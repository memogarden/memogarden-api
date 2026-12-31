"""Drain protocol endpoint (client-platform spec §7.3, phase 3).

POST /mg/drain — the one-way transfer of a client app's local JSON store
into Core, after which the store's drained records are a read-only cache.
Route lives in api/semantic.py (the ``mg_api``/``sse``/``app_drain``
capability trio all ride the /mg path family); this module holds the
semantics.

Auth posture — three lanes (spec §7.3; satellite per handshake spec §5,
api#115):

- **App-key lane** (the original, byte-identical): X-API-Key with the
  ``app_drain`` capability AND the key bound to a client-app Agent
  (``api_keys.agent_entity_id`` → Agent entity whose ``data.app_id``
  matches the request's ``app_id``).
- **Session lane** (``provisional(2026-12-14)``, ruling in
  ``notes/webapp-write-lane-design.md`` §3/§8): on the PLATFORM SURFACE
  ONLY, a cookie+CSRF BFF session (``g.auth_method == "web_session"``,
  actor = operator) MAY drain — the ``app_drain`` capability check does
  not apply (the session rides operator identity, not a key).
  ``app_id`` is bound to the requesting ``/apps/<slug>/`` origin: the
  Referer URL path must be ``^/apps/<app_id>/`` on the request's own
  host (the origin IS the binding — zero new credentials in JS). The
  CSRF layer (double-submit + Origin match) already proves same-origin
  for the session; this binding additionally proves the CALLING APP.
  Anything else — JWT Bearer sessions, a BFF session off the platform
  surface (defensive seal; the cookie lane is platform-only in
  decorators), no credential — is rejected with the same
  ``drain_app_key_only`` code the app-key-only posture always raised.
- **Satellite lane** (api#115, handshake spec §5 data path): an
  enrolled satellite's unbound key (``enrolled:<provider>`` name +
  providers config ``type: "satellite"``; ``app_drain`` granted
  approval-side at the enrollment mint) drains on its own lane —
  optional ``drain_participants`` allowlist from the same config,
  provenance ``actor`` = the provider name. Every intermediate miss
  (key gone, name not ``enrolled:``, no provider row, config not
  satellite) falls through to the app-key lane's checks unchanged.

Edits by global uuid (§7.3-adjacent extension, slice 5.1c): an AMEND
whose ``internal_uuid`` is ``core_``-prefixed resolves DIRECTLY to that
entity (existence-checked by uuid, type-checked, merged with the same
set semantics, NO ``refs`` write) — the post-flip appkit outbox edits
records the app knows only by global uuid (never-drained importer-era
entities included). CREATE records keep internal-uuid idempotency: a
``core_``-prefixed internal uuid on a create (entity or fact) is a
rejected — global uuids are minted only by Core at drain (spec §7.3).

Provenance gains an additive ``lane`` field (``"session"`` |
``"app_key"`` | ``"satellite"``) in the drain block — the P13 audit
criterion; the session lane additionally stamps ``actor`` (the
operator username), and the satellite lane stamps ``actor`` too (the
provider name, api#115). Additive only: consumers ignore unknown
fields, pre-5.1c records without ``lane`` remain valid.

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
- ``deferred`` — something the record needs is not yet drained; the
  record was NOT applied (deferred = no partial application). The SDK
  retries it in a later batch. Producers: a relation target (either
  lane), and — tada#10 — an amend/retire whose OWN target is completely
  unmapped (no entity holds the address at all: the create it addresses
  has not drained yet — the composer's done-inside-the-unflushed-window
  shape). Own-target defers ride the memogarden#35 defer ledger, which
  heals them when the create lands and converts a never-resolving defer
  to the terminal ``rejected`` past the consecutive-flush threshold.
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

Note edits and edge maintenance (tada#7, contract §4-§5): a Note record
may carry ``payload.supersedes`` — the previous head's ref, resolved with
the fact resolver (``soil_`` global / internal uuid). An old note that is
itself already superseded is a rejected ("superseded note is not the live
head", mirroring ``coherence.amend_fact``'s strict guard); the
internal-uuid spelling reaches that verdict through a superseded-aware
ref fallback (the live-only lookups miss a retired head by construction);
otherwise ``soil.mark_superseded(old, new, now)`` runs in the SAME soil
txn right after ``create_fact`` — no ``supersedes`` relation row (the W1
stmt-explain idiom). ``supersedes`` must name a fact of the record's own
type. Records carrying ``supersedes`` or any
entity-typed relation SKIP the snapshot adopt lookup (P5: their
``task_source_id`` matches their own earlier version / the import-era
done snapshot and would return a false ``duplicate via=adopt``).
Relation entries gain an OPTIONAL ``target_type``: ``"item"`` (default —
byte-identical to the importer grammar, soil facts only) or ``"entity"``
(the W1 ``contained_by`` grammar: stored source ``soil_<fact>``,
source_type ``'item'``, target PLAIN entity uuid). Entity-typed targets
resolve through the ENTITY resolver (``_resolve_relation_target``), so a
``core_``-prefixed target is legal there and still rejected outright on
item-typed entries — and the fact lane's dependency on the entity lane
runs through PERSISTED lookups ONLY, never in-batch: entity mints land
in the later pass, so a not-yet-drained entity target defers to a later
batch exactly like every other cross-batch ordering case. ``type =
"Relation"`` records (ops ``retarget``/``remove``) edit one edge in one
soil txn: retarget moves it (the (kind, source, from) edge is deleted if
present — raw SQL, the unexplain precedent; ``sysrel_change_delete``
logs it — and the (kind, source, to) edge inserted via the idempotent
``create_relation``; ``mapped`` when inserted, ``duplicate`` when the
to-edge already existed), remove deletes the (kind, source, from) edge
outright (``mapped`` when present-and-deleted, ``duplicate`` with no
write when already gone — api#119). ``source`` / ``to_target`` resolve
as fact refs, ``from_target`` as an entity ref (superseded-aware).
Idempotency is existence-based; no ref is stored on the edge.

Retire effect (the 2026-12-17 lane-completion slice): records with
``op = "retire"`` end an entity in Core's own grammar — the Task grammar
ends by CONVERSION (schemas/task.yaml: "retire the entity, the fact
carries the memory; a Task never records that anything happened"), so a
companion done/cancel must not amend status; it must supersede. The
record resolves its target exactly like an amend (refs → native-uid
ADOPT with the ambiguity-reject rule; ``core_``-prefixed internal uuid =
direct global address), then performs handle_forget's exact writes
(``api/handlers/core.py``): a bare ``Tombstone`` entity +
``core.entity.supersede(target, tombstone)``. No data is merged — the
forget mechanics are deliberately bare, and attribution rides the
change_log rows the supersede writes (the audit-trail posture forget
itself uses). Idempotent replay: the target row is live-only for the
first application; once superseded, the live lookups miss by
construction, so the replay falls to the SUPERSEDED-AWARE lookups
(``_find_retired_entity``) and reports ``duplicate`` — no second
tombstone, no error. Identity/scope-governance guards are unreachable
through drain (Agent/Operator/Scope are not in ``DRAINABLE_ENTITY_TYPES``);
the RFC-011 §4.9(2) write gate mirrors forget's check, surfaced per-record
(a scope-gate denial rejects the record; drain's contract is per-record
independence, never a whole-batch abort). Retirement ordering follows the
schemas' conversion contract (schemas/task.yaml + event.yaml: "the Event
fact is yielded BEFORE the retire ... a retired Task with no Event
record is the unrecoverable direction and must never occur"), so
handle_drain processes the FACT lane FIRST and the entity lane (retire
included) SECOND, regardless of wire order within the batch — a crash
mid-batch can then only leave the convergent direction (the Event fact
already in soil; the done-set re-delivers and the retire replays as an
idempotent noop). The swap is dependency-safe: fact records are
create-only; item-typed fact relations reference soil facts only (a
``core_`` target on an item-typed entry is still rejected outright),
and the entity-typed relations plus Relation retarget records tada#7
added touch the entity lane through PERSISTED lookups only, never
in-batch (entity mints land in the later pass, and the entity resolver
is superseded-aware) — so the facts-first order cannot invert a
same-batch dependency, and a retire record carries no relations — the
fact pair it rides with references only its own Event.

Create-side native-uid adoption (the duplicate-twins follow-up, same
slice): a CREATE whose ref/native-uid lookups all miss falls back to
``_find_adoptable_entity`` — the importer-era twin that already holds
the native uid is ADOPTED instead of minted (the laundry-detergent
defect): its data is set-merged with the create payload (the client's
full mirror wins — what the user typed locally is what Core converges
to), the ``refs.<app_id>`` backfill + drain provenance stamp are
re-asserted exactly like the amend adopt, and the result reports
``duplicate`` with ``via="adopt"`` (the fact lane's adopt shape) so the
SDK's feedback re-keys the client row to the adopted global. Ambiguous
native uid → per-record ``rejected``, never mint-on-ambiguity.
"""

import hashlib
import json
import logging
import re
import threading
from urllib.parse import urlparse

from flask import g, request

from ..config import settings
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
# rejected (per-record discriminator, design decision 1). tada#7 adds
# one more fact-lane citizen: Relation records (edge maintenance) route
# by RELATION_RECORD_TYPE below.
DRAINABLE_FACT_TYPES = frozenset({"Event", "Note"})

# tada#7 (contract §4c): edge-maintenance records ride the fact lane —
# their payload names soil facts plus the entity edge being moved, and
# the writes are soil writes (system_relation), so the soil txn is the
# right home.
RELATION_RECORD_TYPE = "Relation"

_DRAIN_OPS = frozenset({"create", "amend", "retire"})

# Facts are immutable (ruling R1): create is the only valid op.
_FACT_OP = "create"

# The fact payload's closed shape (design decision 2). Unlike the entity
# payload (schema-identical free-form fields), an unknown fact payload key
# would be silently dropped by the mint — a typo'd canonical_at would
# corrupt fidelity invisibly — so unknown keys are rejected. tada#7 adds
# ``supersedes`` (the previous note head — the edit story; §4b).
_FACT_PAYLOAD_FIELDS = frozenset(
    {"data", "metadata", "canonical_at", "relations", "supersedes"}
)

# tada#7 (contract §4a): relation entries gain an optional target_type —
# "item" (default, byte-identical: soil facts only) or "entity" (the W1
# contained_by grammar, plain entity uuid target).
_RELATION_TARGET_TYPES = frozenset({"item", "entity"})

# tada#7 (contract §4c): the retarget record's closed payload shape —
# edge move: the from-edge dies, a to-edge is inserted.
_RETARGET_OP = "retarget"
_RELATION_PAYLOAD_FIELDS = frozenset(
    {"relation_type", "source", "from_target", "to_target"}
)

# api#119: op ``remove`` — delete the (relation_type, source, from_target)
# edge outright; no to_target (a remove has no destination edge).
_REMOVE_OP = "remove"
_RELATION_REMOVE_PAYLOAD_FIELDS = frozenset(
    {"relation_type", "source", "from_target"}
)

# Per-op closed payload field-sets; an op outside this map is a caller
# bug, loud per-record rejected.
_RELATION_PAYLOAD_FIELDS_BY_OP = {
    _RETARGET_OP: _RELATION_PAYLOAD_FIELDS,
    _REMOVE_OP: _RELATION_REMOVE_PAYLOAD_FIELDS,
}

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


# ---------------------------------------------------------------------------
# Defer accounting (memogarden#35): a drain record whose relation target
# NEVER drains (orphaned draft / deleted parent / picker misfire) used to
# defer forever — the deferred verdict is correct for cross-batch ordering
# (a genuine not-yet-drained target resolves within 1-2 ticks), but a
# never-draining target left the record client-journal `sent`, re-flushing
# on every tick, invisible ("0 pending", no dead-letter chip) — the
# forever-ghost. The ledger counts CONSECUTIVE flushes on which the same
# record (same app_id + internal_uuid + payload hash) defers; past the
# threshold the verdict becomes a terminal `rejected`, which rides the
# client's existing dead-letter machinery (chip + auto-discard) with zero
# client deploy.
#
# Keying: the payload hash (canonical JSON, sha256) makes folded edits —
# a pending create absorbing an amend changes its relations — start a
# FRESH count instead of false-rejecting on a stale one.
#
# In-memory by design: a gunicorn restart resets counts (delays a heal by
# at most `threshold` ticks; acceptable for v1). Stuck records are rare —
# no size cap, no persistence. Entries are deleted the moment the record
# resolves (any non-deferred verdict) or terminal-rejects.
#
# Thread posture: gunicorn gthread workers run this handler per-request
# against a process-global ledger — every mutation is guarded by the lock.
# ---------------------------------------------------------------------------
_DEFER_REASON_PREFIX = "relation target not yet drained: "
_DEFER_REJECT_REASON = (
    "relation target never drained after repeated flushes: {target}"
)

_defer_ledger: dict = {}
_defer_ledger_lock = threading.Lock()


def _payload_hash(payload: dict) -> str:
    """Stable content hash of a record's payload (canonical JSON)."""
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _defer_accounting(app_id: str, rec, result: dict, batch_id) -> dict:
    """One record's post-flight verdict → defer-ledger accounting.

    Called once per record in the response funnel (handle_drain), across
    BOTH lanes. A deferred verdict records the flush and — once the
    consecutive count reaches the threshold — converts to the terminal
    rejected (`relation target never drained after repeated flushes:
    <target>`), deleting the entry. Any non-deferred verdict (mapped /
    duplicate / rejected) clears the key's entry: a resolved record
    resets cleanly.

    Records that never defer (or lack a keyable internal_uuid/payload)
    are pass-through: they never enter the ledger.
    """
    status = result.get("status")
    internal_uuid = rec.get("internal_uuid") if isinstance(rec, dict) else None
    payload = rec.get("payload") if isinstance(rec, dict) else None
    if (
        not isinstance(internal_uuid, str)
        or not internal_uuid
        or not isinstance(payload, dict)
    ):
        # Unkeyable shapes (malformed records reject before any lane
        # resolution) can never have entered the ledger.
        return result

    key = (app_id, internal_uuid, _payload_hash(payload))
    if status != "deferred":
        with _defer_ledger_lock:
            _defer_ledger.pop(key, None)
        return result

    # The deferred reason format is pinned by every producer — the two
    # lanes' relation resolvers and, since tada#10, the entity lane's
    # own-target miss sites (completely-unmapped amend/retire); recover
    # the target for the ledger + terminal reason from it.
    reason = result.get("reason") or ""
    target = (
        reason[len(_DEFER_REASON_PREFIX):]
        if reason.startswith(_DEFER_REASON_PREFIX)
        else (reason or "unknown")
    )

    with _defer_ledger_lock:
        now = isodatetime.now()
        entry = _defer_ledger.get(key)
        if entry is None:
            entry = {
                "count": 0,
                "first": now,
                "last": now,
                "target": target,
                "reason": reason,
            }
            _defer_ledger[key] = entry
        entry["count"] += 1
        entry["last"] = now
        entry["target"] = target
        entry["reason"] = reason
        count = entry["count"]
        threshold = settings.drain_defer_reject_threshold
        if count >= threshold:
            # Terminal: a flush past the threshold exits via the
            # client's dead-letter lane (rejected-only) instead of
            # deferring forever.
            del _defer_ledger[key]

    if count < threshold:
        logger.info(
            "drain defer %s/%s: app=%s uuid=%.18s target=%.64s batch=%s",
            count,
            threshold,
            app_id,
            internal_uuid,
            target,
            batch_id,
        )
        return result

    logger.warning(
        "drain defer terminal reject after %s flushes: app=%s "
        "internal_uuid=%s type=%s op=%s payload=%.2000s",
        count,
        app_id,
        internal_uuid,
        rec.get("type"),
        rec.get("op"),
        json.dumps(payload)[:2000],
    )
    return _result(
        internal_uuid,
        "rejected",
        reason=_DEFER_REJECT_REASON.format(target=target),
    )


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

    # A retire resolves a target and supersedes it — it carries no data.
    # A non-empty payload is a caller bug (a done/cancel that tried to
    # smuggle an amend through the retire op); loud, never silently
    # dropped (the fact-lane closed-shape reasoning).
    if op == "retire" and payload:
        return "retire payload must be empty (the forget mechanics take no data)", None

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


def _drain_provenance(
    rec: dict,
    device_label: str | None,
    lane: str,
    actor: str | None = None,
) -> dict:
    """The data.drain / metadata.drain provenance block (schema-identical
    payload fields plus drain metadata; absent values are omitted, not
    nulled).

    Slice 5.1c: ``lane`` ("session" | "app_key" | "satellite", the
    latter api#115) is stamped on every record — additive, so consumers
    built before the field (and records drained before it existed) stay
    valid. The session lane also stamps ``actor`` (the operator
    username behind the BFF session) — the P13 audit criterion
    (operator attribution visible, no cross-app drain) — and the
    satellite lane stamps ``actor`` with the provider name (api#115).
    The app-key lane needs no ``actor`` stamp: its attribution already
    rides the entity hash chain via the key → Agent binding (RFC-010).
    """
    block: dict = {"lane": lane}
    if actor:
        block["actor"] = actor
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
    # Facts are create-only (above), so the §7.3-adjacent global-uuid
    # rule collapses to one rejection: a core_-prefixed internal uuid
    # claims a Core-minted identity, but creates key on the app-local
    # internal uuid — a prefixed key here would also pollute the
    # metadata.refs.<app_id> idempotency namespace (a core_-prefixed
    # fact target could never be legitimately resolved as a relation
    # target — _resolve_fact_relation_target rejects core_ outright).
    if uid.has_core_prefix(internal_uuid):
        return (
            "create with a core_-prefixed internal_uuid (global uuids "
            "are minted by Core at drain; creates key on the app-local "
            "internal uuid)",
            None,
        )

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
            "(no amend lane — note edits supersede via payload.supersedes, "
            "tada#7)",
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

    # tada#7 (§4b): supersedes names the previous head; the resolver
    # below owns unknown/unmapped verdicts, so here it only needs to be
    # a usable ref.
    supersedes = payload.get("supersedes")
    if supersedes is not None and (
        not isinstance(supersedes, str) or not supersedes
    ):
        return "payload.supersedes must be a non-empty string", None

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
            # tada#7 (§4a): target_type is optional; absent = "item"
            # (byte-identical legacy). Anything else is a caller bug —
            # loud rejected, never a guessed edge grammar.
            target_type = rel.get("target_type")
            if target_type is not None and target_type not in _RELATION_TARGET_TYPES:
                return (
                    "payload.relations target_type must be 'item' or "
                    f"'entity', got {target_type!r}",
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


def _resolve_fact_relations(
    soil, core, app_id: str, payload: dict, overlay: dict, entity_overlay: dict
):
    """Fact-lane relation resolution (tada#7 §4a: per-entry dispatch on
    target_type). Returns (resolved_relations, None) or
    (None, (status, reason)). Item-typed entries (the default, absent
    target_type included) resolve exactly as before — byte-identical
    legacy path. Entity-typed entries resolve through the ENTITY
    resolver: ``core_``-prefixed targets are legal only here, and the
    stored form strips the prefix (the W1 item→entity grammar — plain
    entity uuid target). Entity resolution reads PERSISTED state plus
    ``entity_overlay``, which is empty for the whole fact pass (entity
    mints land in the later pass) — an in-batch entity target is a
    deferred, never a false hit."""
    relations = payload.get("relations")
    if not relations:
        return None, None
    resolved: list[dict] = []
    for rel in relations:
        target = rel["target"]
        if rel.get("target_type") == "entity":
            resolved_uuid, failure = _resolve_relation_target(
                core, app_id, target, entity_overlay
            )
            if resolved_uuid is not None:
                # Strip to the plain entity uuid — the stored item→entity
                # grammar (reconcile.handle_stmt_explain's _contained_by).
                resolved.append(
                    {**rel, "target": uid.strip_prefix(resolved_uuid)}
                )
                continue
        else:
            soil_uuid, failure = _resolve_fact_relation_target(
                soil, app_id, target, overlay
            )
            if soil_uuid is not None:
                if soil_uuid != target:
                    resolved.append({**rel, "target": soil_uuid})
                else:
                    resolved.append(rel)
                continue
        # Unresolvable target: an unknown global uuid is a rejected,
        # a not-yet-drained internal uuid is a deferred (spec §7.3,
        # mirrored verbatim from the entity lane).
        status, reason = failure
        return None, (status, reason)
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
    core,
    app_id: str,
    rec,
    device_label: str | None,
    overlay: dict,
    entity_overlay: dict,
    scope_cache: dict,
    lane: str = "app_key",
    actor: str | None = None,
) -> dict:
    """One fact record inside the soil write txn. Resolution order per
    design decision 4: (a) own-lane ref replay → duplicate via="ref";
    (b) cross-lane adopt → duplicate via="adopt", SKIPPED for records
    carrying ``supersedes`` or an entity-typed relation (P5, tada#7 —
    the snapshot key would match their own earlier version); (c) mint →
    mapped via="mint", with ``payload.supersedes`` resolved and
    ``mark_superseded`` applied in the same txn (contract §4b/§5).
    Ambiguity from either lookup is a rejected — never a
    mint-on-ambiguity (design decision 5).

    ``core`` is the Core HANDLE (not just ``core._conn``) since tada#7:
    entity-typed relation targets resolve through the entity resolver,
    which needs existence checks + persisted ref lookups. Core is only
    ever READ here — every write stays in the soil txn.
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
    #
    # P5 bypass (tada#7): a record that carries supersedes or an
    # entity-typed relation is a drain-lane VERSION of its task's note
    # (an edit, or the live phase's entity-parented head) — its
    # task_source_id matches its own earlier version / the import-era
    # done snapshot, so the snapshot lookup would adopt THAT and drop
    # the newer text as a false duplicate. The own-lane ref replay (a)
    # still ran first, unchanged.
    adopt_bypass = payload.get("supersedes") is not None or any(
        isinstance(rel, dict) and rel.get("target_type") == "entity"
        for rel in (payload.get("relations") or [])
    )
    if not adopt_bypass:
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
    resolved, failure = _resolve_fact_relations(
        soil, core, app_id, payload, overlay, entity_overlay
    )
    if failure is not None:
        status, reason = failure
        return _result(internal_uuid, status, reason=reason)

    # (d) supersedes (tada#7 §4b/§5): resolve the previous head with the
    # fact resolver (soil_ global / internal via overlay + persisted
    # refs). Its verdicts are the contract's: unmapped internal →
    # deferred, unknown soil_ global → rejected. An old note that is
    # ITSELF already superseded is a rejected — a new version may only
    # fork from the live head (mirrors coherence.amend_fact's strict
    # guard; a defer here would retry forever, so it is terminal).
    supersedes_ref = payload.get("supersedes")
    old_note_uuid = None
    if supersedes_ref is not None:
        old_note_uuid, failure = _resolve_fact_relation_target(
            soil, app_id, supersedes_ref, overlay
        )
        if old_note_uuid is None:
            status, reason = failure
            # The live-only lookups miss a SUPERSEDED old head by
            # construction (the superseded_by IS NULL filter is on every
            # fact lookup — contract §1), and a soil_-prefixed ref is
            # the one spelling that gets through (get_fact reads the
            # row directly). So on a deferred INTERNAL ref, fall back to
            # the superseded-aware ref lookup: found there means the
            # old head exists but is retired → the §5 rejection; still
            # missing means it never drained → the defer stands (the
            # client retries until the head arrives).
            if status == "deferred" and not uid.has_soil_prefix(supersedes_ref):
                try:
                    retired = soil.find_fact_by_ref(
                        app_id, supersedes_ref, include_superseded=True
                    )
                except ValueError as exc:
                    return _result(
                        internal_uuid,
                        "rejected",
                        reason=f"ambiguous supersedes ref: {exc}",
                    )
                if retired is not None:
                    return _result(
                        internal_uuid,
                        "rejected",
                        reason="superseded note is not the live head",
                    )
            return _result(internal_uuid, status, reason=reason)
        old_fact = soil.get_fact(uid.strip_prefix(old_note_uuid))
        if old_fact is not None and old_fact._type != rtype:
            # A version forks from its own kind only — a Note supersedes a
            # Note; a resolved ref of another fact type is a caller bug.
            return _result(
                internal_uuid,
                "rejected",
                reason=(
                    f"supersedes must reference a {rtype} fact, got "
                    f"{old_fact._type}"
                ),
            )
        if old_fact is not None and old_fact.superseded_by is not None:
            return _result(
                internal_uuid,
                "rejected",
                reason="superseded note is not the live head",
            )

    now = isodatetime.now()
    mint_metadata = dict(metadata)
    mint_metadata["refs"] = {
        **(mint_metadata.get("refs") or {}),
        app_id: internal_uuid,
    }
    drain_block = _drain_provenance(rec, device_label, lane, actor)
    if drain_block:
        mint_metadata["drain"] = drain_block
    if not isinstance(mint_metadata.get("scopes"), list):
        triage = _resolve_default_scope(core._conn, scope_cache)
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

    if old_note_uuid is not None:
        # Same txn as the mint, after create_fact (contract §4b). No
        # supersedes relation row — the W1 stmt-explain idiom
        # (reconcile.handle_stmt_explain): supersession columns only.
        # mark_superseded normalizes prefixes itself
        # (database.mark_superseded); the row exists (resolved above), so
        # the bool return is not consulted.
        soil.mark_superseded(
            uid.strip_prefix(old_note_uuid), fact_uuid, now
        )

    if resolved:
        # Relation rows built exactly like the importer runtime
        # (provider.create_relations → SystemRelation with a
        # days-since-epoch created_at — tada's _RELATION_EPOCH is
        # datetime(2020, 1, 1, UTC), which is system.soil.current_day()).
        # tada#7: entity-typed entries store the W1 item→entity grammar
        # (target already stripped to the plain uuid by the resolver);
        # item-typed entries store the importer item→item grammar —
        # absent target_type stays "item", byte-identical.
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
                    target_type=rel.get("target_type", "item"),
                    created_at=current_day(),
                    evidence=None,
                    metadata=None,
                )
            )

    return _result(
        internal_uuid, "mapped", global_uuid=fact_uuid, via="mint"
    )


def _validate_relation_record(rec, app_id: str) -> tuple[str | None, dict | None]:
    """Structural + field validation for one Relation record (tada#7
    contract §4c; api#119 adds op ``remove``). op ∈ {retarget, remove},
    each with its own closed payload of non-empty string fields
    (retarget: 4 fields incl. to_target; remove: 3, no to_target — a
    remove has no destination edge) — anything else is a caller bug,
    loud per-record rejected. Same (reason, parsed) contract as
    _validate_fact_record.
    """
    if not isinstance(rec, dict):
        return "record must be an object", None

    internal_uuid = rec.get("internal_uuid")
    if _bad_internal_uuid(internal_uuid):
        return "invalid internal_uuid (non-empty string, <=128 chars, no control chars)", None

    rtype = rec.get("type")
    if rtype != RELATION_RECORD_TYPE:  # pragma: no cover - routed
        return (
            f"type must be {RELATION_RECORD_TYPE!r} for relation "
            f"records, got {rtype!r}",
            None,
        )

    op = rec.get("op")
    payload_fields = _RELATION_PAYLOAD_FIELDS_BY_OP.get(op)
    if payload_fields is None:
        return (
            "relation records support only ops {} (retarget moves an "
            "edge; remove deletes one; edges are not facts or entities "
            "to mint), got {!r}".format(
                ", ".join(
                    repr(o) for o in sorted(_RELATION_PAYLOAD_FIELDS_BY_OP)
                ),
                op,
            ),
            None,
        )

    payload = rec.get("payload")
    if not isinstance(payload, dict):
        return "payload must be an object", None

    unknown = sorted(set(payload) - payload_fields)
    if unknown:
        return (
            "unknown payload field(s): {} (allowed: {})".format(
                ", ".join(unknown), ", ".join(sorted(payload_fields))
            ),
            None,
        )
    for key in sorted(payload_fields):
        value = payload.get(key)
        if not isinstance(value, str) or not value:
            return f"payload.{key} must be a non-empty string", None

    return None, {"internal_uuid": internal_uuid, "payload": payload, "op": op}


def _process_relation_record(
    soil,
    core,
    app_id: str,
    rec,
    overlay: dict,
    entity_overlay: dict,
) -> dict:
    """One Relation record (ops ``retarget``/``remove``, tada#7 contract
    §4c/§5 P6; api#119 adds remove) inside the soil write txn.

    retarget: move the (kind, source, from_target) edge to (kind, source,
    to_target) — delete if present (raw SQL, the unexplain precedent;
    ``sysrel_change_delete`` logs it), insert via the idempotent
    ``create_relation`` unless present. remove: delete the (kind, source,
    from_target) edge outright — the from-edge dies and nothing replaces
    it.

    Ref grammar (P3): ``source`` and ``to_target`` are FACT refs (the
    fact resolver); ``from_target`` is an ENTITY ref — the live-phase
    edge it removes points at the Task entity, whose stored form is the
    plain uuid (the W1 item→entity grammar). Verdicts: unresolvable
    source (and retarget's to_target) defer or reject per the fact
    resolver; an unresolvable from_target is a REJECTED (the note cannot
    have been parented to a target that never drained — a defer would
    retry forever). Idempotency is EXISTENCE-based (P6: no ref is stored
    on the edge): a retarget replay finds the to-edge already present
    and reports duplicate without writing; a remove replay finds the
    from-edge already gone and reports duplicate without writing (api#119
    — no delta, no hash churn). Every result carries
    ``global_uuid = <note soil uuid>`` (the client's settle path expects
    one on fact-lane records). The relation lane is delta-silent for
    both ops (retarget precedent, unchanged).
    """
    reason, parsed = _validate_relation_record(rec, app_id)
    if reason is not None:
        return _result(
            rec.get("internal_uuid") if isinstance(rec, dict) else None,
            "rejected",
            reason=reason,
        )

    internal_uuid = parsed["internal_uuid"]
    payload = parsed["payload"]
    kind = payload["relation_type"]
    op = parsed["op"]

    # Resolve all refs BEFORE any write (deferred = no partial
    # application). source (and retarget's to_target) ride the fact
    # overlay (a same-batch Event mint precedes the relation record in
    # the conversion order); the entity overlay is empty for the whole
    # fact pass, so from_target resolves through PERSISTED state only —
    # the live row first, the superseded-row fallback second (a record
    # replayed after the same-batch retire still resolves).
    source, failure = _resolve_fact_relation_target(
        soil, app_id, payload["source"], overlay
    )
    if source is None:
        status, reason = failure
        return _result(internal_uuid, status, reason=reason)
    if op == _REMOVE_OP:
        return _remove_relation_edge(
            soil, core, app_id, internal_uuid, kind, payload, source,
            entity_overlay,
        )
    to_uuid, failure = _resolve_fact_relation_target(
        soil, app_id, payload["to_target"], overlay
    )
    if to_uuid is None:
        status, reason = failure
        return _result(internal_uuid, status, reason=reason)
    from_uuid, failure = _resolve_relation_target(
        core, app_id, payload["from_target"], entity_overlay
    )
    if from_uuid is None:
        _status, reason = failure
        return _result(internal_uuid, "rejected", reason=reason)

    # Existence probe for the verdict (P6): mapped when this call
    # inserts, duplicate when the to-edge already existed (replay).
    existing_to = soil._get_connection().execute(
        "SELECT uuid FROM system_relation "
        "WHERE kind = ? AND source = ? AND target = ?",
        (kind, source, to_uuid),
    ).fetchone()

    # Delete the from-edge if present — the stored item→entity form is
    # (prefixed fact source, PLAIN entity target), so strip the
    # resolver's core_ prefix. Zero rowcount is fine (P6: delete is
    # best-effort; the verdict rides the insert).
    soil._get_connection().execute(
        "DELETE FROM system_relation WHERE kind = ? AND source = ? "
        "AND target = ?",
        (kind, source, uid.strip_prefix(from_uuid)),
    )

    if existing_to is not None:
        return _result(internal_uuid, "duplicate", global_uuid=source)

    from system.soil import current_day
    from system.soil.relation import SystemRelation

    # The to-edge is the done-phase grammar: note fact → Event FACT,
    # item→item (soil_-prefixed endpoints — create_fact/find_fact_by_ref
    # return the prefixed form).
    soil.create_relation(
        SystemRelation(
            uuid=generate_soil_uuid(),
            kind=kind,
            source=source,
            source_type="item",
            target=to_uuid,
            target_type="item",
            created_at=current_day(),
            evidence=None,
            metadata=None,
        )
    )
    return _result(internal_uuid, "mapped", global_uuid=source)


def _remove_relation_edge(
    soil,
    core,
    app_id: str,
    internal_uuid,
    kind: str,
    payload: dict,
    source: str,
    entity_overlay: dict,
) -> dict:
    """api#119 op ``remove`` tail: resolve the entity ref, probe the
    (kind, source, target) edge, delete it when present. Verdicts:
    unresolvable from_target rejected (the retarget strictness verbatim
    — the edge cannot have existed against a never-drained target, and a
    defer would retry forever); edge PRESENT → deleted → mapped; edge
    ABSENT → duplicate with NO write of any kind (existence-based
    idempotency, the retarget P6 pattern: no delta, no hash churn).
    global_uuid = source either way (the client settles against the note
    fact's identity). No delta emission — the relation lane is
    delta-silent (retarget precedent)."""
    from_uuid, failure = _resolve_relation_target(
        core, app_id, payload["from_target"], entity_overlay
    )
    if from_uuid is None:
        _status, reason = failure
        return _result(internal_uuid, "rejected", reason=reason)

    # Probe/delete the stored item→entity form: (prefixed fact source,
    # PLAIN entity target) — strip the resolver's core_ prefix (the
    # retarget probe/delete precedent, drain _process_relation_record).
    target = uid.strip_prefix(from_uuid)
    existing = soil._get_connection().execute(
        "SELECT uuid FROM system_relation "
        "WHERE kind = ? AND source = ? AND target = ?",
        (kind, source, target),
    ).fetchone()
    if existing is None:
        # Replay of an already-applied remove: no write of any kind.
        return _result(internal_uuid, "duplicate", global_uuid=source)

    soil._get_connection().execute(
        "DELETE FROM system_relation WHERE kind = ? AND source = ? "
        "AND target = ?",
        (kind, source, target),
    )
    return _result(internal_uuid, "mapped", global_uuid=source)


def _authorize_app(core, app_id: str) -> None:
    """App-key lane: the presenting key must be a restricted / bound api
    key whose Agent is a client-app Agent matching ``app_id``.

    Called only when ``g.auth_method == "api_key"`` (the lane dispatch
    below); the internal method re-check stays as a defensive seal so
    the function remains self-contained. JWT/cookie sessions never
    reach the capability gate (operator sovereignty, decorators.py) —
    the session lane is dispatched by ``_authorize_drain_caller``.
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


def _authorize_session(app_id: str) -> str | None:
    """Session lane binding (spec §7.3 session-drain block,
    provisional 2026-12-14): prove the CALLING APP from the request's
    origin — ``app_id`` must equal the slug of the ``/apps/<slug>/``
    page the request came from.

    No Agent row / capability check here: the BFF session rides
    operator identity (decorators set ``actor_type = "operator"``), so
    origin binding + the authenticated operator ARE the authority.

    The binding carrier is the **Referer** header — Origin carries no
    path, so only Referer can name the app page. Fail closed on every
    degenerate shape (missing Referer, non-``/apps/`` path, slug !=
    ``app_id``, cross-host Referer) with the distinct
    ``drain_session_origin_binding`` code — never guess. Scheme and
    port same-origin is already proven by the CSRF layer
    (``enforce_session_csrf``: double-submit token + Origin match),
    which runs earlier in the auth chain; this check pins the HOST and
    PATH dimensions CSRF does not look at.

    Returns the operator attribution handle (the session user's
    username, ``g.username``) for the provenance block.
    """
    referer = request.headers.get("Referer")
    if not referer:
        raise PermissionDenied(
            "session drain requires a Referer origin binding (app_id "
            "must equal the /apps/<slug>/ path of the calling app page)",
            {
                "code": "drain_session_origin_binding",
                "reason": "referer missing",
            },
        )

    parsed = urlparse(referer)
    match = re.match(r"^/apps/([^/]+)/", parsed.path or "")
    slug = match.group(1) if match else None
    if slug != app_id:
        raise PermissionDenied(
            "session drain app_id must equal the Referer's /apps/<slug>/ "
            "path slug (the origin IS the binding)",
            {
                "code": "drain_session_origin_binding",
                "reason": (
                    f"referer path does not bind app_id {app_id!r}"
                ),
            },
        )

    referer_host = (parsed.hostname or "").lower()
    request_host = (urlparse(f"//{request.host}").hostname or "").lower()
    if not referer_host or referer_host != request_host:
        raise PermissionDenied(
            "session drain Referer host must match the request host "
            "(same-origin app binding)",
            {
                "code": "drain_session_origin_binding",
                "reason": "referer host does not match the request host",
            },
        )

    return getattr(g, "username", None)


def _authorize_satellite(core, app_id: str) -> str | None:
    """Satellite lane resolution (api#115, handshake spec §5 data
    path): the presenting key is a satellite's key iff it is UNBOUND
    (satellite keys mint with ``agent_entity_id = NULL``), named
    ``enrolled:<provider_name>``, and its provider row's config JSON
    carries ``type: "satellite"`` — the same config the approval mint
    wrote (satellite spec §4). The provider row IS the authority:
    retiring/deleting it (or flipping its config) un-admits the key —
    every intermediate miss returns ``None`` so the caller falls
    through to ``_authorize_app`` and non-satellite unbound keys keep
    today's exact rejection codes (fail closed — a retired satellite
    is just a miss).

    Participant policy: a non-empty ``drain_participants`` list in the
    same config pins the drainable app_ids (core never sees the
    capability document — participant verification is this provider-row
    config policy, not a crypto check); a non-member is a 403
    ``drain_participant_mismatch``. Malformed config (invalid JSON,
    non-dict) reads as not-satellite.

    Returns:
        The provider name (the provenance ``actor`` handle) when the
        key IS a live satellite's, else ``None`` (fall through).
    """
    key_id = getattr(g, "api_key_id", None)
    if not key_id:
        return None
    key_row = core._conn.execute(
        "SELECT name FROM api_keys WHERE id = ?", (key_id,)
    ).fetchone()
    if key_row is None:
        return None
    name = key_row["name"] or ""
    if not name.startswith("enrolled:"):
        return None
    provider_name = name[len("enrolled:"):]
    provider_row = core._conn.execute(
        "SELECT config FROM providers WHERE name = ?", (provider_name,)
    ).fetchone()
    if provider_row is None:
        return None
    try:
        config = (
            json.loads(provider_row["config"])
            if provider_row["config"]
            else None
        )
    except (ValueError, TypeError):
        return None
    if not isinstance(config, dict) or config.get("type") != "satellite":
        return None
    participants = config.get("drain_participants")
    if isinstance(participants, list) and participants and app_id not in participants:
        raise PermissionDenied(
            "app_id is not in the satellite provider's drain_participants "
            "allowlist",
            {
                "code": "drain_participant_mismatch",
                "provider": provider_name,
            },
        )
    return provider_name


def _authorize_drain_caller(core, app_id: str) -> tuple[str, str | None]:
    """Lane dispatch (spec §7.3 session-drain block, provisional
    2026-12-14). Returns ``(lane, actor_handle)``:

    - ``("app_key", None)`` — X-API-Key callers; ``_authorize_app``
      unchanged (capability-gated, bound client-app Agent, app_id
      matched) — byte-identical on BOTH surfaces.
    - ``("session", <username>)`` — a cookie+CSRF BFF session on the
      PLATFORM SURFACE ONLY, admitted with ``app_id`` bound to the
      Referer origin (``_authorize_session``).
    - ``("satellite", <provider_name>)`` — an enrolled satellite's
      unbound key (``enrolled:<provider>`` + providers config
      ``type: "satellite"``, ``app_drain`` granted approval-side,
      api#115 / handshake spec §5); participant policy rides the
      provider row's config (``_authorize_satellite``).

    Everything else raises ``PermissionDenied`` with the SAME
    ``drain_app_key_only`` code the app-key-only posture always raised:
    JWT Bearer sessions, a BFF session off the platform surface (a
    defensive seal — decorators.py never admits the cookie lane off the
    platform surface, so this is unreachable through HTTP today, but the
    seal keeps drain's own posture true to the "platform surface only"
    ruling even if a future auth path widens), and no credential at all.
    """
    auth_method = getattr(g, "auth_method", None)
    if auth_method == "api_key":
        # Satellite sub-lane first (api#115): an unbound key resolves
        # through its provider row; any miss falls through to the
        # bound-key path so today's rejection codes stand unchanged.
        if getattr(g, "actor_type", None) == "api_key":
            satellite_actor = _authorize_satellite(core, app_id)
            if satellite_actor is not None:
                return "satellite", satellite_actor
        _authorize_app(core, app_id)
        return "app_key", None
    if auth_method == "web_session":
        from ..middleware.platform import is_platform_request

        if is_platform_request():
            return "session", _authorize_session(app_id)
    raise PermissionDenied(
        "drain requires an enrolled client-app api key (X-API-Key with "
        "the app_drain capability), or — on the platform surface only — "
        "an authenticated BFF session bound to the /apps/<slug>/ origin",
        {"code": "drain_app_key_only"},
    )


def _resolve_relation_target(core, app_id: str, target: str, overlay: dict):
    """Resolve one relation target. Returns (global_uuid, None) on
    success or (None, (status, reason)) when the record must defer/reject
    (the fact lane's verdict shape — the caller surfaces it verbatim).

    - ``core_``-prefixed targets are global already — existence-checked,
      passed through (the SDK rewrote refs via its remap, spec §7.3).
    - Internal uuids resolve against the in-batch overlay first (the
      SDK's dependency order keeps referenced-before-referencing within
      one batch common), then the persisted mapping (cross-batch deferred
      retries land here) — the live row first, then a superseded-row
      fallback: a relation into a retired item is legitimate provenance
      (follow-on creates are drafted off retired frames), and the
      fallback resolves it to the superseded row's uuid. The fallback's
      ambiguity (two retired twins on one ref) is a terminal rejected —
      a defer there would retry forever — while a clean miss stays a
      deferred (a genuinely not-yet-drained target is cross-batch
      ordering, not an error).
    """
    if uid.has_core_prefix(target):
        try:
            core.entity.get_by_id(target)
        except ResourceNotFound:
            return None, ("rejected", f"unknown global relation target: {target}")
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
        else:
            # Retired-target fallback (2026-12-24 drain-loop incident):
            # the live lookup misses forever on a target retired before
            # its referencing record drained — a defer would retry
            # forever. A live row always wins over its own superseded
            # twin, so this only fires on genuinely retired targets.
            try:
                retired = core.entity.find_by_ref(
                    app_id, target, include_superseded=True
                )
            except ValueError:
                return None, ("rejected", f"ambiguous relation target: {target}")
            if retired is not None:
                mapped = uid.add_core_prefix(retired["uuid"])
    if mapped is None:
        return None, ("deferred", f"relation target not yet drained: {target}")
    return mapped, None


def _resolve_relations(core, app_id: str, payload: dict, overlay: dict):
    """Returns (resolved_relations, None) or (None, (status, reason))."""
    relations = payload.get("relations")
    if not relations:
        return None, None
    resolved: list[dict] = []
    for rel in relations:
        target = rel["target"]
        global_uuid, failure = _resolve_relation_target(
            core, app_id, target, overlay
        )
        if global_uuid is None:
            # The resolver owns the verdict: an unknown global uuid is a
            # rejected, a not-yet-drained internal uuid a deferred, an
            # ambiguous retired-target fallback a rejected (spec §7.3).
            return None, failure
        if global_uuid != target:
            resolved.append({**rel, "target": global_uuid})
        else:
            resolved.append(rel)
    return resolved, None


def _find_adoptable_entity(
    core, app_id: str, internal_uuid: str, rtype: str
) -> tuple[dict | None, str | None]:
    """Source-id adopt lookup for the ENTITY amend path (the tada
    series-edit blocker, 2026-12-16): importer-era entities were keyed by
    the provider runtime's natural key — metadata merged FLAT into data,
    so the tada importer's upserts carry ``data.source`` = app_id +
    ``data.source_id`` = the native uid and NO ``data.refs.<app_id>``
    stamp — meaning ``find_by_ref`` resolves nothing for a native-uid
    amend. This mirrors the fact lane's ``find_fact_by_source``
    discipline: a type-filtered natural-key lookup (type = the record's
    rtype, so a Task-native-uid amended as Recurrence finds nothing),
    ``None`` on no candidate, and the never-mint-on-ambiguity rule —
    >1 live entity matching one native uid is a contract violation,
    surfaced as (None, reason) for a per-record rejected, never a
    speculative adopt.

    Returns (entity, None) on a hit; (None, None) on no candidate (the
    caller keeps its existing unknown-uuid reject); (None, reason) on
    ambiguity.
    """
    try:
        return core.entity.find_by_data(
            rtype, {"source_id": internal_uuid, "source": app_id}
        ), None
    except ValueError as exc:
        return None, f"ambiguous source ref: {exc}"


def _find_retired_entity(
    core, app_id: str, internal_uuid: str, rtype: str
) -> tuple[dict | None, str | None]:
    """The retire op's idempotent-replay lookup: the SUPERSEDED row a
    prior retire of this same record left behind. The live lookups
    (overlay / find_by_ref / adopt) miss a retired row by construction —
    both ``find_by_ref`` and ``find_by_data`` default to
    ``include_superseded=False`` — so without this lookup every replay
    of a settled retire would die as "unknown internal uuid" instead of
    reporting no-op success. Two shapes, in the amend-adopt's order:
    the refs mapping (type-agnostic — the lane backfilled it on the
    records it drained), then the type-filtered native uid (importer-era
    rows retired through adopt or global-uuid addressing). Any hit here
    is necessarily superseded (the live paths ran first and missed).
    Ambiguity stays the loud contract violation it is on the live side
    (two retired twins matching one native uid — the laundry-detergent
    pair — cannot be disambiguated).

    Returns (entity, None) on a hit; (None, None) on no candidate (the
    caller rejects as unknown); (None, reason) on ambiguity.
    """
    try:
        row = core.entity.find_by_ref(
            app_id, internal_uuid, include_superseded=True
        )
    except ValueError as exc:
        return None, f"ambiguous source ref: {exc}"
    if row is not None:
        return row, None
    try:
        row = core.entity.find_by_data(
            rtype,
            {"source_id": internal_uuid, "source": app_id},
            include_superseded=True,
        )
    except ValueError as exc:
        return None, f"ambiguous source ref: {exc}"
    return row, None


def _address_is_held(core, app_id: str, internal_uuid: str) -> bool:
    """Whether ANY entity — live or superseded, any drainable type, any
    source app — holds this clientRef address (the tada#10 defer
    carve-out's exists-but-foreign test).

    The drain lane's own lookups are deliberately scoped: find_by_ref is
    type-agnostic but live-only, and the adopt / retired-replay lookups
    are type-filtered AND source-filtered (data.source = app_id —
    another app's row must never be adoptable through this app's
    drain). At the complete-miss site those scoped lookups cannot tell
    "never drained, may still heal" (the tada#10 composer window: the
    create lands on a later flush and the deferred amend/retire
    resolves) from "an entity the record can never touch already holds
    the address" (it exists under a different type than the record's
    rtype, under another app's natural key, or as a superseded row —
    none of those ever resolve into the record's hands). The probe
    answers exactly that question, deliberately UNFILTERED: a held
    address keeps today's terminal rejected (it cannot heal, so a defer
    would only delay the dead letter); a completely-unheld address
    defers into the #35 ledger.

    Two shapes, both superseded-aware: the refs stamp (type-agnostic —
    the lane's own mapping key, live and retired), then the importer
    natural key source_id with NO type and NO source filter (the adopt
    key minus both scoping filters; find_by_data is per-type, so this
    iterates DRAINABLE_ENTITY_TYPES — the types a drain record can
    name, hence the types a healing create could mint or adopt
    through). Ambiguity (ValueError) counts as held — it is already a
    terminal rejected on the live side, never a defer. The error path
    only (both call sites sit after every scoped lookup missed), so the
    extra queries never run on the mapped fast path.
    """
    try:
        if (
            core.entity.find_by_ref(
                app_id, internal_uuid, include_superseded=True
            )
            is not None
        ):
            return True
    except ValueError:
        return True
    for entity_type in sorted(DRAINABLE_ENTITY_TYPES):
        try:
            if (
                core.entity.find_by_data(
                    entity_type,
                    {"source_id": internal_uuid},
                    include_superseded=True,
                )
                is not None
            ):
                return True
        except ValueError:
            return True
    return False


def _apply_forget_mechanics(core, entity_id: str) -> None:
    """handle_forget's exact writes (api/handlers/core.py:532-535), the
    retire op's application: a bare ``Tombstone`` entity, then
    ``core.entity.supersede(target, tombstone)``. Deliberately bare —
    no data merge, no provenance stamp: the forget mechanics touch only
    the supersession columns (+ the hash chain), and attribution rides
    the change_log rows both writes produce. The identity
    (Agent/Operator) and Scope-governance guards upstream of forget's
    writes are unreachable here: none of those types are in
    ``DRAINABLE_ENTITY_TYPES``.
    """
    tombstone_id = core.entity.create(entity_type="Tombstone")
    core.entity.supersede(entity_id, tombstone_id)


def _retire_scope_denial(current: dict, actor: str | None) -> str | None:
    """The RFC-011 §4.9(2) write gate, mirrored from handle_forget verbatim:
    retiring a scoped entity is a write on it — strict frame gate, edit/
    amend precedent, no public-visibility short-circuit on writes. In the
    drain context the outcome is PER-RECORD (the reason string for a
    ``rejected`` result), never the whole-batch PermissionDenied forget
    raises — drain's contract is per-record independence. Session-lane
    callers ride operator sovereignty (g.grants None → the gate is
    inactive, same as JWT); app-key lanes with enforcement on are unframed
    (active_scope_for(None) → None), so scoped entities are not theirs to
    retire — the same verdict an api-key actor gets from forget itself.
    """
    from ..middleware.scope_access import (
        active_scope_for,
        enforcement_enabled,
        item_visible,
        requester_has_all_scopes,
    )

    if enforcement_enabled() and not requester_has_all_scopes():
        retire_scopes = (current.get("data") or {}).get("scopes") or []
        if not item_visible(retire_scopes, active_scope_for(actor)):
            return (
                "entity is in a scope you are not inside "
                "(scope_write_denied)"
            )
    return None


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
        # Lane dispatch (spec §7.3 session-drain block): the app-key
        # lane is byte-identical; the session lane is platform-surface-
        # only with the Referer origin binding. `lane`/`actor` ride the
        # provenance blocks (entities data.drain, facts metadata.drain).
        lane, actor = _authorize_drain_caller(core, body.app_id)

        # Per-record discriminator (design decision 1): the record's type
        # routes it — DRAINABLE_FACT_TYPES plus tada#7's Relation
        # retarget records to the soil lane (processed in its own pass
        # FIRST, below; facts live in the soil DB and Core owns the
        # entity connection only — design decision 8), everything else to
        # the entity lane unchanged. Results stay in request order —
        # PROCESSING order is facts-first regardless of wire order, per
        # the schemas' conversion contract (task.yaml/event.yaml: the
        # Event fact lands before the Task retire).
        entity_indices: list[int] = []
        fact_indices: list[int] = []
        for idx, rec in enumerate(body.records):
            if isinstance(rec, dict) and (
                rec.get("type") in DRAINABLE_FACT_TYPES
                or rec.get("type") == RELATION_RECORD_TYPE
            ):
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

        # Fact lane FIRST (the schemas' conversion ordering contract —
        # task.yaml/event.yaml: the Event fact lands BEFORE the Task
        # retire, so a crash mid-batch can only leave the convergent
        # direction: the fact already in soil, the retire replaying as an
        # idempotent noop; the reverse would mint retired-Tasks-with-no-
        # Event, the unrecoverable direction): soil DB, own write txn
        # (design decision 8, amended tada#7 — a fact-lane record still
        # WRITES only the soil DB, so per-record atomicity is preserved;
        # entity-typed relation targets and retarget from_targets READ
        # Core through the entity resolver's persisted lookups, and the
        # entity loop below opens Core's write_txn only after this txn
        # has closed). One overlay PER NAMESPACE: fact_overlay for soil
        # uuids, entity_overlay read-only here (empty for the whole pass
        # — entity mints land in the later pass, so entity-typed targets
        # never resolve in-batch).
        if fact_indices:
            with get_soil() as soil:
                with soil.write_txn():
                    scope_cache: dict = {}
                    fact_overlay: dict[str, str] = {}
                    for idx in fact_indices:
                        rec = body.records[idx]
                        if (
                            isinstance(rec, dict)
                            and rec.get("type") == RELATION_RECORD_TYPE
                        ):
                            results[idx] = _process_relation_record(
                                soil,
                                core,
                                body.app_id,
                                rec,
                                fact_overlay,
                                entity_overlay,
                            )
                        else:
                            results[idx] = _process_fact_record(
                                soil,
                                core,
                                body.app_id,
                                rec,
                                device_label,
                                fact_overlay,
                                entity_overlay,
                                scope_cache,
                                lane=lane,
                                actor=actor,
                            )

        # Entity lane second (facts-first, above, per the conversion
        # contract).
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

                drain_block = _drain_provenance(rec, device_label, lane, actor)

                # §7.3-adjacent extension (slice 5.1c, amended §5.2 "an
                # edit on a global-uuid record"): an AMEND whose
                # internal_uuid is core_-prefixed names its target
                # DIRECTLY — the post-flip appkit outbox edits records
                # the app hydrated from /mg queries and knows only by
                # global uuid, including never-drained importer-era
                # entities. Existence-checked by uuid, type-checked,
                # merged with the same set semantics as the ref-keyed
                # amend below — but NO refs write (a global uuid is not
                # an app-local key; the internal-uuid idempotency
                # mapping is left untouched). CREATE records keep
                # internal-uuid idempotency: a core_-prefixed internal
                # uuid on a create is a rejected (global uuids are
                # minted only by Core at drain, spec §7.3). Failure
                # ordering mirrors the ref-keyed amend (relations
                # resolve before the type check).
                if uid.has_core_prefix(internal_uuid):
                    if op == "create":
                        results[idx] = _result(
                            internal_uuid,
                            "rejected",
                            reason=(
                                "create with a core_-prefixed "
                                "internal_uuid (global uuids are minted "
                                "by Core at drain; creates key on the "
                                "app-local internal uuid)"
                            ),
                        )
                        continue
                    try:
                        current = core.entity.get_by_id(internal_uuid)
                    except ResourceNotFound:
                        # tada#10: a global-uuid address no entity holds
                        # is a completely-unmapped own-target miss —
                        # deferred into the #35 ledger with the same
                        # reason shape as the ref-keyed miss below
                        # (uniform own-target semantics; the threshold
                        # conversion is the terminal backstop, which is
                        # the honest outcome here: Core mints global
                        # uuids, so no later record can ever mint at a
                        # client-named one).
                        results[idx] = _result(
                            internal_uuid,
                            "deferred",
                            reason=(
                                f"{_DEFER_REASON_PREFIX}{internal_uuid}"
                            ),
                        )
                        continue
                    if op == "retire":
                        # Retire by global uuid: the forget mechanics on
                        # the directly-addressed entity. No relation
                        # resolution (the payload is empty by
                        # validation). Type-checked protectively — a
                        # record retires as the type it names.
                        if current.get("type") != rtype:
                            results[idx] = _result(
                                internal_uuid,
                                "rejected",
                                reason=(
                                    "type mismatch: entity is "
                                    f"{current.get('type')}, retire as "
                                    f"{rtype}"
                                ),
                            )
                            continue
                        # Idempotent replay: the target is already
                        # superseded — no-op success (no second
                        # tombstone).
                        if current.get("superseded_by"):
                            results[idx] = _result(
                                internal_uuid,
                                "duplicate",
                                global_uuid=internal_uuid,
                            )
                            continue
                        denial = _retire_scope_denial(current, actor)
                        if denial is not None:
                            results[idx] = _result(
                                internal_uuid, "rejected", reason=denial
                            )
                            continue
                        _apply_forget_mechanics(
                            core, uid.strip_prefix(internal_uuid)
                        )
                        results[idx] = _result(
                            internal_uuid,
                            "mapped",
                            global_uuid=internal_uuid,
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
                    if current.get("type") != rtype:
                        results[idx] = _result(
                            internal_uuid,
                            "rejected",
                            reason=(
                                "type mismatch: entity is "
                                f"{current.get('type')}, amend as {rtype}"
                            ),
                        )
                        continue
                    merged = {**(current.get("data") or {}), **payload}
                    if drain_block:
                        merged["drain"] = {
                            **(merged.get("drain") or {}),
                            **drain_block,
                        }
                    if "relations" in payload:
                        merged["relations"] = resolved or []
                    core.entity.update_data(internal_uuid, merged)
                    results[idx] = _result(
                        internal_uuid,
                        "mapped",
                        global_uuid=internal_uuid,
                    )
                    continue

                # Mapping resolution first: a create replay is a
                # duplicate (idempotent confirmation, relations already
                # stored — skip resolution entirely). An amend/retire
                # without a mapping used to be a terminal rejected on
                # the theory that records drain in dependency order, so
                # "amend-before-create cannot happen in a correct SDK
                # stream" — an assumption tada#10 falsified for real:
                # the composer's done path emits [pair, retire] while
                # the create is still sitting unflushed in the capture
                # window, so the retire drains BEFORE its own create
                # and the terminal reject left the conversion
                # half-applied (completed Event, task stuck live). A
                # completely-unmapped own-target miss is now a DEFERRED
                # (below): the #35 ledger heals it when the create
                # lands on a later flush and converts a never-resolving
                # defer to the terminal rejected past the
                # consecutive-flush threshold. An address that IS held
                # — by an entity the record cannot touch (wrong type,
                # another app's source, a superseded row) — keeps the
                # terminal rejected (exists-but-foreign; it can never
                # heal).
                existing = entity_overlay.get(internal_uuid)
                if existing is None:
                    found = core.entity.find_by_ref(body.app_id, internal_uuid)
                    if found is not None:
                        existing = found["uuid"]

                # ADOPT-on-native-uid (the 2026-12-16 series-edit
                # blocker, widened 2026-12-17 to all three ops): an
                # importer-era entity carries NO data.refs.<app_id> —
                # the tada importer keyed its upserts on
                # (data.source, data.source_id) and never wrote the
                # refs stamp — so find_by_ref misses and a native-uid
                # amend died as "unknown internal uuid". Fall back to
                # the type-filtered source-id adopt lookup (the fact
                # lane's find_fact_by_source discipline). Adopts ARE
                # recorded in the overlay (same-batch relation targets
                # + re-amends resolve), and the apply below then
                # re-asserts data.refs.<app_id> = internal_uuid on the
                # adopted record — the BACKFILL that makes the
                # native-uid idempotency mapping start existing. This is
                # the one place a refs write is correct: the importer
                # era never wrote the stamp, and without it every
                # future record for the same uid would re-adopt
                # instead of resolving through find_by_ref like any
                # drained record.
                #
                # CREATE-side adoption (the duplicate-twins defect, the
                # repair log's finding 1): a lane create whose native
                # uid an importer-era entity already holds adopts it
                # instead of minting a twin — the apply below merges
                # the create's full-mirror payload into the adopted
                # row (the client's view wins; what the user typed
                # locally is what Core converges to). Amends merge
                # exactly as before; retires supersede the twin.
                via_adopt = False
                if existing is None and op in ("amend", "create", "retire"):
                    adopted, ambiguity = _find_adoptable_entity(
                        core, body.app_id, internal_uuid, rtype
                    )
                    if ambiguity is not None:
                        results[idx] = _result(
                            internal_uuid, "rejected", reason=ambiguity
                        )
                        continue
                    if adopted is not None:
                        existing = adopted["uuid"]
                        entity_overlay[internal_uuid] = existing
                        via_adopt = True

                if op == "create" and existing is not None and not via_adopt:
                    results[idx] = _result(
                        internal_uuid,
                        "duplicate",
                        global_uuid=uid.add_core_prefix(existing),
                    )
                    continue
                if op == "amend" and existing is None:
                    # tada#10: completely-unmapped (nothing holds the
                    # address in any form) → deferred into the #35
                    # ledger; exists-but-foreign (held by an entity this
                    # record can never touch — wrong type, another
                    # app's source, a superseded row) → the terminal
                    # rejected, unchanged.
                    if _address_is_held(core, body.app_id, internal_uuid):
                        results[idx] = _result(
                            internal_uuid,
                            "rejected",
                            reason=(
                                "amend for unknown internal uuid (no "
                                "prior drained create)"
                            ),
                        )
                        continue
                    results[idx] = _result(
                        internal_uuid,
                        "deferred",
                        reason=f"{_DEFER_REASON_PREFIX}{internal_uuid}",
                    )
                    continue
                if op == "retire":
                    if existing is None:
                        # No live target: the record may be a REPLAY of
                        # an already-settled retire — the superseded-
                        # aware lookup finds the row the first
                        # application retired. A miss here splits
                        # (tada#10): a completely-unmapped identity —
                        # nothing live or retired holds this address at
                        # all — is the composer-window shape and DEFERS
                        # into the #35 ledger (the create it addresses
                        # may land on a later flush); an address HELD by
                        # an entity the record cannot touch keeps the
                        # terminal rejected (it can never heal).
                        retired, ambiguity = _find_retired_entity(
                            core, body.app_id, internal_uuid, rtype
                        )
                        if ambiguity is not None:
                            results[idx] = _result(
                                internal_uuid, "rejected", reason=ambiguity
                            )
                            continue
                        if retired is not None:
                            results[idx] = _result(
                                internal_uuid,
                                "duplicate",
                                global_uuid=uid.add_core_prefix(
                                    retired["uuid"]
                                ),
                            )
                            continue
                        if _address_is_held(core, body.app_id, internal_uuid):
                            results[idx] = _result(
                                internal_uuid,
                                "rejected",
                                reason=(
                                    "retire for unknown internal uuid (no "
                                    "prior drained create)"
                                ),
                            )
                            continue
                        results[idx] = _result(
                            internal_uuid,
                            "deferred",
                            reason=f"{_DEFER_REASON_PREFIX}{internal_uuid}",
                        )
                        continue
                    current = core.entity.get_by_id(existing)
                    # Protective reject: the record retires as the type
                    # it names (refs lookup is type-agnostic).
                    if current.get("type") != rtype:
                        results[idx] = _result(
                            internal_uuid,
                            "rejected",
                            reason=(
                                "type mismatch: drained as "
                                f"{current.get('type')}, retire as "
                                f"{rtype}"
                            ),
                        )
                        continue
                    # Idempotent replay through a live-resolvable
                    # address (overlay/refs/adopt cannot see it, but a
                    # same-batch earlier retire left the overlay entry,
                    # or the refs row was retired mid-batch): already
                    # superseded → no-op success, no second tombstone.
                    if current.get("superseded_by"):
                        results[idx] = _result(
                            internal_uuid,
                            "duplicate",
                            global_uuid=uid.add_core_prefix(existing),
                        )
                        continue
                    denial = _retire_scope_denial(current, actor)
                    if denial is not None:
                        results[idx] = _result(
                            internal_uuid, "rejected", reason=denial
                        )
                        continue
                    _apply_forget_mechanics(core, existing)
                    results[idx] = _result(
                        internal_uuid,
                        "mapped",
                        global_uuid=uid.add_core_prefix(existing),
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

                if op == "create" and existing is not None:
                    # CREATE-side adopt (via_adopt is necessarily True
                    # here — the plain replay-duplicate case continued
                    # above): merge the full-mirror payload into the
                    # adopted row with the amend's set semantics (the
                    # client's view wins), re-assert the refs backfill +
                    # drain provenance exactly like the amend adopt, and
                    # report `duplicate` with via="adopt" — the fact
                    # lane's adopt shape — so the SDK's feedback re-keys
                    # the optimistic client row onto the adopted global.
                    current = core.entity.get_by_id(existing)
                    if current.get("type") != rtype:
                        results[idx] = _result(
                            internal_uuid,
                            "rejected",
                            reason=(
                                "type mismatch: drained as "
                                f"{current.get('type')}, create as "
                                f"{rtype}"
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
                        "duplicate",
                        global_uuid=uid.add_core_prefix(existing),
                        via="adopt",
                    )
                    continue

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

        # The partition is total (every index belongs to exactly one
        # lane) and each lane assigns every index it owns, so `results`
        # is fully populated in request order.
        #
        # Defer accounting (memogarden#35): one funnel over the fully
        # populated results, both lanes — deferred verdicts count the
        # flush (consecutive per app_id + internal_uuid + payload hash)
        # and convert to a terminal rejected past the threshold; every
        # other verdict clears the key's entry. Lives here rather than
        # in the lane loops so mapped/duplicate/rejected outcomes —
        # which never pass through a failure tuple — clear the ledger
        # too.
        for idx, rec in enumerate(body.records):
            outcome = results[idx]
            if outcome is None:  # pragma: no cover - partition is total
                continue
            results[idx] = _defer_accounting(
                body.app_id, rec, outcome, body.batch_id
            )
        return {"batch_id": body.batch_id, "results": results}
