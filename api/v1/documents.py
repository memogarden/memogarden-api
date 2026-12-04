"""Document read surface — the engine-generated facts behind Artifacts.

The remediation-loop read half (design register 2026-11-29, the Document
ontology ruling): `Document` facts are GENERATED engine output (Docling
today, a remediation engine later) whose bytes live in the content-
addressed store; the fact is the hash-bound record. This surface exposes
them read-only — list/detail/payload — mirroring the artifact surface
(api/v1/artifacts.py, the pattern this file follows wholesale): JWT-only,
§4.5-gated via scope_access, store bytes served through the resolved-path
containment guard. There is NO write surface: Documents are superseded by
engines, never typed into (operator ruling — remediation mints a
superseding Document; the request itself is a Message fact minted by the
artifact flag route, api/v1/artifacts.py POST /<uuid>/flag).
"""

import json
import logging
import os
from pathlib import Path

from flask import Blueprint, jsonify, request, send_file

from system.core import get_core
from system.exceptions import PermissionDenied, ResourceNotFound, ValidationError
from system.soil import get_soil
from utils import uid

from .artifacts import REMEDIATION_PROTOCOL
from ..middleware.decorators import _authenticate_jwt
from ..middleware.scope_access import (
    active_scope_for,
    enforcement_enabled,
    filter_visible,
    item_visible,
    public_scope_uuids,
    requester_has_all_scopes,
    row_labels,
)

logger = logging.getLogger(__name__)

documents_bp = Blueprint("documents", __name__, url_prefix="/documents")

_OFFSET_CAP = 100_000
_LIST_LIMIT_CAP = 500
_CHAIN_CAP = 50  # supersession-walk depth guard (cycles / runaway chains)

_DEFAULT_STORE = "~/.local/share/memogarden/attachments"


def _store_root() -> Path:
    """The content-addressed AttachmentStore root (same resolution the
    docling ingest + the artifact /file endpoint use)."""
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


def _load_document_row(conn, uuid: str):
    """One Document fact row (uuid/data/metadata/supersession), or None.

    Accepts bare or prefixed references — queries the as-given form plus
    its normalized twin, because item.uuid stores the PREFIXED form in
    prod while older rows/tests may use plain (the two-path reality).
    """
    plain = uid.strip_prefix(uuid)
    return conn.execute(
        "SELECT uuid, data, metadata, superseded_by, realized_at, canonical_at "
        "FROM item WHERE _type = 'Document' AND uuid IN (?, ?)",
        (plain, uid.add_soil_prefix(plain)),
    ).fetchone()


def _document_row_payload(row) -> dict:
    """Response shape for one Document fact row (no payload bytes — the
    store serves those via /payload, keeping multi-MB engine JSON out of
    list/detail responses)."""
    data = json.loads(row["data"]) if row["data"] else {}
    metadata = json.loads(row["metadata"]) if row["metadata"] else {}
    sup = row["superseded_by"]
    return {
        "uuid": uid.add_soil_prefix(row["uuid"]),
        "label": data.get("label") or "",
        "format": data.get("format") or "",
        "engine": metadata.get("engine") or "",
        "engine_version": metadata.get("engine_version") or "",
        "content_type": data.get("content_type") or "",
        "pages": data.get("pages"),
        "size": data.get("size"),
        "sha256": data.get("sha256"),
        "derived_from": uid.add_soil_prefix(metadata.get("derived_from"))
        if metadata.get("derived_from") else None,
        # SG-9 scope labels (facts carry them in metadata.scopes) — shown
        # in artilab's document listing (operator, 2026-12-04)
        "scopes": metadata.get("scopes") or [],
        "live": sup is None,
        "superseded_by": uid.add_soil_prefix(sup) if sup else None,
        "realized_at": row["realized_at"],
        "canonical_at": row["canonical_at"],
    }


def _visible(row) -> bool:
    """The §4.5 predicate for one document row, flag- and sovereignty-
    guarded (same shape as artifacts._visible — labels live on
    metadata.scopes for facts)."""
    if not enforcement_enabled() or requester_has_all_scopes():
        return True
    return item_visible(
        row_labels(row["metadata"]),
        active_scope_for(_jwt_actor()),
        public_scope_uuids(),
    )


def _gate(row) -> None:
    """Raise when the §4.5 predicate denies one document."""
    if not _visible(row):
        raise PermissionDenied(
            "Document not visible from your current scope (RFC-011 §4.5)",
            {"uuid": uid.add_soil_prefix(row["uuid"]), "code": "scope_read_denied"},
        )


def _jwt_actor() -> str:
    from flask import g

    return getattr(g, "actor", "") or ""


def _relation_targets(conn, kind: str, direction: str, uuid: str) -> list[str]:
    """Endpoint uuids of relations touching `uuid` along `kind`.

    direction='outbound': source=uuid → returns targets. direction=
    'inbound': target=uuid → returns sources. Matches both uuid forms
    for each endpoint (entities store plain/prefixed historically; items
    store prefixed in prod) and requires the far endpoint to be an item,
    so a uuid collision between planes can't cross-wire the chain.
    """
    plain = uid.strip_prefix(uuid)
    forms = (plain, uid.add_soil_prefix(plain))
    if direction == "outbound":
        rows = conn.execute(
            f"SELECT target FROM system_relation WHERE kind = ? "
            f"AND source IN (?, ?) AND target_type = 'item'",
            (kind, *forms),
        ).fetchall()
    else:
        rows = conn.execute(
            f"SELECT source FROM system_relation WHERE kind = ? "
            f"AND target IN (?, ?) AND source_type = 'item'",
            (kind, *forms),
        ).fetchall()
    return [r[0] for r in rows]


def _document_summaries(conn, uuids: list[str]) -> list[dict]:
    """Lean {uuid, label, engine, format, live, superseded_by} blocks for
    chain members and remediation outcomes (payloads via /payload)."""
    out: list[dict] = []
    seen = set()
    for u in uuids:
        plain = uid.strip_prefix(u)
        if plain in seen:
            continue
        seen.add(plain)
        row = _load_document_row(conn, u)
        if row is None:
            continue
        data = json.loads(row["data"]) if row["data"] else {}
        metadata = json.loads(row["metadata"]) if row["metadata"] else {}
        sup = row["superseded_by"]
        out.append({
            "uuid": uid.add_soil_prefix(row["uuid"]),
            "label": data.get("label") or "",
            "engine": metadata.get("engine") or "",
            "format": data.get("format") or
                      ("docling_document" if metadata.get("engine") == "docling" else ""),
            "live": sup is None,
            "superseded_by": uid.add_soil_prefix(sup) if sup else None,
        })
    return out


def _message_summary(row) -> dict:
    """The remediation-request Message fact, response shape."""
    data = json.loads(row["data"]) if row["data"] else {}
    metadata = json.loads(row["metadata"]) if row["metadata"] else {}
    try:
        body = json.loads(data.get("body")) if data.get("body") else {}
    except (TypeError, json.JSONDecodeError):
        body = {}
    return {
        "uuid": uid.add_soil_prefix(row["uuid"]),
        "from": metadata.get("from") or data.get("sender") or "",
        "lane": metadata.get("lane") or "",
        "protocol": metadata.get("protocol") or "",
        "body": body,
        "realized_at": row["realized_at"],
    }


@documents_bp.get("")
def list_documents():
    """List Document facts, newest first.

    ?engine= exact engine filter · ?derived_from= the source File's
    uuid · ?live=true|false|all (default all) · ?limit/?offset page.
    Visibility runs the §4.5 predicate post-fetch (SG-10) — the total
    reflects the fetched window when filtering hides rows (the same
    trade-off handle_query documents). Superseded rows carry their own
    labels for the gate (they were labeled at creation; the §6(1) live-
    successor refinement is a relabel edge the remediation corpus
    doesn't hit — documents are never relabeled by design).
    """
    _authenticate_jwt()
    limit = _int_arg("limit", 50, _LIST_LIMIT_CAP)
    offset = _int_arg("offset", 0, _OFFSET_CAP)
    engine = (request.args.get("engine") or "").strip()
    derived_from = (request.args.get("derived_from") or "").strip()
    live = (request.args.get("live") or "").strip().lower()
    if live not in ("", "true", "false", "all"):
        raise ValidationError(
            "live must be true, false, or all",
            {"live": live},
        )

    where = ["_type = 'Document'"]
    params: list = []
    if engine:
        where.append("json_extract(metadata, '$.engine') = ?")
        params.append(engine)
    if derived_from:
        plain = uid.strip_prefix(derived_from)
        where.append("json_extract(metadata, '$.derived_from') IN (?, ?)")
        params.extend([plain, uid.add_soil_prefix(plain)])
    if live in ("true", "false"):
        where.append("superseded_by IS NULL" if live == "true" else "superseded_by IS NOT NULL")

    clause = " AND ".join(where)
    with get_soil() as soil:
        conn = soil._get_connection()
        total = conn.execute(
            f"SELECT COUNT(*) FROM item WHERE {clause}", params
        ).fetchone()[0]
        rows = conn.execute(
            f"SELECT uuid, data, metadata, superseded_by, realized_at, canonical_at "
            f"FROM item WHERE {clause} "
            f"ORDER BY realized_at DESC, uuid DESC LIMIT ? OFFSET ?",
            [*params, limit, offset],
        ).fetchall()

    rows = filter_visible(rows, _jwt_actor(), lambda r: row_labels(r["metadata"]))
    return jsonify({
        "documents": [_document_row_payload(r) for r in rows],
        "total": total,
        "offset": offset,
        "limit": limit,
    })


@documents_bp.get("/<uuid>")
def get_document(uuid: str):
    """One document: full record, supersession chain, derived artifacts,
    and the remediation request(s) it is the outcome of."""
    _authenticate_jwt()
    with get_soil() as soil:
        conn = soil._get_connection()
        row = _load_document_row(conn, uuid)
        if row is None:
            raise ResourceNotFound("Document not found", {"uuid": uid.add_soil_prefix(uuid)})
        _gate(row)

        u = row["uuid"]
        # Supersession chain: successors forward (follow superseded_by),
        # predecessors backward (rows pointing at this uuid).
        successors: list[str] = []
        cur = row["superseded_by"]
        seen = {uid.strip_prefix(u)}
        while cur and len(successors) < _CHAIN_CAP:
            successors.append(cur)
            nxt = _load_document_row(conn, cur)
            if nxt is None:
                break
            key = uid.strip_prefix(nxt["uuid"])
            if key in seen:
                break  # cycle — stop walking, report what we hold
            seen.add(key)
            cur = nxt["superseded_by"]
        predecessors = conn.execute(
            "SELECT uuid FROM item WHERE _type = 'Document' AND superseded_by IN (?, ?) "
            "ORDER BY realized_at, uuid",
            (uid.strip_prefix(u), uid.add_soil_prefix(u)),
        ).fetchall()
        chain = _document_summaries(
            conn, [r["uuid"] for r in predecessors] + [u] + successors
        )

        # Artifacts derived from this document (labels only). The stored
        # source.document_uuid is a SOIL uuid (prefixed in prod) — match
        # its plain + soil forms, never core_-prefixed.
        plain = uid.strip_prefix(u)
        with get_core() as core:
            derived = core._conn.execute(
                "SELECT uuid, data FROM entity WHERE type = 'Artifact' "
                "AND superseded_by IS NULL "
                "AND json_extract(data, '$.source.document_uuid') IN (?, ?)",
                (plain, uid.add_soil_prefix(plain)),
            ).fetchall()
        derived_rows = []
        for d in derived:
            ddata = json.loads(d["data"]) if d["data"] else {}
            derived_rows.append({
                "uuid": uid.add_core_prefix(d["uuid"]),
                "label": ddata.get("label") or "",
                "doc_class": ddata.get("doc_class") or "unknown",
            })

        # The remediation request(s) this document is the outcome of
        # (Document —result_of→ Message). Only remediation-protocol
        # messages surface — a plain conversation Message linked by
        # result_of is not a request.
        msg_uuids = _relation_targets(conn, "result_of", "outbound", u)
        requests = []
        for m in msg_uuids:
            mrow = conn.execute(
                "SELECT uuid, data, metadata, realized_at FROM item "
                "WHERE _type = 'Message' AND uuid IN (?, ?)",
                (uid.strip_prefix(m), uid.add_soil_prefix(uid.strip_prefix(m))),
            ).fetchone()
            if mrow is None:
                continue
            mmeta = json.loads(mrow["metadata"]) if mrow["metadata"] else {}
            if mmeta.get("protocol") != REMEDIATION_PROTOCOL:
                continue
            requests.append(_message_summary(mrow))

        source_file = _source_file_block(
            conn, json.loads(row["metadata"] or "{}").get("derived_from")
        )

    return jsonify({
        "document": _document_row_payload(row),
        "chain": chain,
        "derived_artifacts": derived_rows,
        "requests": requests,
        "source_file": source_file,
    })


def _source_file_block(conn, fact_uuid: str | None) -> dict | None:
    """The File fact a Document was derived from — the original file
    the engine read (the document view's 'original file' link). None when
    the reference is unset or dangles (the UI falls back to the bare
    derived_from uuid)."""
    if not fact_uuid:
        return None
    plain = uid.strip_prefix(fact_uuid)
    row = conn.execute(
        "SELECT uuid, data, realized_at FROM item "
        "WHERE _type = 'File' AND uuid IN (?, ?)",
        (plain, uid.add_soil_prefix(plain)),
    ).fetchone()
    if row is None:
        return None
    data = json.loads(row["data"]) if row["data"] else {}
    return {
        "uuid": uid.add_soil_prefix(row["uuid"]),
        "filename": data.get("filename"),
        "size": data.get("size"),
        "mime_type": data.get("mime_type"),
        "realized_at": row["realized_at"],
    }


def _serve_store_path(content_path: str, mimetype: str, ctx_uuid: str):
    """Send one store-relative content_path — resolved under the store
    root and never trusted verbatim (the containment guard the payload
    and artifact /file routes apply)."""
    root = _store_root().resolve()
    candidate = (root / content_path).resolve()
    if not candidate.is_relative_to(root):
        raise PermissionDenied(
            "content_path escapes the attachment store",
            {"uuid": uid.add_soil_prefix(ctx_uuid)},
        )
    if not candidate.is_file():
        raise ResourceNotFound(
            "Stored content missing", {"content_path": str(content_path)}
        )
    return send_file(candidate, mimetype=mimetype, conditional=True)


@documents_bp.get("/<uuid>/payload")
def get_document_payload(uuid: str):
    """The engine payload's bytes from the content-addressed store.

    Serves the JSON exactly as the engine wrote it (sha256-bound; the
    path is resolved under the store root and never trusted verbatim —
    the same guard the artifact /file endpoint applies).
    """
    _authenticate_jwt()
    with get_soil() as soil:
        conn = soil._get_connection()
        row = _load_document_row(conn, uuid)
        if row is None:
            raise ResourceNotFound("Document not found", {"uuid": uid.add_soil_prefix(uuid)})
        _gate(row)

    data = json.loads(row["data"]) if row["data"] else {}
    content_path = data.get("content_path")
    if not content_path:
        raise ResourceNotFound(
            "Document carries no content_path",
            {"uuid": uid.add_soil_prefix(row["uuid"])},
        )
    return _serve_store_path(content_path, "application/json", row["uuid"])


@documents_bp.get("/<uuid>/file")
def get_document_file(uuid: str):
    """The ORIGINAL file's bytes — the derived_from File's store
    content (the document view's 'Open original file' link). Inline only
    for the PDF allowlist, anything else opaque (a tampered fact cannot
    render inline on an api-origin response — the artifact /file rule)."""
    _authenticate_jwt()
    with get_soil() as soil:
        conn = soil._get_connection()
        row = _load_document_row(conn, uuid)
        if row is None:
            raise ResourceNotFound("Document not found", {"uuid": uid.add_soil_prefix(uuid)})
        _gate(row)
        metadata = json.loads(row["metadata"]) if row["metadata"] else {}
        plain = uid.strip_prefix(metadata.get("derived_from") or "")
        fact_row = None
        if plain:
            fact_row = conn.execute(
                "SELECT data FROM item WHERE _type = 'File' AND uuid IN (?, ?)",
                (plain, uid.add_soil_prefix(plain)),
            ).fetchone()
    if fact_row is None:
        raise ResourceNotFound(
            "Document has no source file",
            {"uuid": uid.add_soil_prefix(row["uuid"])},
        )

    fact_data = json.loads(fact_row["data"]) if fact_row["data"] else {}
    content_path = fact_data.get("content_path")
    if not content_path:
        raise ResourceNotFound(
            "Source file carries no content_path",
            {"uuid": uid.add_soil_prefix(row["uuid"])},
        )
    mime = fact_data.get("mime_type")
    return _serve_store_path(
        content_path,
        mime if mime == "application/pdf" else "application/octet-stream",
        row["uuid"],
    )
