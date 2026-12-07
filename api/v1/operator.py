"""Operator-only console reads (RFC-015 §3.3).

Sovereign-operator conveniences backing the Operator Console: the triage
queue, the scopes/grants/policies overview. Both are reads that a JWT
operator could already express through the generic verbs, but not cheaply
(triage needs a metadata.scopes membership probe the generic query does
not offer; the overview joins three stores). They are JWT-only — they
render authority state (grants, policies), and RFC-011 keeps boundary
configuration out of API-key hands even in read form.
"""

import json
import logging
import os
import sqlite3
import threading
import time
from pathlib import Path

from flask import Blueprint, g, jsonify, request

from system.core import get_core
from system.exceptions import ValidationError
from system.soil import get_soil, resolve_chain, resolve_live
from utils import uid

from .. import calendars
from .. import provenance
from ..handlers.core import handle_edit
from ..handlers.decorators import write_verb_audit
from ..handlers.soil import handle_amend
from ..middleware.decorators import _authenticate_jwt
from ..schemas.semantic import AmendRequest, EditRequest
from ..middleware.scope_access import enforcement_enabled
from ..search_daemon import INDEXED_TYPES, TYPE_ALIASES, index_lag, index_watermark
from ..search_daemon import rerank_scores as daemon_rerank
from ..search_daemon import search as daemon_search
from ..series import series_key, series_stats

logger = logging.getLogger(__name__)

operator_bp = Blueprint("operator", __name__)

# Decision-model recommendations (RFC-015 §3.3 extension, 2026-11-22): the
# triage-model batch (~/memogarden/triage-model) precomputes per-item
# recommendations into a JSON sidecar next to the stores. The console
# renders them as read-only badges with a one-tap "apply suggestion", and
# GET /triage/eval scores them against operator decisions already recorded
# in the Action log — no new write path. Absence of a recommendation means
# escalate (the operator decides unaided); the sidecar is operator-owned
# data, never a store of record.
_RECS_CACHE_LOCK = threading.Lock()
_RECS_CACHE: dict = {"path": None, "mtime": None, "doc": {}}


def _recs_path() -> Path:
    env = os.environ.get("MEMOGARDEN_TRIAGE_RECS")
    if env:
        return Path(env)
    with _RECS_CACHE_LOCK:
        cached = _RECS_CACHE["path"]
    if cached is not None:
        return cached
    with get_soil() as soil:
        path = soil.db_path.parent / "triage-model" / "recommendations.json"
    with _RECS_CACHE_LOCK:
        if _RECS_CACHE["path"] is None:
            _RECS_CACHE["path"] = path
        return _RECS_CACHE["path"]


def _load_recs() -> dict:
    """mtime-cached load of the recommendations sidecar.

    Shape: {model, generated_at, tau, recs: {uuid: {pred, confidence,
    runner}}}. Only non-escalated items are present; a missing/absent entry
    means escalate.
    """
    path = _recs_path()
    try:
        mtime = path.stat().st_mtime_ns
    except OSError:
        return {}
    with _RECS_CACHE_LOCK:
        if (
            _RECS_CACHE["mtime"] == mtime
            and _RECS_CACHE.get("loaded_path", path) == path
        ):
            return _RECS_CACHE["doc"]
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            logger.warning("unreadable triage recommendations sidecar at %s", path)
            return {}
        if not isinstance(doc, dict) or not isinstance(doc.get("recs"), dict):
            logger.warning("malformed triage recommendations sidecar at %s", path)
            return {}
        _RECS_CACHE["mtime"] = mtime
        _RECS_CACHE["loaded_path"] = path
        _RECS_CACHE["doc"] = doc
        return doc

# Scope labels live on facts in metadata.scopes and on entities in
# data.scopes (RFC-014 §10) — both as plain uuids (DB convention).
_FACT_SCOPES_SQL = """
    SELECT je.value AS scope_uuid, COUNT(*) AS n
    FROM item, json_each(item.metadata, '$.scopes') je
    WHERE item.superseded_by IS NULL
    GROUP BY je.value
"""

_ENTITY_SCOPES_SQL = """
    SELECT je.value AS scope_uuid, entity.type AS entity_type, COUNT(*) AS n
    FROM entity, json_each(entity.data, '$.scopes') je
    WHERE entity.superseded_by IS NULL AND entity.type != 'Scope'
    GROUP BY je.value, entity.type
"""


# Builtin aliases (RFC-011 §4.1) — same mapping as the runtime's
# policy resolver (provider_runtime._make_scope_resolver). "Personal"
# (renamed from "Private", 2026-11-19) — clean break, no legacy alias.
_BUILTIN_ALIASES = {"triage": "Triage / Untrusted", "personal": "Personal"}


def _resolve_scope(scope_ref: str) -> dict:
    """Resolve a scope by uuid, builtin alias, or label to its entity row.

    Accepts: plain/prefixed uuid, builtin alias ('triage', 'personal'), or
    the scope's label ('Triage / Untrusted'). Raises ValidationError if
    nothing matches — the builtin scopes are seeded at startup, so a
    missing triage scope means a broken deployment, not an empty queue.
    """
    plain = uid.strip_prefix(scope_ref)
    label = _BUILTIN_ALIASES.get(scope_ref, scope_ref)
    with get_core() as core:
        row = core._conn.execute(
            "SELECT uuid, data, created_at FROM entity WHERE type = 'Scope' "
            "AND superseded_by IS NULL AND uuid IN (?, ?)",
            (plain, uid.add_core_prefix(plain)),
        ).fetchone()
        if row is None:
            row = core._conn.execute(
                "SELECT uuid, data, created_at FROM entity WHERE type = 'Scope' "
                "AND superseded_by IS NULL AND json_extract(data, '$.label') = ?",
                (label,),
            ).fetchone()
        if row is None:
            raise ValidationError(
                f"unknown scope: {scope_ref!r} (not a uuid, alias, or label)",
                {"scope": scope_ref},
            )
        return {"uuid": row["uuid"], "data": row["data"], "created_at": row["created_at"]}


# The triage queue collapses supersedes chains for family/stub captions
# (system#11 semantics). That needs every superseded soil row — 67k+ and
# growing with each amend — and rebuilding the map on every request cost
# ~0.5s of each triage load. The map only changes when an amend writes a new
# supersedes edge, and amend goes through the generic handlers (no single
# invalidation seam), so cache with a short TTL: captions may lag a relabel
# by at most _SUP_MAP_TTL seconds. Keyed on the soil db path so test
# fixtures (each with its own database) never share entries. Returns a
# SHARED mapping — read-only use.
_SUP_MAP_TTL = 30.0
_SUP_MAP_LOCK = threading.Lock()
_sup_map_cache: dict = {"key": None, "at": -_SUP_MAP_TTL, "map": {}}


def _load_sup_map() -> dict:
    with _SUP_MAP_LOCK:
        with get_soil() as soil_conn:
            key = str(soil_conn.db_path)
            now = time.monotonic()
            if _sup_map_cache["key"] == key and now - _sup_map_cache["at"] < _SUP_MAP_TTL:
                return _sup_map_cache["map"]
            rows = soil_conn._get_connection().execute(
                "SELECT uuid, superseded_by FROM item WHERE superseded_by IS NOT NULL"
            ).fetchall()
        sup_map = {r["uuid"]: r["superseded_by"] for r in rows}
        _sup_map_cache["key"] = key
        _sup_map_cache["at"] = now
        _sup_map_cache["map"] = sup_map
        return sup_map


def _triage_series_map(core, entity_rows) -> dict:
    """api#94: blast-radius stats for the recurring series represented in
    the returned entity window — {key: {count, first, last}}. Display-only
    (scope edits cascade server-side in handle_edit); lets the console say
    "series ×74 · 2026-08 → 2099-08" before the operator commits. gcal
    Events are the only series-carrying entity type today (RFC-014)."""
    keys = []
    for r in entity_rows:
        d = r["data"]
        if isinstance(d, str):
            d = json.loads(d)
        k = series_key(d or {})
        if k and k not in keys:
            keys.append(k)
    if not keys:
        return {}
    return series_stats(core, "Event", keys)


@operator_bp.get("/triage")
def triage_queue():
    """List facts and entities currently labeled into a scope (RFC-015 §3.3).

    Defaults to the builtin Triage scope; `?scope=` may name any scope by
    uuid, alias, or label. Items newest-first, or `?sort=explore` orders
    facts farthest-first by the decision model's `nn_dist` (cosine distance
    to the nearest operator-decided anchor) so each decision populates the
    least-covered region of the item space. Falls back to `recent` when the
    sidecar predates the signal. `?account=` filters on the RFC-012
    attribution stamp (facts metadata.account / entities data.account).

    Returns:
        200: {"scope": {...}, "facts": [...], "entities": [...],
              "total_facts": n, "total_entities": n, "sort": applied}
        400: Unknown scope / bad limit / bad sort
    """
    _authenticate_jwt()

    scope_ref = request.args.get("scope", "triage")
    scope = _resolve_scope(scope_ref)
    scope_uuid = scope["uuid"]

    account = request.args.get("account")
    entity_type = request.args.get("entity_type")
    raw_limit = request.args.get("limit", "200")
    raw_offset = request.args.get("offset", "0")
    sort_mode = request.args.get("sort", "recent")
    if sort_mode not in ("recent", "explore"):
        raise ValidationError(
            "sort must be 'recent' or 'explore'",
            {"sort": sort_mode},
        ) from None
    try:
        limit = max(1, min(int(raw_limit), 500))
        offset = max(0, int(raw_offset))
    except ValueError:
        raise ValidationError(
            "limit/offset must be integers",
            {"limit": raw_limit, "offset": raw_offset},
        ) from None

    fact_where = """superseded_by IS NULL
        AND EXISTS (SELECT 1 FROM json_each(metadata, '$.scopes') je
                    WHERE je.value = ?)"""
    fact_params: list = [scope_uuid]
    if account:
        fact_where += " AND json_extract(metadata, '$.account') = ?"
        fact_params.append(account)

    # Private-connection access mirrors the RFC-014 mark-occurred probe.
    # Canonical ordering: import batches land with near-identical realized_at
    # (the 2026-11 gmail/gcal backfills), which made the queue meaningless —
    # order by when the thing actually happened, falling back to import time.
    # Explore sort (operator proposal 2026-11-24): nn_dist lives in the
    # recommendations sidecar, not a column — rank ALL matching facts in
    # Python farthest-first, then slice the window. SQL keeps canonical DESC
    # so equal-distance items retain recency order (stable sort); rows with
    # no sidecar entry (new mail, pulled parents) sort last.
    # When ?entity_type= is specified (e.g. Chats tab requesting only
    # ConversationLog entities), skip the Soil facts scan, recs sidecar, and
    # Soil system_relation walk — callers discard facts completely and scanning
    # 500 full Soil facts added ~2.3s + ~3.9MB to every Chats load.
    if entity_type:
        recs_doc = {}
        recs_by_uuid = {}
        applied_sort = "recent"
        facts = []
        total_facts = 0
    else:
        recs_doc = _load_recs()
        recs_by_uuid = recs_doc.get("recs", {})
        applied_sort = sort_mode
        if sort_mode == "explore" and not any(
            "nn_dist" in v for v in list(recs_by_uuid.values())[:200]
        ):
            applied_sort = "recent"  # sidecar predates the exploration signal

        with get_soil() as soil:
            conn = soil._get_connection()
            if applied_sort == "explore":
                rows = conn.execute(
                    f"""SELECT uuid, _type, realized_at, canonical_at, data, metadata
                        FROM item WHERE {fact_where}
                        ORDER BY COALESCE(canonical_at, realized_at) DESC""",
                    fact_params,
                ).fetchall()

                def _nn_key(row):
                    rec = recs_by_uuid.get(uid.add_soil_prefix(row["uuid"])) or {}
                    nd = rec.get("nn_dist")
                    return (nd is None,
                            -(nd if isinstance(nd, (int, float)) else 0.0))

                rows.sort(key=_nn_key)  # stable: ties keep canonical-DESC order
                facts = rows[offset:offset + limit]
            else:
                facts = conn.execute(
                    f"""SELECT uuid, _type, realized_at, canonical_at, data, metadata
                        FROM item WHERE {fact_where}
                        ORDER BY COALESCE(canonical_at, realized_at) DESC LIMIT ? OFFSET ?""",
                    (*fact_params, limit, offset),
                ).fetchall()
            total_facts = conn.execute(
                f"SELECT COUNT(*) AS n FROM item WHERE {fact_where}", fact_params
            ).fetchone()["n"]

    entity_where = """superseded_by IS NULL AND type != 'Scope'
        AND EXISTS (SELECT 1 FROM json_each(data, '$.scopes') je
                    WHERE je.value = ?)"""
    entity_params: list = [scope_uuid]
    if account:
        entity_where += " AND json_extract(data, '$.account') = ?"
        entity_params.append(account)
    if entity_type:
        entity_where += " AND type = ?"
        entity_params.append(entity_type)

    # Entity canonical time lives in type-specific data fields (gcal Events:
    # starts_at; tada Tasks/Recurrences: start_at) — COALESCE down to
    # updated_at so untyped entities still sort by import recency.
    with get_core() as core:
        entities = core._conn.execute(
            f"""SELECT uuid, type, created_at, updated_at, data
                FROM entity WHERE {entity_where}
                ORDER BY COALESCE(
                    json_extract(data, '$.starts_at'),
                    json_extract(data, '$.start_at'),
                    updated_at) DESC LIMIT ? OFFSET ?""",
            (*entity_params, limit, offset),
        ).fetchall()
        total_entities = core._conn.execute(
            f"SELECT COUNT(*) AS n FROM entity WHERE {entity_where}", entity_params
        ).fetchone()["n"]

        def _loads(value):
            if isinstance(value, str):
                return json.loads(value)
            return value

        # Families (RFC-015 §3.3): children are grouped under their parent so a
        # triage decision covers the family (console cascades filings). Two
        # linkages exist today: tada Notes (child metadata.task_source_id ->
        # parent fact data.source_id) and generic contained_by relations
        # (child -> parent). Only pairs with BOTH endpoints inside the returned
        # window are reported; children whose parent fell outside the window
        # get a parent STUB (live version resolved anywhere in the corpus) so
        # the console can caption the orphan instead of showing a mystery row.
        child_parent: dict = {}
        parents_by_source_id: dict = {}
        for r in facts:
            source_id = (_loads(r["data"]) or {}).get("source_id")
            if source_id:
                parents_by_source_id[source_id] = uid.add_soil_prefix(r["uuid"])
        for r in facts:
            task_source_id = (_loads(r["metadata"]) or {}).get("task_source_id")
            if task_source_id and task_source_id in parents_by_source_id:
                child_parent[uid.add_soil_prefix(r["uuid"])] = parents_by_source_id[task_source_id]
        item_by_bare: dict = {}
        for r in facts:
            prefixed = uid.add_soil_prefix(r["uuid"])
            item_by_bare[prefixed.removeprefix("soil_")] = prefixed
        for r in entities:
            prefixed = uid.add_core_prefix(r["uuid"])
            item_by_bare[prefixed.removeprefix("core_")] = prefixed

        # contained_by pairs live in BOTH relation stores: soil's system_relation
        # (provider-created — gmail attachments -> emails, session links) and
        # core's user_relation (RFC-002, dormant). Relation targets may sit on a
        # superseded email version — system#11 semantics: an amended email's
        # attachments keep parented to the version they were captured for — so
        # collapse supersedes chains to the live parent before matching the
        # window.
        if entity_type:
            rel_rows = []
            sup_map = {}
        else:
            with get_soil() as soil2:
                rconn = soil2._get_connection()
                rel_rows = rconn.execute(
                    "SELECT source, target FROM system_relation WHERE kind = 'contained_by'"
                ).fetchall()
            sup_map = _load_sup_map()

        def _live_target(prefixed: str) -> str:
            # system#14: the walk itself lives in system.soil.coherence; this
            # wrapper keeps the queue's degrade-on-cycle contract (drop the
            # pair loudly rather than hang or 500).
            live, _chain, cycle = resolve_chain(prefixed, sup_map)
            if cycle:
                logger.warning("supersedes cycle detected at %s; containment pair dropped", prefixed)
            return live

        user_rel_rows = core._conn.execute(
            "SELECT source, target FROM user_relation WHERE kind = 'contained_by'"
        ).fetchall()
        for rel in list(rel_rows) + list(user_rel_rows):
            child = item_by_bare.get(rel["source"].removeprefix("soil_").removeprefix("core_"))
            parent = item_by_bare.get(
                _live_target(rel["target"]).removeprefix("soil_").removeprefix("core_")
            )
            if child and parent and child != parent:
                child_parent[child] = parent

        # Out-of-window parents split two ways (2026-11-21 operator decision,
        # refining the v1 orphan-stub semantics where actions always stayed on
        # the child):
        #   - Parent still TRIAGE-LABELED (undecided, just on an older page):
        #     PULL it into the window and link the family, so the operator makes
        #     one cascading decision for parent + children — grouping and
        #     cascade are the whole point of families.
        #   - Parent already FILED or UNSCOPED (decision made): keep a caption
        #     STUB only, and never rewrite the parent — the console offers
        #     "→ with parent" on the sibling card instead, moving the CHILDREN
        #     to the parent's destination. Re-opening decided items would
        #     re-litigate choices already made and churn the queue.
        parent_stubs: dict = {}
        # prefixed parent uuid -> payload dict (facts/entities), populated when a
        # triage-labeled out-of-window parent is pulled into the window.
        pulled_facts: dict = {}
        pulled_entities: dict = {}

        def _row_scopes(row, *, entity: bool) -> list:
            """Live scopes of a parent row (facts: metadata.scopes, entities:
            data.scopes — both bare uuids per DB convention)."""
            source = _loads(row["data"]) or {} if entity else (_loads(row["metadata"]) or {})
            return source.get("scopes") or []

        def _stub_from_item(row) -> dict:
            data = _loads(row["data"]) or {}
            meta = _loads(row["metadata"]) or {}
            return {
                "uuid": uid.add_soil_prefix(row["uuid"]),
                "type": row["_type"],
                "title": data.get("title") or data.get("subject")
                or data.get("description") or data.get("label") or "",
                "scopes": meta.get("scopes") or [],
            }

        def _stub_from_entity(row) -> dict:
            data = _loads(row["data"]) or {}
            return {
                "uuid": uid.add_core_prefix(row["uuid"]),
                "type": row["type"],
                "title": data.get("title") or data.get("subject")
                or data.get("description") or data.get("label") or "",
                "scopes": data.get("scopes") or [],
                # machine-bound parents (RFC-013 sessions) — display-only
                # context, distinguishes same-named sessions across machines
                "machine": data.get("machine") or "",
            }

        def _pull_item_parent(row, child: str) -> None:
            """Admit a triage-labeled out-of-window soil item into the window."""
            prefixed = uid.add_soil_prefix(row["uuid"])
            if prefixed not in pulled_facts:
                pulled_facts[prefixed] = {
                    "uuid": prefixed,
                    "type": row["_type"],
                    "realized_at": row["realized_at"],
                    "canonical_at": row["canonical_at"],
                    "data": _loads(row["data"]),
                    "metadata": _loads(row["metadata"]) or {},
                    "pulled_in": True,
                }
            child_parent[child] = prefixed

        def _pull_entity_parent(row, child: str) -> None:
            """Admit a triage-labeled out-of-window core entity into the window."""
            prefixed = uid.add_core_prefix(row["uuid"])
            if prefixed not in pulled_entities:
                payload = {
                    "uuid": prefixed,
                    "type": row["type"],
                    "updated_at": row["updated_at"],
                    "canonical_at": (
                        (_loads(row["data"]) or {}).get("starts_at")
                        or (_loads(row["data"]) or {}).get("start_at")
                        or row["updated_at"] or ""
                    ),
                    "data": _loads(row["data"]),
                    "pulled_in": True,
                }
                pulled_entities[prefixed] = payload
            child_parent[child] = prefixed

        # tada-style children: resolve the live parent by source_id. Triage-
        # labeled parents get pulled in; decided parents become caption stubs.
        for r in facts:
            task_source_id = (_loads(r["metadata"]) or {}).get("task_source_id")
            child_uuid = uid.add_soil_prefix(r["uuid"])
            if not task_source_id or child_uuid in child_parent:
                continue
            with get_soil() as soil2:
                prow = soil2._get_connection().execute(
                    "SELECT uuid, _type, realized_at, canonical_at, data, metadata FROM item "
                    "WHERE json_extract(data, '$.source_id') = ? "
                    "AND superseded_by IS NULL LIMIT 1",
                    (task_source_id,),
                ).fetchone()
            if prow is None:
                continue
            if scope_uuid in _row_scopes(prow, entity=False):
                _pull_item_parent(prow, child_uuid)
            else:
                parent_stubs[child_uuid] = _stub_from_item(prow)

        # contained_by children without in-window parents: resolve the target's
        # live version (the target may live in either layer). Same dual-store
        # read + supersedes collapse as the families map above. NB: soil stores
        # item uuids WITH the soil_ prefix (system_relation targets match), so
        # the item lookup uses the prefixed form; entity rows are bare.
        for rel in list(rel_rows) + list(user_rel_rows):
            child = item_by_bare.get(rel["source"].removeprefix("soil_").removeprefix("core_"))
            if child is None or child in child_parent:
                continue
            live_target = _live_target(rel["target"])
            bare_target = live_target.removeprefix("soil_").removeprefix("core_")
            with get_soil() as soil2:
                prow = soil2._get_connection().execute(
                    "SELECT uuid, _type, realized_at, canonical_at, data, metadata FROM item "
                    "WHERE uuid = ? AND superseded_by IS NULL LIMIT 1", (live_target,)
                ).fetchone()
            if prow is not None:
                if scope_uuid in _row_scopes(prow, entity=False):
                    _pull_item_parent(prow, child)
                else:
                    parent_stubs[child] = _stub_from_item(prow)
                continue
            erow = core._conn.execute(
                "SELECT uuid, type, updated_at, data FROM entity "
                "WHERE uuid = ? AND superseded_by IS NULL LIMIT 1", (bare_target,)
            ).fetchone()
            if erow is not None:
                if scope_uuid in _row_scopes(erow, entity=True):
                    _pull_entity_parent(erow, child)
                else:
                    parent_stubs[child] = _stub_from_entity(erow)

        series_map = _triage_series_map(core, entities)

    # A child processed BEFORE its parent was pulled (relation order) may
    # carry a stub for a parent that has since been admitted — consolidate:
    # the edge replaces the stub, captions go away for that family.
    for child in [c for c, stub in parent_stubs.items() if stub["uuid"] in pulled_facts
                  or stub["uuid"] in pulled_entities]:
        child_parent[child] = parent_stubs[child]["uuid"]
        del parent_stubs[child]

    def _entity_canonical_at(row) -> str:
        data = _loads(row["data"]) or {}
        return (data.get("starts_at") or data.get("start_at")
                or row["updated_at"] or "")

    facts_payload = [
        {
            "uuid": uid.add_soil_prefix(r["uuid"]),
            "type": r["_type"],
            "realized_at": r["realized_at"],
            "canonical_at": r["canonical_at"],
            "data": _loads(r["data"]),
            "metadata": _loads(r["metadata"]) or {},
        }
        for r in facts
    ]
    entities_payload = [
        {
            "uuid": uid.add_core_prefix(r["uuid"]),
            "type": r["type"],
            "updated_at": r["updated_at"],
            "canonical_at": _entity_canonical_at(r),
            "data": _loads(r["data"]),
        }
        for r in entities
    ]

    # Splice each pulled parent in right before its first child's slot, so
    # the family renders together instead of the parent landing at the
    # array tail (out-of-window parents sort older than the whole window).
    for prefixed, payload in list(pulled_facts.items()):
        child = next((c for c, p in child_parent.items() if p == prefixed), None)
        idx = next((i for i, f in enumerate(facts_payload) if f["uuid"] == child),
                   len(facts_payload))
        facts_payload.insert(idx, payload)
    for prefixed, payload in list(pulled_entities.items()):
        child = next((c for c, p in child_parent.items() if p == prefixed), None)
        idx = next((i for i, e in enumerate(entities_payload) if e["uuid"] == child),
                   len(entities_payload))
        entities_payload.insert(idx, payload)

    # Attach decision-model recommendations (badge + one-tap apply in the
    # console). Pulled-in parents are included — they are decisions too.
    # recs_doc/recs_by_uuid were loaded before the fact query (explore rank).
    for f in facts_payload:
        rec = recs_by_uuid.get(f["uuid"])
        if rec:
            f["rec"] = rec

    response = {
        "scope": {
            "uuid": uid.add_core_prefix(scope_uuid),
            "data": _loads(scope["data"]),
            "created_at": scope["created_at"],
        },
        "facts": facts_payload,
        "entities": entities_payload,
        "total_facts": total_facts,
        "total_entities": total_entities,
        "sort": applied_sort,
        "containment": {
            "child_parent": child_parent,
            "parent_stubs": parent_stubs,
        },
        # api#94: recurring-series blast radius for in-window members —
        # {key: {count, first, last}} so the console can show what a scope
        # decision on one card will sweep (a birthday is 70–90 identical
        # occurrences; the largest series is 1,452). Scope edits on series
        # members cascade server-side (handle_edit); this is display-only.
        "series": series_map,
    }
    if recs_doc:
        response["decision_model"] = {
            "model": recs_doc.get("model"),
            "generated_at": recs_doc.get("generated_at"),
            "tau": recs_doc.get("tau"),
        }
    return jsonify(response)


@operator_bp.get("/triage/provenance")
def provenance_audit():
    """Provenance-tree scope-uniformity audit + unified queue (RFC-017 §4/§5).

    Resolves the live classification universe (Email/Message/File/Document/
    Note facts + Artifacts) into provenance trees and verdicts each:
    ``conflict`` — members decided differently (Triage counts, so a decided
    tree with a member still queued is a conflict); ``incomplete`` — one
    scope but undecided members; ``uniform`` — leave alone. Conflicts and
    incompletes always return; uniform trees are capped at
    ``?uniform_limit=N`` (default 0 — the counts carry the total).

    The unified queue (Phase 2) returns decision-ready undecided origins:
    ``queue`` = Triage-stamped singles + uniform-Triage trees (newest
    first), ``entity_queue`` entries are merged in front (chats/calendars/
    tasks — no derivation, §4.5 decision-ready at ingest). ``?queue_limit=`
    (default 100) + ``?queue_offset=`` page the tree part;
    ``counts.queue`` is the full size and ``queue_has_more`` the cursor.
    ``?kind=`` filters the queue to one chip (emails/files/chats/
    calendars/tasks/authored); counts stay global.
    """
    _authenticate_jwt()

    triage = _resolve_scope("triage")
    try:
        uniform_limit = max(0, min(int(request.args.get("uniform_limit", "0")), 200))
    except ValueError:
        raise ValidationError(
            "uniform_limit must be an integer",
            {"uniform_limit": request.args.get("uniform_limit")},
        ) from None
    try:
        queue_limit = max(0, min(int(request.args.get("queue_limit", "100")), 500))
        queue_offset = max(0, int(request.args.get("queue_offset", "0")))
    except ValueError:
        raise ValidationError(
            "queue_limit/queue_offset must be integers",
            {"queue_limit": request.args.get("queue_limit"),
             "queue_offset": request.args.get("queue_offset")},
        ) from None
    kind = request.args.get("kind")
    if kind and kind not in set(provenance.ORIGIN_KINDS.values()) | {"other"}:
        raise ValidationError(
            "unknown kind filter",
            {"kind": kind,
             "known": sorted(set(provenance.ORIGIN_KINDS.values()) | {"other"})},
        )

    with get_soil() as soil, get_core() as core:
        result = provenance.resolve_provenance_trees(
            soil._get_connection(), core._conn, triage["uuid"]
        )
    trees = result["trees"]
    # The decision model's recommendation for the origin — the tree card's
    # scope buttons carry the same ✨ mark the facts queue does.
    recs_by_uuid = _load_recs().get("recs", {})
    for t in trees:
        t["rec"] = recs_by_uuid.get(t["origins"][0]["uuid"]) if t["origins"] else None

    # Unified queue: entity origins first (largest blast radius), then
    # decision-ready undecided tree cards newest first.
    entity_queue = result.get("entity_queue", [])
    tree_queue = result.get("queue", [])
    for e in entity_queue:
        e["rec"] = recs_by_uuid.get(e["uuid"])
    for t in tree_queue:
        t["rec"] = recs_by_uuid.get(t["origins"][0]["uuid"]) if t["origins"] else None
    if kind:
        entity_queue = [e for e in entity_queue if e["kind"] == kind]
        tree_queue = [t for t in tree_queue if t["kind"] == kind]
    queue_page = tree_queue[queue_offset:queue_offset + queue_limit]

    non_uniform = [t for t in trees if t["verdict"] != "uniform"]
    uniform = [t for t in trees if t["verdict"] == "uniform"]
    counts = dict(result["counts"])
    counts["uniform_shown"] = min(uniform_limit, len(uniform))
    counts["queue_total"] = len(entity_queue) + len(tree_queue)
    counts["queue_shown"] = len(entity_queue) + len(queue_page)
    return jsonify({
        "counts": counts,
        "trees": non_uniform + uniform[:uniform_limit],
        "queue": entity_queue + queue_page,
        # kept separate so the console's Load more can compute the tree-page
        # offset (entities are always returned whole, in front)
        "entity_queue": entity_queue,
        "queue_has_more": queue_offset + queue_limit < len(tree_queue),
    })


@operator_bp.post("/triage/provenance/reclassify")
def provenance_reclassify():
    """RFC-017 §4.4 audit action: send tree origins back to Triage.

    Body: ``{"origin_uuids": [...]}`` — origins of conflicted/incomplete
    trees as reported by GET /triage/provenance. Each origin is amended so
    the Triage scope joins its labels (existing scopes stay until the
    operator re-files — the console Apply replaces them wholesale). Writes
    ride the same attributed amend path as console relabels, so the audit
    trail and the eval window see them identically.
    """
    _authenticate_jwt()

    body = request.get_json(silent=True) or {}
    origin_uuids = body.get("origin_uuids")
    if not isinstance(origin_uuids, list) or not origin_uuids:
        raise ValidationError(
            "origin_uuids must be a non-empty list",
            {"origin_uuids": type(origin_uuids).__name__},
        )
    if len(origin_uuids) > 500:
        raise ValidationError(
            "origin_uuids capped at 500 per call",
            {"count": len(origin_uuids)},
        )
    triage = _resolve_scope("triage")
    actor = g.actor

    results, failures = [], []
    with get_soil() as soil:
        for ref in origin_uuids:
            try:
                # system#14: the ref may be stale (an earlier reclassify in
                # this same call superseded it) — resolve the live version
                # before reading or the amend dies on the superseded guard.
                live_uuid, _chain = resolve_live(soil, ref)
                original = soil.get_fact(uid.strip_prefix(live_uuid))
                if original is None:
                    failures.append({"uuid": ref, "error": "fact not found"})
                    continue
                scopes = list((original.metadata or {}).get("scopes") or [])
                if triage["uuid"] in scopes:
                    results.append({
                        "uuid": ref, "amended": False,
                        "reason": "already in triage", "scopes": scopes,
                    })
                    continue
                amend = handle_amend(
                    AmendRequest(
                        op="amend", target=live_uuid, data=original.data,
                        metadata={"scopes": scopes + [triage["uuid"]]},
                    ),
                    actor,
                )
                results.append({
                    "uuid": ref, "amended": True,
                    "new_uuid": amend.get("uuid"),
                    "scopes": scopes + [triage["uuid"]],
                })
            except Exception as exc:  # noqa: BLE001 — per-origin isolation
                failures.append({"uuid": ref, "error": str(exc)})
    return jsonify({"results": results, "failures": failures})


@operator_bp.post("/triage/provenance/decide")
def provenance_decide():
    """RFC-017 §4.3 origin decision: file whole provenance trees in place.

    Body: ``{"origin_uuid": "...", "scope": "<uuid|alias|label>"}`` — or
    ``{"origin_uuid": "...", "unscoped": true}`` to strip every member's
    scopes (→ Public). The whole component stamps wholesale: facts amend
    ``metadata.scopes``, artifacts edit ``data.scopes`` — the origin
    decision IS the tree decision (§4.4 precedence). Pinned members are
    skipped (their scope holds by explicit ruling, §4.4). The remediation
    dispatcher matches process artifacts on ``metadata.lane``, not scopes,
    so lane messages stamp like any other member without leaving the lane.

    Bulk (the unified queue's select-many): pass ``origin_uuids`` (cap
    200/call) instead of ``origin_uuid``. Routing per origin: fact origins
    file their whole tree (collect_tree walks both directions —
    multi-origin remediation grafts included); Event facts with
    ``data.kind='task'`` (tada task origins — deliberately outside
    FACT_TYPES, so collect_trees maps them to None) stamp the single fact
    via the amend path; ConversationLog stamps chat-level (the entity plus
    its ``wa_chat_jid`` messages and files — the v1 name-as-jid link, so
    renamed-chat history keeps its old stamp); Calendar, Task, and
    Recurrence stamp the entity only (the RFC-014 ladder carries events;
    member materialization stays the calendars tab's explicit backfill
    dialog).

    Atomicity: all fact amends share one BEGIN IMMEDIATE transaction and
    all entity edits another — Soil and Core are separate stores, so the
    seam is two coarse commits, not one per member. Members already
    carrying the destination scopes are counted (``already``) and skipped,
    so a retried call is cheap and the response honest; a member reachable
    from two selected origins is claimed by the first and skipped by the
    rest (no double amend, no spurious failure). The plan phase resolves
    every origin against ONE graph load, so bulk cost is a single ~2.5s
    resolve plus the writes. Per-member audit is bypassed because
    ``with_audit`` writes from a second connection and would contend with
    the open write transaction; the verb is attributed once, post-commit,
    with one compact decision Action per origin (the triage_eval decision
    log keys that shape).
    """
    _authenticate_jwt()

    body = request.get_json(silent=True) or {}
    single_ref = body.get("origin_uuid")
    bulk_refs = body.get("origin_uuids")
    if (single_ref is None) == (bulk_refs is None):
        raise ValidationError(
            "pass exactly one of origin_uuid / origin_uuids",
            {"origin_uuid": single_ref,
             "origin_uuids": type(bulk_refs).__name__},
        )
    bulk = single_ref is None
    if bulk:
        if (not isinstance(bulk_refs, list) or not bulk_refs
                or not all(isinstance(r, str) and r for r in bulk_refs)):
            raise ValidationError(
                "origin_uuids must be a non-empty list of uuids",
                {"origin_uuids": type(bulk_refs).__name__},
            )
        if len(bulk_refs) > 200:
            raise ValidationError(
                "origin_uuids capped at 200 per call",
                {"count": len(bulk_refs)},
            )
        origin_refs = bulk_refs
    else:
        if not single_ref or not isinstance(single_ref, str):
            raise ValidationError(
                "origin_uuid is required", {"origin_uuid": single_ref}
            )
        origin_refs = [single_ref]
    unscoped = bool(body.get("unscoped"))
    scope_uuid = None
    if not unscoped:
        scope_ref = body.get("scope")
        if not scope_ref:
            raise ValidationError(
                "scope is required unless unscoped is set",
                {"scope": scope_ref},
            )
        scope_uuid = _resolve_scope(scope_ref)["uuid"]
    actor = g.actor
    new_scopes = [] if unscoped else [scope_uuid]
    started = time.time()

    def _as_dict(value):
        if isinstance(value, str):
            try:
                return json.loads(value)
            except ValueError:
                return {}
        return value or {}

    # ---- plan phase (read-only): resolve every origin's members ----------
    # Read everything before any write so intra-call amends can't supersede
    # a ref we haven't planned yet (no resolve_live dance), and so the
    # write transactions stay pure write bursts. NOTE: planned data/metadata
    # snapshots are written wholesale (set={**data, scopes}) — a concurrent
    # writer between plan and write would be overwritten; acceptable on a
    # single-operator surface, and decide is idempotent on retry.
    origins_plan: list[dict] = []
    failures: list[dict] = []
    # Cross-origin dedupe (review P1-1): one bulk can reach the same live
    # member from two origins (a chat entity card + a tree containing one
    # of its messages, a queue card + a conflict card, a duplicated ref).
    # The first origin claims the member; later ones skip it silently —
    # the stamp lands under the claimant, so the stamped sums stay honest
    # and the strict superseded guard never sees a double amend.
    seen_members: set[str] = set()
    with get_soil() as soil, get_core() as core:
        soil_conn, core_conn = soil._get_connection(), core._conn
        # Classify first (entity origins via core point lookups), then ONE
        # full-corpus graph load for ALL fact origins — collect_tree per
        # origin is ~2s each and a 100-origin bulk blew the 30s worker
        # timeout (code-review P0, 2026-12-07).
        entity_rows: dict[str, object] = {}
        fact_refs: list[str] = []
        for ref in origin_refs:
            row = core_conn.execute(
                "SELECT uuid, type, data FROM entity "
                "WHERE uuid IN (?, ?) AND superseded_by IS NULL",
                (uid.strip_prefix(ref), uid.add_core_prefix(uid.strip_prefix(ref))),
            ).fetchone()
            if row is not None and row["type"] in provenance.ENTITY_ORIGIN_TYPES:
                entity_rows[ref] = row
            else:
                fact_refs.append(ref)
        tree_members = (provenance.collect_trees(soil_conn, core_conn, fact_refs)
                        if fact_refs else {})
        for ref in origin_refs:
            entry = {"origin": ref, "kind": "tree", "stamped": 0,
                     "already": 0, "skipped_pinned": 0,
                     "fact_ops": [], "entity_ops": [], "skips": []}
            if ref in entity_rows:
                # Entity origin (Phase 2): chat-level / entity-only stamping.
                entity_row = entity_rows[ref]
                data = _as_dict(entity_row["data"])
                entry["kind"] = provenance.ORIGIN_KINDS.get(
                    entity_row["type"], "other")
                canonical = uid.add_core_prefix(uid.strip_prefix(ref))
                if data.get("pinned"):
                    # §4.4 on the origin itself: a pinned entity holds its
                    # own scope — the decision would stamp it, so the whole
                    # origin (entity + cascade) is skipped.
                    entry["skips"].append({"uuid": canonical, "skipped": "pinned"})
                    entry["skipped_pinned"] += 1
                    origins_plan.append(entry)
                    continue
                if [s for s in (data.get("scopes") or [])] == new_scopes:
                    entry["already"] += 1
                elif canonical not in seen_members:
                    seen_members.add(canonical)
                    entry["entity_ops"].append({
                        "uuid": canonical,
                        "data": data,
                    })
                if entity_row["type"] == "ConversationLog":
                    chat_key = data.get("chat") or data.get("title")
                    if chat_key:
                        for mrow in soil_conn.execute(
                            """SELECT uuid, data, metadata FROM item
                               WHERE superseded_by IS NULL
                                 AND _type IN (?, ?)
                                 AND json_extract(metadata, '$.wa_chat_jid') = ?""",
                            ("Message", "File", chat_key),
                        ).fetchall():
                            meta = _as_dict(mrow["metadata"])
                            if meta.get("pinned"):
                                entry["skips"].append({
                                    "uuid": mrow["uuid"], "skipped": "pinned"})
                                entry["skipped_pinned"] += 1
                            elif mrow["uuid"] in seen_members:
                                continue  # claimed by another origin
                            elif [s for s in (meta.get("scopes") or [])] == new_scopes:
                                entry["already"] += 1
                            else:
                                seen_members.add(mrow["uuid"])
                                entry["fact_ops"].append({
                                    "uuid": mrow["uuid"],
                                    "data": _as_dict(mrow["data"]),
                                    "metadata": meta,
                                })
                origins_plan.append(entry)
                continue
            members = tree_members.get(ref)
            if members is None:
                # Outside the graph universe. Tada tasks land as Event
                # facts with data.kind='task' — deliberately not in
                # FACT_TYPES (gcal Events stay calendar-governed), so
                # collect_trees maps their refs to None and their queue
                # cards resolve here to a FACT-AMEND of the single fact:
                # resolve_live → read → amend metadata.scopes, mirroring
                # the reclassify endpoint's per-ref handling and the
                # per-member amend semantics below (same write txn, same
                # attributed decision Action with params.target = the
                # origin ref as sent). A core_-prefixed ref that is not
                # an ENTITY_ORIGIN_TYPES entity (an Artifact, a gcal
                # Event) also lands here — normalized to a soil_ uuid
                # that matches no item, so it fails cleanly as an
                # unknown origin below. Per-ref isolation: resolve_live
                # raises on a supersedes cycle, and one bad ref must not
                # kill the batch (same contract as collect_trees) —
                # report and move on, like reclassify does.
                try:
                    live_uuid, _chain = resolve_live(soil, ref)
                    row = soil_conn.execute(
                        "SELECT _type, data, metadata FROM item "
                        "WHERE uuid = ? AND superseded_by IS NULL",
                        (live_uuid,),
                    ).fetchone()
                except Exception as exc:  # noqa: BLE001 — per-ref isolation
                    if not bulk:
                        raise ValidationError(
                            f"unknown origin: {ref!r} ({exc})",
                            {"origin_uuid": ref},
                        ) from None
                    failures.append({"origin": ref, "error": str(exc)})
                    continue
                if (row is not None and row["_type"] == "Event"
                        and (_as_dict(row["data"]) or {}).get("kind") == "task"):
                    meta = _as_dict(row["metadata"])
                    entry["kind"] = provenance.ORIGIN_KINDS.get("Event", "other")
                    if meta.get("pinned"):
                        # §4.4: a pinned fact holds its own scope — the
                        # decision doesn't stamp it.
                        entry["skips"].append(
                            {"uuid": live_uuid, "skipped": "pinned"})
                        entry["skipped_pinned"] += 1
                    elif live_uuid in seen_members:
                        pass  # claimed by another origin in this batch
                    elif [s for s in (meta.get("scopes") or [])] == new_scopes:
                        entry["already"] += 1
                    else:
                        seen_members.add(live_uuid)
                        entry["fact_ops"].append({
                            "uuid": live_uuid,
                            "data": _as_dict(row["data"]),
                            "metadata": meta,
                        })
                    origins_plan.append(entry)
                    continue
                if not bulk:
                    raise ValidationError(
                        f"unknown origin: {ref!r}", {"origin_uuid": ref}
                    ) from None
                failures.append({"origin": ref, "error": "unknown origin"})
                continue
            for m in members:
                if m.get("pinned"):
                    # §4.4: a pinned member holds its own scope — the tree
                    # decision doesn't stamp it.
                    entry["skips"].append({"uuid": m["uuid"], "skipped": "pinned"})
                    entry["skipped_pinned"] += 1
                    continue
                if m["kind"] == "fact":
                    row = soil_conn.execute(
                        "SELECT data, metadata FROM item "
                        "WHERE uuid = ? AND superseded_by IS NULL",
                        # soil item.uuid stores the soil_ prefix — query
                        # AS-GIVEN (a stripped lookup misses the row).
                        (m["uuid"],),
                    ).fetchone()
                    if row is None:
                        failures.append({"origin": ref, "uuid": m["uuid"],
                                         "error": "fact not found"})
                        continue
                    meta = _as_dict(row["metadata"])
                    if [s for s in (meta.get("scopes") or [])] == new_scopes:
                        entry["already"] += 1
                        continue
                    if m["uuid"] in seen_members:
                        continue  # claimed by another origin
                    seen_members.add(m["uuid"])
                    entry["fact_ops"].append({
                        "uuid": m["uuid"], "data": _as_dict(row["data"]),
                        "metadata": meta,
                    })
                else:
                    row = core_conn.execute(
                        "SELECT data FROM entity WHERE uuid = ? "
                        "AND superseded_by IS NULL",
                        (uid.strip_prefix(m["uuid"]),),
                    ).fetchone()
                    if row is None:
                        failures.append({"origin": ref, "uuid": m["uuid"],
                                         "error": "entity not found"})
                        continue
                    data = _as_dict(row["data"])
                    if [s for s in (data.get("scopes") or [])] == new_scopes:
                        entry["already"] += 1
                        continue
                    if m["uuid"] in seen_members:
                        continue  # claimed by another origin
                    seen_members.add(m["uuid"])
                    entry["entity_ops"].append({
                        "uuid": m["uuid"], "data": data,
                    })
            origins_plan.append(entry)

    # ---- write phase: two coarse commits (Soil facts, then Core entities)
    fact_ops = [(e, op) for e in origins_plan for op in e["fact_ops"]]
    entity_ops = [(e, op) for e in origins_plan for op in e["entity_ops"]]
    if fact_ops:
        with get_soil() as soil:
            with soil.write_txn():
                for entry, op in fact_ops:
                    try:
                        amend = handle_amend(
                            AmendRequest(
                                op="amend", target=op["uuid"], data=op["data"],
                                metadata={**(op["metadata"] or {}),
                                          "scopes": new_scopes},
                                bypass_semantic_api=True,
                            ),
                            actor, soil=soil,
                        )
                        op["new_uuid"] = amend.get("uuid")
                        entry["stamped"] += 1
                    except Exception as exc:  # noqa: BLE001 — per-member isolation
                        failures.append({"origin": entry["origin"],
                                         "uuid": op["uuid"], "error": str(exc)})
    if entity_ops:
        with get_core() as core:
            with core.write_txn():
                for entry, op in entity_ops:
                    try:
                        handle_edit(
                            EditRequest(
                                op="edit", target=op["uuid"],
                                set={**op["data"], "scopes": new_scopes},
                                bypass_semantic_api=True,
                            ),
                            actor, core=core,
                        )
                        op["done"] = True
                        entry["stamped"] += 1
                    except Exception as exc:  # noqa: BLE001 — per-member isolation
                        failures.append({"origin": entry["origin"],
                                         "uuid": op["uuid"], "error": str(exc)})

    # ---- attribution: one verb Action + ActionResult post-commit ---------
    decided = [e for e in origins_plan if e["stamped"]]
    summary = {
        "origins": len(origins_plan),
        "stamped": sum(e["stamped"] for e in origins_plan),
        "already": sum(e["already"] for e in origins_plan),
        "skipped_pinned": sum(e["skipped_pinned"] for e in origins_plan),
        "failures": len(failures),
    }
    write_verb_audit(
        "decide",
        {
            "origin_uuid": None if bulk else single_ref,
            "origin_uuids": origin_refs if bulk else None,
            "scope": scope_uuid, "unscoped": unscoped, "bulk": bulk,
        },
        summary,
        started,
        actor,
        decision_actions=[
            {"target": e["origin"], "scopes": new_scopes}
            for e in decided
        ],
    )

    if bulk:
        results = [{
            "origin": e["origin"], "kind": e["kind"], "stamped": e["stamped"],
            "already": e["already"], "skipped_pinned": e["skipped_pinned"],
        } for e in origins_plan]
        return jsonify({
            "scope": scope_uuid, "unscoped": unscoped, "summary": summary,
            "results": results, "failures": failures,
        })
    # Single-origin response: per-member results, the shape the tree card
    # confirm has always rendered. `summary` is additive (Phase 2): it
    # surfaces already/skipped-pinned counts so retries stay honest.
    entry = origins_plan[0] if origins_plan else {
        "fact_ops": [], "entity_ops": [], "skips": []}
    results = list(entry["skips"])
    for op in entry["fact_ops"]:
        if op.get("new_uuid"):
            results.append({"uuid": op["uuid"], "kind": "fact",
                            "new_uuid": op["new_uuid"]})
    for op in entry["entity_ops"]:
        if op.get("done"):
            results.append({"uuid": op["uuid"], "kind": "entity"})
    return jsonify({
        "origin": single_ref, "scope": scope_uuid, "unscoped": unscoped,
        "summary": summary,
        "results": results, "failures": failures,
    })


@operator_bp.post("/triage/provenance/pin")
def provenance_pin():
    """RFC-017 §4.4: pin/unpin a tree member's scope.

    Body: ``{"uuid": "...", "pinned": true|false}``. The marker lives on
    the item itself (``metadata.pinned`` / ``data.pinned``) — relations
    stay dumb per the ratified model. Pinned members hold their own scope:
    the decide verb skips them and the uniformity verdict doesn't count
    them. Attributed via the same amend/edit paths as every other write.
    """
    _authenticate_jwt()

    body = request.get_json(silent=True) or {}
    target = body.get("uuid")
    pinned = body.get("pinned")
    if not isinstance(pinned, bool):
        raise ValidationError(
            "pinned must be a boolean", {"pinned": pinned}
        )
    if not target or not isinstance(target, str):
        raise ValidationError("uuid is required", {"uuid": target})
    actor = g.actor

    results, failures = [], []
    try:
        with get_soil() as soil:
            live_uuid, _chain = resolve_live(soil, target)
            original = soil.get_fact(uid.strip_prefix(live_uuid))
        if original is not None:
            already = bool((original.metadata or {}).get("pinned"))
            if already == pinned:
                results.append({"uuid": target, "pinned": pinned,
                                "reason": "already in requested state"})
                return jsonify({"results": results, "failures": failures})
            metadata = {**(original.metadata or {}), "pinned": pinned}
            amend = handle_amend(
                AmendRequest(
                    op="amend", target=live_uuid, data=original.data,
                    metadata=metadata,
                ),
                actor,
            )
            results.append({"uuid": target, "pinned": pinned,
                            "new_uuid": amend.get("uuid")})
            return jsonify({"results": results, "failures": failures})
        with get_core() as core:
            row = core._conn.execute(
                "SELECT data FROM entity WHERE uuid = ? "
                "AND superseded_by IS NULL",
                (uid.strip_prefix(target),),
            ).fetchone()
        if row is None:
            raise ValidationError(
                f"unknown item: {target!r}", {"uuid": target}
            )
        data = json.loads(row["data"]) if isinstance(row["data"], str) else (row["data"] or {})
        if bool(data.get("pinned")) == pinned:
            results.append({"uuid": target, "pinned": pinned,
                            "reason": "already in requested state"})
            return jsonify({"results": results, "failures": failures})
        handle_edit(
            EditRequest(
                op="edit", target=target,
                set={**data, "pinned": pinned},
            ),
            actor,
        )
        results.append({"uuid": target, "pinned": pinned})
    except ValidationError:
        raise
    except Exception as exc:  # noqa: BLE001 — single-member isolation
        failures.append({"uuid": target, "error": str(exc)})
    return jsonify({"results": results, "failures": failures})


@operator_bp.get("/triage/eval")
def triage_eval():
    """Decision-model agreement tracker (console eval strip).

    The operator's decisions are recorded as operator Actions — per-item
    amends and, since RFC-017, one compact ``decide`` Action per origin
    (tree-granularity decisions; ``params.target`` is the origin uuid).
    This endpoint joins the most recent decision per item (after the
    recommendations sidecar was generated) with the stored recommendation.
    Escalated items (no recommendation) and soft leans are excluded by
    construction; the eval set is the first `n` (default 100) distinct
    targets, ordered by their first post-generation decision, each scored
    against its latest decision. The window resets on every sidecar
    regeneration.
    """
    _authenticate_jwt()

    try:
        n = max(1, min(int(request.args.get("n", "100")), 500))
    except ValueError:
        raise ValidationError(
            "n must be an integer", {"n": request.args.get("n")}
        ) from None

    doc = _load_recs()
    recs_by_uuid = doc.get("recs", {})
    since = doc.get("generated_at")
    if not recs_by_uuid or not since:
        return jsonify({
            "state": "no eval window" if recs_by_uuid
                     else "no recommendations file",
            "n": 0, "target": n,
        })

    def _loads(value):
        if isinstance(value, str):
            return json.loads(value)
        return value

    with get_soil() as soil:
        # INDEXED BY idx_item_realized: the time predicate does the real
        # filtering (since = fresh sidecar generated_at); without the hint
        # sqlite picks idx_item_type and json_extract-scans all 50k+ live
        # Actions per console load (review finding, 2026-11-22). Rows come
        # back pre-ordered, so the temp sort disappears too. String compare
        # relies on generated_at being UTC isoformat (recommend.py contract).
        rows = soil._get_connection().execute(
            """SELECT realized_at, data FROM item
               INDEXED BY idx_item_realized
               WHERE _type = 'Action' AND superseded_by IS NULL
                 AND json_extract(data, '$.actor_type') = 'operator'
                 AND json_extract(data, '$.operation') IN ('amend', 'decide')
                 AND realized_at >= ?
               ORDER BY realized_at ASC""",
            (since,),
        ).fetchall()

    # Scope uuid -> label, for mapping a decision's resulting scopes.
    with get_core() as core_conn:
        scope_rows = core_conn._conn.execute(
            "SELECT uuid, data FROM entity WHERE type = 'Scope' "
            "AND superseded_by IS NULL"
        ).fetchall()
    scope_labels = {}
    for r in scope_rows:
        label = (_loads(r["data"]) or {}).get("label")
        if label:
            scope_labels[r["uuid"]] = label
            scope_labels[uid.add_core_prefix(r["uuid"])] = label

    # Latest decision per target (actions arrive in realized_at order).
    decisions: dict = {}
    for row in rows:
        d = _loads(row["data"]) or {}
        params = d.get("params") or {}
        target = params.get("target")
        if not target:
            continue
        scopes = (params.get("metadata") or {}).get("scopes")
        if scopes is None:
            continue
        if scopes:
            decided = scope_labels.get(scopes[0], scopes[0])
        else:
            decided = "unclassified"  # cleared = explicit unscoped decision
        decisions[target] = {"decided": decided, "at": row["realized_at"]}

    # Eval set: first n decisions with a stored recommendation (non-escalated).
    # Soft entries (low-confidence display-only leans) are not recommendations
    # and never count toward the eval.
    entries = []
    for target, dec in decisions.items():
        rec = recs_by_uuid.get(target)
        if rec is None or rec.get("soft"):
            continue  # escalated, soft lean, or not yet recommended
        rec_pred = rec.get("pred")
        entries.append({
            "uuid": target,
            "at": dec["at"],
            "rec": rec_pred,
            "confidence": rec.get("confidence"),
            "runner": rec.get("runner"),
            "decided": dec["decided"],
            "agree": rec_pred == dec["decided"],
        })
        if len(entries) >= n:
            break

    correct = sum(1 for e in entries if e["agree"])
    return jsonify({
        "model": doc.get("model"),
        "generated_at": since,
        "target": n,
        "n": len(entries),
        "correct": correct,
        "agreement": round(correct / len(entries), 3) if entries else None,
        "decisions": entries,
    })


@operator_bp.get("/items/<uuid>")
def item_inspector(uuid: str):
    """Single-fact inspector behind the console's unique item URLs.

    /console/item?uuid=soil_… fetches this: the live fact (any historical
    uuid resolves forward through the supersedes chain), its scopes, and its
    file family (contained_by children across the whole chain; renamed from 'attachment family' with the Attachment→File fact rename).
    Facts only for now — entity inspection is future work.
    """
    _authenticate_jwt()

    def _loads(value):
        if isinstance(value, str):
            return json.loads(value)
        return value

    if uuid.startswith("core_"):
        return jsonify({"error": "entity inspection is not supported yet; "
                         "facts only"}), 404
    bare = uuid.removeprefix("soil_")

    # Resolve any historical uuid to its live version and collect the full
    # chain for family lookup (system#14: the walk lives in
    # system.soil.coherence — previously re-probed here via relation rows).
    with get_soil() as soil:
        conn = soil._get_connection()
        live, chain = resolve_live(soil, bare)
        row = conn.execute(
            """SELECT uuid, _type, realized_at, canonical_at, data, metadata,
                      superseded_by
               FROM item WHERE uuid = ? AND superseded_by IS NULL""",
            (live,),
        ).fetchone()
        if row is None:
            return jsonify({"error": "item not found", "uuid": live}), 404
        # Family = contained_by children of ANY chain version, collapsed to
        # their live versions (relations pin to capture-time versions —
        # system#11 — so filtering live-only children before collapsing
        # drops every amended File; 2026-11-22 inspector bug).
        child_rows = conn.execute(
            f"""SELECT DISTINCT rel.source FROM system_relation rel
                WHERE rel.kind = 'contained_by'
                  AND rel.target IN ({",".join("?" * len(chain))})""",
            chain,
        ).fetchall()
        sup_map = _load_sup_map()
        live_children = []
        seen_children = set()
        for (child,) in child_rows:
            c, _cchain, _ccycle = resolve_chain(child, sup_map)
            if c not in seen_children:
                seen_children.add(c)
                live_children.append(c)
        # parents / references: contained_by (the container) and replies_to
        # (thread parent) — collapsed to live versions so "browse up" always
        # lands on the current item.
        parent_links = []
        parent_uuids = []
        for kind in ("contained_by", "replies_to"):
            prows = conn.execute(
                f"""SELECT DISTINCT rel.target FROM system_relation rel
                    WHERE rel.kind = '{kind}'
                      AND rel.source IN ({",".join("?" * len(chain))})""",
                chain,
            ).fetchall()
            for (target,) in prows:
                t, _tchain, _tcycle = resolve_chain(target, sup_map)
                if t not in parent_uuids:
                    parent_uuids.append(t)
                    parent_links.append({"uuid": t, "kind": kind})
        parents = []
        if parent_uuids:
            prows = conn.execute(
                f"""SELECT uuid, _type, canonical_at, data, metadata FROM item
                    WHERE superseded_by IS NULL
                      AND uuid IN ({",".join("?" * len(parent_uuids))})""",
                parent_uuids,
            ).fetchall()
        else:
            prows = []
        by_uuid = {r["uuid"]: r for r in prows}
        for link in parent_links:
            r = by_uuid.get(link["uuid"])
            if r is None:
                continue
            d = _loads(r["data"])
            parents.append({
                "uuid": uid.add_soil_prefix(r["uuid"]),
                "kind": link["kind"],
                "type": r["_type"],
                "title": (d.get("title") or d.get("subject")
                          or d.get("filename") or r["uuid"])[:160],
                "scopes": (_loads(r["metadata"]) or {}).get("scopes", []),
            })

        att_rows = []
        if live_children:
            att_rows = conn.execute(
                f"""SELECT uuid, _type, canonical_at, data, metadata
                    FROM item WHERE superseded_by IS NULL
                      AND uuid IN ({",".join("?" * len(live_children))})
                    ORDER BY canonical_at ASC""",
                live_children,
            ).fetchall()

    item = {
        "uuid": uid.add_soil_prefix(row["uuid"]),
        "type": row["_type"],
        "realized_at": row["realized_at"],
        "canonical_at": row["canonical_at"],
        "data": _loads(row["data"]),
        "metadata": _loads(row["metadata"]) or {},
    }
    files = [
        {
            "uuid": uid.add_soil_prefix(a["uuid"]),
            "type": a["_type"],
            "canonical_at": a["canonical_at"],
            "data": _loads(a["data"]),
            "metadata": _loads(a["metadata"]) or {},
        }
        for a in att_rows
    ]
    return jsonify({
        "item": item,
        "chain": [uid.add_soil_prefix(c) for c in chain],
        "files": files,
        "parents": parents,
    })


# Semantic item search (2026-11-22): the query embedding runs in the model
# layer's LAZY daemon (~/memogarden/triage-model/embed_daemon.py — unix
# socket, spawned on first use, idle self-exit). The serving process never
# loads torch (architecture decision, sysinfo incident 2026-11-22); if the
# daemon cannot start, /items/search degrades down the mode ladder.
# api#95 Phase 2: the socket client lives in api/search_daemon.py — the
# verb (handlers/core.py semantic/hybrid) and this console endpoint share
# one protocol implementation.

# api#95 Phase 2: hybrid fuses the lexical plane (FTS5 BM25) with the
# semantic plane (daemon cosine) via Reciprocal Rank Fusion; when either
# plane is unavailable the mode degrades honestly down the ladder.
_RRF_K = 60
# Candidates fetched from EACH plane for a semantic-shaped query. Paging
# walks this fixed-depth list (the depth must not change between pages, or
# RRF would reorder the tail), so those modes end when it runs out.
_FETCH_FLOOR = 50
_RERANK_CANDIDATES = 30   # cross-encoder pair budget (~1s CPU int8)
_OFFSET_CAP = 100_000     # past any real page; SQLite would overflow first


def _index_lag(soil) -> dict:
    """api#91: how far behind the semantic index is, for pages it shaped."""
    watermark = index_watermark()
    if watermark is None:
        return {}
    return {"index_lag": index_lag(soil, watermark)}


@operator_bp.get("/calendars/<uuid>/member-stats")
def calendar_member_stats(uuid: str):
    """Blast radius for the Calendar backfill dialog (Calendar slice,
    2026-12-04): live member Event count for one Calendar entity, keyed by
    the shared (source, account, calendar_id) triple. Read-only — the
    backfill itself rides /mg edit with cascade_members (the console's
    confirm dialog is the operator gate)."""
    _authenticate_jwt()
    bare = uuid.removeprefix("core_")
    with get_core() as core:
        row = core.entity.get_by_id(bare)
        if row is None:
            return jsonify({"error": "entity not found", "uuid": bare}), 404
        if row.get("type") != "Calendar":
            return jsonify(
                {"error": "not a Calendar entity", "type": row.get("type")}
            ), 404
        data = row.get("data") or {}
        key = calendars.calendar_key(data)
        if key is None:
            return jsonify(
                {"error": "calendar entity is missing its natural key",
                 "uuid": bare}
            ), 404
        return jsonify({
            "uuid": uid.add_core_prefix(bare),
            "type": "Calendar",
            "title": data.get("title"),
            "calendar_id": data.get("calendar_id"),
            "members": calendars.calendar_member_stats(core, key),
        })


@operator_bp.get("/items/search")
def items_search():
    """Browse + keyword/semantic item search for the console Items tab.

    ?q= text query (hybrid — lexical FTS5/BM25 fused with semantic daemon
    cosine via RRF — whenever both planes answer; otherwise whichever plane
    is up, down to narrow LIKE keyword matching); ?scope= label or uuid
    filter; ?type= comma list of fact types; ?limit / ?offset page every
    mode.

    Daemon hits are re-checked against LIVE rows for scope and type before
    they are returned (api#91) — the index's build-time metadata is never
    trusted. A semantic-shaped page walks the ranked candidate list until
    it holds `limit` live rows, so dropped hits do not shorten it; `offset`
    and `next_offset` are positions in that candidate list (at most
    _FETCH_FLOOR per plane deep), not counts of returned rows.

    Every response carries `next_offset` and `has_more`; a page a semantic
    plane shaped also carries `index_lag` (indexed-type items changed since
    the index's last catch-up).
    """
    _authenticate_jwt()

    def _loads(value):
        if isinstance(value, str):
            return json.loads(value)
        return value

    q = (request.args.get("q") or "").strip()
    scope_ref = (request.args.get("scope") or "").strip()
    types = [TYPE_ALIASES.get(t.strip(), t.strip())
             for t in (request.args.get("type") or "").split(",")
             if t.strip()]
    try:
        limit = max(1, min(int(request.args.get("limit", "50")), 200))
        offset = min(max(0, int(request.args.get("offset", "0"))), _OFFSET_CAP)
    except ValueError:
        raise ValidationError(
            "limit/offset must be integers",
            {"limit": request.args.get("limit"),
             "offset": request.args.get("offset")},
        ) from None

    # resolve scope filter (label, alias, or uuid) to a scope uuid set
    scope_uuids = None
    if scope_ref:
        with get_core() as core_conn:
            scope_rows = core_conn._conn.execute(
                "SELECT uuid, data FROM entity WHERE type = 'Scope' "
                "AND superseded_by IS NULL").fetchall()
        wanted = scope_ref.removeprefix("core_")
        scope_uuids = []
        for r in scope_rows:
            label = (_loads(r["data"]) or {}).get("label") or ""
            if wanted in (r["uuid"], label):
                scope_uuids.append(r["uuid"])
        if not scope_uuids:
            raise ValidationError("unknown scope", {"scope": scope_ref})

    filtered_types = [t for t in types if t in INDEXED_TYPES] or list(
        INDEXED_TYPES)

    mode_req = (request.args.get("mode") or "").strip().lower()
    if mode_req not in ("", "recent", "keyword", "keyword_fallback",
                        "lexical", "semantic", "hybrid"):
        raise ValidationError(
            "unknown mode",
            {"mode": mode_req},
        )
    # Cross-encoder rerank (api#95 final): opt-in via ?rerank=1 until the
    # golden-set replay justifies flipping the default; the mode badge
    # gains a "+rerank" marker so the operator sees what actually ran.
    rerank_req = (request.args.get("rerank") or "").strip().lower() in (
        "1", "true", "yes", "on")
    # Rerank only permutes the candidate head, so a page entirely beyond it
    # is the same with or without rerank: skip the cross-encoder there — it
    # costs about a second on the single sync worker per click, and an
    # order that could shift if a later page scored where an earlier one
    # had not.
    rerank_req = rerank_req and offset < _RERANK_CANDIDATES

    def _console_row(r):
        d = _loads(r["data"])
        return {
            "uuid": uid.add_soil_prefix(r["uuid"]),
            "type": r["_type"],
            "title": (d.get("title") or d.get("subject")
                      or d.get("filename") or "")[:160],
            "canonical_at": r["canonical_at"],
            "scopes": (_loads(r["metadata"]) or {}).get("scopes", []),
        }

    mode = "recent"
    results: list = []
    # Semantic-shaped modes set these from their candidate list below.
    next_offset: int | None = None
    has_more = False
    # api#91: results a semantic plane shaped come from an index that only
    # catches up when the embed daemon wakes — say how far behind it is.
    freshness: dict = {}
    with get_soil() as soil:
        conn = soil._get_connection()
        base_where = ["superseded_by IS NULL",
                      f"_type IN ({','.join('?' * len(filtered_types))})"]
        base_params: list = list(filtered_types)
        if scope_uuids:
            base_where.append(
                """EXISTS (SELECT 1 FROM json_each(metadata, '$.scopes') je
                            WHERE je.value IN (%s))""" %
                ",".join("?" * len(scope_uuids)))
            base_params.extend(scope_uuids)

        def _recency_or_like(with_like):
            """Recent browse / keyword tail — SQL-ordered, offset-paged."""
            where = list(base_where)
            params = list(base_params)
            if with_like:
                like = f"%{q}%"
                where.append(
                    """(json_extract(data, '$.title') LIKE ? COLLATE NOCASE
                        OR json_extract(data, '$.subject') LIKE ? COLLATE NOCASE
                        OR json_extract(data, '$.filename') LIKE ? COLLATE NOCASE
                        OR json_extract(data, '$.description') LIKE ? COLLATE NOCASE)""")
                params.extend([like] * 4)
            rows = conn.execute(
                f"""SELECT uuid, _type, canonical_at, data, metadata FROM item
                    WHERE {' AND '.join(where)}
                    ORDER BY COALESCE(canonical_at, realized_at) DESC
                    LIMIT ? OFFSET ?""",
                (*params, limit, offset),
            ).fetchall()
            return [_console_row(r) for r in rows]

        def _fts(probe_only=False):
            """Lexical plane query; None when FTS is unavailable (version
            drift, or the item_fts DDL not yet applied)."""
            try:
                return soil.search_items_fts(
                    q,
                    limit=1 if probe_only else limit,
                    offset=0 if probe_only else offset,
                    scope_filter=scope_uuids, live_only=True,
                    types=filtered_types,
                )
            except (AttributeError, sqlite3.OperationalError):
                return None

        def _uuid_scores(pairs):
            """Render uuid+score pairs in order, fetched against LIVE rows.

            Daemon hits are only a ranking hint: each uuid is re-read and
            dropped unless it is still live, still in the requested scope
            AND still of a requested type (api#91 — the daemon answers from
            build-time metadata, which a relabel or a superseding version
            can have made wrong).
            """
            out = []
            uuids = [u for u, _ in pairs]
            scores = dict(pairs)
            if uuids:
                where = ["superseded_by IS NULL",
                         f"uuid IN ({','.join('?' * len(uuids))})",
                         f"_type IN ({','.join('?' * len(filtered_types))})"]
                params: list = [*uuids, *filtered_types]
                if scope_uuids:
                    where.append(
                        """EXISTS (SELECT 1 FROM json_each(metadata, '$.scopes') je
                                        WHERE je.value IN (%s))""" %
                        ",".join("?" * len(scope_uuids)))
                    params.extend(scope_uuids)
                rows = conn.execute(
                    f"""SELECT uuid, _type, canonical_at, data, metadata FROM item
                        WHERE {' AND '.join(where)}""",
                    params,
                ).fetchall()
                by_uuid = {r["uuid"]: r for r in rows}
                for u in uuids:
                    if u in by_uuid:
                        row = _console_row(by_uuid[u])
                        row["score"] = scores.get(u)
                        out.append(row)
            return out

        def _live_page(ranked):
            """One page of a ranked candidate list, starting at `offset`.

            Walks `ranked` until it holds `limit` live rows: a candidate
            the re-check drops (superseded, relabeled or retyped since the
            index was built) must not shorten the page — the console reads
            a short page as the end of results (api#91). Returns
            (rows, next_offset, has_more), the offsets being positions in
            `ranked`.
            """
            rows, position = [], offset
            while position < len(ranked) and len(rows) < limit:
                need = limit - len(rows)
                rows.extend(_uuid_scores(ranked[position:position + need]))
                position += need
            position = min(position, len(ranked))
            return rows, position, position < len(ranked)

        if not q or mode_req == "recent":
            results = _recency_or_like(with_like=False)

        elif mode_req in ("keyword", "keyword_fallback"):
            mode = "keyword_fallback"
            results = _recency_or_like(with_like=True)

        elif mode_req == "lexical":
            # Probe first so the mode is stable across pages: a query with
            # any FTS hits stays lexical even when a page runs past the
            # hits (an empty tail page) — flipping to LIKE mid-scroll
            # would reorder and duplicate results. Zero hits falls through
            # to the narrow LIKE path: unicode61 does not tokenize CJK
            # runs, and short/substring recall is what LIKE is still for.
            # The guard keeps the ladder intact on version drift (system
            # package older than api, or the item_fts DDL not yet applied).
            probe = _fts(probe_only=True)
            if probe:
                mode = "lexical"
                for r in _fts():
                    row = _console_row(r)
                    row["score"] = round(-r["rank"], 3)
                    results.append(row)
            else:
                mode = "keyword_fallback"
                results = _recency_or_like(with_like=True)

        elif mode_req == "semantic":
            hits = daemon_search(q, scopes=scope_uuids,
                                 types=filtered_types,
                                 k=max(limit, _FETCH_FLOOR))
            if hits is None:
                mode = "keyword_fallback"
                results = _recency_or_like(with_like=True)
            else:
                mode = "semantic"
                freshness = _index_lag(soil)
                ordered = hits
                if rerank_req:
                    head = hits[:_RERANK_CANDIDATES]
                    scored = daemon_rerank(q, [u for u, _ in head])
                    if scored:
                        head_set = {u for u, _ in head}
                        ordered = (
                            [(u, round(scored[u], 4)) for u, _ in
                             sorted(
                                 ((u, sc) for u, sc in scored.items()
                                  if u in head_set),
                                 key=lambda kv: -kv[1])]
                            + [hp for hp in head if hp[0] not in scored]
                            + hits[_RERANK_CANDIDATES:])
                        mode = "semantic+rerank"
                results, next_offset, has_more = _live_page(ordered)

        else:  # hybrid — the default whenever a query is present
            # api#95 Phase 2: fuse the lexical plane (FTS5 BM25, pre-match
            # scope-enforced) with the semantic plane (daemon cosine,
            # capture-time mask + console scope filter) via Reciprocal
            # Rank Fusion. Exact tokens, ids and names come from BM25;
            # paraphrase recall comes from the embeddings. Either plane
            # missing degrades honestly down the ladder.
            fetch_n = max(limit, _FETCH_FLOOR)
            lex_ranked = None
            probe = _fts(probe_only=True)
            if probe:
                try:
                    lex_ranked = [
                        (r["uuid"], round(-r["rank"], 3))
                        for r in soil.search_items_fts(
                            q, limit=fetch_n, scope_filter=scope_uuids,
                            live_only=True, types=filtered_types)
                    ]
                except (AttributeError, sqlite3.OperationalError):
                    lex_ranked = None
            sem_hits = daemon_search(q, scopes=scope_uuids,
                                     types=filtered_types, k=fetch_n)
            if lex_ranked is not None and sem_hits is not None:
                mode = "hybrid"
                freshness = _index_lag(soil)
                rrf: dict = {}
                for channel in (lex_ranked, sem_hits):
                    for rank, (u, _s) in enumerate(channel):
                        rrf[u] = rrf.get(u, 0.0) + 1.0 / (_RRF_K + rank + 1)
                fused = sorted(rrf.items(), key=lambda kv: -kv[1])
                if rerank_req:
                    head = fused[:_RERANK_CANDIDATES]
                    scored = daemon_rerank(q, [u for u, _ in head])
                    if scored:
                        head_set = {u for u, _ in head}
                        fused = (
                            [(u, round(scored[u], 4)) for u, _ in
                             sorted(
                                 ((u, sc) for u, sc in scored.items()
                                  if u in head_set),
                                 key=lambda kv: -kv[1])]
                            + [hp for hp in head if hp[0] not in scored]
                            + fused[_RERANK_CANDIDATES:])
                        mode = "hybrid+rerank"
                # api#96: page the fused list like every other mode. The
                # whole candidate union used to come back regardless of
                # limit, so "Load more" re-appended page one forever.
                results, next_offset, has_more = _live_page(fused)
            elif lex_ranked is not None:
                mode = "lexical"
                for r in _fts():
                    row = _console_row(r)
                    row["score"] = round(-r["rank"], 3)
                    results.append(row)
            elif sem_hits is not None:
                mode = "semantic"
                ordered = sem_hits
                if rerank_req:
                    head = sem_hits[:_RERANK_CANDIDATES]
                    scored = daemon_rerank(q, [u for u, _ in head])
                    if scored:
                        head_set = {u for u, _ in head}
                        ordered = (
                            [(u, round(scored[u], 4)) for u, _ in
                             sorted(
                                 ((u, sc) for u, sc in scored.items()
                                  if u in head_set),
                                 key=lambda kv: -kv[1])]
                            + [hp for hp in head if hp[0] not in scored]
                            + sem_hits[_RERANK_CANDIDATES:])
                        mode = "semantic+rerank"
                freshness = _index_lag(soil)
                results, next_offset, has_more = _live_page(ordered)
            else:
                mode = "keyword_fallback"
                results = _recency_or_like(with_like=True)

    if next_offset is None:
        # The SQL-paged modes (recent, keyword, lexical) advance by the
        # rows they returned; a full page means there may be more.
        next_offset = offset + len(results)
        has_more = len(results) == limit

    return jsonify({"mode": mode, "q": q, "results": results,
                    "offset": offset, "limit": limit,
                    "next_offset": next_offset, "has_more": has_more,
                    **freshness})


@operator_bp.get("/scopes/overview")
def scopes_overview():
    """Authority-state overview: scopes, item counts, grants, policies (RFC-015 §3.3).

    One read for the console's Scopes & grants screen: every scope with
    its labeled-item counts (facts + entities), every live key with its
    grants (and the agent it binds to), every provider's scope policy,
    and every account's per-account scope_policy override (RFC-012
    pattern; null = the account inherits its provider's policy).

    Returns:
        200: {"enforcement": bool, "scopes": [...], "grants": [...],
              "provider_policies": {name: policy},
              "account_policies": {provider: [{id, label, subject,
              scope_policy}]}}
    """
    _authenticate_jwt()

    with get_soil() as soil:
        fact_counts = {
            r["scope_uuid"]: r["n"]
            for r in soil._get_connection().execute(_FACT_SCOPES_SQL).fetchall()
        }

    with get_core() as core:
        scope_rows = core._conn.execute(
            "SELECT uuid, data, created_at FROM entity "
            "WHERE type = 'Scope' AND superseded_by IS NULL ORDER BY created_at ASC"
        ).fetchall()

        entity_counts: dict = {}
        for r in core._conn.execute(_ENTITY_SCOPES_SQL).fetchall():
            entity_counts.setdefault(r["scope_uuid"], {})[r["entity_type"]] = r["n"]

        scopes = []
        for row in scope_rows:
            data = row["data"]
            if isinstance(data, str):
                data = json.loads(data)
            scopes.append({
                "uuid": uid.add_core_prefix(row["uuid"]),
                "label": data.get("label"),
                "description": data.get("description"),
                "visibility": data.get("visibility") or "private",
                "created_at": row["created_at"],
                "fact_count": fact_counts.get(row["uuid"], 0),
                "entity_counts": entity_counts.get(row["uuid"], {}),
            })

        # Live keys + grants, with agent attribution resolved to labels.
        key_rows = core._conn.execute(
            """SELECT k.id, k.name, k.key_prefix, k.agent_entity_id, k.grants,
                      k.last_seen, k.revoked_at, a.data AS agent_data
               FROM api_keys k
               LEFT JOIN entity a ON a.uuid = k.agent_entity_id
               WHERE k.revoked_at IS NULL
               ORDER BY k.created_at ASC"""
        ).fetchall()
        grants = []
        for row in key_rows:
            raw_grants = row["grants"]
            if isinstance(raw_grants, str):
                raw_grants = json.loads(raw_grants)
            agent_data = row["agent_data"]
            if isinstance(agent_data, str):
                agent_data = json.loads(agent_data) if agent_data else {}
            grants.append({
                "key_id": uid.add_core_prefix(row["id"]),
                "key_label": row["name"],
                "key_prefix": row["key_prefix"],
                "agent_entity_id": uid.add_core_prefix(row["agent_entity_id"])
                if row["agent_entity_id"] else None,
                "agent_label": (agent_data or {}).get("label"),
                "last_seen": row["last_seen"],
                "grants": raw_grants or [],
            })

        policy_rows = core._conn.execute(
            "SELECT name, scope_policy FROM providers ORDER BY name ASC"
        ).fetchall()
        policies = {}
        for row in policy_rows:
            raw = row["scope_policy"]
            policies[row["name"]] = (
                json.loads(raw) if isinstance(raw, str) and raw else (raw or None)
            )

        # Per-account overrides (RFC-012 pattern): NULL = inherit provider policy.
        account_rows = core._conn.execute(
            "SELECT provider_name, id, label, subject, scope_policy "
            "FROM provider_accounts ORDER BY provider_name, label, subject ASC"
        ).fetchall()
        account_policies: dict = {}
        for row in account_rows:
            raw = row["scope_policy"]
            account_policies.setdefault(row["provider_name"], []).append({
                "id": row["id"],
                "label": row["label"],
                "subject": row["subject"],
                "scope_policy": (
                    json.loads(raw) if isinstance(raw, str) and raw else (raw or None)
                ),
            })

    return jsonify({
        "enforcement": enforcement_enabled(),
        "scopes": scopes,
        "grants": grants,
        "provider_policies": policies,
        "account_policies": account_policies,
    })
