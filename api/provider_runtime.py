"""Provider runtime: executes registered providers inside the server process.

This is the piece that makes providers first-class server residents (PRD
client-server process model): providers run in-process, using in-process
Core/Soil operations, instead of writing to the databases from a sidecar.

Execution model:
- A run is claimed by INSERTing a 'running' row into provider_runs; the
  partial unique index makes this a single-flight lock per (provider,
  account) that works across gunicorn workers (second claim fails with
  IntegrityError → ConflictError).
- The run executes in a daemon thread; the HTTP handler returns 202
  immediately with the run id.
- Provider contract: cls(config: dict[, account: dict]) constructs the
  provider from its registry config (account-backed providers additionally
  receive the account context — detected via the __init__ signature);
  sync(since) yields Facts — either system.soil.Fact instances or dicts
  with {type, data, metadata[, canonical_at]} keys. Optional
  create_relations(fact) returns SystemRelation objects to store. Optional
  PLATFORMS class attribute restricts accepted account platforms. Optional
  verify_account(account, config) probes credential health server-side.
- Account context (RFC-012): account-backed providers run once per
  (provider, account); a raised exception with a truthy `auth_failure`
  attribute parks the account in needs_reauth instead of hammering it on
  every heartbeat.
"""

import json
import logging
import sqlite3
import time
import socket
import threading
from contextlib import ExitStack

from system.core import get_core
from system.exceptions import LockConflictError, ValidationError
from system.soil import Fact, generate_soil_uuid, get_soil
from utils import isodatetime, uid
from utils.scope import resolve_scope_ref

from . import provider_registry
from .calendars import calendar_key
from .middleware.scope_access import inherit_derived_scopes
from .search_daemon import _embed_sock
from .series import series_key, series_members
from .provider_registry import (
    PUSH_TRANSPORT,
    accepts_account_cls,
    claim_run,
    finish_run,
    get_due_accounts,
    get_due_providers,
    get_last_success_at,
    get_provider,
    import_provider_module,
    validate_provider_origin,
)

logger = logging.getLogger(__name__)


def _account_context(account: dict) -> dict:
    """The context dict handed to account-backed providers (RFC-012 §4.5).

    Registry fields only — there are no secrets in the account row, but
    keep this an explicit projection so the provider contract stays stable.
    """
    return {
        "id": account["id"],
        "platform": account["platform"],
        "subject": account["subject"],
        "label": account["label"],
        "credential_ref": account["credential_ref"],
        "config": account.get("config") or {},
        # Per-account scope_policy override ({rules, default} | None) —
        # read by _execute_run; NULL = inherit the provider-level policy.
        "scope_policy": account.get("scope_policy"),
    }


def start_run(
    name: str,
    triggered_by: str = "manual",
    account_id: str = "",
    triggered_by_key: str | None = None,
    external_app_id: str | None = None,
) -> dict:
    """Start a provider run in a background thread.

    Args:
        name: Registered provider name
        triggered_by: 'heartbeat' | 'manual' | 'external-app'
        account_id: '' for a provider-level run; else run this specific
            account binding (RFC-012 §4.5)
        triggered_by_key: api_keys.name of the authenticating key — every
            lane tags itself.
        external_app_id: verbatim app-supplied id (X-External-App-Id header)
            when an external app triggers the run.

    Returns:
        {"name", "run_id", "status": "running"} (plus "account_id"/"subject"
        for account runs) — poll GET /providers/{name} or the accounts
        endpoints for last_status / next_due_at.

    Raises:
        ResourceNotFound: Unknown provider or account
        LockConflictError: A run is already in flight for this provider
            (provider-level) or (provider, account)
    """
    manifest = get_provider(name)  # 404 if unknown
    if manifest.get("transport") == PUSH_TRANSPORT:
        raise ValidationError(
            f"provider '{name}' is a push provider — its code lives on the "
            "remote node; it ingests via POST /api/v1/providers/{name}/push "
            "and POST /api/v1/providers/{name}/files, not server-side runs",
            {"name": name, "transport": "push"},
        )
    account = None
    config = manifest["config"]
    interval = manifest["interval"]
    if account_id:
        account = provider_registry.get_account(name, account_id)
        config = {**config, **(account.get("config") or {})}
        interval = account.get("interval") or manifest["interval"]

    run_id = claim_run(name, triggered_by, account_id=account_id,
                       triggered_by_key=triggered_by_key,
                       external_app_id=external_app_id)
    since = get_last_success_at(name, account_id=account_id)

    thread = threading.Thread(
        target=_execute_run,
        args=(
            run_id,
            name,
            manifest["module"],
            manifest["class"],
            config,
            since,
            interval,
            _account_context(account) if account else None,
        ),
        daemon=True,
        name=f"provider-run-{name}" + (f"-{account['subject']}" if account else ""),
    )
    thread.start()
    logger.info(
        "Provider run started: %s run_id=%s triggered_by=%s%s",
        name, run_id, triggered_by,
        f" account={account['subject']}" if account else "",
    )
    result = {"name": name, "run_id": run_id, "status": "running"}
    if account:
        result["account_id"] = account["id"]
        result["subject"] = account["subject"]
    return result


def start_provider_run(
    name: str,
    triggered_by: str = "manual",
    triggered_by_key: str | None = None,
    external_app_id: str | None = None,
) -> dict:
    """Trigger runs for a provider now (manual, even if not yet due).

    Account-less providers start one provider-level run (RFC-004 behavior).
    Account-backed providers start every active account in parallel —
    single-flight is per (provider, account), so each 202s or 409s
    independently.
    """
    get_provider(name)  # 404 if unknown
    accounts = provider_registry.list_accounts(name)
    if not accounts:
        return start_run(name, triggered_by, triggered_by_key=triggered_by_key,
                         external_app_id=external_app_id)

    triggered, skipped = [], []
    for account in accounts:
        if account["status"] != "active":
            skipped.append({
                "account_id": account["id"],
                "subject": account["subject"],
                "reason": f"status is {account['status']}",
            })
            continue
        try:
            started = start_run(name, triggered_by, account_id=account["id"],
                                triggered_by_key=triggered_by_key,
                                external_app_id=external_app_id)
            triggered.append(started)
        except LockConflictError:
            skipped.append({
                "account_id": account["id"],
                "subject": account["subject"],
                "reason": "already running",
            })
    return {"name": name, "triggered": triggered, "skipped": skipped}


def run_all_due(
    triggered_by: str = "heartbeat",
    triggered_by_key: str | None = None,
    external_app_id: str | None = None,
) -> dict:
    """Run every due work item: account-less providers plus due accounts.

    The systemd heartbeat timer pokes POST /api/v1/providers/run; the server
    decides due-ness from intervals against last_run_at — provider-level for
    account-less providers, per-account for account-backed ones (RFC-012
    §4.5). Accounts in needs_reauth/disabled are skipped by the scheduler,
    not by error handling.

    Returns:
        {"triggered": [{name[, account, subject], run_id, status}...],
         "skipped": [{name[, account, subject], reason}...]}
    """
    triggered, skipped = [], []
    for manifest in get_due_providers():
        try:
            triggered.append(start_run(manifest["name"], triggered_by,
                                       triggered_by_key=triggered_by_key,
                                       external_app_id=external_app_id))
        except LockConflictError:
            skipped.append({"name": manifest["name"], "reason": "already running"})
    for account in get_due_accounts():
        label = {"name": account["provider_name"], "account": account["subject"]}
        try:
            started = start_run(
                account["provider_name"], triggered_by, account_id=account["id"],
                triggered_by_key=triggered_by_key,
                external_app_id=external_app_id,
            )
            triggered.append(started)
        except LockConflictError:
            skipped.append({**label, "reason": "already running"})
    return {"triggered": triggered, "skipped": skipped}


def verify_account(name: str, account_id: str) -> dict:
    """Probe an account's credential health server-side (RFC-012 §6.1).

    Delegates to the provider class's verify_account(account, config) hook
    — credential mechanics are platform knowledge the API layer does not
    own. A passing probe re-activates a needs_reauth account; a failing
    probe parks it there (the heartbeat skips it until re-linked).

    Returns:
        The updated account manifest
    """
    manifest = get_provider(name)
    if manifest.get("transport") == PUSH_TRANSPORT:
        raise ValidationError(
            f"provider '{name}' is a push provider — credential verification "
            "is a provider-class concern and push providers have no class",
            {"name": name, "transport": "push"},
        )
    account = provider_registry.get_account(name, account_id)

    mod = import_provider_module(manifest["module"])
    cls = getattr(mod, manifest["class"], None)
    hook = getattr(cls, "verify_account", None) if cls is not None else None
    if not callable(hook):
        raise ValidationError(
            f"provider '{name}' does not support server-side credential "
            "verification (no verify_account hook)",
            {"provider": name},
        )

    config = {**manifest["config"], **(account.get("config") or {})}
    try:
        outcome = hook(_account_context(account), config)
        if not isinstance(outcome, dict):
            outcome = {"ok": bool(outcome)}
        ok = bool(outcome.get("ok"))
        error = None if ok else str(outcome.get("error") or "verification failed")
    except Exception as e:  # noqa: BLE001 — a broken hook is a failed probe
        logger.exception("Account verify failed: %s/%s", name, account_id)
        ok, error = False, f"{type(e).__name__}: {e}"

    logger.info(
        "Account verify %s: %s/%s subject=%s",
        "ok" if ok else "failed", name, account_id, account["subject"],
    )
    return provider_registry.mark_account_verified(name, account_id, ok, error)


def _ping_embed_daemon() -> None:
    """Fire-and-forget wake for the semantic-search index (api#95 phase 2).

    After a provider run lands facts, a one-shot connect to the embed
    daemon's socket makes systemd activate (or keep alive) the daemon,
    whose startup catches the change_log up into the vector index — index
    freshness tracks ingestion (≤1h via the heartbeat) instead of waiting
    for the next query's cold start. Failures are swallowed by design:
    the daemon may not be installed (memogarden-search is optional), the
    socket may be stale, the daemon may be busy — search quality must
    never depend on a best-effort ping. Socket path resolution is
    search_daemon's (MEMOGARDEN_EMBED_SOCK override, same default).
    """
    sock_path = _embed_sock()
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(2)
            sock.connect(str(sock_path))
            sock.sendall(b'{"op":"ping"}')
            sock.recv(256)  # drain the {"ok": true} reply; daemon closes next
        logger.debug("Embed daemon pinged via %s", sock_path)
    except Exception as e:  # noqa: BLE001 — best-effort by contract
        logger.debug("Embed daemon ping skipped (%s): %s", sock_path, e)


class _IngestSession:
    """The per-yield ingest pipeline, shared by server-side runs and push
    batches (provider_push lane).

    Extracted verbatim from _execute_run (which had this logic inline) so
    a remote provider's pushed events flow through the EXACT same ladder
    as a local provider's sync yields — scope inheritance (derived →
    parent) → scope policy → File sha256 dedupe → create_fact (per-fact
    commit) → relations — and the run detail counters mean the same thing
    on both paths.

    Counters land in run detail via `counters`; `facts` records every
    ingested fact as {"uuid", "deduped"} so push callers learn canonical
    ids back; `process` returns the stored fact (None for entity ops) so
    the push path can do its data-driven containment pass.
    """

    def __init__(self, name: str, run_id: str, scope_policy: dict | None,
                 resolve_scope, capabilities: list[str],
                 relations_fn=None):
        self.name = name
        self.run_id = run_id
        self.scope_policy = scope_policy
        self.resolve_scope = resolve_scope
        self.capabilities = capabilities or []
        self.relations_fn = relations_fn
        self._soil = None
        self._stack: ExitStack | None = None
        self._core = None
        self.counters = {
            "facts_inserted": 0,
            "facts_deduped": 0,
            "entities_created": 0,
            "entities_updated": 0,
            "entities_noop": 0,
            "entities_retired": 0,
            "entities_retired_noop": 0,
            "relations_created": 0,
        }
        self.facts: list[dict] = []

    def bind(self, soil, stack: ExitStack) -> None:
        """Attach an open Soil handle + ExitStack (lazily opens Core)."""
        self._soil = soil
        self._stack = stack

    def _ensure_core(self):
        """Open the Core connection lazily — only when a yield actually
        carries an entity op (a fact-only batch pays no Core connection)."""
        if self._core is None:
            self._core = self._stack.enter_context(get_core())
        return self._core

    def process(self, yielded) -> Fact | None:
        """Ingest one yielded item; returns the stored fact or None."""
        soil = self._soil
        if isinstance(yielded, dict) and yielded.get("op") == "upsert_entity":
            # RFC-014 §3: providers yield, MemoGarden stores. A provider
            # that yields entities without declaring ENTITY_UPSERTS is a
            # contract violation — fail the run.
            if "upsert_entities" not in self.capabilities:
                raise ValidationError(
                    f"provider '{self.name}' yielded an entity upsert but does "
                    "not declare ENTITY_UPSERTS (capability "
                    "'upsert_entities' missing from registration)",
                    {"provider": self.name},
                )
            core_ctx = self._ensure_core()
            outcome = _upsert_entity(
                yielded, soil, core_ctx, self.name, self.run_id,
                self.scope_policy, self.resolve_scope,
            )
            if outcome == "created":
                self.counters["entities_created"] += 1
            elif outcome == "updated":
                self.counters["entities_updated"] += 1
            else:
                self.counters["entities_noop"] += 1
            # Core-first commit ordering (RFC-008): a crash between the two
            # commits can lose an EntityDelta (recovered on the next upsert)
            # but must never orphan one — an EntityDelta in Soil without its
            # entity in Core is a consistency-check failure; the reverse is
            # not checked.
            core_ctx._conn.commit()
            soil.commit()
            return None
        if isinstance(yielded, dict) and yielded.get("op") == "retire_entity":
            # Tada ontology (#30): the conversion complement — a provider
            # retires an entity it previously upserted, its occurrence
            # already landed as a fact. Same contract as upserts: an
            # undeclared capability fails the run.
            if "retire_entities" not in self.capabilities:
                raise ValidationError(
                    f"provider '{self.name}' yielded an entity retire but does "
                    "not declare ENTITY_RETIRES (capability "
                    "'retire_entities' missing from registration)",
                    {"provider": self.name},
                )
            core_ctx = self._ensure_core()
            outcome = _retire_entity(
                yielded, soil, core_ctx, self.name, self.run_id,
            )
            if outcome == "retired":
                self.counters["entities_retired"] += 1
            else:
                self.counters["entities_retired_noop"] += 1
            # The retire writes an EntityDelta to Soil, so the RFC-008
            # posture applies: Core first, then Soil. A crash between them
            # drops only the audit delta — the retirement itself is durable
            # in Core, and a replayed retire is a noop.
            core_ctx._conn.commit()
            soil.commit()
            return None
        fact = _to_fact(yielded)
        # RFC-011 §4.6 / SG-9: a fact derived from a source item
        # (metadata.derived_from) inherits that source's CURRENT
        # labels verbatim — text extracted from a scoped document
        # must not become a plaintext side-channel. Ahead of the
        # parent rule and the policy: a decided source outranks both.
        _inherit_derived_scopes(fact, soil)
        # RFC-012 §4.9 addendum (2026-11-21 operator decision): a fact
        # yielded with a parent reference (metadata.parent_uuid — the
        # push/upload key; metadata.email_uuid — gmail) inherits the
        # parent's CURRENT scopes when the parent has any, so a
        # late-extracted attachment of an already-filed email lands filed
        # instead of stranding in triage as an orphan. Undecided/unscoped
        # parents fall through to the policy unchanged (fail-closed).
        _inherit_parent_scopes(fact, soil)
        # RFC-011 §4.8 (item 4): providers label at creation per the
        # operator's policy — the framework applies it, providers
        # cannot forget (SG-7: providers are never scope-gated).
        _apply_scope_policy(fact, self.scope_policy, self.resolve_scope)
        # memogarden#23: within-scope / Triage File sha256 dedupe across
        # providers. Cross-scope copies remain separate files; within the
        # same scope set, reuse the existing live File fact UUID so
        # relations still attach provenance. Run check + insert under
        # BEGIN IMMEDIATE inside the bounded SQLITE_BUSY retry loop to
        # close the cross-provider TOCTOU race when multiple providers
        # run concurrently.
        deduped = False
        for _attempt in range(3):
            try:
                conn = soil._get_connection()
                if not conn.in_transaction:
                    conn.execute("BEGIN IMMEDIATE")
                dup_uuid = _find_duplicate_file_fact(soil, fact)
                if dup_uuid is not None:
                    conn.rollback()
                    fact.uuid = dup_uuid
                    deduped = True
                    break
                soil.create_fact(fact)
                soil.commit()
                break
            except sqlite3.OperationalError as e:
                if "locked" not in str(e).lower() or _attempt == 2:
                    raise
                soil._get_connection().rollback()
                time.sleep(0.4 * (_attempt + 1))
        if deduped:
            self.counters["facts_deduped"] += 1
        else:
            # Commit before relations: providers hold their own Soil
            # instance (get_soil() is not cached), and a separate
            # connection cannot see this transaction's uncommitted rows —
            # same-run relation targets (a note's task, a reply's parent)
            # would resolve to nothing.
            soil.commit()
            self.counters["facts_inserted"] += 1
        self.facts.append({"uuid": fact.uuid, "deduped": deduped})
        if callable(self.relations_fn):
            for relation in (self.relations_fn(fact) or []):
                soil.create_relation(relation)
                self.counters["relations_created"] += 1
        return fact


def _execute_run(
    run_id: str,
    name: str,
    module: str,
    class_name: str,
    config: dict,
    since: str | None,
    interval: int,
    account: dict | None = None,
) -> None:
    """Thread body: instantiate the provider, sync, store facts, record outcome."""
    manifest = get_provider(name)
    started_at = isodatetime.now()

    try:
        mod = import_provider_module(module)
        # Defense in depth: roots may have tightened since registration —
        # a run must not execute code that is no longer origin-valid.
        validate_provider_origin(module, mod)
        cls = getattr(mod, class_name)
        if account is not None and accepts_account_cls(cls):
            provider = cls(config=config, account=account)
        else:
            provider = cls(config=config)

        # Per-account override (RFC-012 config-override pattern): an
        # account-set scope_policy REPLACES the provider-level policy
        # entirely when set — runs are strictly per-account, so the
        # effective policy is a property of the ingesting account, not a
        # rule matched against item content (the provider rules DSL stays
        # for that). NULL/absent = inherit the provider policy.
        scope_policy = (account or {}).get("scope_policy") or manifest.get("scope_policy")
        resolve_scope = _make_scope_resolver()
        capabilities = manifest.get("capabilities") or []
        session = _IngestSession(
            name=name, run_id=run_id, scope_policy=scope_policy,
            resolve_scope=resolve_scope, capabilities=capabilities,
            relations_fn=getattr(provider, "create_relations", None),
        )
        with get_soil() as soil, ExitStack() as stack:
            session.bind(soil, stack)
            for yielded in provider.sync(since=since):
                session.process(yielded)

        detail = session.counters
        finish_run(run_id, name, started_at, "success", detail, interval,
                   account_id=account["id"] if account else "")
        logger.info("Provider run succeeded: %s run_id=%s %s", name, run_id, detail)

    except Exception as e:  # noqa: BLE001 — a failing provider must not crash the server
        logger.exception("Provider run failed: %s run_id=%s", name, run_id)
        detail = {"error": f"{type(e).__name__}: {e}"}
        try:
            # RFC-012 §4.2: an auth failure on an account run parks the
            # account in needs_reauth — the heartbeat then skips it until
            # re-linked, instead of hammering a dead credential hourly.
            if account is not None and getattr(e, "auth_failure", False):
                provider_registry.set_account_status(
                    name, account["id"], "needs_reauth", error=detail["error"]
                )
            finish_run(run_id, name, started_at, "failed", detail, interval,
                       account_id=account["id"] if account else "")
        except Exception:  # noqa: BLE001 — bookkeeping must never mask the original error
            logger.exception("Failed to record run outcome: %s run_id=%s", name, run_id)
    # Both completion paths land here — a failed run may still have
    # committed facts per-fact before crashing, so the wake (and the
    # catch-up it triggers) is not success-gated. Fire-and-forget:
    # never raises, at most 2s of the run thread's tail.
    _ping_embed_daemon()


def _to_fact(yielded) -> Fact:
    """Normalize a provider-yielded item into a Soil Fact."""
    if isinstance(yielded, Fact):
        return yielded
    if isinstance(yielded, dict):
        now = isodatetime.now()
        return Fact(
            uuid=generate_soil_uuid(),
            _type=yielded["type"],
            realized_at=yielded.get("realized_at", now),
            canonical_at=yielded.get("canonical_at", now),
            data=yielded.get("data", {}),
            metadata=yielded.get("metadata", {}),
            integrity_hash=None,  # computed by create_fact
            fidelity="full",
        )
    raise TypeError(
        f"provider yielded {type(yielded).__name__}; expected system.soil.Fact "
        "or dict with {type, data, metadata}"
    )


def _match_policy_scope(merged: dict, policy: dict | None):
    """First-match-wins rule evaluation over a merged data view.

    Returns the matched scope reference, the policy default, or None for
    explicitly unscoped. Absent policy = the ratified fail-closed default
    (triage, 2026-11-12). Shared by the fact path (_apply_scope_policy)
    and the entity upsert path so both label with the exact same rule
    semantics (RFC-011 §4.8 item 4 / RFC-014 §10).
    """
    for rule in (policy or {}).get("rules", []):
        match = rule.get("match", {})
        if all(merged.get(field) == value for field, value in match.items()):
            return rule.get("scope")
    return (policy or {}).get("default", "triage")


def _apply_entity_scopes(target: dict, scope_policy: dict | None, resolve_scope) -> None:
    """Entity analogue of _apply_scope_policy (RFC-014 §10).

    Same rule semantics (shared _match_policy_scope); the label lands in
    `data.scopes` instead of metadata.scopes, because Core entities have
    a single JSON data column. A provider-set `scopes` wins (SG-7).
    """
    if target.get("scopes"):
        return  # provider labeled it — provider wins
    scope_ref = _match_policy_scope(target, scope_policy)
    if scope_ref is None:
        return  # explicitly unscoped
    scope_uuid = resolve_scope(scope_ref)
    if scope_uuid:
        target["scopes"] = [scope_uuid]


def _upsert_entity(
    yielded: dict,
    soil,
    core,
    provider_name: str,
    run_id: str,
    scope_policy: dict | None,
    resolve_scope,
) -> str:
    """Store one provider-yielded entity upsert (RFC-014 §3).

    Storage mapping: Core entities have a single JSON data column, so the
    merged view of yielded data + metadata is stored flat in entity.data
    (data/metadata must not collide — the merge would be ambiguous).

    Update semantics: incoming top-level keys merge OVER the stored data
    (absent keys keep stored values; an explicit null clears), then the
    scope ladder re-applies to the merged result — labels follow the most
    specific decision (provider-set `scopes` wins (SG-7), then the series
    decision (api#94), then the calendar's (Calendar slice, 2026-12-04),
    then the live policy; the fail-closed Triage stamp is not a decision
    and never overrides a stored one). Google resources arrive complete on
    change, so merge is faithful; the merge exists for tombstones, whose
    payloads guarantee only ids — the stamps must not clobber stored
    belief fields (RFC-014 §4.5).

    No-op rule: stored etag AND source_status both unchanged → skip (an
    hourly run over an unchanged calendar stays cheap, and the delta
    stream stays signal, RFC-014 §4.4).

    Returns "created" | "updated" | "noop". Writes are NOT committed here —
    the run loop commits Core before Soil (RFC-008 orphan-delta ordering).
    """
    entity_type = yielded.get("type")
    data = yielded.get("data") or {}
    metadata = yielded.get("metadata") or {}
    if not entity_type or not isinstance(data, dict) or not isinstance(metadata, dict):
        raise ValidationError(
            "entity upsert requires {op, type, key, data[, metadata]} with dict data",
            {"provider": provider_name, "got_type": type(entity_type).__name__},
        )
    collisions = sorted(set(data) & set(metadata))
    if collisions:
        raise ValidationError(
            f"entity upsert data/metadata key collision: {collisions}",
            {"provider": provider_name, "keys": collisions},
        )

    incoming = {**data, **metadata}
    key = yielded.get("key")
    if not isinstance(key, dict) or not key:
        raise ValidationError(
            "entity upsert requires a non-empty natural key",
            {"provider": provider_name},
        )

    stored = core.entity.find_by_data(entity_type, key)
    if stored is None:
        # A create must carry its full natural key in the payload — the
        # stored data is what every future lookup matches against. A merge
        # (update) may be stamp-only: tombstone payloads guarantee only
        # ids (RFC-014 §4.5), so requiring key fields there would make
        # removal stamps impossible.
        missing = [field for field in key if field not in incoming]
        if missing:
            raise ValidationError(
                f"natural key fields missing from the upsert payload: {missing}",
                {"provider": provider_name, "missing": missing},
            )
        nulls = [field for field in key if incoming.get(field) is None]
        if nulls:
            # json_extract = NULL never matches (NULL is NULL in SQL), so a
            # null key field would create a duplicate entity every run.
            raise ValidationError(
                f"natural key fields must not be null: {nulls}",
                {"provider": provider_name, "nulls": nulls},
            )
    if stored is not None:
        stored_data = stored["data"]
        if (
            stored_data.get("etag") == incoming.get("etag")
            and stored_data.get("source_status") == incoming.get("source_status")
        ):
            return "noop"

    # Scope label (RFC-014 §10): provider-set wins; otherwise the most
    # specific decision — series (api#94), then calendar (Calendar slice,
    # 2026-12-04), then the live policy. Labels ride `data.scopes` — the
    # entity analogue of fact metadata.scopes (entities have no metadata
    # column; the future entity read-path enforcement reads this).
    triage_uuid = resolve_scope("triage")
    if stored is None:
        if not _inherit_series_scopes(incoming, core, entity_type, triage_uuid):
            if not _inherit_calendar_scopes(incoming, core, entity_type, triage_uuid):
                _apply_entity_scopes(incoming, scope_policy, resolve_scope)
        core.entity.create(entity_type=entity_type, data=incoming)
        return "created"

    entity_id = stored["uuid"]
    previous_hash = stored["hash"]
    # Merge semantics (RFC-014 §3): incoming top-level keys overwrite,
    # absent keys keep stored values — Google resources arrive complete
    # on change, and tombstones are stamp-only payloads that must not
    # clobber stored belief fields. Stored runtime labels don't survive
    # the merge; the inheritance ladder then restores the most specific
    # decision on top (without it every etag bump would silently re-label
    # decided items to the policy default — the drift #94 kills), and
    # only an undecided item falls through to the live policy.
    merged = {k: v for k, v in stored_data.items() if k != "scopes"}
    merged.update(incoming)
    # The fail-closed stamp never overrides a decision: a provider that
    # stamps its default ("triage", e.g. whatsapp chat-entity metadata)
    # must not wipe the operator's stored decision on re-upsert. When the
    # merged result carries exactly the stamp, restore the stored decision
    # if there was one; otherwise drop the stamp and let the ladder decide
    # fresh (series → calendar → policy), stamp included.
    if _scopes_are_stamp(merged.get("scopes"), triage_uuid):
        if _decided_scopes(stored_data.get("scopes"), triage_uuid):
            merged["scopes"] = list(stored_data["scopes"])
        else:
            merged.pop("scopes", None)
    if not _inherit_series_scopes(merged, core, entity_type, triage_uuid):
        if not _inherit_calendar_scopes(merged, core, entity_type, triage_uuid):
            _apply_entity_scopes(merged, scope_policy, resolve_scope)
    changed = {
        field: {"from": stored_data.get(field), "to": value}
        for field, value in merged.items()
        if stored_data.get(field) != value
    }
    if not changed:
        # Etag churned but content converged (Google etag noise) — nothing
        # to record, and an empty delta would be noise in the stream.
        return "noop"
    core.entity.update_data(entity_id, merged)
    new_hash = core.entity.get_current_hash(entity_id)
    soil.create_fact(
        Fact(
            uuid=generate_soil_uuid(),
            _type="EntityDelta",
            realized_at=isodatetime.now(),
            canonical_at=isodatetime.now(),
            data={
                # entity_uuid per the entitydelta schema (core_-prefixed);
                # entity_id mirrors it plain because the RFC-008 orphan
                # checker reads data.entity_id.
                "entity_uuid": uid.add_core_prefix(entity_id),
                "entity_id": entity_id,
                "entity_type": entity_type,
                "commit": new_hash,
                "parent": previous_hash,
                "ops": {"changed": changed},
            },
            metadata={
                "provider": provider_name,
                "run_id": run_id,
                "source": "provider_runtime",
            },
            integrity_hash=None,  # computed by create_fact
            fidelity="full",
        )
    )
    return "updated"


def _retire_entity(
    yielded: dict,
    soil,
    core,
    provider_name: str,
    run_id: str,
) -> str:
    """Retire one provider-yielded entity (tada Task→Event conversion).

    Soft-delete via supersession against a fresh Tombstone — the exact
    mechanism /mg forget uses, minus the identity guard (providers cannot
    yield identity types; Task is not one).

    Idempotent: an unknown key — never created, or already retired — is a
    success no-op, because find_by_data excludes superseded rows, so a
    conversion replay converges instead of failing the run.

    Audit: writes an EntityDelta fact with ops {"retired": ...} so the
    retirement joins the same delta stream entity updates write. A crash
    after the Core commit but before this fact lands drops only the audit
    line — the retirement itself is durable in Core, and a replayed retire
    is a noop that writes no second delta.

    Returns "retired" | "noop". Writes are NOT committed here — the run
    loop commits Core before Soil (RFC-008 ordering).
    """
    entity_type = yielded.get("type")
    key = yielded.get("key")
    if not entity_type or not isinstance(key, dict) or not key:
        raise ValidationError(
            "entity retire requires {op, type, key} with a non-empty key dict",
            {"provider": provider_name},
        )

    stored = core.entity.find_by_data(entity_type, key)
    if stored is None:
        # Never created, or already retired — conversion replays converge.
        return "noop"

    entity_id = stored["uuid"]
    tombstone_id = core.entity.create(entity_type="Tombstone")
    core.entity.supersede(entity_id, tombstone_id)
    new_hash = core.entity.get_current_hash(entity_id)
    soil.create_fact(
        Fact(
            uuid=generate_soil_uuid(),
            _type="EntityDelta",
            realized_at=isodatetime.now(),
            canonical_at=isodatetime.now(),
            data={
                # entity_uuid per the entitydelta schema (core_-prefixed);
                # entity_id mirrors it plain for the RFC-008 orphan checker.
                "entity_uuid": uid.add_core_prefix(entity_id),
                "entity_id": entity_id,
                "entity_type": entity_type,
                "commit": new_hash,
                "parent": stored["hash"],
                "ops": {"retired": {"provider": provider_name, "key": key}},
                "tombstone": uid.add_core_prefix(tombstone_id),
            },
            metadata={
                "provider": provider_name,
                "run_id": run_id,
                "source": "provider_runtime",
            },
            integrity_hash=None,  # computed by create_fact
            fidelity="full",
        )
    )
    return "retired"


def _make_scope_resolver():
    """Resolve a policy scope reference to a plain scope uuid, cached per run.

    The ref grammar (prefixed/bare uuid → builtin alias → Scope label →
    None) lives in utils.scope — ONE grammar for every lane (heal
    2026-11-29: the sessions importer's verbatim mirror moved there too).
    Unknown references resolve to None — the item is left unscoped and the
    miss is logged (visible failure beats silent mislabeling).
    """
    cache: dict = {}

    def resolve(ref):
        if ref in cache:
            return cache[ref]
        from system.core import get_core

        with get_core() as core:
            uuid_val = resolve_scope_ref(core._conn, ref)
        if uuid_val is None:
            logger.warning(
                "scope policy references unknown scope %r — item left unscoped", ref
            )
        cache[ref] = uuid_val
        return uuid_val

    return resolve


def _inherit_derived_scopes(fact: Fact, soil) -> None:
    """RFC-011 §4.6 / SG-9: a yielded fact that declares a source item
    (metadata.derived_from) copies that source's CURRENT scope labels.

    The anti-side-channel default for extraction: text pulled out of a
    Finances-scoped PDF lands labeled Finances, whatever the provider's
    policy would have done with an unattributed fact — so it can never be
    filed to Public by a triage pass that never saw the source's scope.
    Providers are not principals (SG-7), so there is no grant to narrow by;
    the source's labels are applied as they stand, triage included: a
    derived fact is never more visible than its source.

    Order of precedence across the creation-time rules: provider-set scopes
    win, then this, then the parent rule (_inherit_parent_scopes), then the
    scope policy. A labeled source outranks both the parent rule and the
    policy. An unlabeled or missing source, or the
    MEMOGARDEN_DERIVE_INHERIT_SCOPE=off escape hatch, falls through.

    Args:
        fact: the fact about to be created (mutated in place).
        soil: open Soil handle — the source's labels are read live.
    """
    inherit_derived_scopes(fact.metadata, soil)


def _inherit_parent_scopes(fact: Fact, soil) -> None:
    """RFC-012 §4.9 addendum (2026-11-21 operator decision): a yielded fact
    carrying a parent reference (metadata.email_uuid — gmail attachments;
    metadata.parent_uuid — the generic push/upload lane key) inherits the
    parent's CURRENT scopes at extraction when the parent has any.
    Late-extracted attachments of already-filed emails then land
    filed instead of stranding in triage as orphan rows.

    Order of precedence: provider-set scopes win (unchanged), then the
    derived-source rule (_inherit_derived_scopes), then parent inheritance,
    then the scope policy. Parents with NO scopes (unscoped)
    or still sitting in triage fall through to the policy unchanged —
    fail-closed defaults are never weakened by inheritance, and an
    undecided (triage-labeled) parent keeps routing children to triage,
    where the in-window family grouping cascades the operator's decision.

    A missing/superseded parent row is a no-op: the next hourly coverage
    scan re-derives coverage from message ids, not from this stamp.
    """
    metadata = fact.metadata or {}
    if metadata.get("scopes"):
        return  # provider labeled it — provider wins
    # parent_uuid: the generic parent reference (push/upload lane — a phone
    # upload may belong to a conversation or a page visit); email_uuid: the
    # gmail legacy key, unchanged.
    parent_ref = metadata.get("parent_uuid") or metadata.get("email_uuid")
    if not parent_ref:
        return
    conn = soil._get_connection()
    canonical = uid.add_soil_prefix(uid.strip_prefix(parent_ref))
    row = conn.execute(
        "SELECT metadata FROM item WHERE uuid IN (?, ?) "
        "AND superseded_by IS NULL LIMIT 1",
        (parent_ref, canonical),
    ).fetchone()
    if row is None:
        return
    parent_meta = row["metadata"]
    if isinstance(parent_meta, str):
        parent_meta = json.loads(parent_meta) if parent_meta else {}
    scopes = (parent_meta or {}).get("scopes") or []
    if scopes:
        metadata["scopes"] = list(scopes)
        fact.metadata = metadata


def _scopes_are_stamp(scopes, triage_uuid) -> bool:
    """True when a scopes list is exactly the runtime fail-closed stamp
    ([<triage>]).

    The stamp is the signature of 'no decision has been made here yet',
    never of a decision: the operator's console never offers '→ Triage'
    (the Triage scope is filtered out of every action-button set), and
    providers only stamp triage as their fail-closed default (SG-7
    stamping, e.g. the whatsapp chat-entity metadata). Treating it as
    undecided lets container/series decisions override a stale policy
    label without weakening any real decision ([] and every named scope
    remain decisions).
    """
    return triage_uuid is not None and list(scopes or []) == [triage_uuid]


def _decided_scopes(scopes, triage_uuid) -> bool:
    """True when a scopes list carries a decision: a list at all, and not
    exactly the fail-closed stamp ([] — → Public — is a decision)."""
    return isinstance(scopes, list) and not _scopes_are_stamp(scopes, triage_uuid)


def _inherit_series_scopes(target: dict, core, entity_type: str,
                           triage_uuid: str | None = None) -> bool:
    """api#94: an occurrence of an already-decided series inherits the
    series' scopes at ingestion.

    Series scope is DERIVED (no new entity type — api#94 operator decision):
    the most recent live sibling that carries a scopes DECISION is the
    series' current decision, and its list is copied verbatim. A present-
    but-empty [] is a real decision (cleared / → Public) and inherits like
    any label — otherwise every etag bump would re-label Public series back
    to the policy default. Siblings never decided are ignored, so a
    never-triaged series still follows the policy.

    Amended 2026-12-04 (Calendar slice): the fail-closed Triage stamp
    ([<triage>]) is not a decision — a sibling carrying only the policy
    default is skipped, so a decided calendar (or policy change) can reach
    recurring instances that were seeded under the fail-closed default
    instead of being locked to it forever by their series key.

    Precedence: provider-set scopes win (truthy `scopes` on the target →
    no-op, and the policy early-returns on them too), then series
    inheritance, then calendar inheritance, then the scope policy — hence
    this runs BEFORE the calendar/policy steps at both upsert paths,
    returning whether it fired so the caller can skip the later steps when
    a series decision landed (including the empty-list one the policy
    would otherwise overwrite).

    A per-instance override (edit with cascade_series=false) reverts if
    Google later changes that occurrence: the sync treats the changed event
    as a fresh belief and re-inherits the series decision. That is the
    documented default — instances do not drift out of the series' scope.

    Args:
        target: the entity data dict (merged upsert payload), mutated in
            place when a series decision applies — same shape
            _apply_entity_scopes receives (scopes ride data.scopes).
        core: open Core context (the run loop holds one).
        entity_type: the entity type being stored.
        triage_uuid: the resolved triage scope uuid (stamp detection);
            None disables stamp detection (legacy behavior).

    Returns:
        True when a series decision was applied (scopes key now set,
        possibly []); False when the caller should fall through to the
        calendar/policy steps.
    """
    if target.get("scopes"):
        return False  # provider labeled it — provider wins
    key = series_key(target)
    if key is None:
        return False
    for sibling in series_members(core, entity_type, key):
        s_data = sibling["data"]
        if isinstance(s_data, str):
            s_data = json.loads(s_data)
        s_scopes = (s_data or {}).get("scopes")
        if _decided_scopes(s_scopes, triage_uuid):
            target["scopes"] = list(s_scopes)
            return True
    return False


def _inherit_calendar_scopes(target: dict, core, entity_type: str,
                             triage_uuid: str | None = None) -> bool:
    """Calendar slice (2026-12-04): a decided Calendar's scopes govern its
    event stream at ingestion — the ConversationLog chat→Message analogue
    for entities.

    Two directions, one belief:
    - An Event upsert inherits its calendar's CURRENT decision (looked up
      by the shared natural key {source, account, calendar_id}) when no
      more specific series decision exists — the blanket default for the
      stream, [] included (whole calendar public, e.g. holidays).
    - A Calendar upsert inherits its OWN stored decision: the update path
      strips stored scopes before re-labeling, so without the self-lookup
      every Google-side calendarList etag bump would re-triage a decided
      calendar (the same drift the series inheritance kills for events).

    The fail-closed Triage stamp on the calendar is not a decision: a
    freshly seeded (policy-stamped) calendar leaves its events to the
    ladder's later steps, exactly like an undecided series sibling.

    Precedence: provider-set scopes win, then series (api#94 — a specific
    recurring decision refines the calendar's blanket), then calendar,
    then the scope policy — this runs between them at both upsert paths.

    Args:
        target: the entity data dict (merged upsert payload), mutated in
            place when a calendar decision applies.
        core: open Core context (the run loop holds one).
        entity_type: the entity type being stored ("Event" or "Calendar").
        triage_uuid: the resolved triage scope uuid (stamp detection);
            None disables stamp detection.

    Returns:
        True when a calendar decision was applied (scopes key now set,
        possibly []); False when the caller should fall through to policy.
    """
    if target.get("scopes"):
        return False  # provider labeled it — provider wins
    if entity_type not in ("Event", "Calendar"):
        return False
    key = calendar_key(target)
    if key is None:
        return False
    stored = core.entity.find_by_data("Calendar", key)
    if stored is None:
        return False
    c_data = stored.get("data")
    if isinstance(c_data, str):
        c_data = json.loads(c_data) if c_data else {}
    c_scopes = (c_data or {}).get("scopes")
    if not _decided_scopes(c_scopes, triage_uuid):
        return False
    target["scopes"] = list(c_scopes)
    return True


def _apply_scope_policy(fact: Fact, policy: dict | None, resolve_scope) -> None:
    """RFC-011 §4.8 (item 4): apply the operator's scope policy to a fact.

    Rules-based: ordered {match, scope} rules evaluated first-match-wins
    against a merged view of the fact's data and metadata; the default
    catch-all routes unmatched items to triage (ratified 2026-11-12 —
    fail-closed). A scope of null on a matching rule (or a null default)
    delivers the item unscoped. A provider-set metadata.scopes wins over
    the policy.
    """
    metadata = dict(fact.metadata or {})
    if isinstance(metadata.get("scopes"), list):
        return  # provider labeled it (incl. explicit [] = cleared/unclassified) — provider wins

    merged = {**(fact.data or {}), **metadata}
    scope_ref = _match_policy_scope(merged, policy)
    if scope_ref is None:
        return  # explicitly unscoped
    scope_uuid = resolve_scope(scope_ref)
    if scope_uuid:
        metadata["scopes"] = [scope_uuid]
        fact.metadata = metadata


def _find_duplicate_file_fact(soil, fact: Fact) -> str | None:
    """Return the UUID of an existing live File fact with the same sha256 in
    the exact same scope set, or None if no within-scope duplicate exists.

    Cross-scope copies are intentionally NOT deduplicated (operator ruling
    2026-12-02 / memogarden#23): identical bytes in different scopes remain
    distinct File facts. Intentionally checks live facts only (superseded
    facts are history and do not block a fresh provider yield; CSS20 folder
    reappearance gating lives in docling-extractor).
    """
    if fact._type != "File":
        return None
    sha = (fact.data or {}).get("sha256")
    if not isinstance(sha, str) or not sha.strip():
        return None
    from utils.scope import normalized_scope_set

    target_scopes = normalized_scope_set((fact.metadata or {}).get("scopes"))
    rows = soil._get_connection().execute(
        """SELECT uuid, json_extract(metadata, '$.scopes') AS scopes
           FROM item
           WHERE _type = 'File'
             AND superseded_by IS NULL
             AND json_extract(data, '$.sha256') = ?
           ORDER BY realized_at DESC""",
        (sha,),
    ).fetchall()
    for row in rows:
        if normalized_scope_set(row["scopes"]) == target_scopes:
            return row["uuid"]
    return None


# ============================================================================
# Push lane (remote provider nodes — MG Android / Terrarium Android)
# ============================================================================

_PUSH_EVENT_CAP = 500


def _is_idempotent_event(event) -> bool:
    """True for an Event-type yield carrying a stable data.event_uuid — the
    shape the schema's unique idx_event_verdict_identity dedupes on."""
    return (
        isinstance(event, dict)
        and event.get("type") == "Event"
        and isinstance((event.get("data") or {}).get("event_uuid"), str)
        and bool(event["data"]["event_uuid"])
    )


def _validate_push_events(events: list) -> None:
    """Pre-flight every pushed event BEFORE the run is claimed, so a
    malformed batch fails with 400 and zero writes instead of stranding a
    half-committed run row. Envelope-level only — the deep contract stays
    where it lives (_upsert_entity/_to_fact raise at the offending event);
    Pydantic (PushEventsRequest) has already pinned the outer envelope.
    """
    for i, ev in enumerate(events):
        if not isinstance(ev, dict):
            raise ValidationError(
                f"events[{i}] must be an object", {"index": i}
            )
        op = ev.get("op")
        if op is None:
            if not isinstance(ev.get("type"), str) or not ev["type"]:
                raise ValidationError(
                    f"events[{i}]: fact events require a type string",
                    {"index": i},
                )
            continue
        if op == "upsert_entity":
            key = ev.get("key")
            if not isinstance(key, dict) or not key:
                raise ValidationError(
                    f"events[{i}]: upsert_entity requires a non-empty key object",
                    {"index": i},
                )
            collisions = sorted(
                set(ev.get("data") or {}) & set(ev.get("metadata") or {})
            )
            if collisions:
                raise ValidationError(
                    f"events[{i}]: entity upsert data/metadata key collision: "
                    f"{collisions}",
                    {"index": i, "keys": collisions},
                )
        elif op == "retire_entity":
            key = ev.get("key")
            if not isinstance(key, dict) or not key:
                raise ValidationError(
                    f"events[{i}]: retire_entity requires a non-empty key object",
                    {"index": i},
                )
        else:
            raise ValidationError(
                f"events[{i}]: unknown op {op!r} "
                "(expected 'upsert_entity', 'retire_entity', or no op for a fact)",
                {"index": i},
            )


def _create_push_containment(pairs: list[tuple[str, str]], soil, provider: str,
                             run_id: str) -> int:
    """Post-batch containment pass: facts pushed with metadata.parent_uuid
    get a contained_by relation to their parent once the whole batch is
    stored — children may precede parents within one flush batch, so the
    pass runs after the loop. This is the data-driven push equivalent of a
    provider's create_relations hook (gmail's email attachments).

    A missing/superseded parent (or a parent outside the Soil item table —
    containment targets Soil items, not Core entities) skips the relation
    with a warning, not an error: a redelivered batch converges instead of
    failing, and the scope ladder has already handled inheritance.
    """
    from system.soil.relation import SystemRelation

    created = 0
    conn = soil._get_connection()
    for fact_uuid, parent_ref in pairs:
        canonical = uid.add_soil_prefix(uid.strip_prefix(parent_ref))
        row = conn.execute(
            "SELECT uuid FROM item WHERE uuid IN (?, ?) "
            "AND superseded_by IS NULL LIMIT 1",
            (parent_ref, canonical),
        ).fetchone()
        if row is None:
            logger.warning(
                "push containment: parent %r not found (provider=%s run=%s) — "
                "relation skipped", parent_ref, provider, run_id,
            )
            continue
        soil.create_relation(SystemRelation(
            uuid=generate_soil_uuid(), kind="contained_by",
            source=fact_uuid, source_type="item",
            target=row["uuid"], target_type="item",
            created_at=isodatetime.now_unix() // 86400,
            evidence=None, metadata=None,
        ))
        created += 1
    return created


def execute_push(
    name: str,
    events: list,
    account_id: str = "",
    triggered_by: str = "external-app",
    triggered_by_key: str | None = None,
    external_app_id: str | None = None,
) -> dict:
    """Ingest a remote push provider's events synchronously.

    The remote complement of start_run/_execute_run (provider_push lane):
    same claim — single-flight per (provider, account) via the partial
    unique index — same per-yield pipeline through _IngestSession, same
    finish_run bookkeeping (the run lands in provider_runs with
    triggered_by='external-app' and the authenticating key's name), but
    the events arrive on the request instead of from provider.sync(), and
    a push batch is small enough to process inline, so the caller gets the
    FINAL run state rather than a 202-poll contract.

    Delivery contract is at-least-once: facts commit individually, so a
    mid-batch failure leaves earlier events stored and the client may
    redeliver the batch. File yields dedupe on sha256 (memogarden#23);
    Event yields carrying a stable data.event_uuid dedupe via the schema's
    unique index — a redelivered idempotent event is counted
    events_deduped, not failed.

    Containment: a fact event with metadata.parent_uuid gets a
    contained_by relation to its parent in a post-batch pass (children may
    precede parents in one batch); the same key drives parent scope
    inheritance during the per-fact ladder, so send parents first when a
    child must land pre-labeled.

    Returns:
        {"name", "run_id", "status": "success", "detail": {counters...},
         "facts": [{"uuid", "deduped"}...]} — poll-free.

    Raises:
        ResourceNotFound: Unknown provider
        ValidationError: Not a push provider, empty/oversized batch, or a
            malformed event (raised BEFORE the run is claimed — zero writes)
        LockConflictError: A run is already in flight for this (provider,
            account)
    """
    manifest = get_provider(name)
    if manifest.get("transport") != PUSH_TRANSPORT:
        raise ValidationError(
            f"provider '{name}' is not a push provider (transport="
            f"{manifest.get('transport')!r}) — only push providers accept "
            "HTTP ingest; server-side providers run via POST .../run",
            {"name": name},
        )
    if not isinstance(events, list) or not events:
        raise ValidationError(
            "events must be a non-empty list", {"name": name}
        )
    if len(events) > _PUSH_EVENT_CAP:
        raise ValidationError(
            f"push batch exceeds the {_PUSH_EVENT_CAP}-event cap — split it "
            "across pushes",
            {"name": name, "count": len(events), "cap": _PUSH_EVENT_CAP},
        )
    _validate_push_events(events)

    # Per-account override (RFC-012): account scope_policy replaces the
    # provider-level policy entirely, same as the in-server lane.
    scope_policy = manifest.get("scope_policy")
    if account_id:
        account = provider_registry.get_account(name, account_id)
        scope_policy = account.get("scope_policy") or scope_policy
    resolve_scope = _make_scope_resolver()

    run_id = claim_run(name, triggered_by, account_id=account_id,
                       triggered_by_key=triggered_by_key,
                       external_app_id=external_app_id)
    started_at = isodatetime.now()

    session = _IngestSession(
        name=name, run_id=run_id, scope_policy=scope_policy,
        resolve_scope=resolve_scope,
        capabilities=manifest.get("capabilities") or [],
        relations_fn=None,  # containment is data-driven (parent_uuid)
    )
    events_deduped = 0
    try:
        with get_soil() as soil, ExitStack() as stack:
            session.bind(soil, stack)
            containment_pairs: list[tuple[str, str]] = []
            for event in events:
                try:
                    fact = session.process(event)
                except sqlite3.IntegrityError:
                    if not _is_idempotent_event(event):
                        raise
                    # duplicate delivery of an idempotent Event: roll back
                    # the failed insert and count it — at-least-once
                    # redelivery is a no-op, not a batch failure.
                    soil._get_connection().rollback()
                    events_deduped += 1
                    continue
                metadata = getattr(fact, "metadata", None) or {}
                parent = metadata.get("parent_uuid")
                if fact is not None and parent:
                    containment_pairs.append((fact.uuid, parent))
            relations = _create_push_containment(
                containment_pairs, soil, name, run_id
            )
            session.counters["relations_created"] += relations
    except Exception as e:  # noqa: BLE001 — a failing push must not crash the server
        logger.exception("Provider push failed: %s run_id=%s", name, run_id)
        try:
            finish_run(run_id, name, started_at, "failed",
                       {"error": f"{type(e).__name__}: {e}"},
                       manifest["interval"], account_id=account_id)
        except Exception:  # noqa: BLE001 — bookkeeping must never mask the original error
            logger.exception("Failed to record push outcome: %s run_id=%s",
                             name, run_id)
        raise

    detail = {**session.counters, "events_deduped": events_deduped}
    finish_run(run_id, name, started_at, "success", detail,
               manifest["interval"], account_id=account_id)
    # Same freshness posture as _execute_run: pushed facts join the vector
    # index via the change_log catch-up (not success-gated, never raises).
    _ping_embed_daemon()
    logger.info("Provider push succeeded: %s run_id=%s %s", name, run_id, detail)
    return {
        "name": name,
        "run_id": run_id,
        "status": "success",
        "detail": detail,
        "facts": session.facts,
    }
