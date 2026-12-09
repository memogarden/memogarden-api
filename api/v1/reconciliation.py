"""Operator console reconciliation reads (RFC-015 §3.3 pattern).

Reads backing the console's Reconciliation screen: statement artifacts
with their row-coverage rollup, and one artifact's rows with their full
link state. Both are JWT-only — they render the sovereign operator's
verification view of the agent-auto-linked rows (match_method
'candidate') and the disposition state of the rest.

The writes do NOT live here: every row action goes through the /mg
reconciliation verbs (reconcile / unreconcile / stmt.explain /
stmt.unexplain) with the operator JWT, exactly like the console's other
actions — this blueprint is reads only.

- GET /api/v1/reconciliation        — statement artifacts + coverage
  (?limit/?offset page; sorted open-rows desc then period desc)
- GET /api/v1/reconciliation/<uuid> — one artifact's rows with links
  (tx description/date/match_method), explanations (note text), open
  rows marked, and superseded rows annotated (`superseded_by` — row
  supersession, operator ruling 2026-12-09); the screen layers ONE
  match.candidates call on top for the open rows' proposals.
"""

import json
import logging
from contextlib import contextmanager

from flask import Blueprint, jsonify, request

from system.core import get_core
from system.exceptions import ValidationError
from system.soil import get_soil
from utils import uid

from ..artifact_spans import content_version_of
from ..handlers.reconcile import (
    EXPLAIN_KIND,
    RECONCILE_KIND,
    SUPERSEDED_BY_KIND,
    _load_artifact_with_tables,
    _stmt_row_target,
)
from ..middleware.decorators import _authenticate_jwt

logger = logging.getLogger(__name__)

reconciliation_bp = Blueprint("reconciliation", __name__)

# List-page bounds (the artifacts list's caps pattern).
_LIST_LIMIT_CAP = 200
_OFFSET_CAP = 10000


def _loads(value):
    if isinstance(value, str):
        return json.loads(value)
    return value


def _int_arg(name: str, default: int, cap: int) -> int:
    raw = (request.args.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ValidationError(
            f"{name} must be an integer",
            {"arg": name},
        ) from None
    return max(0, min(value, cap))


@contextmanager
def _core_conn():
    """An open core connection (single-read convenience)."""
    with get_core() as core:
        yield core._conn


def _statement_row_edges():
    """All statement-row edges of the three row-level relation kinds.

    Returns (links, explained, superseded):
    - links: {artifact_plain: {row_target: [edge dicts]}} — each edge
      dict carries `source` (tx uuid) and `metadata` (match_method...);
    - explained: {artifact_plain: {row_target: note_uuid}};
    - superseded: {artifact_plain: {row_addr: superseding_addr}} —
      `superseded_by` edges are keyed by their SOURCE (the superseded
      row's stmt_row address — the only kind that SOURCES rows); the
      value is the authoritative (superseding) row's address.
    """
    with get_soil() as soil:
        rel_rows = (
            soil._get_connection()
            .execute(
                "SELECT kind, source, target, metadata FROM system_relation "
                "WHERE kind IN (?, ?, ?)",
                (RECONCILE_KIND, EXPLAIN_KIND, SUPERSEDED_BY_KIND),
            )
            .fetchall()
        )

    links: dict = {}
    explained: dict = {}
    superseded: dict = {}
    for rel in rel_rows:
        if rel["kind"] == SUPERSEDED_BY_KIND:
            if not rel["source"].startswith("stmt_row:"):
                continue
            artifact_plain = rel["source"].split("#", 1)[0][
                len("stmt_row:") :
            ]
            superseded.setdefault(artifact_plain, {})[rel["source"]] = rel[
                "target"
            ]
            continue
        target = rel["target"]
        if not target.startswith("stmt_row:"):
            continue
        artifact_plain = target.split("#", 1)[0][len("stmt_row:") :]
        if rel["kind"] == EXPLAIN_KIND:
            explained.setdefault(artifact_plain, {})[target] = rel["source"]
        else:
            meta = _loads(rel["metadata"]) if rel["metadata"] else {}
            links.setdefault(artifact_plain, {}).setdefault(target, []).append(
                {
                    "source": rel["source"],
                    "metadata": meta or {},
                }
            )
    return links, explained, superseded


def _coverage(artifact_plain, tables, links_by_target, explained_targets, superseded_sources=()):
    """(total, linked, explained, open, candidate_rows, manual_rows, superseded).

    A row is linked when ≥ 1 reconciled_by edge points at it, explained
    when an explained_by edge does (explained ≠ linked — operator
    ruling 2026-12-09), open when neither, superseded when a
    superseded_by relation sources it (row-level supersession, operator
    ruling 2026-12-09: the superseded row counts only as superseded —
    stale links/explanations from the dead manifest row don't count).
    The match_method breakdown counts LINKED rows: a row with any
    'candidate' edge counts there, otherwise 'manual'.
    """
    total = 0
    linked = 0
    explained = 0
    candidate_rows = 0
    manual_rows = 0
    superseded = 0
    for table in tables:
        for row in table.get("rows") or []:
            total += 1
            target = _stmt_row_target(artifact_plain, table.get("table_fp"), row.get("row_key"))
            if target in superseded_sources:
                superseded += 1
                continue
            edges = links_by_target.get(target)
            if edges:
                linked += 1
                if any(e["metadata"].get("match_method") == "candidate" for e in edges):
                    candidate_rows += 1
                else:
                    manual_rows += 1
            elif target in explained_targets:
                explained += 1
    open_rows = total - linked - explained - superseded
    return total, linked, explained, open_rows, candidate_rows, manual_rows, superseded


@reconciliation_bp.get("/reconciliation")
def reconciliation_list():
    """Statement artifacts with reconciliation coverage (console list).

    Every live Artifact with doc_class 'statement' AND extracted tables,
    one row per artifact: label/institution/period plus coverage
    (linked/explained/superseded/open of total rows) and the
    match_method breakdown of the linked rows (n candidate / n manual —
    the agent-auto-linked rows surface here for verification).
    Superseded rows (row-level `superseded_by`, operator ruling
    2026-12-09) count only in `superseded_rows` — the open-count work
    queue excludes them. Sorted open-rows desc (the work queue first),
    then period desc (missing period last).
    ?limit/?offset page (default 50, cap 200).
    """
    _authenticate_jwt()

    limit = _int_arg("limit", 50, _LIST_LIMIT_CAP) or 1
    offset = _int_arg("offset", 0, _OFFSET_CAP)

    links_by_artifact, explained_by_artifact, superseded_by_artifact = (
        _statement_row_edges()
    )

    with _core_conn() as conn:
        rows = conn.execute(
            """SELECT uuid, data, updated_at FROM entity
               WHERE type = 'Artifact' AND superseded_by IS NULL
                 AND json_extract(data, '$.doc_class') = 'statement'
                 AND json_array_length(data, '$.tables') > 0""",
        ).fetchall()

    statements = []
    for row in rows:
        plain = uid.strip_prefix(row["uuid"])
        data = _loads(row["data"]) or {}
        tables = data.get("tables") or []
        links_by_target = links_by_artifact.get(plain, {})
        explained_targets = explained_by_artifact.get(plain, {})
        superseded_sources = superseded_by_artifact.get(plain, {})
        (total, linked, explained_n, open_rows, candidate_rows, manual_rows, superseded_n) = _coverage(
            plain, tables, links_by_target, explained_targets, superseded_sources
        )
        classification = data.get("classification") or {}
        statements.append(
            {
                "uuid": uid.add_core_prefix(plain),
                "label": data.get("label") or "",
                "institution": classification.get("institution"),
                "period": classification.get("period"),
                "total_rows": total,
                "linked_rows": linked,
                "explained_rows": explained_n,
                "superseded_rows": superseded_n,
                "open_rows": open_rows,
                "candidate_rows": candidate_rows,
                "manual_rows": manual_rows,
                "updated_at": row["updated_at"],
            }
        )

    # Work queue first: most open rows, then newest period (a missing
    # period sorts last within its open count).
    statements.sort(
        key=lambda s: (s["open_rows"], s["period"] or ""),
        reverse=True,
    )
    total = len(statements)
    page = statements[offset : offset + limit]
    return jsonify(
        {
            "statements": page,
            "total": total,
            "offset": offset,
            "limit": limit,
        }
    )


@reconciliation_bp.get("/reconciliation/<uuid>")
def reconciliation_detail(uuid: str):
    """One statement artifact's rows with their full link state.

    Per row: date/amount/meaning/desc plus
    - `links`: [{tx, description, transaction_date, match_method}]
      from the reconciled_by edges (match_method is the candidate/manual
      badge — the verification queue filters on it client-side),
    - `explanation`: {note, text} from the explained_by edge's Note
      entity, when present,
    - `state`: 'linked' | 'explained' | 'open' | 'superseded' (linked
      wins when a row carries both; a superseded row wins over all —
      row-level `superseded_by`, operator ruling 2026-12-09: it counts
      only as superseded and is excluded from the open-work queue),
    - when superseded: `superseded: true` + `superseded_by` (the
      authoritative row's full stmt_row address) for the dimmed
      annotation rendering.

    The candidates for open rows are NOT resolved here — the screen
    makes ONE match.candidates /mg call per detail view and merges by
    (table_fp, row_key) client-side.
    """
    _authenticate_jwt()

    artifact, tables = _load_artifact_with_tables(uuid)
    artifact_plain = uid.strip_prefix(artifact["uuid"])
    data = artifact.get("data") or {}
    classification = data.get("classification") or {}

    links_by_artifact, explained_by_artifact, superseded_by_artifact = (
        _statement_row_edges()
    )
    links_by_target = links_by_artifact.get(artifact_plain, {})
    explained_by_target = explained_by_artifact.get(artifact_plain, {})
    superseded_by_source = superseded_by_artifact.get(artifact_plain, {})

    # Batch-resolve every edge endpoint (tx entities + Note entities —
    # both core entities) in one query.
    endpoint_plain = sorted(
        {uid.strip_prefix(edge["source"]) for edges in links_by_target.values() for edge in edges}
        | {uid.strip_prefix(src) for src in explained_by_target.values()}
    )
    entities: dict[str, dict] = {}
    if endpoint_plain:
        ph = ", ".join("?" for _ in endpoint_plain)
        with _core_conn() as conn:
            for erow in conn.execute(
                f"SELECT uuid, data FROM entity WHERE uuid IN ({ph})",
                endpoint_plain,
            ).fetchall():
                entities[erow["uuid"]] = _loads(erow["data"]) or {}

    rows_result = []
    for table in tables:
        table_fp = table.get("table_fp")
        for row in table.get("rows") or []:
            target = _stmt_row_target(artifact_plain, table_fp, row.get("row_key"))
            links = []
            for edge in links_by_target.get(target, []):
                tx_plain = uid.strip_prefix(edge["source"])
                tx_data = entities.get(tx_plain, {})
                links.append(
                    {
                        "tx": uid.add_core_prefix(tx_plain),
                        "description": tx_data.get("description"),
                        "transaction_date": tx_data.get("transaction_date"),
                        "match_method": (edge["metadata"].get("match_method") or "manual"),
                    }
                )
            explanation = None
            note_source = explained_by_target.get(target)
            if note_source:
                note_plain = uid.strip_prefix(note_source)
                explanation = {
                    "note": uid.add_core_prefix(note_plain),
                    "text": entities.get(note_plain, {}).get("text"),
                }
            superseded_target = superseded_by_source.get(target)
            if superseded_target is not None:
                # Supersession wins over everything: the row counts only
                # as superseded, whatever stale edges the dead manifest
                # row still carries (operator ruling 2026-12-09).
                state = "superseded"
            else:
                state = "linked" if links else ("explained" if explanation else "open")
            row_entry = {
                "table_fp": table_fp,
                "row_key": row.get("row_key"),
                "ord": row.get("ord"),
                "date": row.get("date"),
                "desc": row.get("desc"),
                "amount": row.get("amount"),
                "direction": row.get("direction"),
                "meaning": row.get("meaning"),
                "links": links,
                "explanation": explanation,
                "state": state,
            }
            if superseded_target is not None:
                row_entry["superseded"] = True
                row_entry["superseded_by"] = superseded_target
            rows_result.append(row_entry)

    return jsonify(
        {
            "artifact": uid.add_core_prefix(artifact_plain),
            "label": data.get("label") or "",
            "institution": classification.get("institution"),
            "period": classification.get("period"),
            "content_version": content_version_of(data.get("content") or ""),
            "rows": rows_result,
            "counts": {
                "total": len(rows_result),
                "linked": sum(1 for r in rows_result if r["state"] == "linked"),
                "explained": sum(1 for r in rows_result if r["state"] == "explained"),
                "open": sum(1 for r in rows_result if r["state"] == "open"),
            },
        }
    )
