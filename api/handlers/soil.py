"""Soil bundle verb handlers.

Implements the Soil bundle verbs from RFC-005 v7:
- add: Add fact (bring external data into MemoGarden)
- amend: Amend fact (create superseding fact)
- get: Get fact by UUID
- query: Query facts with filters

Session 2: Baseline fact types only (Note, Message, Email, ToolCall, etc.)

Session 20B: Event Integration
Publishes SSE events for fact operations:
- message_sent: Published when Message fact is added
"""

import json
import logging
import re
from contextlib import nullcontext

from system.exceptions import PermissionDenied, ValidationError
from system.soil import Fact, amend_fact, generate_soil_uuid, get_soil
from utils import isodatetime, uid

from ..schemas.semantic import (
    AddRequest,
    AmendRequest,
    GetRequest,
    QueryRequest,
)
from ..events import publish_message_sent
from ..middleware.scope_access import (
    active_scope_for,
    derived_scopes_for_requester,
    enforcement_enabled,
    filter_visible,
    gate_labels_for_item,
    item_visible,
    normalize_scopes,
    public_scope_uuids,
    requester_has_all_scopes,
    require_scope_grant,
)
from .decorators import with_audit

logger = logging.getLogger(__name__)

# Baseline fact types that can be added via Semantic API
# Session 2: These are the types defined in memogarden/schemas/types/facts/
BASELINE_ITEM_TYPES = {
    "Note",
    "Message",
    "Email",
    "ToolCall",
    "EntityDelta",
    "SystemEvent",
    # The occurrence record (tada ontology; schemas/event.yaml FACT section)
    # — agents record occurrences via /mg add; providers bypass this
    # whitelist. gcal's legacy EventOccurrence converges here (#31).
    "Event",
    # Operator-authored (memogarden import opml): one fact per subscribed
    # RSS/Atom feed; Entry facts themselves enter via the provider runtime,
    # not this verb (schemas/subscription.yaml).
    "Subscription",
}


# ============================================================================
# Helper Functions
# ============================================================================

def _fact_to_response(item) -> dict:
    """Convert a Fact object to fact response dict.

    Adds soil_ prefix to UUIDs and includes all fact fields.
    """
    return {
        "uuid": uid.add_soil_prefix(item.uuid),
        "type": item._type,
        "data": item.data,
        "metadata": item.metadata or {},
        # Hash and integrity
        "integrity_hash": item.integrity_hash,
        "fidelity": item.fidelity,
        # Timestamps
        "realized_at": item.realized_at,
        "canonical_at": item.canonical_at,
        # Supersession fields
        "superseded_by": uid.add_soil_prefix(item.superseded_by) if item.superseded_by else None,
        "superseded_at": item.superseded_at,
    }

def _row_to_fact_response(row) -> dict:
    """Convert a database row to fact response dict.

    Adds soil_ prefix to UUIDs and includes all fact fields.
    """
    fact_uuid = row["uuid"]

    # Parse JSON data if present
    try:
        data_value = row["data"]
        data = json.loads(data_value) if data_value else {}
    except (json.JSONDecodeError, TypeError, KeyError):
        data = {}

    # Parse JSON metadata if present
    try:
        metadata_value = row["metadata"]
        metadata = json.loads(metadata_value) if metadata_value else {}
    except (json.JSONDecodeError, TypeError, KeyError):
        metadata = {}

    # Helper to safely get optional values from sqlite3.Row
    def safe_get(key, default=None):
        try:
            val = row[key]
            return val if val is not None else default
        except (KeyError, IndexError):
            return default

    return {
        "uuid": uid.add_soil_prefix(fact_uuid),
        "type": row["_type"],
        "data": data,
        "metadata": metadata,
        # Hash and integrity
        "integrity_hash": row["integrity_hash"],
        "fidelity": row["fidelity"],
        # Timestamps
        "realized_at": row["realized_at"],
        "canonical_at": row["canonical_at"],
        # Supersession fields
        "superseded_by": uid.add_soil_prefix(safe_get("superseded_by")) if safe_get("superseded_by") else None,
        "superseded_at": safe_get("superseded_at"),
    }


def _fact_relations_by_source(conn, fact_uuids: list) -> dict:
    """Batched system_relation edges for one page of facts (F fold-in,
    P4 slice C item 8): ONE query per page over idx_sysrel_source,
    grouped by stored item uuid — never one query per row.

    Storage-uuid reality this must absorb: soil item rows carry their
    uuid PREFIXED (soil_…), and system_relation endpoints are written
    prefixed by modern writers (audit result_of, amend's supersedes) but
    BARE by importer-era rows — so the match admits both spellings per
    uuid, still one query (2N placeholders). Results are keyed by the
    prefixed stored form.

    Every requested uuid is pre-seeded so each returned row carries
    `relations: []` when it has no edges. Targets are prefixed per their
    target_type ('item' → soil_, 'entity' → core_; both helpers are
    idempotent, so bare storage forms normalize cleanly) to match the /mg
    uuid convention the client keys records by; free-form pointer spaces
    (e.g. stmt_row addresses) are neither plane's uuid space, so they are
    returned raw rather than mis-prefixed by a heuristic.
    """
    grouped: dict = {u: [] for u in fact_uuids}
    if not fact_uuids:
        return grouped
    # Either spelling of a page uuid maps back to its prefixed stored form.
    key_for: dict = {}
    for u in fact_uuids:
        key_for[u] = u
        key_for[uid.strip_prefix(u)] = u
    bare = [uid.strip_prefix(u) for u in fact_uuids]
    prefixed_placeholders = ",".join("?" * len(fact_uuids))
    bare_placeholders = ",".join("?" * len(bare))
    rows = conn.execute(
        f"SELECT source, kind, target, target_type FROM system_relation "
        f"WHERE source IN ({prefixed_placeholders}) "
        f"OR source IN ({bare_placeholders})",
        [*fact_uuids, *bare],
    ).fetchall()
    for row in rows:
        canonical = key_for.get(row["source"])
        if canonical is None:
            continue  # defensive: IN clause can only return page uuids
        if row["target_type"] == "item":
            target = uid.add_soil_prefix(row["target"])
        elif row["target_type"] == "entity":
            target = uid.add_core_prefix(row["target"])
        else:
            target = row["target"]
        grouped[canonical].append(
            {"relation_type": row["kind"], "target": target}
        )
    return grouped


# ============================================================================
# Verb Handlers
# ============================================================================

@with_audit
def handle_add(request: AddRequest, actor: str) -> dict:
    """Handle add verb - add a new fact (Fact) to Soil.

    Session 2: Supports baseline fact types only.
    Facts are immutable once created. Use `amend` to create superseding facts.

    Session 20B: Publishes message_sent SSE event for Message facts.

    Args:
        request: Validated AddRequest
        actor: Authenticated user/agent UUID

    Returns:
        dict with created fact data
    """
    with get_soil() as soil:
        # Validate item type is in baseline
        if request.type not in BASELINE_ITEM_TYPES:
            raise ValueError(
                f"Item type '{request.type}' not supported. "
                f"Baseline types: {', '.join(sorted(BASELINE_ITEM_TYPES))}. "
                f"Custom schema registration not yet implemented."
            )

        # Get current time for realized_at
        now = isodatetime.now()

        # Use provided canonical_at or default to realized_at
        canonical_at = request.canonical_at
        if canonical_at is None:
            canonical_at = now

        # RFC-011 §4.6: scope applied at creation — first rule that applies
        # wins: explicit labels, then the derived source (SG-9), then the
        # creator's active scope. Explicit caller-supplied labels require
        # the requester to hold grants for them (operator JWT bypasses —
        # SG-11) — grant-gated only under enforcement (§8 advisory mode:
        # flag off, nothing is checked).
        metadata = dict(request.metadata) if request.metadata else {}
        explicit_scopes = metadata.get("scopes")
        if explicit_scopes:
            # Grant checks are an enforcement activity — §8 advisory mode
            # (flag off) accepts labels unchecked so provisioning flows work.
            if enforcement_enabled() and not requester_has_all_scopes():
                for s in explicit_scopes:
                    require_scope_grant(uid.strip_prefix(s) if isinstance(s, str) else s)
            metadata["scopes"] = normalize_scopes(explicit_scopes)
        else:
            # SG-9: a fact derived from a source item inherits that source's
            # current labels, so extracted text can never be more visible
            # than the document it came from. Runs in advisory mode too;
            # returns [] when the switch is off or nothing survives.
            inherited = derived_scopes_for_requester(
                soil, metadata.get("derived_from"))
            if inherited:
                metadata["scopes"] = inherited
            else:
                # Items created inside a scope are labeled before the flag
                # flips (no silently-global corpus) — advisory included.
                active_scope = active_scope_for(actor)
                if active_scope:
                    metadata["scopes"] = [active_scope]

        # Create Fact
        item = Fact(
            uuid=generate_soil_uuid(),
            _type=request.type,
            realized_at=now,
            canonical_at=canonical_at,
            data=request.data,
            metadata=metadata or None,
            integrity_hash=None,  # Will be computed by create_item
            fidelity="full",
        )

        # Create item in Soil
        item_uuid = soil.create_fact(item)

        # Fetch created item
        item = soil.get_fact(item_uuid)

        # Session 20B: Publish SSE event for Message facts
        if request.type == "Message":
            # Extract conversation log UUID from Message data
            log_uuid = request.data.get("log_uuid")
            sender = request.data.get("sender", "unknown")
            content = request.data.get("description", "")
            fragments = request.data.get("fragments", [])
            scope_uuid = request.data.get("scope_uuid")

            publish_message_sent(
                log_uuid=log_uuid,
                message_uuid=item_uuid,
                sender=sender,
                content=content,
                fragments=fragments,
                scope_uuid=scope_uuid,
                # RFC-011 §4.9(5): the payload carries the whole message —
                # judged on the labels just written, not a re-read (the
                # fact's own transaction may still be open here).
                item_labels={
                    uid.add_soil_prefix(item_uuid): list(metadata.get("scopes") or [])},
            )

        return _fact_to_response(item)


@with_audit
def handle_amend(request: AmendRequest, actor: str, *, soil=None) -> dict:
    """Handle amend verb - amend a fact by creating a superseding fact.

    Creates a new Fact with the corrected data and creates a `supersedes`
    system relation linking the new fact to the original.

    The original fact remains immutable but is marked as superseded.

    Args:
        request: Validated AmendRequest
        actor: Authenticated user/agent UUID
        soil: open Soil store. Bulk verbs (e.g. the RFC-017 origin-scope
            decide) pass the session they hold so every write commits
            together — one session, one commit. Omitted (the default), a
            fresh session is opened and committed here.

    Returns:
        dict with amended fact data
    """
    # Attribution (with_audit) writes its Action facts in a separate
    # immediate-commit context regardless — the audit trail is best-effort
    # and never rides the caller's state transaction.
    soil_ctx = nullcontext(soil) if soil is not None else get_soil()
    with soil_ctx as soil:
        # Strip prefix to get raw UUID
        target_id = uid.strip_prefix(request.target)

        # Get original item
        original = soil.get_fact(target_id)
        if original is None:
            from system.exceptions import ResourceNotFound
            raise ResourceNotFound(
                f"Fact not found: {request.target}",
                details={"target": request.target}
            )

        # The superseded guard intentionally fires LATE (system#14): scope
        # enforcement below runs first, so an unauthorized caller learns
        # nothing about supersession state (403 before 400). The guard
        # itself lives in system.soil.coherence.amend_fact with the
        # machine-actionable resolve-and-retry contract
        # (details.superseded_by → retarget and retry; the SDK's
        # amend_metadata/amend_scopes sugar does it automatically).

        # RFC-011 §4.5: writes require the requester's active scope to be
        # one of the item's labels (operator JWT bypasses — SG-11). The
        # amended fact inherits the original's scope labels via the
        # metadata merge below (SG-9 derivation inheritance).
        if enforcement_enabled() and not requester_has_all_scopes():
            original_scopes = (original.metadata or {}).get("scopes") or []
            if not item_visible(original_scopes, active_scope_for(actor)):
                raise PermissionDenied(
                    "Item is in a scope you are not inside",
                    {"target": request.target, "item_scopes": original_scopes,
                     "code": "scope_write_denied"},
                )

        # Merge metadata with original metadata (computed once; the label
        # diff below and the Fact construction share it)
        new_metadata = {}
        if original.metadata:
            new_metadata.update(original.metadata)
        if request.metadata:
            new_metadata.update(request.metadata)
        if "scopes" in new_metadata:
            new_metadata["scopes"] = normalize_scopes(new_metadata["scopes"] or [])

        # RFC-011 v1.2 (D2): symmetric label grants. A label added OR
        # removed by a non-sovereign principal requires a grant on that
        # label's scope — amend's metadata merge is a relabel channel, and
        # removal is the exposure-widening direction (de-scoped items fall
        # back to global). The before-state persists in the superseded
        # original and the amend is audited via with_audit, satisfying
        # SG-8's relabel record.
        if enforcement_enabled() and not requester_has_all_scopes():
            old_labels = set((original.metadata or {}).get("scopes") or [])
            new_labels = set(new_metadata.get("scopes") or [])
            for changed in old_labels.symmetric_difference(new_labels):
                require_scope_grant(changed)

        # Mechanical amend (new Fact + superseded marker + supersedes
        # relation) lives in system.soil.coherence — system#14's single
        # canonical implementation. amend_fact also re-checks the superseded
        # guard (a concurrent amend may have landed mid-handler) and stores
        # uuids normalized-prefixed, fixing the bare-target supersedes
        # relations bare-uuid callers used to produce.
        amended = amend_fact(
            soil,
            request.target,
            data=request.data,
            metadata=new_metadata if new_metadata else None,
            canonical_at=request.canonical_at,
            evidence={"source": "user_stated", "method": "semantic_api_amend"},
        )

        return _fact_to_response(amended)


@with_audit
def handle_get_fact(request: GetRequest, actor: str) -> dict:
    """Handle get verb - get fact by UUID.

    Supports prefixed and non-prefixed UUIDs.
    UUID must have soil_ prefix (or be recognized as a fact UUID).

    Args:
        request: Validated GetRequest
        actor: Authenticated user/agent UUID

    Returns:
        dict with fact data
    """
    with get_soil() as soil:
        item = soil.get_fact(request.target)

        if item is None:
            from system.exceptions import ResourceNotFound
            raise ResourceNotFound(
                f"Fact not found: {request.target}",
                details={"target": request.target}
            )

        # RFC-011 §4.5 read gate (SG-1/SG-5): scoped items are readable
        # only from inside one of their scopes (operator JWT bypasses).
        # READ semantics — public-visibility labels relax this gate (most
        # permissive wins); the amend write gate below stays strict.
        # A superseded item is gated by its LIVE successor's labels
        # (visibility addendum §6 item 1, option (a) — api#97): the
        # relabel's decision lives there, never on the stale row.
        if enforcement_enabled() and not requester_has_all_scopes():
            item_scopes = gate_labels_for_item(soil, item)
            if item_scopes is None or not item_visible(
                item_scopes, active_scope_for(actor), public_scope_uuids()
            ):
                raise PermissionDenied(
                    "Item is in a scope you are not inside",
                    {"target": request.target, "item_scopes": item_scopes,
                     "code": "scope_read_denied"},
                )

        return _fact_to_response(item)


@with_audit
def handle_query_facts(request: QueryRequest, actor: str) -> dict:
    """Handle query verb - query facts with filters.

    Filters mirror the entity contract (handle_query, #111): both the
    top-level `type` and the documented `{"_type": T}` filter resolve as
    the item._type filter (disagreeing values are rejected with 400);
    every other key is a data-field equality match on fact `data` (dotted
    keys address nested fields; the reserved `metadata.` prefix addresses
    the metadata column). All filters are WHERE-level, so filtering
    happens BEFORE pagination. RFC-011 §4.9: results are visibility-
    filtered after fetch (SG-10) — `total` reflects the fetched set,
    `count` what is returned.

    Args:
        request: Validated QueryRequest
        actor: Authenticated user/agent UUID

    Returns:
        dict with query results (results, total, start_index, count).
        Delta pulls (since_seq present) additionally carry `vanished`
        (filter-scoped drop list — uuids whose current row is not live)
        and `next_seq` (the Soil change_log MAX(seq) at query time);
        legacy pulls omit both fields for a byte-identical shape.
    """
    with get_soil() as soil:
        # P4 delta (slice C): read the feed watermark FIRST, at query time.
        # Any write committing after this point gets seq > next_seq, so the
        # next pull re-examines it — reading MAX(seq) after the scans below
        # could stamp the cursor past rows those scans never saw.
        next_seq = None
        if request.since_seq is not None:
            next_seq = soil.max_change_seq()
            # §6(a) empty-range fast path (load-bearing for probe-v2 idle
            # ticks): no feed rows beyond the cursor → the delta answer is
            # trivially empty. Return without touching `item` at all —
            # one MAX query, done.
            if next_seq <= request.since_seq:
                return {
                    "results": [],
                    "total": 0,
                    "start_index": request.start_index,
                    "count": 0,
                    "vanished": [],
                    "next_seq": next_seq,
                }

        # Build WHERE clause — filter_parts holds the type + data-field
        # predicates and is REUSED VERBATIM by the vanished query below,
        # so the P5-inlined path literals stay byte-identical across both
        # (each dotted segment double-quoted; only [A-Za-z0-9_.-] admitted).
        filter_parts = []
        filter_params: list = []
        where_parts = []
        params: list = []

        # #111: resolve the documented {"_type": T} filter as the type
        # filter, parity with the entity branch of handle_query — fact
        # data carries no _type field, so letting it fall through to
        # data-field equality would match nothing.
        type_filter = request.type
        data_filters: dict = {}
        for field, value in (request.filters or {}).items():
            if field == "_type":
                if type_filter and type_filter != value:
                    raise ValidationError(
                        "conflicting type filters: 'type' and filters._type disagree",
                        {"type": type_filter, "filters._type": value},
                    )
                type_filter = type_filter or value
                continue
            data_filters[field] = value

        # Filter by type
        if type_filter:
            filter_parts.append("_type = ?")
            filter_params.append(type_filter)

        # RFC-010: equality filters on fact data fields (dotted keys
        # address nested fields, e.g. "params.resource"). Powers per-agent
        # traceability:
        #   {"op": "query", "target_type": "fact", "type": "Action",
        #    "filters": {"actor": "core_...", "actor_type": "agent"}}
        # The reserved `metadata.` dotted prefix addresses the metadata
        # column instead (same path rule) — Event facts carry their
        # terminal verdict and provenance there (source/status/
        # resolved_at), so without it "all completed tada tasks" is
        # inexpressible (#65). Bare "metadata" is rejected as ambiguous.
        # Slice 5.1b (design decision 13): nested paths reach sub-objects
        # — `metadata.refs.<app_id>` is the drained-fact remap
        # re-derivation query — and app_ids may carry dashes, so `-`
        # joined the field charset and each dotted segment is individually
        # double-quoted in the JSON path (SQLite accepts quoted labels
        # for every segment the regex admits; quotes themselves are
        # excluded, so the quoting cannot be escaped).
        # P5 (2026-12-16): the VALIDATED path is inlined as a literal
        # instead of bound. SQLite matches expression indexes only against
        # byte-identical literals — a bound path parameter can never
        # engage idx_item_metadata_source / idx_item_metadata_day
        # (schemas/sql/soil.sql), so every metadata/data-path filter
        # degenerated to a full item scan (the tada companion walk cost
        # 2-2.9 s/page on prod). Inlining is injection-safe because the
        # regex guard above admits only [A-Za-z0-9_.-] segments and each
        # is double-quoted (quotes cannot enter a segment); VALUES stay
        # bound parameters.
        if data_filters:
            for field, value in data_filters.items():
                if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]*", field):
                    raise ValidationError(
                        f"Invalid filter field: {field!r} (expected plain or dotted data field name)"
                    )
                if field == "metadata":
                    raise ValidationError(
                        "Ambiguous filter field 'metadata' (reserved "
                        "prefix — use dotted keys like 'metadata.source')"
                    )
                if field.startswith("metadata."):
                    column = "metadata"
                    path = field[len("metadata."):]
                else:
                    column = "data"
                    path = field
                path_literal = (
                    "$." + ".".join('"%s"' % seg for seg in path.split("."))
                )
                filter_parts.append(f"json_extract({column}, '{path_literal}') = ?")
                filter_params.append(value)

        # Compose the item predicate: the shared filter parts + the delta
        # restriction (P4: restrict to uuids the Soil change_log touched
        # after the cursor — PK-range on change_log.seq, cheap for small
        # gaps) + the liveness filter. The metadata/data expressions keep
        # their exact P5 literal bytes so the expression indexes stay
        # eligible regardless of the added conjuncts.
        where_parts = list(filter_parts)
        params = list(filter_params)
        if request.since_seq is not None:
            where_parts.append(
                "uuid IN (SELECT uuid FROM change_log "
                "WHERE seq > ? AND tbl = 'item')"
            )
            params.append(request.since_seq)

        # Filter by superseded status (default: exclude superseded)
        where_parts.append("superseded_by IS NULL")

        # Build full query
        # Slice 7 (agent-surface lane #2): realized_at alone is not a total
        # order — facts created in the same microsecond tie, and WITHOUT a
        # tiebreaker their relative order is unspecified, making paged walks
        # unstable (rows repeated or skipped across pages). uuid is the
        # item table's PRIMARY KEY — unique, so realized_at DESC + uuid DESC
        # is a TOTAL order and every walk of the same rows yields the same
        # gap-free sequence. (item has no seq column — change_log.seq is per
        # plane, not per row — and uuid4 is not monotonic; uniqueness is
        # what matters for determinism.)
        where_clause = " AND ".join(where_parts) if where_parts else "1=1"
        query = f"""
            SELECT * FROM item
            WHERE {where_clause}
            ORDER BY realized_at DESC, uuid DESC
            LIMIT ? OFFSET ?
        """

        params.extend([request.count, request.start_index])

        # Execute query
        # TODO: Add public API method to Soil for querying items with filters
        # This is a temporary workaround accessing private connection until
        # Soil.query_items_with_filters() or similar public method exists.
        rows = soil._get_connection().execute(query, params).fetchall()

        # Get total count
        count_query = f"SELECT COUNT(*) as total FROM item WHERE {where_clause}"
        total_row = soil._get_connection().execute(count_query, params[:-2]).fetchone()
        total = total_row["total"]

        # RFC-011 §4.9: filtered before the response is built — scoped
        # items outside the requester's active scope never surface (SG-10).
        # NOTE: exclusions after LIMIT can shorten pages; acceptable for v1
        # (flag default off; SQL-level pre-filter is the indexed follow-up).
        def _row_scopes(row) -> list | None:
            try:
                metadata = json.loads(row["metadata"]) if row["metadata"] else {}
            except (json.JSONDecodeError, TypeError):
                metadata = {}
            return metadata.get("scopes")

        visible_rows = filter_visible(rows, actor, _row_scopes)

        # Convert rows to response format; F fold-in (P4 slice C item 8):
        # each fact row gains `relations` — its system_relation edges,
        # batched as ONE query per page over idx_sysrel_source.
        relations_by_source = _fact_relations_by_source(
            soil._get_connection(), [row["uuid"] for row in visible_rows]
        )
        results = []
        for row in visible_rows:
            response_row = _row_to_fact_response(row)
            response_row["relations"] = relations_by_source.get(row["uuid"], [])
            results.append(response_row)

        result = {
            "results": results,
            "total": total,
            "start_index": request.start_index,
            "count": len(results),
        }

        # P4 delta: the vanished drop list (spec §6(c) — filter-scoped).
        # One query over the same change_log range: uuids whose current row
        # is NOT live. A row still present (superseded) is scoped by the
        # SAME filter parts as results, judged against its own current
        # columns (an amend replaces the uuid, so a stale row keeps the
        # metadata it had); a hard-deleted row is gone, so its former
        # filter membership is unknowable without a tombstone table
        # (ratified non-goal) — it rides the list unconditionally, which is
        # safe: dropping a uuid the client never held is a no-op. No cap
        # (deletes ride whole; the page limit applies to `results` only).
        if request.since_seq is not None:
            filter_clause = " AND ".join(filter_parts) if filter_parts else "1=1"
            vanished_rows = soil._get_connection().execute(
                f"""
                SELECT DISTINCT cl.uuid AS uuid, i.metadata AS metadata
                FROM change_log cl
                LEFT JOIN item i ON i.uuid = cl.uuid
                WHERE cl.seq > ? AND cl.tbl = 'item'
                  AND (
                    i.uuid IS NULL
                    OR (i.superseded_by IS NOT NULL AND ({filter_clause}))
                  )
                """,
                [request.since_seq, *filter_params],
            ).fetchall()
            # Same visibility posture as results (SG-10): a scoped
            # candidate outside the requester's frame must not surface.
            # `_row_scopes` reads the aliased metadata column, so absent
            # rows (metadata NULL → no labels) pass — nothing left to gate.
            vanished = [
                uid.add_soil_prefix(row["uuid"])
                for row in filter_visible(vanished_rows, actor, _row_scopes)
            ]
            result["vanished"] = vanished
            result["next_seq"] = next_seq

        return result
