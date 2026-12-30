"""Provider registry endpoints (RFC-004 §12.2).

All routes hang off the ApiV1 blueprint (authentication enforced by its
before_request handler). The `run` provider name is reserved at registration
so POST /providers/run (the heartbeat entry point) stays unambiguous.
"""

import logging

from flask import Blueprint, g, jsonify, request
from werkzeug.exceptions import RequestEntityTooLarge

from system.core import get_core
from system.exceptions import ValidationError

from .. import provider_registry, provider_runtime
from ..attachments import attachment_store
from ..config import settings
from ..middleware.api_keys import get_api_key_by_id
from ..middleware.decorators import _authenticate_jwt
from ..schemas.provider import (
    PushEventsRequest,
    RegisterAccountRequest,
    RegisterProviderRequest,
    ScopePolicyRequest,
    UpdateAccountRequest,
    UpdateProviderRequest,
)
from ..validation import validate_request

logger = logging.getLogger(__name__)

providers_bp = Blueprint("providers", __name__, url_prefix="/providers")


@providers_bp.post("")
@validate_request
def register_provider(data: RegisterProviderRequest):
    """Register a data provider.

    Operator-gated (JWT only): registering ingestion code is a trust act
    (RFC-015 §2.1 #6) — D1's invariant applied to those who shape it, the
    same gate PUT /<name>/scope-policy and POST /<name>/accounts already
    carry. API keys keep full read and run-trigger access (#58).

    The server validates the registration at the door: module must be
    importable in the server environment, class must conform to the Provider
    Protocol; derived capabilities are stored in the manifest.

    Returns:
        201: Stored manifest (echo of payload + server-assigned fields:
             capabilities, registered_at, last_run_id, last_run_at,
             last_status, next_due_at)
        400: Validation error (bad schema, unimportable module, Protocol
             mismatch, reserved name)
        409: Name already registered
    """
    _authenticate_jwt()
    return jsonify(provider_registry.register_provider(data)), 201


@providers_bp.get("")
def list_providers():
    """List registered providers with status."""
    providers = provider_registry.list_providers()
    return jsonify({"providers": providers, "count": len(providers)})


@providers_bp.get("/<name>")
def get_provider(name: str):
    """Get a single provider manifest by name."""
    return jsonify(provider_registry.get_provider(name))


@providers_bp.patch("/<name>")
@validate_request
def update_provider(name: str, data: UpdateProviderRequest):
    """Update mutable provider fields (enabled, interval, description, config).

    module and class are immutable — re-register instead (once deletion
    exists; today a duplicate name 409s, so treat rename as future work).
    """
    return jsonify(provider_registry.update_provider(name, data))


@providers_bp.delete("/<name>")
def retire_provider(name: str):
    """Retire a provider — hard delete of its registry rows (api#117).

    Operator-gated (JWT only; API keys are never accepted): retiring
    ingestion code and revoking the keys it minted is a trust act
    (RFC-015 §2.1 #6 / RFC-010 D1) — the same gate as POST ""
    registration.

    The providers row and its provider_accounts rows are removed (the
    HACM credentials they reference stay operator-managed); every
    api_key minted by the provider's enrollments is revoked (revoked_at
    stamped, rows preserved). Run history and enrollment records are
    kept — the preserved rows plus the server warning line are the audit
    trail. Refused with 409 while a run is in flight. The name is freed:
    re-registration and enrollment intake both work again.

    Returns:
        200: {"retired": <name>, "accounts_removed": <n>,
              "keys_revoked": [{"id", "name"}, ...]}
        401: Not operator-authenticated (JWT required)
        404: Unknown provider
        409: A run is in flight for this provider
    """
    _authenticate_jwt()
    return jsonify(provider_registry.retire_provider(name))


@providers_bp.get("/<name>/runs")
def list_provider_runs(name: str):
    """List recent runs for a provider, newest first (RFC-015 §3.2).

    Read-only operational visibility (RFC-015 §2.2 — the operator's
    verification instrument for delegated run triggers). Matches provider
    GET's principal class: any authenticated principal may read.

    Query params:
        account_id: filter to one account ('' selects provider-level runs)
        status: 'running' | 'success' | 'failed'
        limit: row cap (default 50, hard cap 200)

    Returns:
        200: {"runs": [...], "count": n}
        404: Unknown provider
        400: Bad status filter
    """
    account_id = request.args.get("account_id")
    status = request.args.get("status")
    raw_limit = request.args.get("limit", "50")
    try:
        limit = int(raw_limit)
    except ValueError:
        from system.exceptions import ValidationError

        raise ValidationError(
            f"limit must be an integer, got {raw_limit!r}",
            {"limit": raw_limit},
        ) from None
    runs = provider_registry.list_runs(
        name, account_id=account_id, status=status, limit=limit
    )
    return jsonify({"runs": runs, "count": len(runs)})


@providers_bp.put("/<name>/scope-policy")
@validate_request
def set_scope_policy(name: str, data: ScopePolicyRequest):
    """Set a provider's scope policy (RFC-011 §4.8, item 4). Operator-gated:
    JWT only — a provider's labeling policy is boundary configuration, and
    boundary configuration is operator-governed (D1's invariant applied to
    those who shape it).

    The policy applies at fact creation in the provider runtime: ordered
    first-match-wins rules over the created fact's data+metadata fields,
    default catch-all → triage when omitted (ratified default — fail-closed).

    Returns:
        Updated manifest including the stored scope_policy
    """
    _authenticate_jwt()
    policy = {"rules": [rule.model_dump() for rule in data.rules]}
    if data.default is not None or "default" in data.model_fields_set:
        policy["default"] = data.default
    return jsonify(provider_registry.set_scope_policy(name, policy))


def _trigger_tagging() -> tuple[str | None, str | None]:
    """(authenticating key name, external app id) for run tagging
    (RFC-012 tagging, operator directive 2026-11-28).

    Every lane tags itself: the authenticating key's name travels with the
    run. An external app additionally self-describes via the
    X-External-App-Id header — recorded verbatim (≤200 chars), never
    validated: we don't presume how the app manages its automations. An
    empty/oversized-stripped value is treated as absent.
    """
    key_name = None
    key_id = getattr(g, "api_key_id", None)
    if key_id:
        with get_core() as core:
            key = get_api_key_by_id(core._conn, key_id)
        key_name = key.name if key else None
    app_id = (request.headers.get("X-External-App-Id") or "").strip()[:200] or None
    return key_name, app_id


@providers_bp.post("/run")
def run_due_providers():
    """Run all due work (heartbeat entry point).

    The systemd ingest timer pokes this endpoint; the server decides
    due-ness from intervals against last_run_at — provider-level for
    account-less providers, per-account for account-backed ones (RFC-012
    §4.5). Runs execute in background threads; this returns immediately.

    The authenticating key's name is recorded on every run
    (triggered_by_key); an external app may self-describe via
    X-External-App-Id (recorded verbatim as external_app_id).
    """
    key_name, app_id = _trigger_tagging()
    return jsonify(provider_runtime.run_all_due(
        triggered_by="heartbeat",
        triggered_by_key=key_name,
        external_app_id=app_id,
    )), 202


@providers_bp.post("/<name>/run")
def run_provider(name: str):
    """Trigger runs for a specific provider (manual, even if not yet due).

    Account-less providers start one provider-level run. Account-backed
    providers start every active account in parallel (RFC-012 §4.5).

    When the caller presents an X-External-App-Id header the run is
    tagged triggered_by='external-app' with the header value recorded
    verbatim (external_app_id) — the app self-describes, we don't
    presume how it manages its automations. Otherwise triggered_by is
    'manual'.

    Returns:
        202: Provider-level {"name", "run_id", "status": "running"} or
             account-backed {"name", "triggered": [...], "skipped": [...]}
        404: Unknown provider
        409: Single-flight lock held (provider-level only; account runs
             report collisions per account inside "skipped")
    """
    key_name, app_id = _trigger_tagging()
    return jsonify(provider_runtime.start_provider_run(
        name,
        triggered_by="external-app" if app_id else "manual",
        triggered_by_key=key_name,
        external_app_id=app_id,
    )), 202


# ============================================================================
# Push lane (remote provider nodes — provider_push / artifact_write)
# ============================================================================


@providers_bp.post("/<name>/push")
@validate_request
def push_events(name: str, data: PushEventsRequest):
    """Push ingest events to a push provider (remote provider nodes).

    The provider_push lane — MG Android / Terrarium Android are the first
    remote nodes, whose provider code lives on the device, so ingest is
    HTTP: events arrive here and flow through the SAME runtime pipeline as
    a server-side provider's sync yields (SG-7 scope_policy labeling,
    provider_runs bookkeeping, per-key triggered_by tagging). Unlike the
    run endpoints this processes synchronously and answers with the FINAL
    run state: a push batch is small (events are capped), while a
    server-side sync can take minutes.

    Auth: any authenticated principal (operator JWT or unrestricted API
    key), or a restricted key carrying the provider_push capability. The
    run records the authenticating key's name (triggered_by_key) —
    attribution travels with the label.

    Delivery is at-least-once: facts commit individually, so a mid-batch
    failure leaves earlier events stored and the client redelivers the
    batch; redelivery dedupes on File sha256 and on Event data.event_uuid
    (events_deduped), and a contained_by parent re-links when it arrives.

    Event shapes (envelope pinned by PushEventsRequest):
      fact:   {"type", "data", "metadata", "realized_at"?, "canonical_at"?}
      entity: {"op": "upsert_entity"|"retire_entity", "type", "key",
               "data", "metadata"} — the provider must declare the
               matching entity capability at registration.

    Returns:
        200: {"name", "run_id", "status": "success",
              "detail": {facts_inserted, facts_deduped, entities_*,
                         relations_created, events_deduped},
              "facts": [{"uuid", "deduped"}...]}
        400: Not a push provider, empty/oversized batch, or malformed
             event — raised BEFORE the run is claimed (zero writes)
        404: Unknown provider
        409: Single-flight lock held for this (provider, account)
    """
    key_name, app_id = _trigger_tagging()
    return jsonify(provider_runtime.execute_push(
        name,
        # Pydantic dumps optional fields as explicit nulls; the runtime
        # contract treats absent and null alike (an explicit realized_at
        # null must mean "now", not a NULL column), so strip top-level
        # Nones at the boundary.
        [
            {key: value for key, value in event.model_dump().items()
             if value is not None}
            for event in data.events
        ],
        account_id=data.account_id,
        triggered_by="external-app",
        triggered_by_key=key_name,
        external_app_id=app_id,
    ))


@providers_bp.post("/<name>/files")
def upload_file(name: str):
    """Upload file bytes to a push provider (artifact_write lane).

    Remote nodes with byte custody (phone photos/recordings, Terrarium
    Android downloads) POST raw bytes; the endpoint writes them into the
    shared content-addressed AttachmentStore and lands a File fact through
    the same pipeline as every other attachment lane — within-scope sha256
    dedupe (memogarden#23), SG-7 policy labeling, run bookkeeping. Downstream
    postprocessing (docling extract → Document + Artifact) picks the file up
    through the same idempotence gates it applies to provider-minted files.

    Auth: any authenticated principal, or a restricted key carrying the
    artifact_write capability (distinct from provider_push — a lane that
    may push events need not upload bytes, and vice versa).

    Query params:
        filename: required original filename (its extension feeds the
            store's safe-extension handling; stored as data.filename/title)
        mime_type: optional MIME type, stored as data.mime_type (the
            request's own Content-Type is the transport's, not the file's)
        parent_uuid: optional Soil item uuid — the File fact inherits the
            parent's CURRENT scopes (metadata.parent_uuid ladder) and gains
            a contained_by relation; the parent must already exist
        account_id: optional provider account binding (RFC-012)

    Body: raw bytes; over settings.max_upload_bytes is a 413 (Flask's
    global MAX_CONTENT_LENGTH guards every route beyond that).

    Returns:
        200: {"name", "run_id", "status", "file_uuid", "sha256", "size",
              "deduped", "detail"} — deduped=true means the bytes already
              had a live File fact in this scope set; file_uuid is the
              canonical (existing) id in that case
        400: Missing filename, empty body, or not a push provider
        404: Unknown provider
        409: Single-flight lock held
        413: Body over the upload/server cap
    """
    manifest = provider_registry.get_provider(name)  # 404 if unknown
    if manifest.get("transport") != provider_registry.PUSH_TRANSPORT:
        raise ValidationError(
            f"provider '{name}' is not a push provider — file uploads are "
            "the artifact_write lane of remote provider nodes",
            {"name": name},
        )
    filename = (request.args.get("filename") or "").strip()
    if not filename:
        raise ValidationError(
            "filename query parameter is required", {"name": name}
        )
    mime_type = (request.args.get("mime_type") or "").strip()[:120] or None
    parent_uuid = (request.args.get("parent_uuid") or "").strip() or None
    account_id = (request.args.get("account_id") or "").strip()

    data = request.get_data(cache=False)
    if not data:
        raise ValidationError("empty upload body", {"name": name})
    if len(data) > settings.max_upload_bytes:
        raise RequestEntityTooLarge

    content_path, sha256 = attachment_store().write(data, filename)
    metadata: dict = {}
    if parent_uuid:
        metadata["parent_uuid"] = parent_uuid
    if account_id:
        metadata["account"] = account_id
    event = {
        "type": "File",
        "data": {
            "filename": filename,
            "mime_type": mime_type,
            "size": len(data),
            "sha256": sha256,
            "title": filename,
            "content_path": content_path,
        },
        "metadata": metadata,
    }
    key_name, app_id = _trigger_tagging()
    result = provider_runtime.execute_push(
        name,
        [event],
        account_id=account_id,
        triggered_by="external-app",
        triggered_by_key=key_name,
        external_app_id=app_id,
    )
    facts = result.get("facts") or []
    file_uuid = facts[0]["uuid"] if facts else None
    deduped = bool(facts and facts[0]["deduped"])
    return jsonify({
        "name": name,
        "run_id": result["run_id"],
        "status": result["status"],
        "file_uuid": file_uuid,
        "sha256": sha256,
        "size": len(data),
        "deduped": deduped,
        "detail": result["detail"],
    })


# ============================================================================
# Provider accounts (RFC-012 §6.1)
# ============================================================================


@providers_bp.post("/<name>/accounts")
@validate_request
def register_account(name: str, data: RegisterAccountRequest):
    """Bind an upstream account to a provider (RFC-012).

    Tokens never transit the API: consent happens CLI-local and the secret
    lives in HACM under `credential_ref` (default {platform}:{subject}).
    The subject must already be verified against that credential by the
    linking flow (INV-3) — the server records the binding, it does not
    attest it.

    Returns:
        201: Stored account manifest
        400: Bad schema, or platform rejected by the provider class
        404: Unknown provider
        409: (provider, subject) already registered
    """
    return jsonify(provider_registry.register_account(name, data)), 201


@providers_bp.get("/<name>/accounts")
def list_accounts(name: str):
    """List a provider's account bindings with status (RFC-012)."""
    accounts = provider_registry.list_accounts(name)
    return jsonify({"accounts": accounts, "count": len(accounts)})


@providers_bp.get("/<name>/accounts/<account_id>")
def get_account(name: str, account_id: str):
    """Get one account binding (RFC-012)."""
    return jsonify(provider_registry.get_account(name, account_id))


@providers_bp.patch("/<name>/accounts/<account_id>")
@validate_request
def update_account(name: str, account_id: str, data: UpdateAccountRequest):
    """Update mutable account fields (label, status, config, scope_policy,
    interval).

    `scope_policy` is operator-gated (JWT only, checked below) — a scope
    label is authority-boundary configuration, same invariant as
    PUT /providers/{name}/scope-policy. The other mutable fields accept
    JWT or API key as before. platform/subject/credential_ref are
    immutable — remove and re-register instead (the credential they
    reference is operator-managed in HACM).
    """
    if "scope_policy" in data.model_fields_set:
        _authenticate_jwt()
    return jsonify(provider_registry.update_account(name, account_id, data))


@providers_bp.delete("/<name>/accounts/<account_id>")
def remove_account(name: str, account_id: str):
    """Delete an account binding (RFC-012).

    Removes the registry row only — the HACM credential it references is
    operator-managed (custody operations stay on the host side, INV-2).
    """
    provider_registry.remove_account(name, account_id)
    return "", 204


@providers_bp.post("/<name>/accounts/<account_id>/verify")
def verify_account(name: str, account_id: str):
    """Probe an account's credential health server-side (RFC-012 §6.1).

    Delegates to the provider's verify_account hook. A passing probe
    re-activates a needs_reauth account; a failing probe parks it there.

    Returns:
        200: Updated account manifest (status/error/last_verified_at)
        400: Provider has no verify_account hook
        404: Unknown provider or account
    """
    return jsonify(provider_runtime.verify_account(name, account_id))


@providers_bp.post("/<name>/accounts/<account_id>/run")
def run_account(name: str, account_id: str):
    """Trigger a run for one specific account (manual, RFC-012 §6.1).

    Returns:
        202: {"name", "account_id", "subject", "run_id", "status": "running"}
        404: Unknown provider or account
        409: A run is already in flight for this (provider, account)
    """
    return jsonify(
        provider_runtime.start_run(name, triggered_by="manual", account_id=account_id)
    ), 202
