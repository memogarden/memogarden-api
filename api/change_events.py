"""Entity-change SSE emission — the P6 push-as-trigger half (tada sync
lane, 2026-12-17).

The change feed is trigger-maintained INSIDE SQLite (schemas/sql/core.sql
and soil.sql §CHANGE FEED): every write to the content tables appends its
feed rows in the write's own transaction, through every writer path. There
is therefore no Python write point to instrument — the emitter brackets
the /mg write dispatch instead:

1. ``read_watermarks()`` before the verb runs — both planes' feed
   watermarks, the SAME ``MAX(seq)`` the delta ``next_seq`` reads
   (``Core.max_change_seq`` / ``Soil.max_change_seq``).
2. ``publish_changes_since(before)`` after the verb committed — sweep the
   feed rows the dispatch added on each plane, dedupe per uuid, and
   publish one ``entity_changed`` / ``fact_changed`` event per plane.

The event is a NOTIFICATION, not a data channel: the payload names what
changed (tbl, uuid, kind, seq) and carries no row data. Subscribers react
with their own scoped delta pull, so scope visibility is never bypassed
by the event; under enforcement the §4.9(5) suppress (api/events.py)
still judges the changed uuids against each connection's grant.

Everything here is best-effort: a watermark read or sweep failure logs
and emits nothing — the subscriber's interval tick is the liveness
fallback by design, and a lost notification may cost one delta tick, not
data. Nothing may ever fail the write that fed it.
"""

import logging

logger = logging.getLogger(__name__)

# A single dispatch's aggregated payload is capped: the notification does
# not need completeness (any event triggers a full delta tick), but the
# per-connection SSE queues must not swallow a multi-thousand-entry dict.
MAX_CHANGES_PER_EVENT = 200
# Sweep-loop safety cap (changes_since returns ≤ its limit per call; a
# pathological dispatch — e.g. a bulk drain — still terminates).
MAX_SWEEP_ROWS = 10_000


def read_watermarks() -> tuple[int, int] | None:
    """Both planes' change-feed watermarks at dispatch start.

    Returns:
        (core_seq, soil_seq), or None when the reads fail (emission is
        disabled for this request — the interval tick stays the fallback).
    """
    try:
        from system.core import get_core
        from system.soil import get_soil

        with get_core() as core, get_soil() as soil:
            return (core.max_change_seq(), soil.max_change_seq())
    except Exception:
        logger.exception("change-events watermark read failed; emission skipped")
        return None


def publish_changes_since(before: tuple[int, int]) -> int:
    """Publish entity_changed / fact_changed for feed rows added since
    ``before``. Fire AFTER the dispatch committed (handler returned
    successfully): rolled-back writes leave no feed rows, and a failed
    dispatch must never publish.

    Concurrent writers' rows may land inside this request's diff window
    and be announced here — harmless: subscribers coalesce events into
    one delta tick, and the delta cursor is the subscriber's own, so a
    duplicate notification costs at most one quiet fast-path tick.

    Returns:
        Number of events published (0-2). Never raises.
    """
    try:
        return _publish_changes_since(before)
    except Exception:
        logger.exception("change-events emission failed; subscribers fall back to their interval tick")
        return 0


def _publish_changes_since(before: tuple[int, int]) -> int:
    from api.events import publish_entity_changes, publish_fact_changes
    from api.middleware import scope_access
    from system.core import get_core
    from system.soil import get_soil

    published = 0
    with get_core() as core, get_soil() as soil:
        core_rows = _sweep(core.changes_since, before[0])
        soil_rows = _sweep(soil.changes_since, before[1])
        # §4.9(5) suppress input. Relations are not labelable rows — the
        # relation publishers' precedent (handle_link: "the payload names
        # both endpoints — judge by them") judges an edge by its ENDPOINTS,
        # so they are resolved here and handed to live_labels in one batch.
        # Enforcement off → no suppression anywhere; skip the reads.
        item_labels = None
        if scope_access.enforcement_enabled() and (core_rows or soil_rows):
            refs = [r["uuid"] for r in core_rows + soil_rows]
            unresolvable = _collect_relation_refs(core, soil, core_rows + soil_rows, refs)
            item_labels = scope_access.live_labels(refs)
            if unresolvable:
                item_labels[_UNRESOLVABLE_REF] = [_UNRESOLVABLE_LABEL]

    core_changes = _dedupe(core_rows)
    soil_changes = _dedupe(soil_rows)
    if core_changes:
        published += publish_entity_changes(core_changes, item_labels)
    if soil_changes:
        published += publish_fact_changes(soil_changes, item_labels)
    return published


_UNRESOLVABLE_REF = "\x00gone-relation"
_UNRESOLVABLE_LABEL = "\x00unresolvable"


def _collect_relation_refs(core, soil, rows: list[dict], refs: list[str]) -> bool:
    """Append every relation feed row's ENDPOINT uuids to `refs` (the
    §4.9(5) batch the live_labels read judges). Returns True when any
    relation row could not be resolved to endpoints — a DELETED edge
    leaves nothing to read after its commit — in which case the caller
    stamps the sentinel ref with an unresolvable label: the §4.9(5)
    predicate then suppresses the whole event for non-sovereign
    connections (fail closed; a missed notification costs one interval
    tick, a leaked edge existence breaks the invariant)."""
    unresolvable = False
    for row in rows:
        if row["tbl"] not in ("user_relation", "system_relation"):
            continue
        endpoints: tuple[str, str] | None = None
        try:
            if row["tbl"] == "user_relation":
                rel = core.relation.get_by_id(row["uuid"])
                if rel is not None:
                    endpoints = (rel["source"], rel["target"])
            else:
                found = soil._get_connection().execute(
                    "SELECT source, target FROM system_relation WHERE uuid = ?",
                    (row["uuid"],),
                ).fetchone()
                if found is not None:
                    endpoints = (found["source"], found["target"])
        except Exception:
            logger.exception("relation endpoint lookup failed for %s", row["uuid"])
        if endpoints is None:
            unresolvable = True
            continue
        refs.extend(endpoints)
    return unresolvable


def _sweep(sweep, after_seq: int) -> list[dict]:
    """Drain one plane's feed past the watermark, bounded."""
    rows: list[dict] = []
    cursor = after_seq
    while len(rows) < MAX_SWEEP_ROWS:
        batch = sweep(cursor)
        if not batch:
            break
        rows.extend(batch)
        cursor = batch[-1]["seq"]
        if len(batch) < 1000:
            break
    return rows[:MAX_SWEEP_ROWS]


def _dedupe(rows: list[dict]) -> list[dict]:
    """Per-uuid dedupe in seq order (the feed double-fires one logical
    write by design — see core.sql §CHANGE FEED); the LAST row per uuid
    wins (max seq, its kind). Payload capped at MAX_CHANGES_PER_EVENT
    entries with a ``truncated`` stamp."""
    by_uuid: dict[str, dict] = {}
    for row in rows:
        by_uuid[row["uuid"]] = {
            "tbl": row["tbl"],
            "uuid": row["uuid"],
            "kind": row["kind"],
            "seq": row["seq"],
        }
    changes = sorted(by_uuid.values(), key=lambda c: c["seq"])
    if len(changes) > MAX_CHANGES_PER_EVENT:
        return changes[:MAX_CHANGES_PER_EVENT] + [
            {"truncated": len(changes) - MAX_CHANGES_PER_EVENT}
        ]
    return changes
