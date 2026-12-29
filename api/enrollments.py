"""App enrollment service (RFC-018): the pending store behind the grant flow.

The enrollments table (schema 20261211) is infrastructure state alongside
providers/api_keys — deliberately outside the entity/delta machinery. This
module owns the lifecycle:

    intake (public) → PENDING → review (JWT: approve/reject) → APPROVED
                    → claim (public, claim token) → CLAIMED → live key

Flow shape (RFC-018 §6 + the device-flow correction): the claim token is
minted AT INTAKE and returned to the app exactly once; the app holds it,
polls GET /<id> until 'approved', then POSTs it to /claim to receive its
API key exactly once. The console operator never handles credential
material — approval is the only operator act.

Credential minting (the one subtlety): approval ATOMICALLY creates the
provider row and the api_keys row (RFC-018 §6 step 4 — approval is the
trust act; INV-1's carve-out), but the plaintext key material is never
stored. It is DERIVED: HMAC(server secret, key id + claim-token hash), a
pure function the claim verb recomputes once from the stored hash. This
reconciles "approval atomically mints" with the single-show discipline
(plaintext exists only in the claim response; at rest there is only
bcrypt). The claim NULLs the stored claim-token hash, so post-claim the
key is unreconstructable even with the server secret — the derivation
window is exactly approve→claim, bounded by the claim TTL and the
sweep's revoke. A leaked claim token pre-claim is the standing risk
either way — it redeems once, then status='claimed' locks the row.
Unclaimed approvals expire as decision records: the sweep and the lazy
claim-path expiry revoke the minted key row alongside flipping the
enrollment to 'expired' (RFC-018 §6 step 5 / §10: never a live key
nobody picked up).

Audit posture (RFC-008 audit-after-state): the operator-attributed Action
fact is written AFTER the core txn commits — a crash between them loses
only the audit line, never atomicity.

Abuse posture (RFC-018 §10): intake is rate-limited per source IP (in-
process sliding window — single-sync-worker deployment, so process-local
is the whole world) and the pending queue is depth-bounded; overflow fails
closed with 429 envelopes assembled at the route layer. TTL expiry is
lazy (checked when touched) plus the startup sweep.
"""

import hashlib
import hmac
import json
import logging
import re
import sqlite3
import threading
import time
from collections import deque
from datetime import datetime, timedelta

from system.core import get_core
from system.exceptions import (
    LockConflictError,
    PermissionDenied,
    ResourceNotFound,
    ValidationError,
)
from utils import hash_chain, isodatetime, secret, uid
from utils.scope import resolve_scope_ref

from . import instance_identity
from .config import settings
from .middleware.api import _record_identity_action
from .middleware.api_keys import (
    get_api_key_prefix,
    hash_api_key,
    verify_api_key,
)
from .middleware.platform import get_instance_id
from .provider_registry import RESERVED_NAMES, get_provider
from .schemas.enrollment import ApproveRequest, EnrollRequest

logger = logging.getLogger(__name__)

# Same slug grammar as the registry's name column (schemas/sql/core.sql).
_NAME_PATTERN = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")

# Restricted-key classes an app may ask for (E3 vocabulary minus
# provider_run — an enrolled app ingests, it does not trigger runs).
ENROLLABLE_CAPABILITIES = frozenset({"provider_push", "artifact_write"})
# Push provider row's declared entity-lane vocabulary (registry's).
ENROLLABLE_PROVIDER_CAPABILITIES = frozenset({"upsert_entities", "retire_entities"})
# Client-app capability vocabulary (client-platform spec §10.2): what the
# client_app class asks for. Mint-time class-consistency is defense in
# depth — the Pydantic Literals pin the union vocabulary.
CLIENT_APP_CAPABILITIES = frozenset({"mg_api", "sse", "app_drain"})

_COLUMNS = (
    "id, provider_name, display_name, device_fingerprint, status, requested, "
    "approved, decided_at, decided_by, expires_at, claim_token_hash, "
    "claim_expires_at, api_key_id, source_ip, created_at, updated_at"
)


# ============================================================================
# Route-layer conversion exceptions (410 / 429 envelopes)
# ============================================================================
# No new MemoGardenError subclasses: these stay module-local and the ROUTE
# converts them to their HTTP envelopes, keeping exception→status mapping
# out of the service layer.


class EnrollmentGone(Exception):
    """The enrollment expired (pending TTL out, or approved-unclaimed past
    the claim TTL). Route converts to a 410 Expired envelope."""

    def __init__(self, message: str, details: dict | None = None):
        super().__init__(message)
        self.message = message
        self.details = details or {}


class EnrollmentRateLimited(Exception):
    """Intake rate limit tripped for this source IP. Route converts to a
    429 RateLimited envelope (details.code = 'rate_limited')."""

    def __init__(self, message: str = "too many enrollment requests",
                 details: dict | None = None):
        super().__init__(message)
        self.message = message
        self.details = details or {}


class EnrollmentQueueFull(Exception):
    """Pending queue at depth. Route converts to a 429 QueueFull envelope
    (details.code = 'queue_full') — overflow fails closed (RFC-018 §10)."""

    def __init__(self, message: str = "enrollment queue is full, try again later",
                 details: dict | None = None):
        super().__init__(message)
        self.message = message
        self.details = details or {}


# ============================================================================
# Intake rate limiter — per-source-IP sliding window, process-local
# ============================================================================

_RATE_LOCK = threading.Lock()
_RATE_HITS: dict[str, deque[float]] = {}
_RATE_WINDOW_SECONDS = 3600.0


def enforce_rate_limit(source_ip: str | None) -> None:
    """Sliding-window rate check for the public intake.

    Source note: behind the tada tunnel the socket peer (and thus
    request.remote_addr) collapses to a localhost address, so in that
    topology this enforces a per-INSTANCE limit rather than a per-client
    one — acceptable v1 posture (20/hour is ample for a personal
    system's device churn) and it fails closed. X-Forwarded-For parsing
    is a later refinement (only sane with a trusted-proxy count).

    Raises:
        EnrollmentRateLimited: When the source already made
            settings.enrollment_rate_limit_per_hour intakes in the last
            hour. A configured limit below 1 denies all intakes.
    """
    limit = settings.enrollment_rate_limit_per_hour
    now = time.monotonic()
    key = source_ip or "unknown"
    with _RATE_LOCK:
        hits = _RATE_HITS.setdefault(key, deque())
        while hits and now - hits[0] > _RATE_WINDOW_SECONDS:
            hits.popleft()
        if len(hits) >= limit:
            raise EnrollmentRateLimited()
        hits.append(now)


def reset_rate_limiter() -> None:
    """Clear the rate window (test isolation; harmless in production)."""
    with _RATE_LOCK:
        _RATE_HITS.clear()


# ============================================================================
# Helpers
# ============================================================================


def _now() -> str:
    return isodatetime.now()


def _now_plus(minutes: int) -> str:
    """Current UTC plus ``minutes``, as an ISO string (TTL columns)."""
    base = datetime.fromisoformat(isodatetime.now())
    return isodatetime.to_timestamp(base + timedelta(minutes=minutes))


def _parse_json(raw: str | None) -> dict:
    if not raw:
        return {}
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return {}


def _public_manifest(row) -> dict:
    """The app-facing manifest: status-poll shape. NEVER carries requested/
    approved detail, token hashes, key ids, or source forensics."""
    manifest = {
        "id": row["id"],
        "status": row["status"],
        "provider_name": row["provider_name"],
        "display_name": row["display_name"],
        "created_at": row["created_at"],
        "expires_at": row["expires_at"],
    }
    if row["decided_at"]:
        manifest["decided_at"] = row["decided_at"]
    return manifest


def _review_manifest(row) -> dict:
    """The operator-facing manifest (console review card + audit): adds the
    request context, the decision record, and intake forensics."""
    manifest = _public_manifest(row)
    manifest.update({
        "device_fingerprint": row["device_fingerprint"],
        "source_ip": row["source_ip"],
        "requested": _parse_json(row["requested"]),
        # Enrollment class discriminator (client-platform spec §10.5):
        # the review card renders it; legacy rows read back as provider.
        "target_class": _parse_json(row["requested"]).get(
            "target_class", "provider_node"
        ),
        "decided_at": row["decided_at"],
        "decided_by": row["decided_by"],
        "api_key_id": row["api_key_id"],
    })
    if row["approved"]:
        manifest["approved"] = _parse_json(row["approved"])
    return manifest


def _get_row(conn, enrollment_id: str):
    return conn.execute(
        f"SELECT {_COLUMNS} FROM enrollments WHERE id = ?",
        (enrollment_id,),
    ).fetchone()


def _derive_enrolled_key(claim_token_hash: str, key_id: str) -> str:
    """Derive the enrolled key's plaintext from stored state + server secret.

    See the module docstring: approval mints the api_keys row atomically
    (RFC-018 §6 step 4) while the plaintext exists only as this pure
    function, recomputed once by the claim verb. Domain-separated HMAC;
    the JWT secret is the server-side secret input (one-way — derivation
    reveals nothing about it).
    """
    digest = hmac.new(
        settings.jwt_secret_key.encode(),
        f"enrollment-key:{key_id}:{claim_token_hash}".encode(),
        hashlib.sha256,
    ).hexdigest()
    # api#113: embed the key id (hyphenless hex) so verify routes by
    # api_keys.id — the same single mint format as create_api_key.
    return f"{secret.API_KEY_PREFIX}_agent_{key_id.replace('-', '')}_{digest}"


# ============================================================================
# Satellite registration profile (satellite handshake spec §4, Phase-1 D4)
# ============================================================================

# The verify-before-sign payload a type: satellite intake must carry —
# the identity key's possession proof (app_pubkey + mint self-sig over
# the rebuilt mint string v2) plus the TLS key's CSR, bound by
# tls_spki_hash. Verified IN THIS ORDER (spec §3 wire rules first, then
# hygiene, then signatures) BEFORE anything is stored as mintable.
_SATELLITE_PAYLOAD_FIELDS = (
    "app_pubkey",
    "mint_sig",
    "ext",
    "tls_spki_hash",
    "csr_pem",
)


def _verify_satellite_payload(payload: EnrollRequest) -> dict:
    """Verify a satellite registration payload, fail closed.

    Gates (satellite spec §3/§4, each a wire rule before any rebuild):
    the payload fields are present; strict base64 on pubkey/sig (44/88
    char forms); tls_spki_hash lowercase hex sha256; ext parses as a
    JSON object string with the §3 verifier policy (any critical-listed
    key rejects — a v1 verifier understands none); small-order/
    canonical check on app_pubkey; the mint self-signature over the
    REBUILT mint string v2 with THIS instance's id (the anti-replay
    binding) verifies under app_pubkey; the CSR parses, self-signature
    verifies, and its SPKI hash equals the mint string's tls_spki_hash.
    Subject and requested extensions are IGNORED, never honored.

    Returns:
        The validated material (verbatim strings), stored with the
        enrollment row so approval can mint without re-verification.

    Raises:
        ValidationError: any gate fails (→ 400; nothing stored).
    """
    missing = [
        field
        for field in _SATELLITE_PAYLOAD_FIELDS
        if getattr(payload, field) is None
    ]
    if missing:
        raise ValidationError(
            "satellite registration requires the verify-before-sign payload",
            {"code": "satellite_payload_missing", "missing": missing},
        )

    # Grammar gates first (spec §3: checked BEFORE any canonical-string
    # rebuild), then the small-order hygiene (D2), then the signatures.
    app_pubkey_raw = instance_identity.strict_b64_decode(payload.app_pubkey)
    if (
        app_pubkey_raw is None
        or len(app_pubkey_raw) != 32
        or len(payload.app_pubkey) != instance_identity._PUBKEY_B64_LEN
    ):
        raise ValidationError(
            "app_pubkey is not strict base64 of 32 raw bytes",
            {"code": "satellite_grammar"},
        )
    instance_identity.validate_ed25519_pubkey(app_pubkey_raw)
    instance_identity.verify_mint_self_signature(
        get_instance_id(),
        payload.app_pubkey,
        payload.tls_spki_hash,
        payload.ext,
        payload.mint_sig,
    )

    csr = instance_identity.load_pkcs10_csr(payload.csr_pem)
    instance_identity.verify_csr_self_signature(csr)
    spki_hash = instance_identity.csr_spki_sha256(csr)
    if spki_hash != payload.tls_spki_hash:
        raise ValidationError(
            "tls_spki_hash does not match the CSR public key's SPKI — "
            "the mint string does not vouch for this TLS key",
            {
                "code": "csr_spki_mismatch",
                "tls_spki_hash": payload.tls_spki_hash,
                "csr_spki_sha256": spki_hash,
            },
        )
    return {field: getattr(payload, field) for field in _SATELLITE_PAYLOAD_FIELDS}


# ============================================================================
# Intake (public)
# ============================================================================


def create_enrollment(payload: EnrollRequest, source_ip: str | None) -> dict:
    """Register a linking request — the flow's one unauthenticated write.

    Creates inert pending state only (RFC-010 INV-1 carve-out: no identity,
    no grant, no credential). Returns the app-facing manifest plus the
    claim token IN PLAINTEXT, exactly once — the app holds it for the
    completion step (device-flow shape).

    Raises:
        ValidationError: Bad slug, reserved name, or capability vocabulary
            violation (the Pydantic schema is the first gate; this is
            defense in depth).
        LockConflictError: Name already a REGISTERED provider (409 —
            conflict, not malformed payload).
        EnrollmentQueueFull: Pending queue at settings.enrollment_max_pending.
    """
    name = payload.provider_name
    if not _NAME_PATTERN.match(name):
        raise ValidationError(
            f"provider name '{name}' must match ^[a-z][a-z0-9_-]{{0,63}}$",
            {"provider_name": name},
        )
    if name in RESERVED_NAMES:
        raise ValidationError(
            f"provider name '{name}' is reserved",
            {"provider_name": name, "reserved": sorted(RESERVED_NAMES)},
        )
    try:
        get_provider(name)
    except ResourceNotFound:
        pass  # free
    else:
        raise LockConflictError(
            f"name '{name}' is already a registered provider",
            {"provider_name": name},
        )

    wants = payload.wants
    if payload.target_class == "client_app":
        # client_app class consistency (client-platform spec §10.2): the
        # vocabulary is the client-app set, at least one capability is
        # required (client-app keys are capability-scoped, never
        # unrestricted), and the provider entity-lane vocabulary does not
        # apply — a client_app mints an Agent, not a providers row.
        unknown_caps = set(wants.capabilities) - CLIENT_APP_CAPABILITIES
        if unknown_caps:
            raise ValidationError(
                "unknown capabilities requested",
                {
                    "capabilities": sorted(unknown_caps),
                    "allowed": sorted(CLIENT_APP_CAPABILITIES),
                },
            )
        if not wants.capabilities:
            raise ValidationError(
                "client_app enrollment must request at least one capability — "
                "client-app keys are capability-scoped",
                {"target_class": "client_app"},
            )
        if wants.provider_capabilities:
            raise ValidationError(
                "provider_capabilities apply only to provider_node enrollments",
                {"target_class": "client_app"},
            )
    else:
        # provider_node (the default class): the existing check, unchanged.
        unknown_caps = set(wants.capabilities) - ENROLLABLE_CAPABILITIES
        unknown_pcaps = (
            set(wants.provider_capabilities) - ENROLLABLE_PROVIDER_CAPABILITIES
        )
        if unknown_caps or unknown_pcaps:
            raise ValidationError(
                "unknown capabilities requested",
                {
                    "capabilities": sorted(unknown_caps),
                    "provider_capabilities": sorted(unknown_pcaps),
                    "allowed": sorted(ENROLLABLE_CAPABILITIES),
                    "allowed_provider_capabilities": sorted(
                        ENROLLABLE_PROVIDER_CAPABILITIES
                    ),
                },
            )

    # Satellite registration profile (satellite handshake spec §4,
    # Phase-1 D4): a type: satellite manifest is a push-transport
    # provider node (target_class provider_node) and must carry the
    # verify-before-sign payload — mint self-sig + CSR self-sig + SPKI
    # binding, verified BEFORE anything is stored as mintable (fail
    # closed → 400). Non-satellite types keep the default path unchanged.
    satellite_material = None
    if payload.type == "satellite":
        if payload.target_class != "provider_node":
            raise ValidationError(
                "type: satellite requires target_class provider_node "
                "(a satellite is a push-transport provider node)",
                {
                    "code": "satellite_target_class",
                    "target_class": payload.target_class,
                },
            )
        satellite_material = _verify_satellite_payload(payload)

    now = _now()
    pending_depth = _pending_depth()
    if pending_depth >= settings.enrollment_max_pending:
        logger.info("Enrollment intake rejected: queue full (%d pending)", pending_depth)
        raise EnrollmentQueueFull()

    enrollment_id = secret.generate_uuid()
    # The claim token: the app's redemption credential, hashed at rest,
    # returned ONCE here (RFC-018 §6 as revised — token minted at intake).
    claim_token = secret.generate_token()
    expires_at = _now_plus(settings.enrollment_pending_ttl_minutes)

    with get_core() as core, core.write_txn():
        # The requested JSON is the payload column of record (the repo's
        # convention): capabilities + class ride here already; the
        # manifest type joins them (RFC-004 §12.2 amended), and a
        # satellite intake adds the VERIFIED material under "satellite"
        # so approval can mint without re-verification (D4/D5).
        requested_json = {
            "capabilities": list(wants.capabilities),
            "provider_capabilities": list(wants.provider_capabilities),
            "scope_grants": list(wants.scope_grants),
            # Enrollment class (client-platform spec §10.5) rides in
            # the requested JSON — no schema change; legacy rows
            # without the key read back as "provider_node" via
            # .get("target_class", "provider_node").
            "target_class": payload.target_class,
            # Manifest type (RFC-004 §12.2 as amended by the satellite
            # handshake spec v0.3 §4); legacy rows read back "server".
            "type": payload.type,
        }
        if satellite_material is not None:
            requested_json["satellite"] = satellite_material
        core._conn.execute(
            """INSERT INTO enrollments
               (id, provider_name, display_name, device_fingerprint, status,
                requested, expires_at, claim_token_hash, source_ip,
                created_at, updated_at)
               VALUES (?, ?, ?, ?, 'pending', ?, ?, ?, ?, ?, ?)""",
            (
                enrollment_id,
                name,
                payload.display_name,
                payload.device_fingerprint,
                json.dumps(requested_json),
                expires_at,
                hash_api_key(claim_token),
                source_ip,
                now,
                now,
            ),
        )

    logger.info(
        "Enrollment intake: %s (provider=%s, ip=%s)",
        enrollment_id, name, source_ip,
    )
    row = _read_row(enrollment_id)
    manifest = _public_manifest(row)
    manifest["claim_token"] = claim_token  # plaintext, shown once
    return manifest


def _pending_depth() -> int:
    with get_core() as core:
        row = core._conn.execute(
            "SELECT COUNT(*) AS n FROM enrollments WHERE status = 'pending'"
        ).fetchone()
        return row["n"]


def _read_row(enrollment_id: str):
    with get_core() as core:
        return _get_row(core._conn, enrollment_id)


# ============================================================================
# Review (operator JWT)
# ============================================================================


def list_pending() -> list[dict]:
    """Pending enrollments, newest first, with review-card context."""
    with get_core() as core:
        rows = core._conn.execute(
            f"SELECT {_COLUMNS} FROM enrollments WHERE status = 'pending' "
            "ORDER BY created_at DESC"
        ).fetchall()
        return [_review_manifest(row) for row in rows]


def get_enrollment(enrollment_id: str) -> dict:
    """One enrollment's app-facing manifest (the poll verb's body).

    Raises:
        ResourceNotFound: Unknown id (404 at the route).
    """
    row = _read_row(enrollment_id)
    if row is None:
        raise ResourceNotFound(
            "enrollment not found", {"enrollment_id": enrollment_id}
        )
    return _public_manifest(row)


def _lazy_expire_pending(conn, enrollment_id: str) -> None:
    """Flip a pending row past its TTL to 'expired' — inside the CALLER's
    write_txn. The caller commits, then raises EnrollmentGone (raising
    inside the txn would roll the flip back)."""
    conn.execute(
        "UPDATE enrollments SET status = 'expired', updated_at = ? "
        "WHERE id = ?",
        (_now(), enrollment_id),
    )


def approve_enrollment(
    enrollment_id: str,
    decided_by: str,
    approved: ApproveRequest | None = None,
) -> dict:
    """Operator approval — the trust act (RFC-018 §6 steps 3-4, JWT-gated
    at the route). Atomic mint inside ONE write_txn:

    - enrollment row → 'approved' with the approved set, decision
      attribution, and the claim window (claim_expires_at);
    - providers row (push transport shape — the enrolled app is a provider
      node; module/class '' and DECLARED capabilities, registry INSERT
      shape replicated because register_provider opens its own txn);
    - ApiKey entity row + api_keys row with exactly the approved grants and
      restricted-key capabilities (create_api_key's INSERT shapes
      replicated for the same reason; the plaintext is derived, never
      stored — see _derive_enrolled_key).

    The claim token is NOT touched: intake minted it; the app already
    holds it. An approved name that collides with a registered provider
    fails the whole txn and the row STAYS PENDING (re-reviewable).

    Args:
        enrollment_id: The pending enrollment.
        decided_by: Operator user id (RFC-010 INV-2 attribution).
        approved: Optional overrides; omitted fields keep the requested
            values (scope_grants given = replaces; [] = no grants).

    Returns:
        The updated review manifest.

    Raises:
        EnrollmentGone: Pending request past its TTL (flipped 'expired').
        LockConflictError: Row already decided, or minted name already
            registered (both 409; a name conflict leaves the row pending).
        ValidationError: Unknown scope references (row stays pending).
    """
    now = _now()
    expired_pending = False
    try:
        with get_core() as core, core.write_txn():
            row = _get_row(core._conn, enrollment_id)
            if row is None:
                raise ResourceNotFound(
                    "enrollment not found", {"enrollment_id": enrollment_id}
                )
            if row["status"] == "pending" and row["expires_at"] < now:
                # Commit the expire flip (below), then answer 410.
                _lazy_expire_pending(core._conn, enrollment_id)
                expired_pending = True
            elif row["status"] != "pending":
                raise LockConflictError(
                    f"enrollment is already {row['status']}",
                    {"enrollment_id": enrollment_id, "status": row["status"]},
                )
            else:
                _mint_approval(
                    core._conn,
                    row,
                    decided_by,
                    approved,
                    now,
                )
    except sqlite3.IntegrityError as e:
        raise LockConflictError(
            f"enrollment mint conflicted: {e}",
            {"enrollment_id": enrollment_id},
        ) from None

    if expired_pending:
        raise EnrollmentGone(
            "enrollment request has expired — submit a new one",
            {"enrollment_id": enrollment_id, "code": "expired"},
        )

    minted = _read_row(enrollment_id)
    approved_set = _parse_json(minted["approved"])
    # RFC-008 audit-after-state: the txn committed; a crash here loses only
    # the audit line. Attribution: the approving operator (g.username set
    # by the route's JWT auth) — the request → decision → credential chain
    # in one Action fact (RFC-010 INV-2).
    action_details = {
        "resource": "enrollment",
        "enrollment_id": enrollment_id,
        "provider_name": approved_set.get("provider_name"),
        "api_key_id": minted["api_key_id"],
        "capabilities": approved_set.get("capabilities", []),
        "provider_capabilities": approved_set.get(
            "provider_capabilities", []
        ),
        "scope_grants": approved_set.get("scope_grants", []),
        "requested": _parse_json(minted["requested"]),
    }
    # client_app mints (client-platform spec §10.5): record the Agent
    # identity the approval created/reused. provider_node details are
    # unchanged.
    if approved_set.get("target_class") == "client_app":
        action_details["agent_id"] = approved_set.get("agent_entity_id")
    _record_identity_action("enrollment_approve", action_details)
    logger.info(
        "Enrollment approved: %s (provider=%s, key=%s) by %s",
        enrollment_id,
        approved_set.get("provider_name"),
        minted["api_key_id"],
        decided_by,
    )
    return _review_manifest(minted)


def _resolve_or_mint_app_agent(conn, row, decided_by: str, mint_name: str,
                               now: str) -> str:
    """The client_app identity leg (client-platform spec §10.5 mint):
    idempotently resolve the Agent entity for app ``mint_name`` —
    ``data.app_id`` is the lookup key (json_extract; thin storage, no new
    unique index — the query IS the mechanism). Found → reuse the uuid
    untouched (the Agent and its grants persist across re-enrollments);
    not found → mint (check-then-insert; single sync worker makes TOCTOU
    moot — same accepted posture as create_agent's label check, RFC-010
    OQ1). INSERT shape replicates create_agent's (core_-prefixed uuid,
    hash-chained entity row)."""
    existing = conn.execute(
        "SELECT uuid FROM entity "
        "WHERE type = 'Agent' AND json_extract(data, '$.app_id') = ?",
        (mint_name,),
    ).fetchone()
    if existing:
        return existing["uuid"]

    agent_data = {
        "label": row["display_name"] or mint_name,
        "owner": decided_by,
        "description": f"client-app enrollment {row['id']} ({mint_name})",
        "app_id": mint_name,
    }
    agent_id = uid.add_core_prefix(secret.generate_uuid())
    entity_hash = hash_chain.compute_entity_hash(
        entity_type="Agent", created_at=now, updated_at=now, previous_hash=None,
    )
    conn.execute(
        """INSERT INTO entity (uuid, type, hash, version,
               created_at, updated_at, data)
           VALUES (?, 'Agent', ?, 1, ?, ?, ?)""",
        (agent_id, entity_hash, now, now, json.dumps(agent_data)),
    )
    return agent_id


def _mint_approval(conn, row, decided_by: str, approved: ApproveRequest | None,
                   now: str) -> None:
    """The mint half of approval, inside the caller's write_txn: resolve
    the approved set, then INSERT providers + ApiKey entity + api_keys and
    flip the enrollment row to 'approved'. Any raise rolls the whole mint
    back and the row stays pending.

    Class discriminator (client-platform spec §10.2/§10.5): provider_node
    rows mint the providers row + key exactly as RFC-018 landed;
    client_app rows mint Agent (idempotent, agent = the app) +
    capability-scoped api key bound to it — apps are clients, not
    provider nodes, so the providers INSERT is skipped."""

    requested = _parse_json(row["requested"])
    target_class = requested.get("target_class", "provider_node")
    key_caps = (approved.capabilities if approved is not None
                and approved.capabilities is not None
                else requested.get("capabilities", []))
    provider_caps = (approved.provider_capabilities if approved is not None
                     and approved.provider_capabilities is not None
                     else requested.get("provider_capabilities", []))
    grant_refs = (approved.scope_grants if approved is not None
                  and approved.scope_grants is not None
                  else requested.get("scope_grants", []))
    mint_name = (approved.provider_name if approved is not None
                 and approved.provider_name
                 else row["provider_name"])

    if mint_name in RESERVED_NAMES:
        raise ValidationError(
            f"provider name '{mint_name}' is reserved",
            {"provider_name": mint_name, "reserved": sorted(RESERVED_NAMES)},
        )
    if mint_name != row["provider_name"] and not _NAME_PATTERN.match(mint_name):
        raise ValidationError(
            f"provider name '{mint_name}' must match ^[a-z][a-z0-9_-]{{0,63}}$",
            {"provider_name": mint_name},
        )

    # Mint-time class consistency (defense in depth — intake validation
    # and the Pydantic Literals are the first gates): the effective
    # approved capability set must belong to the row's class AND, for a
    # client_app row, be non-empty (an empty set would mint an
    # UNRESTRICTED key — empty capabilities skip the E3 gate everywhere —
    # while the client_app mint shape is capability-scoped by normative
    # definition, spec §10.2/§10.5; an operator who truly wants an
    # unrestricted key for a client uses the /api-keys lane). A
    # provider_capabilities override never applies to a client_app row.
    if target_class == "client_app":
        off_class = set(key_caps) - CLIENT_APP_CAPABILITIES
        if off_class:
            raise ValidationError(
                "approved capabilities are not valid for a client_app "
                "enrollment",
                {
                    "target_class": "client_app",
                    "capabilities": sorted(off_class),
                    "allowed": sorted(CLIENT_APP_CAPABILITIES),
                },
            )
        if not key_caps:
            raise ValidationError(
                "client_app approval must carry at least one capability — "
                "client-app keys are capability-scoped",
                {"target_class": "client_app", "enrollment_id": row["id"]},
            )
        if approved is not None and approved.provider_capabilities is not None:
            raise ValidationError(
                "provider_capabilities apply only to provider_node "
                "enrollments",
                {"target_class": "client_app"},
            )
    else:
        off_class = set(key_caps) - ENROLLABLE_CAPABILITIES
        if off_class:
            raise ValidationError(
                "approved capabilities are not valid for a provider_node "
                "enrollment",
                {
                    "target_class": "provider_node",
                    "capabilities": sorted(off_class),
                    "allowed": sorted(ENROLLABLE_CAPABILITIES),
                },
            )

    # Scope refs resolve INSIDE the txn: an unknown ref fails the approval
    # (rollback) and the row stays pending.
    resolved_scopes: list[str] = []
    bad_refs: list[str] = []
    for ref in grant_refs:
        uuid_val = resolve_scope_ref(conn, ref)
        if uuid_val is None:
            bad_refs.append(ref)
        else:
            resolved_scopes.append(uuid_val)
    if bad_refs:
        raise ValidationError(
            f"unknown scope references: {', '.join(bad_refs)}",
            {"scope_grants": bad_refs},
        )

    # Name authority: the registry row is the conflict oracle.
    taken = conn.execute(
        "SELECT 1 FROM providers WHERE name = ?", (mint_name,)
    ).fetchone()
    if taken:
        raise LockConflictError(
            f"provider '{mint_name}' is already registered — "
            "approve with a provider_name override",
            {"enrollment_id": row["id"], "name": mint_name},
        )

    # ---- satellite approval mint (satellite handshake spec §4, D5): the
    # attestation (instance-key-signed, 90 d provisional) + the TLS leaf
    # (internal CA, IP SAN 127.0.0.1 ONLY — structural; CSR-requested
    # SANs are ignored). Runs INSIDE this txn: any raise rolls the whole
    # mint back and the row stays pending (fail closed — including the
    # CA-material-absent typed error). The mint lane's intake already
    # verified the payload (verify-before-sign); approval mints WITHOUT
    # re-verification from the stored material (D4).
    satellite = requested.get("type") == "satellite"
    satellite_material = requested.get("satellite") if satellite else None
    if satellite:
        if target_class != "provider_node":
            # Defense in depth at mint (intake already rejected).
            raise ValidationError(
                "type: satellite requires target_class provider_node",
                {
                    "code": "satellite_target_class",
                    "target_class": target_class,
                },
            )
        if not isinstance(satellite_material, dict):
            raise ValidationError(
                "satellite enrollment carries no verified registration "
                "material",
                {"code": "satellite_material_missing",
                 "enrollment_id": row["id"]},
            )
        # api#115 (handshake spec §5 data path): the satellite's drain
        # rides the app-key lane, so the minted key needs the app_drain
        # capability — granted HERE, approval-side: the device requests
        # only provider_push (frozen wire contract; intake validation is
        # untouched), and the union also guarantees the key can never
        # mint unrestricted (an empty request still carries app_drain,
        # keeping the restricted-key gate armed).
        if "app_drain" not in key_caps:
            key_caps = list(key_caps) + ["app_drain"]
        attested = instance_identity.mint_attestation_document(
            get_instance_id(), satellite_material["app_pubkey"]
        )
        csr = instance_identity.load_pkcs10_csr(satellite_material["csr_pem"])
        leaf_pem = instance_identity.mint_satellite_leaf(csr)
        satellite_mint = {
            "attestation": attested["attestation"],
            "attestation_id": attested["attestation_id"],
            "leaf_pem": leaf_pem,
        }

    # ---- client_app identity leg (spec §10.2/§10.5): before the new key
    # INSERT, inside this same txn — revoke the prior key for this device
    # label (re-enrollment: reinstall/key rotation; the SHOULD of §10.2
    # implemented as always-revoke at mint), then resolve-or-mint the app
    # Agent (idempotent per app; the Agent and its grants persist).
    # api_key_id is only ever set on approved/claimed rows, so the
    # IS NOT NULL filter selects exactly prior live-credential decisions. ----
    agent_entity_id = None
    if target_class == "client_app":
        prior = conn.execute(
            """SELECT DISTINCT api_key_id FROM enrollments
               WHERE provider_name = ? AND device_fingerprint = ?
                 AND id != ? AND api_key_id IS NOT NULL""",
            (mint_name, row["device_fingerprint"], row["id"]),
        ).fetchall()
        for p in prior:
            conn.execute(
                "UPDATE api_keys SET revoked_at = ? WHERE id = ? "
                "AND revoked_at IS NULL",
                (now, p["api_key_id"]),
            )
        agent_entity_id = _resolve_or_mint_app_agent(
            conn, row, decided_by, mint_name, now
        )

    # ---- mint the credential (create_api_key INSERT shapes) ----
    key_id = secret.generate_uuid()
    claim_token_hash = row["claim_token_hash"]
    if not claim_token_hash:
        # Cannot happen through the intake path (the token is minted
        # there); refuse rather than mint an unclaimable key.
        raise ValidationError(
            "enrollment has no claim token to bind the key to",
            {"enrollment_id": row["id"]},
        )
    plain_key = _derive_enrolled_key(claim_token_hash, key_id)
    key_hash = hash_api_key(plain_key)
    key_prefix = get_api_key_prefix(plain_key)
    entity_hash = hash_chain.compute_entity_hash(
        entity_type="ApiKey",
        created_at=now,
        updated_at=now,
        previous_hash=None,
    )
    conn.execute(
        """INSERT INTO entity (uuid, type, hash, version,
               created_at, updated_at, data)
           VALUES (?, 'ApiKey', ?, 1, ?, ?, '{}')""",
        (key_id, entity_hash, now, now),
    )
    grant_entries = [
        {
            "grant_id": secret.generate_uuid(),
            "scope_uuid": scope_uuid,
            "granted_at": now,
            "expires_at": None,
        }
        for scope_uuid in resolved_scopes
    ]
    conn.execute(
        """INSERT INTO api_keys
           (id, user_id, name, description, key_hash, key_prefix,
            agent_entity_id, grants, capabilities, expires_at,
            created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)""",
        (
            key_id,
            decided_by,
            f"enrolled:{mint_name}",
            f"RFC-018 enrollment {row['id']} "
            f"({row['display_name'] or mint_name})",
            key_hash,
            key_prefix,
            # provider_node: NULL (unchanged RFC-018 shape — unbound key);
            # client_app: the app Agent's core_-prefixed uuid (the
            # capability-scoped key is bound to its identity).
            agent_entity_id,
            json.dumps(grant_entries),
            json.dumps(list(key_caps)),
            now,
        ),
    )

    # ---- mint the provider row (register_provider push shape) —
    # provider_node only: a client_app mints NO providers row (apps are
    # clients, not provider nodes — client-platform spec §10.5). ----
    if target_class != "client_app":
        # The manifest type + attestation_id ride the config JSON lane
        # (no type column in the providers DDL — system-repo schema
        # deliberately untouched; RFC-004 §12.2: provider-opaque,
        # references-only). The attestation_id is the audit reference:
        # audit = the provider row (satellite spec §4 A7).
        provider_config = (
            {
                "type": "satellite",
                "attestation_id": satellite_mint["attestation_id"],
            }
            if satellite
            else {}
        )
        conn.execute(
            """INSERT INTO providers
               (name, module, class, transport, interval, enabled,
                description, config, capabilities, registered_at)
               VALUES (?, '', '', 'push', 3600, 1, ?, ?, ?, ?)""",
            (
                mint_name,
                f"RFC-018 enrolled app '{row['display_name'] or mint_name}' "
                f"(enrollment {row['id']})",
                json.dumps(provider_config),
                json.dumps(list(provider_caps)),
                now,
            ),
        )

    # ---- decide the enrollment row ----
    if target_class == "client_app":
        approved_json = json.dumps({
            "provider_name": mint_name,
            "target_class": "client_app",
            "capabilities": list(key_caps),
            "provider_capabilities": [],
            "scope_grants": resolved_scopes,
            "agent_entity_id": agent_entity_id,
        })
    elif satellite:
        # Satellite profile (satellite spec §4): the approved JSON
        # persists the attestation document + the TLS leaf so the claim
        # response can serve them. Public material only (no credential).
        approved_json = json.dumps({
            "provider_name": mint_name,
            "type": "satellite",
            "capabilities": list(key_caps),
            "provider_capabilities": list(provider_caps),
            "scope_grants": resolved_scopes,
            "satellite": satellite_mint,
        })
    else:
        # provider_node approved JSON is UNCHANGED (Android wire compat).
        approved_json = json.dumps({
            "provider_name": mint_name,
            "capabilities": list(key_caps),
            "provider_capabilities": list(provider_caps),
            "scope_grants": resolved_scopes,
        })
    conn.execute(
        """UPDATE enrollments
           SET status = 'approved', approved = ?, decided_at = ?,
               decided_by = ?, claim_expires_at = ?, api_key_id = ?,
               updated_at = ?
           WHERE id = ?""",
        (
            approved_json,
            now,
            decided_by,
            _now_plus(settings.enrollment_claim_ttl_minutes),
            key_id,
            now,
            row["id"],
        ),
    )


def reject_enrollment(enrollment_id: str, decided_by: str) -> dict:
    """Operator rejection — the row becomes a decision record; a
    re-requesting app is a new review (RFC-018 §6).

    Raises:
        EnrollmentGone: Pending request past its TTL (flipped 'expired').
        LockConflictError: Row already decided (409).
    """
    now = _now()
    expired_pending = False
    with get_core() as core, core.write_txn():
        row = _get_row(core._conn, enrollment_id)
        if row is None:
            raise ResourceNotFound(
                "enrollment not found", {"enrollment_id": enrollment_id}
            )
        if row["status"] == "pending" and row["expires_at"] < now:
            # Commit the expire flip, then answer 410 below.
            _lazy_expire_pending(core._conn, enrollment_id)
            expired_pending = True
        elif row["status"] != "pending":
            raise LockConflictError(
                f"enrollment is already {row['status']}",
                {"enrollment_id": enrollment_id, "status": row["status"]},
            )
        else:
            core._conn.execute(
                """UPDATE enrollments
                   SET status = 'rejected', decided_at = ?, decided_by = ?,
                       updated_at = ?
                   WHERE id = ?""",
                (now, decided_by, now, enrollment_id),
            )
    if expired_pending:
        raise EnrollmentGone(
            "enrollment request has expired — submit a new one",
            {"enrollment_id": enrollment_id, "code": "expired"},
        )
    logger.info("Enrollment rejected: %s by %s", enrollment_id, decided_by)
    return _review_manifest(_read_row(enrollment_id))


# ============================================================================
# Claim (public completion step)
# ============================================================================


def claim_enrollment(enrollment_id: str, claim_token: str) -> dict:
    """Complete the flow: the app trades its claim token for its API key,
    exactly once (RFC-018 §6 step 5).

    Terminal states answer as the route's contract expects: expired rows
    → EnrollmentGone (410), decided rows → LockConflictError (409), token
    mismatch → PermissionDenied (403). On success the row locks to
    'claimed' and the derived plaintext key is recomputed and returned —
    the only place key material ever leaves the server.

    Returns:
        {api_key, key_id, provider_name, capabilities, scope_grants} —
        scope_grants are the RESOLVED scope uuids from the approval.
    """
    now = _now()
    row = _read_row(enrollment_id)
    if row is None:
        raise ResourceNotFound(
            "enrollment not found", {"enrollment_id": enrollment_id}
        )

    status = row["status"]
    if status == "claimed":
        raise LockConflictError(
            "enrollment has already been claimed",
            {"enrollment_id": enrollment_id, "code": "already_claimed"},
        )
    if status == "expired":
        raise EnrollmentGone(
            "enrollment has expired — the approval was never claimed in time; "
            "request enrollment again",
            {"enrollment_id": enrollment_id, "code": "expired"},
        )
    if status == "rejected":
        raise LockConflictError(
            "enrollment was rejected by the operator",
            {"enrollment_id": enrollment_id, "code": "rejected"},
        )
    if status == "pending":
        raise LockConflictError(
            "enrollment is still awaiting operator approval",
            {"enrollment_id": enrollment_id, "code": "not_approved"},
        )

    # status == 'approved': claim window first (410 wins over token
    # verdict), then the token itself.
    if row["claim_expires_at"] and row["claim_expires_at"] < now:
        _expire_approved(row)
        raise EnrollmentGone(
            "approval expired unclaimed — request enrollment again",
            {"enrollment_id": enrollment_id, "code": "expired"},
        )
    if not row["claim_token_hash"] or not verify_api_key(
        claim_token, row["claim_token_hash"]
    ):
        raise PermissionDenied(
            "invalid claim token",
            {"enrollment_id": enrollment_id, "code": "invalid_claim_token"},
        )

    approved_set = _parse_json(row["approved"])
    with get_core() as core, core.write_txn():
        cursor = core._conn.execute(
            # claim_token_hash NULLed with the flip: post-claim, the derived
            # key must be UNRECONSTRUCTABLE even given the server secret —
            # otherwise jwt_secret + the stored hash would re-derive every
            # enrolled key forever. The claim window (bounded by the claim
            # TTL + revocation) remains the only exposure.
            "UPDATE enrollments SET status = 'claimed', claim_token_hash = NULL, "
            "updated_at = ? WHERE id = ? AND status = 'approved'",
            (now, enrollment_id),
        )
        if cursor.rowcount == 0:
            # A concurrent claim won the flip — the key shows once.
            raise LockConflictError(
                "enrollment has already been claimed",
                {"enrollment_id": enrollment_id, "code": "already_claimed"},
            )

    logger.info(
        "Enrollment claimed: %s (provider=%s, key=%s)",
        enrollment_id, approved_set.get("provider_name"), row["api_key_id"],
    )
    result = {
        "api_key": _derive_enrolled_key(row["claim_token_hash"], row["api_key_id"]),
        "key_id": row["api_key_id"],
        "provider_name": approved_set.get("provider_name", row["provider_name"]),
        "capabilities": approved_set.get("capabilities", []),
        "scope_grants": approved_set.get("scope_grants", []),
    }
    # client_app only (client-platform spec §10.5): the app learns the
    # Agent identity its key is bound to. The provider_node claim dict
    # stays byte-identical (the landed Android app parses it).
    if approved_set.get("target_class") == "client_app":
        result["agent_id"] = approved_set.get("agent_entity_id")
    # Satellite profile (satellite spec §4): the claim response serves
    # the attestation document + the CA-issued TLS leaf minted at
    # approval — public material, persisted with the approved JSON
    # exactly for this delivery. The satellite stores both alongside its
    # local store (§4 custody) and verifies capabilities offline (§5).
    if approved_set.get("type") == "satellite":
        satellite_mint = approved_set.get("satellite") or {}
        result["attestation"] = satellite_mint.get("attestation")
        result["tls_leaf_pem"] = satellite_mint.get("leaf_pem")
        result["attestation_id"] = satellite_mint.get("attestation_id")
    return result


def _expire_approved(row) -> None:
    """Flip an approved-unclaimed (past claim TTL) row to 'expired' AND
    revoke the minted key — the decision record never leaves a live
    credential behind (RFC-018 §6 step 5, §10)."""
    now = _now()
    with get_core() as core, core.write_txn():
        core._conn.execute(
            "UPDATE enrollments SET status = 'expired', updated_at = ? "
            "WHERE id = ? AND status = 'approved'",
            (now, row["id"]),
        )
        if row["api_key_id"]:
            core._conn.execute(
                "UPDATE api_keys SET revoked_at = ? "
                "WHERE id = ? AND revoked_at IS NULL",
                (now, row["api_key_id"]),
            )


# ============================================================================
# Startup sweep
# ============================================================================


def expire_stale_enrollments() -> int:
    """Expire stale rows at startup (wired next to cleanup_orphaned_runs):
    pending past the intake TTL, and approved-unclaimed past the claim TTL
    (with the minted key revoked). Returns the count flipped."""
    now = _now()
    flipped = 0
    with get_core() as core, core.write_txn():
        cursor = core._conn.execute(
            "UPDATE enrollments SET status = 'expired', updated_at = ? "
            "WHERE status = 'pending' AND expires_at < ?",
            (now, now),
        )
        flipped += cursor.rowcount
        stale = core._conn.execute(
            "SELECT id, api_key_id FROM enrollments "
            "WHERE status = 'approved' AND claim_expires_at < ?",
            (now,),
        ).fetchall()
        for row in stale:
            if row["api_key_id"]:
                core._conn.execute(
                    "UPDATE api_keys SET revoked_at = ? "
                    "WHERE id = ? AND revoked_at IS NULL",
                    (now, row["api_key_id"]),
                )
            core._conn.execute(
                "UPDATE enrollments SET status = 'expired', updated_at = ? "
                "WHERE id = ?",
                (now, row["id"]),
            )
            flipped += 1
    if flipped:
        logger.info("Expired %d stale enrollment(s)", flipped)
    return flipped
