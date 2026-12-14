"""Drain protocol endpoint (client-platform spec §7.3, phase 3).

POST /mg/drain — the one-way transfer of a client app's local JSON store
into Core, after which the store's drained records are a read-only cache.
Route lives in api/semantic.py (the ``mg_api``/``sse``/``app_drain``
capability trio all ride the /mg path family); this module holds the
semantics.

Auth posture: X-API-Key with the ``app_drain`` capability AND the key
bound to a client-app Agent (``api_keys.agent_entity_id`` → Agent entity
whose ``data.app_id`` matches the request's ``app_id``). JWT/cookie
sessions are operator-sovereign and skip the capability gate, so the
handler re-checks the binding itself — drain is app-key-only.

Mapping/idempotency: the app-local internal uuid persists as
``data.refs.<app_id>`` on the minted entity (the ``refs.<system>``
pattern — Billy's ``idx_entity_refs_billy`` is the in-repo precedent;
check-then-insert, no new index — same accepted posture as the phase-2
Agent mint). Lookups ride the type-agnostic
``EntityOperations.find_by_ref``. Statuses per spec §7.3:

- ``mapped`` — applied; carries the minted (or amended entity's) global
  uuid, ``core_``-prefixed at the API boundary.
- ``duplicate`` — create replay against an existing mapping; idempotent
  success, carries the same global uuid. In-batch replays resolve the
  same way (same-connection reads + the in-batch overlay).
- ``deferred`` — a relation target is not yet drained; the record was
  NOT applied (deferred = no partial application). The SDK retries it in
  a later batch.
- ``rejected`` — validation failure; reason carries the problem.

Per-record atomicity: each record applies or fails independently; the
batch result is a report, not a transaction. Validation failures are
reported per record; unexpected infrastructure failures abort the whole
request (500) — the SDK replays unacked batches safely (idempotent by
internal uuid). No per-batch soil Action facts in v1: attribution rides
the entities' ``data.drain`` provenance blocks and the entity hash chain.

Fact lane (slice 5.1b, ruling R1 + design decisions 1-10): records whose
``type`` is in ``DRAINABLE_FACT_TYPES`` (Event/Note) drain into Soil, not
Core — facts are immutable, so op = ``create`` only and replay is
``duplicate``. The idempotency key is ``metadata.refs.<app_id>`` on the
minted fact (parallel to entities' ``data.refs.<app_id>``), resolved via
``Soil.find_fact_by_ref``. Before minting, the handler ADOPTS an existing
importer-lane fact for the same snapshot entry —
``Soil.find_fact_by_source`` on (``metadata.source`` = app_id,
``data.source_id`` for Event / ``metadata.task_source_id`` for Note,
``metadata.day`` narrow when the payload carries it) — so the importer
and drain lanes can both be live without double-minting; an ambiguous
adopt key is a per-record ``rejected`` (never mint-on-ambiguity). Minting
mirrors the provider persistence path (``Fact`` + ``soil.create_fact``,
payload ``data`` untouched, ``canonical_at`` preserved or ``realized_at``,
scope-consistent with the importer lane's fail-closed triage default) and
runs inside ``get_soil()`` + ``Soil.write_txn`` — facts live in the soil
DB, and Core owns the entity connection only. Fact ``payload.relations``
resolve in-batch overlay → ``find_fact_by_ref`` → adopt lookup → else the
whole record defers (never partially applied), and relation rows are
built exactly like the importer runtime's (``SystemRelation``,
days-since-epoch ``created_at``). Results gain an additive ``via`` field
(``ref`` | ``adopt`` | ``mint``); ``duplicate``/``mapped`` facts always
carry their ``soil_``-prefixed ``global_uuid`` (remap re-derivation
depends on it).
"""

import json
import logging
import re

from flask import g

from system.core import get_core
from system.exceptions import (
    PermissionDenied,
    ResourceNotFound,
    ValidationError,
)
from system.soil import Fact, generate_soil_uuid, get_soil
from utils import isodatetime, uid
from utils.scope import resolve_scope_ref

from .core import BASELINE_ENTITY_TYPES

logger = logging.getLogger(__name__)

# Same name shape the enrollment mint enforces for provider_name /
# mint_name (^ [a-z][a-z0-9_-]{0,63} $) — app_id doubles as the
# data.refs.<app_id> JSON-path segment, so the charset gate is load
# bearing for both find_by_ref and the data merge.
_APP_ID_PATTERN = r"[a-z][a-z0-9_-]{0,63}"

# Drain mints entities through the /mg create whitelist minus the
# operator-gated security boundary (Scope mint is RFC-011 v1.2 D1
# operator-gated; identity types are not in BASELINE at all).
DRAINABLE_ENTITY_TYPES = frozenset(BASELINE_ENTITY_TYPES - {"Scope"})

# Slice 5.1b fact lane (ruling R1): the snapshot fact types tada drains.
# A record's ``type`` routes per-record — these go to the soil lane,
# entity types above to the (unchanged) core lane, anything else is a
# rejected (per-record discriminator, design decision 1).
DRAINABLE_FACT_TYPES = frozenset({"Event", "Note"})

_DRAIN_OPS = frozenset({"create", "amend"})

# Facts are immutable (ruling R1): create is the only valid op.
_FACT_OP = "create"

# The fact payload's closed shape (design decision 2). Unlike the entity
# payload (schema-identical free-form fields), an unknown fact payload key
# would be silently dropped by the mint — a typo'd canonical_at would
# corrupt fidelity invisibly — so unknown keys are rejected.
_FACT_PAYLOAD_FIELDS = frozenset({"data", "metadata", "canonical_at", "relations"})

# Request-size guard for the sync worker (unspecified in the spec; the
# SDK chunks its drain_log into batches well below this).
MAX_DRAIN_BATCH_RECORDS = 1000

_MAX_INTERNAL_UUID_LEN = 128

_STATUSES = ("mapped", "duplicate", "deferred", "rejected")


def _result(internal_uuid, status, global_uuid=None, reason=None, via=None) -> dict:
    if status not in _STATUSES:  # pragma: no cover - internal contract
        raise ValueError(f"unknown drain status: {status}")
    out: dict = {"internal_uuid": internal_uuid, "status": status}
    if global_uuid is not None:
        out["global_uuid"] = global_uuid
    if reason is not None:
        out["reason"] = reason
    if via is not None:
        # Additive observability (design decision 6): which resolution
        # path produced the mapping — own-lane ref replay, cross-lane
        # adopt, or a fresh mint. Consumers ignore unknown fields.
        out["via"] = via
    return out


def _bad_internal_uuid(value) -> bool:
    return (
        not isinstance(value, str)
        or not value
        or len(value) > _MAX_INTERNAL_UUID_LEN
        or any(ord(ch) < 32 for ch in value)
    )


def _validate_record(rec, app_id: str) -> tuple[str | None, dict | None]:
    """Structural + field validation for one record.

    Returns (None, parsed) when the record shape is processable, or
    (reason, None) when it must be reported ``rejected``.
    """
    if not isinstance(rec, dict):
        return "record must be an object", None

    internal_uuid = rec.get("internal_uuid")
    if _bad_internal_uuid(internal_uuid):
        return "invalid internal_uuid (non-empty string, <=128 chars, no control chars)", None

    rtype = rec.get("type")
    if rtype not in DRAINABLE_ENTITY_TYPES:
        return (
            "unknown or non-drainable type: {!r} (drainable: {})".format(
                rtype, ", ".join(sorted(DRAINABLE_ENTITY_TYPES))
            ),
            None,
        )

    op = rec.get("op")
    if op not in _DRAIN_OPS:
        return f"op must be one of {sorted(_DRAIN_OPS)}, got {op!r}", None

    payload = rec.get("payload")
    if not isinstance(payload, dict):
        return "payload must be an object", None

    # Drain-owned namespaces on the minted entity's data — the app may
    # not collide with the mapping key or the provenance block.
    if "drain" in payload:
        return "payload must not carry the drain-owned 'drain' key", None
    refs = payload.get("refs")
    if refs is not None:
        if not isinstance(refs, dict):
            return "payload.refs must be an object", None
        if app_id in refs:
            return (
                f"payload must not carry the drain-owned refs.{app_id} "
                "mapping key",
                None,
            )

    for ts_key in ("client_created_at", "client_updated_at"):
        value = rec.get(ts_key)
        if value is not None and not isinstance(value, str):
            return f"{ts_key} must be an ISO-8601 string", None

    relations = payload.get("relations")
    if relations is not None:
        if not isinstance(relations, list):
            return "payload.relations must be a list", None
        for rel in relations:
            if (
                not isinstance(rel, dict)
                or not isinstance(rel.get("target"), str)
                or not rel.get("target")
            ):
                return (
                    "payload.relations entries must be objects with a "
                    "non-empty 'target' string",
                    None,
                )

    return None, {
        "internal_uuid": internal_uuid,
        "type": rtype,
        "op": op,
        "payload": payload,
    }


def _drain_provenance(rec: dict, device_label: str | None) -> dict:
    """The data.drain provenance block (schema-identical payload fields
    plus drain metadata; absent values are omitted, not nulled)."""
    block: dict = {}
    if device_label:
        block["device"] = device_label
    for request_key, block_key in (
        ("client_created_at", "client_created_at"),
        ("client_updated_at", "client_updated_at"),
    ):
        value = rec.get(request_key)
        if value is not None:
            block[block_key] = value
    return block


def _validate_fact_record(rec, app_id: str) -> tuple[str | None, dict | None]:
    """Structural + field validation for one FACT record (design
    decisions 2, 5.1b). Facts are immutable — only ``create`` applies;
    the mint-owned metadata namespaces (``metadata.refs.<app_id>``,
    ``metadata.drain``) are collision-guarded, and ``metadata.source``
    must equal the draining app_id when present (the adopt key's
    identity — a mismatched source would mint a fact the adopt lookup
    could never find again).

    Returns (None, parsed) or (reason, None) — same contract as
    _validate_record.
    """
    if not isinstance(rec, dict):
        return "record must be an object", None

    internal_uuid = rec.get("internal_uuid")
    if _bad_internal_uuid(internal_uuid):
        return "invalid internal_uuid (non-empty string, <=128 chars, no control chars)", None

    rtype = rec.get("type")
    if rtype not in DRAINABLE_FACT_TYPES:  # pragma: no cover - routed
        return (
            "unknown or non-drainable fact type: {!r} (drainable "
            "facts: {})".format(rtype, ", ".join(sorted(DRAINABLE_FACT_TYPES))),
            None,
        )

    op = rec.get("op")
    if op != _FACT_OP:
        return (
            f"facts are immutable: op must be {_FACT_OP!r}, got {op!r} "
            "(no amend lane — supersession is not a drain operation)",
            None,
        )

    payload = rec.get("payload")
    if not isinstance(payload, dict):
        return "payload must be an object", None

    unknown = sorted(set(payload) - _FACT_PAYLOAD_FIELDS)
    if unknown:
        return (
            "unknown payload field(s): {} (allowed: {})".format(
                ", ".join(unknown), ", ".join(sorted(_FACT_PAYLOAD_FIELDS))
            ),
            None,
        )

    data = payload.get("data")
    if not isinstance(data, dict):
        return "payload.data must be an object", None

    # Drain-owned namespaces live in the minted fact's METADATA (the
    # ruling's idempotency key is metadata.refs.<app_id> — parallel to
    # the entity lane's data.refs.<app_id>).
    metadata = payload.get("metadata")
    if metadata is not None:
        if not isinstance(metadata, dict):
            return "payload.metadata must be an object", None
        if "drain" in metadata:
            return (
                "payload.metadata must not carry the drain-owned "
                "'drain' key",
                None,
            )
        refs = metadata.get("refs")
        if refs is not None:
            if not isinstance(refs, dict):
                return "payload.metadata.refs must be an object", None
            if app_id in refs:
                return (
                    f"payload.metadata must not carry the drain-owned "
                    f"refs.{app_id} mapping key",
                    None,
                )
        source = metadata.get("source")
        if source is not None and source != app_id:
            return (
                f"payload.metadata.source must equal the draining "
                f"app_id {app_id!r}, got {source!r}",
                None,
            )

    canonical_at = payload.get("canonical_at")
    if canonical_at is not None and not isinstance(canonical_at, str):
        return "payload.canonical_at must be an ISO-8601 string", None

    for ts_key in ("client_created_at", "client_updated_at"):
        value = rec.get(ts_key)
        if value is not None and not isinstance(value, str):
            return f"{ts_key} must be an ISO-8601 string", None

    relations = payload.get("relations")
    if relations is not None:
        if not isinstance(relations, list):
            return "payload.relations must be a list", None
        for rel in relations:
            if (
                not isinstance(rel, dict)
                or not isinstance(rel.get("target"), str)
                or not rel.get("target")
            ):
                return (
                    "payload.relations entries must be objects with a "
                    "non-empty 'target' string",
                    None,
                )

    return None, {
        "internal_uuid": internal_uuid,
        "type": rtype,
        "payload": payload,
    }


def _resolve_fact_relation_target(soil, app_id: str, target: str, overlay: dict):
    """Resolve one FACT relation target. Returns (soil_uuid, None) on
    success or (None, (status, reason)) when the record must defer/reject
    (design decision 7 — entity-lane deferral semantics, soil lookups).

    - ``soil_``-prefixed targets are global already — existence-checked,
      passed through (the SDK rewrote refs via its remap, spec §7.3;
      fact remap VALUES are soil_-prefixed, decision 12). A ``core_``-
      prefixed target has no legitimate fact producer — facts reference
      facts — and is rejected outright (a defer would retry forever).
    - Internal uuids resolve against the in-batch overlay first (mints
      AND adopts are recorded — a same-batch Note references its Event
      even when that Event was an adopt), then the persisted ref mapping,
      then the cross-lane adopt lookup (an importer-lane target drained
      before its referencing record). The adopt lookup is type-agnostic
      (the referencing record does not know the target's type); an
      ambiguous target is a rejected — never a speculative mint.
    """
    if uid.has_soil_prefix(target):
        if soil.get_fact(target) is None:
            return None, ("rejected", f"unknown global relation target: {target}")
        return target, None
    if uid.has_core_prefix(target):
        return None, (
            "rejected",
            f"fact relations reference soil facts, not core entities: {target}",
        )

    mapped = overlay.get(target)
    if mapped is None:
        existing = soil.find_fact_by_ref(app_id, target)
        if existing is not None:
            mapped = existing["uuid"]
    if mapped is None:
        try:
            adopted = soil.find_fact_by_source(app_id, target)
        except ValueError as exc:
            # Ambiguous without a day narrow — the SDK never sends days
            # for bare relation targets, so this is terminal.
            return None, ("rejected", f"ambiguous relation target: {exc}")
        if adopted is not None:
            mapped = adopted["uuid"]
    if mapped is None:
        return None, ("deferred", f"relation target not yet drained: {target}")
    return mapped, None


def _resolve_fact_relations(soil, app_id: str, payload: dict, overlay: dict):
    """Fact-lane relation resolution. Returns (resolved_relations, None)
    or (None, (status, reason))."""
    relations = payload.get("relations")
    if not relations:
        return None, None
    resolved: list[dict] = []
    for rel in relations:
        target = rel["target"]
        soil_uuid, failure = _resolve_fact_relation_target(
            soil, app_id, target, overlay
        )
        if soil_uuid is None:
            # Unresolvable target: an unknown global uuid is a rejected,
            # a not-yet-drained internal uuid is a deferred (spec §7.3,
            # mirrored verbatim from the entity lane).
            status, reason = failure
            return None, (status, reason)
        if soil_uuid != target:
            resolved.append({**rel, "target": soil_uuid})
        else:
            resolved.append(rel)
    return resolved, None


def _resolve_default_scope(core_conn, cache: dict) -> str | None:
    """The importer lane's fail-closed scope outcome, resolved once per
    request (scope-consistency invariant, design decision 9).

    Trace of what the importer lane produces for tada facts: the
    translation (translate.py) carries no derived_from/parent refs, so
    both inheritance rules are no-ops and the outcome comes from the
    scope policy — whose ratified fail-closed default is the ``triage``
    scope (provider_runtime._match_policy_scope, RFC-011 §4.8). Drained
    facts get the same stamp through the ONE shared ref grammar
    (utils.scope.resolve_scope_ref — same resolution the runtime's
    _make_scope_resolver performs). An unresolved triage scope leaves the
    fact unscoped, exactly like the runtime's visible-failure posture.
    """
    if "triage" not in cache:
        cache["triage"] = resolve_scope_ref(core_conn, "triage")
        if cache["triage"] is None:
            logger.warning(
                "drain fact lane: triage scope unresolved — minted "
                "facts left unscoped"
            )
    return cache["triage"]


def _process_fact_record(
    soil,
    core_conn,
    app_id: str,
    rec,
    device_label: str | None,
    overlay: dict,
    scope_cache: dict,
) -> dict:
    """One fact record inside the soil write txn. Resolution order per
    design decision 4: (a) own-lane ref replay → duplicate via="ref";
    (b) cross-lane adopt → duplicate via="adopt"; (c) mint → mapped
    via="mint". Ambiguity from either lookup is a rejected — never a
    mint-on-ambiguity (design decision 5).
    """
    reason, parsed = _validate_fact_record(rec, app_id)
    if reason is not None:
        return _result(
            rec.get("internal_uuid") if isinstance(rec, dict) else None,
            "rejected",
            reason=reason,
        )

    internal_uuid = parsed["internal_uuid"]
    rtype = parsed["type"]
    payload = parsed["payload"]
    metadata = payload.get("metadata") or {}

    # (a) Own-lane replay: the in-batch overlay first (mints AND adopts
    # are recorded), then the persisted metadata.refs.<app_id> mapping.
    # app_id is regex-validated at the top of handle_drain, so neither
    # lookup can raise on its key.
    existing = overlay.get(internal_uuid)
    if existing is None:
        found = soil.find_fact_by_ref(app_id, internal_uuid)
        if found is not None:
            existing = found["uuid"]
    if existing is not None:
        return _result(
            internal_uuid, "duplicate", global_uuid=existing, via="ref"
        )

    # (b) Cross-lane adopt: the importer lane's identity for the same
    # snapshot entry — data.source_id for Events, metadata.task_source_id
    # for Notes (translate.py is the shape of record), narrowed by the
    # payload's day when it carries one (recurring tasks yield one Event
    # per (source_id, day); decision 5). A record without its source key
    # cannot adopt (nothing to match); ambiguity → rejected, never mint.
    if rtype == "Event":
        adopt_id = payload["data"].get("source_id")
    else:
        adopt_id = metadata.get("task_source_id")
    if isinstance(adopt_id, str) and adopt_id:
        day = metadata.get("day")
        try:
            adopted = soil.find_fact_by_source(
                app_id,
                adopt_id,
                day=day if isinstance(day, str) else None,
                item_type=rtype,
            )
        except ValueError as exc:
            return _result(
                internal_uuid,
                "rejected",
                reason=f"ambiguous source ref: {exc}",
            )
        if adopted is not None:
            adopted_uuid = adopted["uuid"]
            # Recorded so same-batch relation targets (a Note's Event)
            # resolve even when this record was an adopt, not a mint.
            overlay[internal_uuid] = adopted_uuid
            return _result(
                internal_uuid,
                "duplicate",
                global_uuid=adopted_uuid,
                via="adopt",
            )

    # (c) Mint via the importer persistence path: payload.data untouched;
    # the server overlays refs.<app_id> + the drain provenance block into
    # metadata; canonical_at is preserved from the payload or defaults to
    # realized_at (handle_add semantics); scope outcome mirrors the
    # importer lane's (explicit payload scopes win — SG-7 — otherwise the
    # fail-closed triage default).
    resolved, failure = _resolve_fact_relations(soil, app_id, payload, overlay)
    if failure is not None:
        status, reason = failure
        return _result(internal_uuid, status, reason=reason)

    now = isodatetime.now()
    mint_metadata = dict(metadata)
    mint_metadata["refs"] = {
        **(mint_metadata.get("refs") or {}),
        app_id: internal_uuid,
    }
    drain_block = _drain_provenance(rec, device_label)
    if drain_block:
        mint_metadata["drain"] = drain_block
    if not isinstance(mint_metadata.get("scopes"), list):
        triage = _resolve_default_scope(core_conn, scope_cache)
        if triage:
            mint_metadata["scopes"] = [triage]

    canonical_at = payload.get("canonical_at")
    if canonical_at is None:
        canonical_at = now

    fact = Fact(
        uuid=generate_soil_uuid(),
        _type=rtype,
        realized_at=now,
        canonical_at=canonical_at,
        data=dict(payload["data"]),
        metadata=mint_metadata,
        integrity_hash=None,  # computed by create_fact
        fidelity="full",
    )
    fact_uuid = soil.create_fact(fact)
    overlay[internal_uuid] = fact_uuid

    if resolved:
        # Relation rows built exactly like the importer runtime
        # (provider.create_relations → SystemRelation with a
        # days-since-epoch created_at — tada's _RELATION_EPOCH is
        # datetime(2020, 1, 1, UTC), which is system.soil.current_day()).
        from system.soil import current_day
        from system.soil.relation import SystemRelation

        for rel in resolved:
            soil.create_relation(
                SystemRelation(
                    uuid=generate_soil_uuid(),
                    kind=rel["relation_type"],
                    source=fact_uuid,
                    source_type="item",
                    target=rel["target"],
                    target_type="item",
                    created_at=current_day(),
                    evidence=None,
                    metadata=None,
                )
            )

    return _result(
        internal_uuid, "mapped", global_uuid=fact_uuid, via="mint"
    )


def _authorize_app(core, app_id: str) -> None:
    """Drain is app-key-only: the presenting key must be a restricted /
    bound api key whose Agent is a client-app Agent matching ``app_id``.

    JWT/cookie sessions never reach the capability gate (operator
    sovereignty, decorators.py) and are rejected here — they carry no
    agent binding to drain under.
    """
    if getattr(g, "auth_method", None) != "api_key":
        raise PermissionDenied(
            "drain requires an enrolled client-app api key (X-API-Key "
            "with the app_drain capability); JWT/cookie sessions cannot "
            "drain",
            {"code": "drain_app_key_only"},
        )
    actor = getattr(g, "actor", None)
    if getattr(g, "actor_type", None) != "agent" or not actor:
        raise PermissionDenied(
            "drain requires an api key bound to a client-app Agent "
            "(agent_entity_id); the presenting key is unbound",
            {"code": "drain_unbound_key"},
        )
    # Agent rows store core_-prefixed uuids by mint convention (both
    # create_agent and the enrollment mint INSERT the prefixed form),
    # while EntityOperations.get_by_id strips its input and matches
    # plain — match both forms here (same core._conn access pattern the
    # auth middleware uses for key rows).
    row = core._conn.execute(
        "SELECT uuid, data FROM entity WHERE (uuid = ? OR uuid = ?) "
        "AND type = 'Agent'",
        (actor, uid.strip_prefix(actor)),
    ).fetchone()
    if row is None:
        raise PermissionDenied(
            "the presenting key's bound Agent no longer exists",
            {"code": "drain_agent_missing"},
        )
    agent_data = json.loads(row["data"]) if row["data"] else {}
    bound_app_id = agent_data.get("app_id")
    if not bound_app_id:
        raise PermissionDenied(
            "the key's bound Agent is not a client-app Agent "
            "(no data.app_id)",
            {"code": "drain_not_client_app"},
        )
    if app_id != bound_app_id:
        raise PermissionDenied(
            "app_id does not match the key's enrolled app",
            {"code": "drain_app_mismatch", "expected": bound_app_id},
        )


def _resolve_relation_target(core, app_id: str, target: str, overlay: dict):
    """Resolve one relation target. Returns (global_uuid, None) on
    success or (None, reason) when the record must defer/reject.

    - ``core_``-prefixed targets are global already — existence-checked,
      passed through (the SDK rewrote refs via its remap, spec §7.3).
    - Internal uuids resolve against the in-batch overlay first (the
      SDK's dependency order keeps referenced-before-referencing within
      one batch common), then the persisted mapping (cross-batch deferred
      retries land here).
    """
    if uid.has_core_prefix(target):
        try:
            core.entity.get_by_id(target)
        except ResourceNotFound:
            return None, f"unknown global relation target: {target}"
        return target, None

    mapped = overlay.get(target)
    if mapped is not None:
        # In-batch mints ride the plain uuid (core.entity.create's
        # return); the API-boundary form is prefixed, matching what the
        # persisted-lookup path below and the SDK's remap.json carry.
        mapped = uid.add_core_prefix(mapped)
    else:
        existing = core.entity.find_by_ref(app_id, target)
        if existing is not None:
            mapped = uid.add_core_prefix(existing["uuid"])
    if mapped is None:
        return None, f"relation target not yet drained: {target}"
    return mapped, None


def _resolve_relations(core, app_id: str, payload: dict, overlay: dict):
    """Returns (resolved_relations, None) or (None, (status, reason))."""
    relations = payload.get("relations")
    if not relations:
        return None, None
    resolved: list[dict] = []
    for rel in relations:
        target = rel["target"]
        global_uuid, reason = _resolve_relation_target(
            core, app_id, target, overlay
        )
        if global_uuid is None:
            # Unresolvable target: an unknown global uuid is a rejected,
            # a not-yet-drained internal uuid is a deferred (spec §7.3).
            status = (
                "rejected" if uid.has_core_prefix(target) else "deferred"
            )
            return None, (status, reason)
        if global_uuid != target:
            resolved.append({**rel, "target": global_uuid})
        else:
            resolved.append(rel)
    return resolved, None


def handle_drain(body) -> dict:
    """Process one drain batch (spec §7.3). Returns the report body:

    ``{"batch_id": ..., "results": [{internal_uuid, status,
    global_uuid?, reason?}, ...]}`` — results in request order.
    """
    if not re.fullmatch(_APP_ID_PATTERN, body.app_id):
        raise ValidationError(
            "app_id must match ^[a-z][a-z0-9_-]{0,63}$",
            {"app_id": body.app_id},
        )
    if len(body.records) > MAX_DRAIN_BATCH_RECORDS:
        raise ValidationError(
            "batch too large: {} records (max {})".format(
                len(body.records), MAX_DRAIN_BATCH_RECORDS
            ),
            {"code": "drain_batch_too_large", "max": MAX_DRAIN_BATCH_RECORDS},
        )

    device_label = body.device_label

    with get_core() as core:
        _authorize_app(core, body.app_id)

        # Per-record discriminator (design decision 1): the record's type
        # routes it — DRAINABLE_FACT_TYPES to the soil lane (processed in
        # its own pass below; facts live in the soil DB and Core owns the
        # entity connection only — design decision 8), everything else to
        # the entity lane unchanged. Results stay in request order.
        entity_indices: list[int] = []
        fact_indices: list[int] = []
        for idx, rec in enumerate(body.records):
            if isinstance(rec, dict) and rec.get("type") in DRAINABLE_FACT_TYPES:
                fact_indices.append(idx)
            else:
                entity_indices.append(idx)

        results: list[dict | None] = [None] * len(body.records)
        # internal uuid -> plain uuid minted earlier in THIS batch (the
        # dependency-order fast path; persisted lookups cover the rest —
        # the same-connection txn makes both consistent). One overlay PER
        # LANE: the entity lane stores core-plain uuids, the fact lane
        # soil_-prefixed uuids — lookups and relations are namespace-local,
        # and a shared dict could hand a fact relation target an entity's
        # uuid (or vice versa).
        entity_overlay: dict[str, str] = {}

        with core.write_txn():
            for idx in entity_indices:
                rec = body.records[idx]
                reason, parsed = _validate_record(rec, body.app_id)
                if reason is not None:
                    results[idx] = _result(
                        rec.get("internal_uuid")
                        if isinstance(rec, dict)
                        else None,
                        "rejected",
                        reason=reason,
                    )
                    continue

                internal_uuid = parsed["internal_uuid"]
                rtype = parsed["type"]
                op = parsed["op"]
                payload = parsed["payload"]

                # Mapping resolution first: a create replay is a
                # duplicate (idempotent confirmation, relations already
                # stored — skip resolution entirely); an amend without a
                # mapping is a rejected (spec: records drain in
                # dependency order, so amend-before-create cannot happen
                # in a correct SDK stream).
                existing = entity_overlay.get(internal_uuid)
                if existing is None:
                    found = core.entity.find_by_ref(body.app_id, internal_uuid)
                    if found is not None:
                        existing = found["uuid"]

                if op == "create" and existing is not None:
                    results[idx] = _result(
                        internal_uuid,
                        "duplicate",
                        global_uuid=uid.add_core_prefix(existing),
                    )
                    continue
                if op == "amend" and existing is None:
                    results[idx] = _result(
                        internal_uuid,
                        "rejected",
                        reason=(
                            "amend for unknown internal uuid (no "
                            "prior drained create)"
                        ),
                    )
                    continue

                resolved, failure = _resolve_relations(
                    core, body.app_id, payload, entity_overlay
                )
                if failure is not None:
                    status, reason = failure
                    results[idx] = _result(
                        internal_uuid, status, reason=reason
                    )
                    continue

                drain_block = _drain_provenance(rec, device_label)

                if op == "create":
                    data = dict(payload)
                    data["refs"] = {
                        **(payload.get("refs") or {}),
                        body.app_id: internal_uuid,
                    }
                    if drain_block:
                        data["drain"] = drain_block
                    if "relations" in payload:
                        data["relations"] = resolved or []

                    entity_uuid = core.entity.create(
                        entity_type=rtype, data=data
                    )
                    entity_overlay[internal_uuid] = entity_uuid
                    results[idx] = _result(
                        internal_uuid,
                        "mapped",
                        global_uuid=uid.add_core_prefix(entity_uuid),
                    )
                    continue

                # op == "amend" — set semantics: payload fields win,
                # other keys survive; the drain-owned namespaces are
                # re-asserted (payload cannot have touched them —
                # _validate_record rejects collisions). Relations are
                # only touched when the amend payload carries them
                # (an absent key preserves the created record's
                # relations; an explicit empty list clears them).
                current = core.entity.get_by_id(existing)
                # Protective reject: the record amends as the type it
                # was first minted as.
                if current.get("type") != rtype:
                    results[idx] = _result(
                        internal_uuid,
                        "rejected",
                        reason=(
                            "type mismatch: drained as "
                            f"{current.get('type')}, amend as {rtype}"
                        ),
                    )
                    continue

                merged = {**(current.get("data") or {}), **payload}
                merged["refs"] = {
                    **(merged.get("refs") or {}),
                    body.app_id: internal_uuid,
                }
                if drain_block:
                    merged["drain"] = {
                        **(merged.get("drain") or {}),
                        **drain_block,
                    }
                if "relations" in payload:
                    merged["relations"] = resolved or []

                core.entity.update_data(existing, merged)
                results[idx] = _result(
                    internal_uuid,
                    "mapped",
                    global_uuid=uid.add_core_prefix(existing),
                )

        # Fact lane: soil DB, own write txn (design decision 8 — a fact
        # record touches only the soil DB, so per-record atomicity is
        # preserved; Core's write_txn covers the entity loop above).
        if fact_indices:
            with get_soil() as soil:
                with soil.write_txn():
                    scope_cache: dict = {}
                    fact_overlay: dict[str, str] = {}
                    for idx in fact_indices:
                        results[idx] = _process_fact_record(
                            soil,
                            core._conn,
                            body.app_id,
                            body.records[idx],
                            device_label,
                            fact_overlay,
                            scope_cache,
                        )

        # The partition is total (every index belongs to exactly one
        # lane) and each lane assigns every index it owns, so `results`
        # is fully populated in request order.
        return {"batch_id": body.batch_id, "results": results}
