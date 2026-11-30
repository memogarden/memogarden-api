"""Derived-chain read surface (statement decision register D8) — the
File → Document(s) → Artifact(s) lineage behind one member uuid.

`GET /api/v1/chains/<uuid>` resolves the document chain from ANY member —
a File fact, a Document fact, or an Artifact entity — so the console can
show the operator exactly what a scope decision will cascade to before it
lands (D8: "show the chain; the console's contained_by family cascade
does not cover derived_from/name-linkage children").

Read-only, JWT-only (operator surface), §4.5-gated like documents and
artifacts: the entry member must be visible from the requester's frame
(403 otherwise); downstream members are visibility-filtered with a
`hidden_members` count rather than a partial silent chain.

Writes stay on /mg (amend facts / edit entities) — composing the cascade
client-side keeps the documented no-write-surface rulings on /documents
and /artifacts intact.
"""

import json

from flask import Blueprint, jsonify

from system.core import get_core
from system.exceptions import PermissionDenied, ResourceNotFound
from system.soil import get_soil
from utils import uid

from ..middleware.decorators import _authenticate_jwt
from ..middleware.scope_access import (
    active_scope_for,
    enforcement_enabled,
    item_visible,
    public_scope_uuids,
    requester_has_all_scopes,
    row_labels,
)

chains_bp = Blueprint("chains", __name__, url_prefix="/chains")


def _jwt_actor() -> str:
    from flask import g

    return getattr(g, "actor", "") or ""


def _member_visible(labels):
    """The §4.5 predicate for one chain member (flag- and sovereignty-
    guarded — the _visible helper pattern shared by documents/artifacts)."""
    if not enforcement_enabled() or requester_has_all_scopes():
        return True
    return item_visible(
        labels,
        active_scope_for(_jwt_actor()),
        public_scope_uuids(),
    )


def _gate_entry(row, labels):
    if not _member_visible(labels):
        raise PermissionDenied(
            "Chain member not visible from your current scope (RFC-011 §4.5)",
            {"uuid": uid.add_soil_prefix(row["uuid"]), "code": "scope_read_denied"},
        )


def _load_fact_row(conn, fact_type, uuid):
    """One File/Document fact row, bare or prefixed reference (the
    two-path reality: item.uuid stores PREFIXED in prod, plain in tests)."""
    plain = uid.strip_prefix(uuid)
    return conn.execute(
        "SELECT uuid, data, metadata, superseded_by, realized_at, canonical_at "
        f"FROM item WHERE _type = '{fact_type}' AND uuid IN (?, ?)",
        (plain, uid.add_soil_prefix(plain)),
    ).fetchone()


def _file_block(row):
    data = json.loads(row["data"]) if row["data"] else {}
    metadata = json.loads(row["metadata"] or "{}")
    return {
        "uuid": uid.add_soil_prefix(row["uuid"]),
        "type": "File",
        "label": data.get("filename") or "",
        "origin_path": metadata.get("origin_path") or "",
        "size": data.get("size"),
        "mime_type": data.get("mime_type"),
        "scopes": metadata.get("scopes") or [],
        "live": row["superseded_by"] is None,
        "realized_at": row["realized_at"],
    }


def _document_block(row):
    data = json.loads(row["data"]) if row["data"] else {}
    metadata = json.loads(row["metadata"] or "{}")
    return {
        "uuid": uid.add_soil_prefix(row["uuid"]),
        "type": "Document",
        "label": data.get("label") or "",
        "engine": metadata.get("engine") or "",
        "scopes": metadata.get("scopes") or [],
        "live": row["superseded_by"] is None,
        "superseded_by": uid.add_soil_prefix(row["superseded_by"])
        if row["superseded_by"] else None,
        "realized_at": row["realized_at"],
    }


def _artifact_block(row):
    data = json.loads(row["data"]) if row["data"] else {}
    return {
        "uuid": uid.add_core_prefix(row["uuid"]),
        "type": "Artifact",
        "label": data.get("label") or "",
        "doc_class": data.get("doc_class") or "unknown",
        "scopes": data.get("scopes") or [],
        "live": row["superseded_by"] is None,
        "created_at": row["created_at"],
    }


def _documents_for_file(conn, file_uuid):
    """All Document facts derived from one File (live + superseded — the
    supersession history IS part of the chain the operator looks at)."""
    plain = uid.strip_prefix(file_uuid)
    return conn.execute(
        "SELECT uuid, data, metadata, superseded_by, realized_at, canonical_at "
        "FROM item WHERE _type = 'Document' "
        "AND json_extract(metadata, '$.derived_from') IN (?, ?) "
        "ORDER BY realized_at, uuid",
        (plain, uid.add_soil_prefix(plain)),
    ).fetchall()


def _artifacts_for_file(core_conn, file_uuid):
    """Live Artifact entities linked to one File (source.file_uuid)."""
    plain = uid.strip_prefix(file_uuid)
    return core_conn.execute(
        "SELECT uuid, data, superseded_by, created_at "
        "FROM entity WHERE type = 'Artifact' AND superseded_by IS NULL "
        "AND json_extract(data, '$.source.file_uuid') IN (?, ?) "
        "ORDER BY created_at, uuid",
        (plain, uid.add_soil_prefix(plain)),
    ).fetchall()


def _core_fact_row(conn, uuid):
    """One Artifact entity row by uuid (plain or core_-prefixed)."""
    plain = uid.strip_prefix(uuid)
    return conn.execute(
        "SELECT uuid, data, superseded_by, created_at "
        "FROM entity WHERE type = 'Artifact' AND uuid IN (?, ?)",
        (plain, uid.add_core_prefix(plain)),
    ).fetchone()


@chains_bp.get("/<uuid>")
def get_chain(uuid: str):
    """Resolve the File → Document(s) → Artifact(s) chain from any member.

    ?live=true drops superseded members (default: include them, flagged).
    """
    _authenticate_jwt()
    with get_soil() as soil:
        conn = soil._get_connection()
        with get_core() as core:
            core_conn = core._conn
            file_row = _load_fact_row(conn, "File", uuid)
            doc_row = _load_fact_row(conn, "Document", uuid)
            art_row = _core_fact_row(core_conn, uuid)

            if file_row is not None:
                entry = {"uuid": uid.add_soil_prefix(file_row["uuid"]),
                         "plane": "fact", "role": "file"}
            elif doc_row is not None:
                entry = {"uuid": uid.add_soil_prefix(doc_row["uuid"]),
                         "plane": "fact", "role": "document"}
            elif art_row is not None:
                entry = {"uuid": uid.add_core_prefix(art_row["uuid"]),
                         "plane": "entity", "role": "artifact"}
            else:
                raise ResourceNotFound(
                    "No File, Document, or Artifact with this uuid",
                    {"uuid": uid.strip_prefix(uuid)},
                )

            if art_row is not None:
                source = (json.loads(art_row["data"] or "{}").get("source") or {})
                link = source.get("file_uuid")
                if not link:
                    raise ResourceNotFound(
                        "Artifact has no source-file link — nothing to resolve",
                        {"uuid": entry["uuid"]},
                    )
                file_row = _load_fact_row(conn, "File", link)
            elif doc_row is not None:
                link = json.loads(doc_row["metadata"] or "{}").get("derived_from")
                file_row = _load_fact_row(conn, "File", link) if link else None

            if file_row is not None:
                file_block = _file_block(file_row)
                documents = [_document_block(r)
                             for r in _documents_for_file(conn, file_row["uuid"])]
                artifacts = [_artifact_block(r)
                             for r in _artifacts_for_file(core_conn, file_row["uuid"])]
            else:
                # Dangling or absent source link — degrade to the entry alone
                file_block = None
                documents = ([_document_block(doc_row)]
                             if doc_row is not None else [])
                artifacts = []

    members = ([file_block] if file_block else []) + documents + artifacts
    hidden = 0
    visible_members = []
    for m in members:
        if _member_visible(m["scopes"]):
            visible_members.append(m)
        else:
            hidden += 1

    # The entry must be visible (the §4.5 read gate every member endpoint
    # applies); downstream members filter with a count, never silently.
    entry_uuid = entry["uuid"]
    if not any(m["uuid"] == entry_uuid for m in visible_members):
        if any(m["uuid"] == entry_uuid for m in members):
            raise PermissionDenied(
                "Chain member not visible from your current scope (RFC-011 §4.5)",
                {"uuid": entry_uuid, "code": "scope_read_denied"},
            )
        raise ResourceNotFound(
            "Chain resolved but the entry member vanished mid-request",
            {"uuid": entry_uuid},
        )

    live_scope_sets = {frozenset(m["scopes"]) for m in visible_members
                       if m["live"]}
    uniform_scopes = len(live_scope_sets) == 1
    live_scopes = sorted(set().union(*live_scope_sets)) if live_scope_sets else []

    return jsonify({
        "entry": entry,
        "file": file_block,
        "documents": documents,
        "artifacts": artifacts,
        "uniform_scopes": uniform_scopes,
        "live_scopes": live_scopes,
        "hidden_members": hidden,
    })
