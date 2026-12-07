"""Artifact read surface — listing, search, detail, source access.

Statement-pipeline register v2 D9 (the trial-exit slice): Core `Artifact`
entities — the docling trial's structured documents — become browsable the
way a file manager would be, without ever exposing the store layout.
JWT-only (operator surfaces; API keys keep entity reads through the /mg
get/query verbs, which gate with the same predicates).

Scope: artifact labels live in `data.scopes` (plain uuids, the entity
convention) and every read runs the RFC-011 §4.5 predicate through
scope_access — advisory while MEMOGARDEN_SCOPE_ENFORCEMENT is off,
enforced when it flips. Search is ladder-shaped like /items/search:
recent → keyword_fallback (LIKE via core.entity.search) → lexical
(entity_fts BM25 via Core.search_entity_fts — the runtime-ensured
internal index; FTS failures degrade down the ladder, never up).

No write surface: relabels go through the existing /mg edit verb
(cascade to derived facts is D8, a later slice). Content never appears
in list payloads — detail, the source-file download, and the fragment-span
read (§15.5 single resolver) are the only content channels.
"""

import json
import logging
import os
import sqlite3
from pathlib import Path

from flask import Blueprint, jsonify, request, send_file

from api.artifact_spans import content_version_of, spans_for, status_for
from system.core import get_core
from system.exceptions import PermissionDenied, ResourceNotFound, ValidationError
from system.soil import (
    Fact,
    SystemRelation,
    current_day,
    generate_soil_uuid,
    get_soil,
)
from utils import isodatetime, uid

from ..middleware.decorators import _authenticate_jwt
from ..middleware.scope_access import (
    active_scope_for,
    enforcement_enabled,
    filter_visible,
    inherit_derived_scopes,
    item_visible,
    public_scope_uuids,
    requester_has_all_scopes,
    row_labels,
)

logger = logging.getLogger(__name__)

artifacts_bp = Blueprint("artifacts", __name__, url_prefix="/artifacts")

_OFFSET_CAP = 100_000
_LIST_LIMIT_CAP = 500
_SEARCH_LIMIT_CAP = 200

_DEFAULT_STORE = "~/.local/share/memogarden/attachments"

# The remediation-request convention (register 2026-11-29, operator
# rulings): the request is a Message fact (its OWN type) carrying this
# protocol + lane, related to its originator Artifact via `triggers` —
# the kind's first user. The outcome Document answers with `result_of`.
REMEDIATION_PROTOCOL = "remediation.request.v1"
REMEDIATION_LANE = "triage"
DEFAULT_REMEDIATION_ENGINE = "glm-ocr"


def _store_root() -> Path:
    """The content-addressed AttachmentStore root (same resolution the
    docling ingest uses: MEMOGARDEN_ATTACHMENT_STORE, else the data dir's
    attachments/)."""
    root = os.environ.get("MEMOGARDEN_ATTACHMENT_STORE") or _DEFAULT_STORE
    return Path(root).expanduser()


def _int_arg(name: str, default: int, cap: int) -> int:
    raw = request.args.get(name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ValidationError(
            f"{name} must be an integer",
            {name: raw},
        ) from None
    return min(max(value, 0), cap)


def _resolve_scope_ref(scope_ref: str) -> str:
    """A ?scope= reference (plain/prefixed uuid, builtin alias, or label)
    to the scope's plain uuid. Same resolution rules as the triage queue."""
    from .operator import _BUILTIN_ALIASES

    plain = uid.strip_prefix(scope_ref)
    label = _BUILTIN_ALIASES.get(scope_ref, scope_ref)
    with get_core() as core:
        row = core._conn.execute(
            "SELECT uuid FROM entity WHERE type = 'Scope' "
            "AND superseded_by IS NULL AND uuid IN (?, ?)",
            (plain, uid.add_core_prefix(plain)),
        ).fetchone()
        if row is None:
            row = core._conn.execute(
                "SELECT uuid FROM entity WHERE type = 'Scope' "
                "AND superseded_by IS NULL "
                "AND json_extract(data, '$.label') = ?",
                (label,),
            ).fetchone()
    if row is None:
        raise ValidationError(
            f"unknown scope: {scope_ref!r} (not a uuid, alias, or label)",
            {"scope": scope_ref},
        )
    return row["uuid"]


def _artifact_row(entity: dict) -> dict:
    """Console row shape for one live Artifact entity (no content).

    C1 (register, amends A2): the classification object carries
    structure/institution/period item metadata; `category` is retired
    and `mixed` no longer exists as a value or flag."""
    data = entity.get("data") or {}
    extraction = data.get("extraction") or {}
    classification = data.get("classification") or {}
    source = data.get("source") or {}
    return {
        "uuid": uid.add_core_prefix(entity["uuid"]),
        "label": data.get("label") or "",
        "doc_class": data.get("doc_class") or "unknown",
        "confidence": classification.get("confidence"),
        "structure": classification.get("structure"),
        "institution": classification.get("institution"),
        "period": classification.get("period"),
        "scopes": data.get("scopes") or [],
        "pages": extraction.get("pages"),
        "seconds": extraction.get("seconds"),
        "truncated": bool(extraction.get("truncated")),
        "content_type": data.get("content_type") or "",
        "created_at": entity.get("created_at"),
        "updated_at": entity.get("updated_at"),
        "_document_uuid": source.get("document_uuid"),
    }


def _document_states(doc_uuids: list[str]) -> dict[str, str | None]:
    """Bulk liveness of the linked Document facts: plain uuid ->
    superseded_by (None = live). One soil query per page. item.uuid
    stores the prefixed form, so the query uses the references as given
    and the result keys normalize to plain."""
    given = sorted({u for u in doc_uuids if u})
    if not given:
        return {}
    ph = ", ".join("?" for _ in given)
    with get_soil() as soil:
        rows = soil._get_connection().execute(
            f"SELECT uuid, superseded_by FROM item WHERE uuid IN ({ph})",
            given,
        ).fetchall()
    return {uid.strip_prefix(r["uuid"]): r["superseded_by"] for r in rows}


def _annotate_documents(rows: list[dict]) -> None:
    """Convert each row's private _document_uuid into the public
    `document` block: {uuid, live, superseded_by}. A superseded Document
    means the artifact was derived from a stale version — surfaced per
    the operator's visibility ruling, reusing the fact's own
    superseded_by column (no new ontology)."""
    states = _document_states([r["_document_uuid"] for r in rows
                               if r.get("_document_uuid")])
    for r in rows:
        du = r.pop("_document_uuid", None)
        sup = states.get(uid.strip_prefix(du)) if du else None
        r["document"] = ({
            "uuid": uid.add_soil_prefix(du),
            "live": sup is None,
            "superseded_by": uid.add_soil_prefix(sup) if sup else None,
        } if du else None)
        r["document_stale"] = bool(du and sup is not None)


def _load_artifact(uuid: str, core=None,
                   allow_superseded: bool = False) -> dict | None:
    """One Artifact entity row (data JSON parsed), or None.

    Superseded rows are excluded by default — every list/search/queue
    surface is live-only (the _list_entities WHERE clause, the FTS
    live_only probe, the keyword fallback's superseded_by IS NULL inside
    core.entity.search, and the lexical walk's re-check). The explicit-
    UUID display routes (detail / file / spans) pass allow_superseded:
    a superseded artifact stays viewable when asked for BY UUID, per
    the operator visibility ruling (2026-11-30) — lists never surface
    superseded rows, explicit display must.

    Pass `core` to reuse an open connection (the search walk re-loads up
    to `limit` hits — one connection, not one per hit).
    """
    plain = uid.strip_prefix(uuid)
    if core is None:
        with get_core() as core:
            return _load_artifact(uuid, core=core,
                                  allow_superseded=allow_superseded)

    sql = ("SELECT uuid, type, data, created_at, updated_at, superseded_by "
           "FROM entity WHERE uuid IN (?, ?) AND type = 'Artifact'")
    if not allow_superseded:
        sql += " AND superseded_by IS NULL"
    row = core._conn.execute(
        sql, (plain, uid.add_core_prefix(plain)),
    ).fetchone()
    if row is None:
        return None
    entity = dict(row)
    entity["data"] = json.loads(entity["data"]) if entity["data"] else {}
    return entity


def _visible(entity: dict) -> bool:
    """The §4.5 predicate, flag- and sovereignty-guarded (SG-11: a JWT
    operator session sees everything; API keys are 401'd at these routes
    anyway — the check exists so the surface stays correct if it ever
    widens, and to keep search results honest under enforcement)."""
    if not enforcement_enabled() or requester_has_all_scopes():
        return True
    return item_visible(
        row_labels(entity.get("data")),
        active_scope_for(_jwt_actor()),
        public_scope_uuids(),
    )


def _gate(entity: dict) -> None:
    """Raise when the §4.5 predicate denies one artifact."""
    if not _visible(entity):
        raise PermissionDenied(
            "Artifact not visible from your current scope (RFC-011 §4.5)",
            {"uuid": uid.add_core_prefix(entity["uuid"]),
             "code": "scope_read_denied"},
        )


def _jwt_actor() -> str:
    from flask import g

    return getattr(g, "actor", "") or ""


# C1 (register, amends A2 — provisional): the classification object's
# structure/institution/period tags are queryable item metadata. One
# dict threads through the list/lexical/keyword paths as a single
# argument; the ladder re-checks decide on the LIVE row, never a cached
# projection.
_TYPE_FILTER_PATHS = {
    "institution": "$.classification.institution",
    "period": "$.classification.period",
}


def _parse_type_filters() -> dict:
    """?has_transactions=true|false · ?institution= / ?period= equality."""
    out: dict = {}
    ht = (request.args.get("has_transactions") or "").strip().lower()
    if ht not in ("", "true", "false"):
        raise ValidationError(
            "has_transactions must be true or false",
            {"has_transactions": ht},
        )
    if ht:
        out["has_transactions"] = ht
    for key in _TYPE_FILTER_PATHS:
        val = (request.args.get(key) or "").strip()
        if val:
            out[key] = val
    return out


def _type_filter_where(tf: dict) -> tuple[list, list]:
    """SQL WHERE clauses + params for the type filters (_list_entities)."""
    where: list = []
    params: list = []
    ht = tf.get("has_transactions")
    if ht == "true":
        where.append("COALESCE(json_extract(data, "
                     "'$.classification.structure.transaction_rows'), 0) > 0")
    elif ht == "false":
        where.append("COALESCE(json_extract(data, "
                     "'$.classification.structure.transaction_rows'), 0) = 0")
    for key, path in _TYPE_FILTER_PATHS.items():
        if key in tf:
            where.append(f"json_extract(data, '{path}') = ?")
            params.append(tf[key])
    return where, params


def _type_filter_match(entity: dict, tf: dict) -> bool:
    """Re-check predicate for the lexical/keyword ladders."""
    cls = (entity.get("data") or {}).get("classification") or {}
    rows = (cls.get("structure") or {}).get("transaction_rows") or 0
    ht = tf.get("has_transactions")
    if ht == "true" and rows <= 0:
        return False
    if ht == "false" and rows > 0:
        return False
    for key in _TYPE_FILTER_PATHS:
        if key in tf and (cls.get(key) or "") != tf[key]:
            return False
    return True


@artifacts_bp.get("")
def list_artifacts():
    """List live Artifact documents, newest first.

    ?doc_class= filter (statement/overview/bill/notice/policy/document/
    unknown) · ?has_transactions=true|false (structure tag) ·
    ?institution= / ?period= equality · ?scope= narrow-to-scope filter ·
    ?limit/?offset page. Visibility runs the §4.5 predicate post-fetch
    (SG-10) — the total reflects the fetched window when filtering
    hides rows (the same trade-off handle_query documents).
    """
    _authenticate_jwt()
    limit = _int_arg("limit", 50, _LIST_LIMIT_CAP)
    offset = _int_arg("offset", 0, _OFFSET_CAP)
    doc_class = (request.args.get("doc_class") or "").strip()
    review = (request.args.get("review") or "").strip().lower()
    if review not in ("", "pending"):
        raise ValidationError(
            "review must be 'pending'", {"review": review},
        )
    type_filters = _parse_type_filters()
    scope_ref = (request.args.get("scope") or "").strip()
    scope_uuid = _resolve_scope_ref(scope_ref) if scope_ref else None

    entities, total = _list_entities(
        doc_class, scope_uuid, limit, offset, review_pending=(review == "pending"),
        type_filters=type_filters,
    )
    entities = filter_visible(entities, _jwt_actor(), lambda e: (e.get("data") or {}).get("scopes"))
    rows = [_artifact_row(e) for e in entities]
    _annotate_documents(rows)
    stale_filter = (request.args.get("document_stale") or "").strip().lower()
    if stale_filter in ("true", "false"):
        wanted = stale_filter == "true"
        rows = [r for r in rows if r["document_stale"] == wanted]
    return jsonify({
        "artifacts": rows,
        "total": total,
        "offset": offset,
        "limit": limit,
    })


@artifacts_bp.get("/search")
def search_artifacts():
    """Document search for the console Documents tab.

    ?q= text query · ?scope= filter · ?doc_class= filter ·
    ?has_transactions=true|false · ?institution= / ?period= equality ·
    ?limit/?offset.
    Ladder, degrading downward never upward: lexical (entity_fts BM25 —
    the runtime-ensured internal index) → keyword_fallback (LIKE via
    core.entity.search) → recent (no query). Lexical hits are re-checked
    against the LIVE entity row for existence and scope before they are
    returned — the index is never trusted, the same boundary rule
    /items/search applies. Every response carries next_offset/has_more.
    """
    _authenticate_jwt()
    q = (request.args.get("q") or "").strip()
    doc_class = (request.args.get("doc_class") or "").strip()
    review = (request.args.get("review") or "").strip().lower()
    if review not in ("", "pending"):
        raise ValidationError(
            "review must be 'pending'", {"review": review},
        )
    type_filters = _parse_type_filters()
    review_pending = review == "pending"
    scope_ref = (request.args.get("scope") or "").strip()
    limit = _int_arg("limit", 50, _SEARCH_LIMIT_CAP)
    offset = _int_arg("offset", 0, _OFFSET_CAP)
    scope_uuid = _resolve_scope_ref(scope_ref) if scope_ref else None
    stale_filter = (request.args.get("document_stale") or "").strip().lower()
    if stale_filter not in ("", "true", "false"):
        raise ValidationError(
            "document_stale must be true or false",
            {"document_stale": stale_filter},
        )

    if not q:
        entities, total = _list_entities(
            doc_class, scope_uuid, limit, offset, review_pending=review_pending,
            type_filters=type_filters,
        )
        entities = filter_visible(entities, _jwt_actor(), lambda e: (e.get("data") or {}).get("scopes"))
        rows = [_artifact_row(e) for e in entities]
        _annotate_documents(rows)
        if stale_filter in ("true", "false"):
            wanted = stale_filter == "true"
            rows = [r for r in rows if r["document_stale"] == wanted]
        return jsonify({
            "mode": "recent",
            "q": "",
            "results": rows,
            "offset": offset,
            "limit": limit,
            "next_offset": offset + len(rows) if rows and len(rows) == limit else None,
            "has_more": len(rows) == limit,
        })

    # Enforcement runs in the per-hit re-check (_visible) rather than a
    # pre-match allowlist: the fallback plane fetches whole windows, and
    # one predicate serves both planes and the flag/sovereignty guards.

    mode = "lexical"
    rows: list = []
    next_offset: int | None = None
    has_more = False
    if q:
        try:
            # Probe first so the mode is stable across pages (the
            # /items/search rule): a query with any FTS hits stays
            # lexical even when a page runs past the hits. Zero hits
            # falls through to the LIKE recall tail — unicode61 does not
            # tokenize CJK runs, and short/substring recall is what LIKE
            # is still for.
            with get_core() as core:
                probe = core.search_entity_fts(
                    q, limit=1, offset=0, live_only=True, types=["Artifact"]
                )
            if not probe:
                mode = "keyword_fallback"
            else:
                rows, next_offset, has_more = _lexical_page(
                    q, limit, offset, scope_uuid, doc_class, review_pending,
                    type_filters,
                )
        except (AttributeError, sqlite3.DatabaseError) as e:
            # DatabaseError covers OperationalError and FTS5 corruption
            # ("database disk image is malformed") — the ladder degrades
            # downward, never 500s.
            logger.warning("artifact lexical search degraded: %s", e)
            mode = "keyword_fallback"

        if mode == "keyword_fallback":
            rows = _keyword_page(q, limit, offset, scope_uuid, doc_class,
                                 review_pending, type_filters)

        _annotate_documents(rows)
        if stale_filter in ("true", "false"):
            wanted = stale_filter == "true"
            rows = [r for r in rows if r["document_stale"] == wanted]
        if mode != "lexical":
            # the lexical walk's offsets are candidate-list positions —
            # they survive as computed; only SQL-paged modes recompute
            next_offset = offset + len(rows) if rows and len(rows) == limit else None
            has_more = len(rows) == limit

    return jsonify({
        "mode": mode,
        "q": q,
        "results": rows,
        "offset": offset,
        "limit": limit,
        "next_offset": next_offset,
        "has_more": has_more,
    })


def _lexical_page(q: str, limit: int, offset: int, scope_uuid: str | None,
                  doc_class: str, review_pending: bool = False,
                  type_filters: dict | None = None):
    """One page of the ranked candidate list, starting at candidate
    position `offset`.

    Walks FTS pages until it holds `limit` LIVE rows: a candidate the
    re-check drops (superseded, relabeled or uncategorized since the
    index caught up) must not shorten the page — the console reads a
    short page as the end of results (the api#91 rule, /items/search's
    _live_page). The offsets are positions in the candidate list, not
    counts of returned rows. Lexical hits are re-checked against the
    LIVE entity row for existence, scope, doc_class and §4.5 visibility —
    the index is never trusted.
    """
    rows: list = []
    position = offset
    exhausted = False
    with get_core() as core:
        while len(rows) < limit and not exhausted:
            need = limit - len(rows)
            hits = core.search_entity_fts(
                q, limit=need, offset=position,
                live_only=True, types=["Artifact"],
            )
            if not hits:
                exhausted = True
                break
            for hit in hits:
                entity = _load_artifact(hit["uuid"], core=core)
                if entity is None:
                    continue  # superseded/gone since indexing
                if scope_uuid and scope_uuid not in [
                    uid.strip_prefix(s) for s in entity["data"].get("scopes") or []
                ]:
                    continue
                if doc_class and (entity["data"].get("doc_class") or "unknown") != doc_class:
                    continue
                if type_filters and not _type_filter_match(entity, type_filters):
                    continue
                if review_pending and (entity["data"].get("classification") or {}).get("review"):
                    continue
                if not _visible(entity):
                    continue
                row = _artifact_row(entity)
                row["score"] = round(-hit["rank"], 3)
                rows.append(row)
            position += len(hits)
            if len(hits) < need:
                exhausted = True
    if exhausted:
        return rows, None, False
    return rows, position, True


def _keyword_page(q: str, limit: int, offset: int, scope_uuid: str | None,
                  doc_class: str, review_pending: bool = False,
                  type_filters: dict | None = None) -> list:
    """The LIKE recall tail (core.entity.search has no offset, so the
    window is fetched whole and sliced — pages stay duplicate-free)."""
    with get_core() as core:
        entities = core.entity.search(
            q, coverage="content", limit=limit + offset,
            allowed_scopes=None,  # re-filtered below, same as lexical
        )
    entities = [
        e for e in entities
        if e.get("type") == "Artifact"
        and (not doc_class or (e.get("data") or {}).get("doc_class", "unknown") == doc_class)
        and (not type_filters or _type_filter_match(e, type_filters))
        and (not scope_uuid or scope_uuid in [
            uid.strip_prefix(s) for s in (e.get("data") or {}).get("scopes") or []
        ])
        and (not review_pending or not (e.get("data") or {}).get("classification", {}).get("review"))
        and _visible(e)
    ]
    return [_artifact_row(e) for e in entities[offset:offset + limit]]


def _list_entities(doc_class: str, scope_uuid: str | None, limit: int,
                   offset: int, review_pending: bool = False,
                   type_filters: dict | None = None):
    """The list query behind ?recent mode and GET /artifacts.

    Self-contained raw query (query_with_filters cannot express the
    review-pending IS NULL clause). review_pending drops artifacts that
    already carry a classification.review verdict — the triage queue's
    'still to look at' semantics. type_filters carry the C1
    structure/institution/period equality predicates."""
    where = ["type = 'Artifact'", "superseded_by IS NULL"]
    params: list = []
    if doc_class:
        where.append("json_extract(data, '$.doc_class') = ?")
        params.append(doc_class)
    if type_filters:
        extra_where, extra_params = _type_filter_where(type_filters)
        where.extend(extra_where)
        params.extend(extra_params)
    if review_pending:
        where.append(
            "json_extract(data, '$.classification.review.verdict') IS NULL"
        )
    if scope_uuid:
        where.append(
            """EXISTS (SELECT 1 FROM json_each(data, '$.scopes') je
                        WHERE je.value IN (?, ?))"""
        )
        params.extend([scope_uuid, uid.add_core_prefix(scope_uuid)])
    clause = " AND ".join(where)
    with get_core() as core:
        entities = [
            dict(r) for r in core._conn.execute(
                f"""SELECT uuid, type, data, created_at, updated_at
                    FROM entity WHERE {clause}
                    ORDER BY created_at DESC LIMIT ? OFFSET ?""",
                (*params, limit, offset),
            ).fetchall()
        ]
        total = core._conn.execute(
            f"SELECT COUNT(*) FROM entity WHERE {clause}", params
        ).fetchone()[0]
    for e in entities:
        if e.get("data"):
            e["data"] = json.loads(e["data"])
    return entities, total


@artifacts_bp.get("/<uuid>")
def get_artifact(uuid: str):
    """One document: full content, provenance, and its source fact.

    Explicit-UUID display serves superseded artifacts too (operator
    visibility ruling 2026-11-30): the row carries `superseded: true`
    + `superseded_by` so the UI can mark it — lists never surface them,
    only explicit UUID requests do."""
    _authenticate_jwt()
    entity = _load_artifact(uuid, allow_superseded=True)
    if entity is None:
        raise ResourceNotFound("Artifact not found", {"uuid": uuid})
    _gate(entity)

    data = entity["data"]
    source = data.get("source") or {}
    fact_uuid = source.get("file_uuid")
    source_fact = None
    if fact_uuid:
        with get_soil() as soil:
            conn = soil._get_connection()
            fact_row = conn.execute(
                "SELECT uuid, data, metadata, realized_at, canonical_at FROM item "
                "WHERE uuid IN (?, ?)",
                (uid.strip_prefix(fact_uuid), uid.add_soil_prefix(uid.strip_prefix(fact_uuid))),
            ).fetchone()
        if fact_row is not None:
            fact_data = json.loads(fact_row["data"]) if fact_row["data"] else {}
            source_fact = {
                "uuid": uid.add_soil_prefix(fact_row["uuid"]),
                "filename": fact_data.get("filename") or data.get("label"),
                "mime_type": fact_data.get("mime_type"),
                "size": fact_data.get("size"),
                "sha256": fact_data.get("sha256") or source.get("sha256"),
                "realized_at": fact_row["realized_at"],
                "canonical_at": fact_row["canonical_at"],
            }

    row = _artifact_row(entity)
    row.pop("_document_uuid", None)
    sup = entity.get("superseded_by")
    row["superseded"] = sup is not None
    row["superseded_by"] = uid.add_core_prefix(sup) if sup else None
    return jsonify({
        "artifact": {
            **row,
            "content": data.get("content") or "",
            "source": source,
            "classification": data.get("classification") or {},
        },
        "source_fact": source_fact,
        "document": _document_block(source.get("document_uuid")),
        "remediation": _remediation_requests(entity["uuid"]),
    })


def _document_block(doc_uuid: str | None) -> dict | None:
    """The linked Document fact for the detail view — liveness plus the
    engine/format context the provenance strip renders. A superseded
    Document means this artifact was derived from a stale version (the
    UI surfaces it; remediation mints the successor). A missing row
    (fixture artifacts, backfill race) reports live with no engine —
    the strip renders "File → Artifact" for those."""
    if not doc_uuid:
        return None
    plain = uid.strip_prefix(doc_uuid)
    with get_soil() as soil:
        row = soil._get_connection().execute(
            "SELECT uuid, data, metadata, superseded_by FROM item "
            "WHERE _type = 'Document' AND uuid IN (?, ?)",
            (plain, uid.add_soil_prefix(plain)),
        ).fetchone()
    if row is None:
        return {
            "uuid": uid.add_soil_prefix(plain),
            "live": True,
            "superseded_by": None,
            "engine": None,
            "format": None,
            "pages": None,
        }
    data = json.loads(row["data"]) if row["data"] else {}
    metadata = json.loads(row["metadata"]) if row["metadata"] else {}
    sup = row["superseded_by"]
    return {
        "uuid": uid.add_soil_prefix(row["uuid"]),
        "live": sup is None,
        "superseded_by": uid.add_soil_prefix(sup) if sup else None,
        "engine": metadata.get("engine"),
        "format": data.get("format"),
        "pages": data.get("pages"),
    }


def _remediation_requests(artifact_uuid: str) -> list[dict]:
    """The causation chain read-back for one artifact: each
    `Artifact —triggers→ Message` remediation request with its outcome
    Document(s) (`Document —result_of→ Message`). Completion state is
    the relation graph — a request with no outcome is still pending."""
    plain = uid.strip_prefix(artifact_uuid)
    requests: list[dict] = []
    with get_soil() as soil:
        conn = soil._get_connection()
        rels = conn.execute(
            "SELECT target, created_at FROM system_relation "
            "WHERE kind = 'triggers' AND source IN (?, ?) "
            "AND target_type = 'item' ORDER BY created_at DESC, rowid DESC",
            (plain, uid.add_core_prefix(plain)),
        ).fetchall()
        for rel in rels:
            t_plain = uid.strip_prefix(rel["target"])
            mrow = conn.execute(
                "SELECT uuid, data, metadata, realized_at FROM item "
                "WHERE _type = 'Message' AND uuid IN (?, ?)",
                (t_plain, uid.add_soil_prefix(t_plain)),
            ).fetchone()
            if mrow is None:
                continue
            mdata = json.loads(mrow["data"]) if mrow["data"] else {}
            mmeta = json.loads(mrow["metadata"]) if mrow["metadata"] else {}
            if mmeta.get("protocol") != REMEDIATION_PROTOCOL:
                continue
            try:
                body = json.loads(mdata.get("body")) if mdata.get("body") else {}
            except (TypeError, json.JSONDecodeError):
                body = {}
            outcomes: list[dict] = []
            out_rels = conn.execute(
                "SELECT source FROM system_relation "
                "WHERE kind = 'result_of' AND target IN (?, ?)",
                (t_plain, uid.add_soil_prefix(t_plain)),
            ).fetchall()
            for o in out_rels:
                o_plain = uid.strip_prefix(o["source"])
                drow = conn.execute(
                    "SELECT uuid, data, metadata, superseded_by FROM item "
                    "WHERE _type = 'Document' AND uuid IN (?, ?)",
                    (o_plain, uid.add_soil_prefix(o_plain)),
                ).fetchone()
                if drow is None:
                    continue
                ddata = json.loads(drow["data"]) if drow["data"] else {}
                dmeta = json.loads(drow["metadata"]) if drow["metadata"] else {}
                sup = drow["superseded_by"]
                outcomes.append({
                    "uuid": uid.add_soil_prefix(drow["uuid"]),
                    "engine": dmeta.get("engine") or "",
                    "format": ddata.get("format") or "",
                    "live": sup is None,
                    "superseded_by": uid.add_soil_prefix(sup) if sup else None,
                })
            requests.append({
                "uuid": uid.add_soil_prefix(mrow["uuid"]),
                "from": mmeta.get("from") or mdata.get("sender") or "",
                "lane": mmeta.get("lane") or "",
                "body": body,
                "reason": body.get("reason") or "",
                "engine": body.get("engine") or "",
                "outcomes": outcomes,
                "realized_at": mrow["realized_at"],
            })
    return requests


@artifacts_bp.get("/<uuid>/file")
def get_artifact_file(uuid: str):
    """The source document's bytes, from the content-addressed store.

    Serves the PDF exactly as ingested (sha256-verified at ingest; the
    path is resolved under the store root and never trusted verbatim).
    Explicit-UUID display: superseded artifacts are served too (the
    detail view's PDF pane needs them)."""
    _authenticate_jwt()
    entity = _load_artifact(uuid, allow_superseded=True)
    if entity is None:
        raise ResourceNotFound("Artifact not found", {"uuid": uuid})
    _gate(entity)

    fact_uuid = (entity["data"].get("source") or {}).get("file_uuid")
    if not fact_uuid:
        raise ResourceNotFound(
            "Artifact has no source fact", {"uuid": uid.add_core_prefix(entity["uuid"])}
        )
    with get_soil() as soil:
        fact_row = soil._get_connection().execute(
            "SELECT data FROM item WHERE uuid IN (?, ?)",
            (uid.strip_prefix(fact_uuid), uid.add_soil_prefix(uid.strip_prefix(fact_uuid))),
        ).fetchone()
    if fact_row is None:
        raise ResourceNotFound("Source fact not found", {"file_uuid": fact_uuid})

    fact_data = json.loads(fact_row["data"]) if fact_row["data"] else {}
    content_path = fact_data.get("content_path")
    if not content_path:
        raise ResourceNotFound(
            "Source fact carries no content_path",
            {"file_uuid": uid.add_soil_prefix(fact_uuid)},
        )

    root = _store_root().resolve()
    candidate = (root / content_path).resolve()
    if not candidate.is_relative_to(root):
        from system.exceptions import PermissionDenied

        raise PermissionDenied(
            "content_path escapes the attachment store",
            {"file_uuid": uid.add_soil_prefix(fact_uuid)},
        )
    if not candidate.is_file():
        raise ResourceNotFound(
            "Stored content missing", {"content_path": str(content_path)}
        )
    # The mime comes from agent-written fact JSON — allowlist the trial
    # contract (PDFs) and serve anything else as an opaque download, so a
    # tampered fact can never render inline on an api-origin response.
    mime = fact_data.get("mime_type")
    return send_file(
        candidate,
        mimetype=mime if mime == "application/pdf" else "application/octet-stream",
        conditional=True,
    )


@artifacts_bp.get("/<uuid>/spans")
def artifact_spans(uuid):
    """Fragment spans for the artifact's HEAD content version (§15.4/§15.5).

    The single-resolver read surface: every app resolves ^ids through this
    route — spans are canonical state (schema 20261130), chunked by the
    Artifact Handler and persisted by the bridge. status: `ok` (spans
    follow, ordered by document position) · `pending` (§15.6 step 4 — the
    producer was down at commit; the sweep fills it) · `none` (never
    chunked — pre-span artifact). Explicit-UUID display serves superseded
    artifacts (same ruling as the detail route).
    """
    _authenticate_jwt()
    entity = _load_artifact(uuid, allow_superseded=True)
    if entity is None:
        raise ResourceNotFound(
            "Artifact not found", {"uuid": uid.add_core_prefix(uid.strip_prefix(uuid))}
        )
    _gate(entity)

    content = entity["data"].get("content") or ""
    version = content_version_of(content)
    with get_core() as core:
        status = status_for(core._conn, entity["uuid"], version)
        spans = spans_for(core._conn, entity["uuid"], version) if status == "ok" else []
    return jsonify({
        "artifact_uuid": uid.add_core_prefix(entity["uuid"]),
        "content_version": version,
        "doc_class": entity["data"].get("doc_class") or "unknown",
        "status": status,
        "spans": spans,
    })


@artifacts_bp.post("/<uuid>/flag")
def flag_artifact(uuid: str):
    """Flag this artifact's recognition as bad — mint the remediation
    REQUEST (register 2026-11-29, operator rulings).

    The request is a `Message` fact (its OWN type, not a Note extension):
    data.body = JSON {action, artifact_uuid, document_uuid,
    file_uuid, engine, reason}, metadata.protocol/lane/from mark
    the convention + lane + requester, metadata.derived_from names the
    source File (SG-9 — the message inherits its scopes, falling
    back to the artifact's own). The artifact row itself is untouched
    (the request never rides artifact.data). The `triggers` relation is
    the causation edge — remediation is the kind's first user.

    The dispatcher (triage lane, timer tail over the change_log) routes
    the minted message to the GLM-OCR handler; a superseding Document
    answers with `result_of`. Re-flagging after an outcome mints a fresh
    request — no mutable status field exists on facts.

    Body: {reason: str required, engine: str optional (defaults to
    glm-ocr — the D7 recovery path; docling's knob-exhausted scan-table
    case)}. Returns 201 with the minted message + relation uuids.
    """
    _authenticate_jwt()
    entity = _load_artifact(uuid)
    if entity is None:
        raise ResourceNotFound(
            "Artifact not found",
            {"uuid": uid.add_core_prefix(uid.strip_prefix(uuid))},
        )
    _gate(entity)

    body_in = request.get_json(silent=True) or {}
    reason = (body_in.get("reason") or "").strip()
    if not reason:
        raise ValidationError(
            "reason is required — say what the extraction got wrong",
            {"reason": reason},
        )
    engine = (body_in.get("engine") or DEFAULT_REMEDIATION_ENGINE).strip()

    payload_body, msg_uuid, relation_uuid = _mint_remediation_request(
        entity, engine, reason
    )

    return jsonify({
        "message": {
            "uuid": msg_uuid,
            "lane": REMEDIATION_LANE,
            "protocol": REMEDIATION_PROTOCOL,
            "body": payload_body,
        },
        "relation_uuid": relation_uuid,
    }), 201


def _mint_remediation_request(entity: dict, engine: str,
                              reason: str) -> tuple[dict, str, str]:
    """Mint the remediation REQUEST for one artifact — the Message fact +
    its `triggers` causation edge. Shared by the flag route and the
    review endpoint (verdict=remediate).

    Returns (payload_body, message uuid prefixed, relation uuid prefixed).
    Raises ValidationError/ResourceNotFound for the degenerate shapes.
    """
    data = entity["data"]
    source = data.get("source") or {}
    file_uuid = source.get("file_uuid")
    document_uuid = source.get("document_uuid")
    if not file_uuid:
        raise ValidationError(
            "Artifact has no source file — nothing to re-extract "
            "(captured notes are not flaggable)",
            {"uuid": uid.add_core_prefix(entity["uuid"])},
        )

    actor = _jwt_actor()
    payload_body = {
        "action": "remediate",
        "artifact_uuid": uid.add_core_prefix(entity["uuid"]),
        "document_uuid": uid.add_soil_prefix(document_uuid) if document_uuid else None,
        "file_uuid": uid.add_soil_prefix(file_uuid),
        "engine": engine,
        "reason": reason,
    }
    metadata = {
        "protocol": REMEDIATION_PROTOCOL,
        "lane": REMEDIATION_LANE,
        "from": actor,
        # SG-9 marker: the source File's current labels are copied
        # below; an unlabeled source falls back to the artifact's own.
        "derived_from": file_uuid,
    }

    now = isodatetime.now()
    with get_soil() as soil:
        inherit_derived_scopes(metadata, soil)
        if not metadata.get("scopes"):
            artifact_scopes = [
                uid.strip_prefix(s) for s in data.get("scopes") or []
                if isinstance(s, str)
            ]
            if artifact_scopes:
                metadata["scopes"] = artifact_scopes
        msg_uuid = soil.create_fact(Fact(
            uuid=generate_soil_uuid(),
            _type="Message",
            realized_at=now,
            canonical_at=now,
            data={
                "label": f"Remediation request — {data.get('label') or 'artifact'}",
                "content_type": "application/json",
                "body": json.dumps(payload_body, ensure_ascii=False),
                "sender": actor,
            },
            metadata=metadata,
            integrity_hash=None,
            fidelity="full",
        ))
        relation_uuid = soil.create_relation(SystemRelation(
            uuid=generate_soil_uuid(),
            kind="triggers",
            source=entity["uuid"],  # entity uuid as stored
            source_type="entity",
            target=msg_uuid,
            target_type="item",
            created_at=current_day(),
        ))

    return payload_body, uid.add_soil_prefix(msg_uuid), uid.add_soil_prefix(relation_uuid)


@artifacts_bp.post("/<uuid>/review")
def review_artifact(uuid: str):
    """Record the identification verdict from triage review and clear the
    document from the review queue.

    verdict 'ok' — identification accepted; stamps
    `data.classification.review` = {verdict, reason?, by, at}.
    verdict 'remediate' — stamps the same and mints the remediation
    request (the identical Message the flag route mints); the dispatch
    lane executes D7 and the artifact re-derives from the superseding
    Document. Both stamps are the eval log: doc_class x verdict x
    remediation outcome feeds the autodetection rules.

    Body: {verdict: 'ok'|'remediate', reason?: str (required for
    remediate), engine?: str}. Returns the updated review block.
    """
    _authenticate_jwt()
    body_in = request.get_json(silent=True) or {}
    verdict = (body_in.get("verdict") or "").strip().lower()
    if verdict not in ("ok", "remediate"):
        raise ValidationError(
            "verdict must be 'ok' or 'remediate'",
            {"verdict": verdict},
        )
    reason = (body_in.get("reason") or "").strip()
    if verdict == "remediate" and not reason:
        raise ValidationError(
            "reason is required when remediating — say what the "
            "extraction got wrong",
            {"reason": reason},
        )
    engine = (body_in.get("engine") or DEFAULT_REMEDIATION_ENGINE).strip()

    entity = _load_artifact(uuid)
    if entity is None:
        raise ResourceNotFound(
            "Artifact not found",
            {"uuid": uid.add_core_prefix(uid.strip_prefix(uuid))},
        )
    _gate(entity)

    minted = None
    if verdict == "remediate":
        _payload, msg_uuid, _rel = _mint_remediation_request(entity, engine, reason)
        minted = {"message_uuid": msg_uuid}

    plain = uid.strip_prefix(uuid)
    with get_core() as core:
        row = core._conn.execute(
            "SELECT data FROM entity WHERE uuid IN (?, ?)",
            (plain, uid.add_core_prefix(plain)),
        ).fetchone()
        if row is None:
            raise ResourceNotFound(
                "Artifact not found", {"uuid": uid.add_core_prefix(plain)}
            )
        data = json.loads(row["data"]) if row["data"] else {}
        classification = data.get("classification") or {}
        classification["review"] = {
            "verdict": verdict,
            "reason": reason or None,
            "by": _jwt_actor(),
            "at": isodatetime.now(),
        }
        data["classification"] = classification
        core.entity.update_data(entity["uuid"], data)

    return jsonify({
        "uuid": uid.add_core_prefix(entity["uuid"]),
        "doc_class": data.get("doc_class") or "unknown",
        "review": classification["review"],
        "remediation": minted,
    })
