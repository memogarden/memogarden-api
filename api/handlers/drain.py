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
from utils import uid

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

_DRAIN_OPS = frozenset({"create", "amend"})

# Request-size guard for the sync worker (unspecified in the spec; the
# SDK chunks its drain_log into batches well below this).
MAX_DRAIN_BATCH_RECORDS = 1000

_MAX_INTERNAL_UUID_LEN = 128

_STATUSES = ("mapped", "duplicate", "deferred", "rejected")


def _result(internal_uuid, status, global_uuid=None, reason=None) -> dict:
    if status not in _STATUSES:  # pragma: no cover - internal contract
        raise ValueError(f"unknown drain status: {status}")
    out: dict = {"internal_uuid": internal_uuid, "status": status}
    if global_uuid is not None:
        out["global_uuid"] = global_uuid
    if reason is not None:
        out["reason"] = reason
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

        results: list[dict] = []
        # internal uuid -> plain uuid minted earlier in THIS batch (the
        # dependency-order fast path; persisted lookups cover the rest —
        # the same-connection txn makes both consistent).
        overlay: dict[str, str] = {}

        with core.write_txn():
            for rec in body.records:
                reason, parsed = _validate_record(rec, body.app_id)
                if reason is not None:
                    results.append(
                        _result(
                            rec.get("internal_uuid")
                            if isinstance(rec, dict)
                            else None,
                            "rejected",
                            reason=reason,
                        )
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
                existing = overlay.get(internal_uuid)
                if existing is None:
                    found = core.entity.find_by_ref(body.app_id, internal_uuid)
                    if found is not None:
                        existing = found["uuid"]

                if op == "create" and existing is not None:
                    results.append(
                        _result(
                            internal_uuid,
                            "duplicate",
                            global_uuid=uid.add_core_prefix(existing),
                        )
                    )
                    continue
                if op == "amend" and existing is None:
                    results.append(
                        _result(
                            internal_uuid,
                            "rejected",
                            reason=(
                                "amend for unknown internal uuid (no "
                                "prior drained create)"
                            ),
                        )
                    )
                    continue

                resolved, failure = _resolve_relations(
                    core, body.app_id, payload, overlay
                )
                if failure is not None:
                    status, reason = failure
                    results.append(
                        _result(internal_uuid, status, reason=reason)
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
                    overlay[internal_uuid] = entity_uuid
                    results.append(
                        _result(
                            internal_uuid,
                            "mapped",
                            global_uuid=uid.add_core_prefix(entity_uuid),
                        )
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
                    results.append(
                        _result(
                            internal_uuid,
                            "rejected",
                            reason=(
                                "type mismatch: drained as "
                                f"{current.get('type')}, amend as {rtype}"
                            ),
                        )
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
                results.append(
                    _result(
                        internal_uuid,
                        "mapped",
                        global_uuid=uid.add_core_prefix(existing),
                    )
                )

        return {"batch_id": body.batch_id, "results": results}
