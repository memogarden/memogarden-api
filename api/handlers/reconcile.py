"""Reconciliation bundle verb handlers.

Reconciliation Step 5 — the link verb: connect one extracted statement
row (an artifact's `data.tables[*].rows[*]` entry) to the live
Transaction entity it represents. The edge is a Soil `reconciled_by`
system relation:

    source = plain tx uuid          (source_type='entity')
    target = stmt_row:<artifact uuid>#^<table_fp>:<row_key>
                                    (target_type='stmt_row')

The target is a *statement-row pointer*, not an entity uuid — the row
lives inside the artifact's extracted tables, addressed by the table
fingerprint and the row's base36 key. `metadata` records the exact
versions the human/agent saw when deciding (content_version,
artifact_version, tx_version) plus match_method and actor, so a later
re-extraction (new content_version) can be detected as stale evidence.

Verbs:
- reconcile: create the edge (idempotent on the (tx, row) pair)
- unreconcile: remove the edge
- match.candidates: read-only proposal of candidate transactions per
  row (amount magnitude ± tolerance, period ± 1 month window, desc
  token overlap) — NEVER links anything
- stmt.completeness: row-centric linked/unlinked rollup for one
  statement artifact (complete = zero unlinked rows)
"""

import logging

from system.core import get_core
from system.exceptions import ResourceNotFound, ValidationError
from system.soil import (
    SystemRelation,
    current_day,
    generate_soil_uuid,
    get_soil,
)
from utils import uid

from ..artifact_spans import content_version_of
from ..schemas.semantic import (
    MatchCandidatesRequest,
    ReconcileRequest,
    StmtCompletenessRequest,
    UnreconcileRequest,
)
from .decorators import with_audit

logger = logging.getLogger(__name__)

RECONCILE_KIND = "reconciled_by"

# Amount tolerance: statement rows are display-rounded ("500.00"),
# entities carry full precision — 1 cent of drift is the same row.
AMOUNT_TOLERANCE = 0.011

# Minimum description token-overlap ratio for a candidate to survive
# the (optional) desc filter; either side empty → no desc signal.
DESC_OVERLAP_FLOOR = 0.3

# Candidate scan bounds: live Transaction entities are walked in pages
# through the Core public API (no LIKE over data JSON there); this cap
# keeps a pathological store from scanning forever.
_SCAN_PAGE = 500
_SCAN_CAP = 20000


# ============================================================================
# Helpers
# ============================================================================

def _stmt_row_target(artifact_plain: str, table_fp: str, row_key: str) -> str:
    """The canonical reconciled_by target pointer for one statement row."""
    return f"stmt_row:{artifact_plain}#^{table_fp}:{row_key}"


def _find_table(tables: list, table_fp: str) -> dict | None:
    for table in tables:
        if table.get("table_fp") == table_fp:
            return table
    return None


def _find_row(table: dict, row_key: str) -> dict | None:
    for row in table.get("rows") or []:
        if row.get("row_key") == row_key:
            return row
    return None


def _load_artifact_with_tables(artifact_ref: str) -> tuple[dict, list]:
    """Load one Artifact entity and its extracted tables.

    Returns (entity, tables). Raises ResourceNotFound for a missing /
    non-Artifact uuid and ValidationError for an unextracted artifact
    (no `tables` in data).
    """
    with get_core() as core:
        artifact = core.entity.get_by_id(uid.strip_prefix(artifact_ref))
    if artifact.get("type") != "Artifact":
        raise ResourceNotFound(
            f"Entity '{artifact_ref}' is not an Artifact",
            {"uuid": artifact_ref, "type": artifact.get("type")},
        )
    data = artifact.get("data") or {}
    tables = data.get("tables")
    if not tables:
        raise ValidationError(
            "artifact has no extracted tables (unextracted)",
            {"uuid": uid.add_core_prefix(artifact["uuid"])},
        )
    return artifact, tables


def _month_window(period: str | None) -> list[str] | None:
    """YYYY-MM strings for period-1 / period / period+1.

    None (or an unparseable period) means no date filtering — the
    artifact never claimed a statement month.
    """
    if not period or len(period) < 7:
        return None
    try:
        year = int(period[:4])
        month = int(period[5:7])
    except ValueError:
        return None
    months = []
    for delta in (-1, 0, 1):
        total = year * 12 + (month - 1) + delta
        months.append(f"{total // 12:04d}-{total % 12 + 1:02d}")
    return months


def _live_transactions(core) -> list[dict]:
    """All live Transaction entities, walked in pages (Core public API)."""
    txs: list[dict] = []
    offset = 0
    while offset < _SCAN_CAP:
        page, total = core.entity.query_with_filters(
            entity_type="Transaction",
            include_superseded=False,
            limit=_SCAN_PAGE,
            offset=offset,
        )
        txs.extend(page)
        offset += len(page)
        if len(page) < _SCAN_PAGE or offset >= total:
            break
    return txs


def _desc_overlap(row_desc: str, tx_desc: str) -> float:
    """Token-overlap ratio (Jaccard) between row and tx descriptions."""
    row_tokens = set((row_desc or "").lower().split())
    tx_tokens = set((tx_desc or "").lower().split())
    if not row_tokens or not tx_tokens:
        return 0.0
    return len(row_tokens & tx_tokens) / len(row_tokens | tx_tokens)


def _select_rows(tables: list, table_fp: str | None,
                 row_key: str | None) -> list[tuple[dict, dict]]:
    """Resolve the requested (table, row) selection for match.candidates.

    - neither filter → every row of every table
    - table_fp only → every row of that table (404 if the table is absent)
    - row_key only → first row with that key across tables (404 if none)
    - both → that exact row (404 if table or row absent)

    The 404s are loud by design: pointing at a row that no longer
    exists must fail, not silently answer with an empty set.
    """
    if table_fp is None and row_key is None:
        return [
            (table, row)
            for table in tables
            for row in table.get("rows") or []
        ]

    if table_fp is not None:
        table = _find_table(tables, table_fp)
        if table is None:
            raise ResourceNotFound(
                "stmt_row not found in extracted tables",
                {"table_fp": table_fp, "row_key": row_key},
            )
        if row_key is None:
            return [(table, row) for row in table.get("rows") or []]
        row = _find_row(table, row_key)
        if row is None:
            raise ResourceNotFound(
                "stmt_row not found in extracted tables",
                {"table_fp": table_fp, "row_key": row_key},
            )
        return [(table, row)]

    # row_key only — search across tables
    for table in tables:
        row = _find_row(table, row_key or "")
        if row is not None:
            return [(table, row)]
    raise ResourceNotFound(
        "stmt_row not found in extracted tables",
        {"row_key": row_key},
    )


def _row_links(relations: list, artifact_plain: str) -> dict[str, list[str]]:
    """Map row_key → [target pointer strings] for one artifact's edges."""
    prefix = f"stmt_row:{artifact_plain}#"
    linked: dict[str, list[str]] = {}
    for rel in relations:
        if not rel.target.startswith(prefix):
            continue
        rest = rel.target[len(prefix):]  # ^<table_fp>:<row_key>
        if ":" not in rest:
            continue
        row_key = rest.split(":", 1)[1]
        linked.setdefault(row_key, []).append(rel.target)
    return linked


# ============================================================================
# Verb Handlers
# ============================================================================

@with_audit
def handle_reconcile(request: ReconcileRequest, actor: str) -> dict:
    """Handle reconcile verb — link one statement row to a Transaction.

    Resolves both endpoints through Core (loud 404/400 on any dangling
    reference — including a row_key absent from the extracted tables:
    the dangle is by design, a reconcile against a hallucinated row
    must fail), then writes the `reconciled_by` edge in its own Soil
    context after the Core session has closed (split-store pattern).

    Idempotent: re-reconciling an existing (tx, row) pair returns the
    existing relation uuid with created: False instead of duplicating
    (the UNIQUE(kind, source, target) constraint backs this up).
    """
    tx_plain = uid.strip_prefix(request.tx)
    artifact_plain = uid.strip_prefix(request.artifact)

    # --- Core reads (session closes before any Soil write) ---
    with get_core() as core:
        tx = core.entity.get_by_id(tx_plain)
        if tx.get("type") != "Transaction":
            raise ResourceNotFound(
                f"Entity '{request.tx}' is not a Transaction",
                {"uuid": request.tx, "type": tx.get("type")},
            )

        artifact = core.entity.get_by_id(artifact_plain)
        if artifact.get("type") != "Artifact":
            raise ResourceNotFound(
                f"Entity '{request.artifact}' is not an Artifact",
                {"uuid": request.artifact, "type": artifact.get("type")},
            )

        data = artifact.get("data") or {}
        tables = data.get("tables")
        if not tables:
            raise ValidationError(
                "artifact has no extracted tables (unextracted)",
                {"uuid": uid.add_core_prefix(artifact["uuid"])},
            )

        table = _find_table(tables, request.table_fp)
        row = _find_row(table, request.row_key) if table is not None else None
        if table is None or row is None:
            raise ResourceNotFound(
                "stmt_row not found in extracted tables",
                {"table_fp": request.table_fp, "row_key": request.row_key},
            )

        # Version pinning: what exactly did the reconciler see?
        tx_version = tx["version"]
        artifact_version = artifact["version"]
        content_version = content_version_of(data.get("content") or "")

    target = _stmt_row_target(artifact_plain, request.table_fp, request.row_key)
    metadata = {
        "content_version": content_version,
        "artifact_version": artifact_version,
        "tx_version": tx_version,
        "match_method": request.match_method,
        "actor": actor,
    }
    if request.note:
        metadata["note"] = request.note

    # --- Soil write (own context; commits on exit) ---
    with get_soil() as soil:
        existing = [
            rel for rel in soil.get_relations(source=tx_plain,
                                              kind=RECONCILE_KIND)
            if rel.target == target
        ]
        if existing:
            relation_uuid = existing[0].uuid
            created = False
        else:
            relation_uuid = soil.create_relation(SystemRelation(
                uuid=generate_soil_uuid(),
                kind=RECONCILE_KIND,
                source=tx_plain,
                source_type="entity",
                target=target,
                target_type="stmt_row",
                created_at=current_day(),
                metadata=metadata,
            ))
            created = True

    return {
        "relation": relation_uuid,
        "created": created,
        "source": uid.add_core_prefix(tx_plain),
        "source_type": "entity",
        "target": target,
        "target_type": "stmt_row",
        "content_version": content_version,
        "tx_version": tx_version,
        "artifact_version": artifact_version,
        "match_method": request.match_method,
    }


@with_audit
def handle_unreconcile(request: UnreconcileRequest, actor: str) -> dict:
    """Handle unreconcile verb — remove one reconciled_by edge.

    Looks the edge up by its (kind, source, target) triple; 404 when
    absent. There is no Soil delete helper yet, so the removal is a raw
    DELETE over the soil connection (committed on context exit).
    """
    tx_plain = uid.strip_prefix(request.tx)
    artifact_plain = uid.strip_prefix(request.artifact)
    target = _stmt_row_target(artifact_plain, request.table_fp,
                              request.row_key)

    with get_soil() as soil:
        existing = [
            rel for rel in soil.get_relations(source=tx_plain,
                                              kind=RECONCILE_KIND)
            if rel.target == target
        ]
        if not existing:
            raise ResourceNotFound(
                "reconciled_by relation not found",
                {"source": tx_plain, "target": target},
            )
        relation_uuid = existing[0].uuid
        soil._get_connection().execute(
            "DELETE FROM system_relation WHERE kind = ? AND source = ? "
            "AND target = ?",
            (RECONCILE_KIND, tx_plain, target),
        )
        soil._get_connection().commit()

    return {"deleted": True, "relation": relation_uuid}


def handle_match_candidates(request: MatchCandidatesRequest,
                            actor: str) -> dict:
    """Handle match.candidates verb — propose transactions per row.

    Read-only (no audit fact — pure proposal, zero state change, and it
    may be called speculatively per row). For each requested row the
    candidates are live Transaction entities that:

    (a) fall inside the artifact `classification.period` month ± 1
        (month-prefix match; skipped entirely when the artifact has no
        period),
    (b) match the row's amount magnitude within ± 0.011 (tx amounts are
        signed; statement rows are magnitudes),
    (c) pass the optional description similarity (token overlap
        >= 0.3, or either side empty → no desc signal).

    Each candidate carries date_match (row's DD == tx's DD; unknown row
    date counts as a match) and exact_date (full date equality), and
    score (desc token overlap). Sorted date_match desc, then score
    desc, capped at `limit`. The response also carries the row's
    existing reconciled_by target pointers so the caller sees current
    link state. NEVER links anything.
    """
    artifact, tables = _load_artifact_with_tables(request.artifact)
    artifact_plain = uid.strip_prefix(artifact["uuid"])
    data = artifact.get("data") or {}
    period = (data.get("classification") or {}).get("period")
    window = _month_window(period)

    selected = _select_rows(tables, request.table_fp, request.row_key)

    with get_core() as core:
        transactions = _live_transactions(core)

    with get_soil() as soil:
        linked = _row_links(
            soil.get_relations(kind=RECONCILE_KIND), artifact_plain)

    rows_result = []
    for table, row in selected:
        row_key = row.get("row_key")
        row_amount = row.get("amount")
        row_date = row.get("date")
        row_day = row_date[8:10] if row_date and len(row_date) >= 10 else None

        candidates = []
        if row_amount is not None:
            for tx in transactions:
                tdata = tx.get("data") or {}
                tx_amount = tdata.get("amount")
                if tx_amount is None:
                    continue
                try:
                    if abs(abs(float(tx_amount)) - float(row_amount)) \
                            > AMOUNT_TOLERANCE:
                        continue
                except (TypeError, ValueError):
                    continue

                tx_date = tdata.get("transaction_date")
                if window is not None:
                    if not tx_date or not any(
                            tx_date.startswith(f"{m}-") for m in window):
                        continue

                score = _desc_overlap(row.get("desc") or "",
                                      tdata.get("description") or "")
                both_have_desc = bool((row.get("desc") or "").strip()) \
                    and bool((tdata.get("description") or "").strip())
                if both_have_desc and score < DESC_OVERLAP_FLOOR:
                    continue

                tx_day = (tx_date[8:10]
                          if tx_date and len(tx_date) >= 10 else None)
                date_match = row_day is None or tx_day == row_day
                exact_date = bool(
                    row_date and tx_date and tx_date[:10] == row_date[:10])

                candidates.append({
                    "uuid": uid.add_core_prefix(tx["uuid"]),
                    "transaction_date": tx_date,
                    "amount": tx_amount,
                    "description": tdata.get("description"),
                    "account": tdata.get("account"),
                    "category": tdata.get("category"),
                    "date_match": date_match,
                    "exact_date": exact_date,
                    "score": score,
                })

        candidates.sort(key=lambda c: (not c["date_match"], -c["score"]))
        candidates = candidates[:request.limit]

        rows_result.append({
            "row_key": row_key,
            "table_fp": table.get("table_fp"),
            "ord": row.get("ord"),
            "date": row_date,
            "desc": row.get("desc"),
            "amount": row_amount,
            "direction": row.get("direction"),
            "candidates": candidates,
        })

    return {
        "artifact": uid.add_core_prefix(artifact["uuid"]),
        "period": period,
        "rows": rows_result,
        "linked": linked,
    }


@with_audit
def handle_stmt_completeness(request: StmtCompletenessRequest,
                             actor: str) -> dict:
    """Handle stmt.completeness verb — row-centric link rollup.

    Every extracted row is either linked (≥ 1 reconciled_by edge) or
    unlinked; the statement is complete when zero rows are unlinked.
    Links are resolved from Soil edges whose target points into this
    artifact (`stmt_row:<uuid>#` prefix), reported as the linked tx
    uuids per row.
    """
    artifact, tables = _load_artifact_with_tables(request.artifact)
    artifact_plain = uid.strip_prefix(artifact["uuid"])
    data = artifact.get("data") or {}
    period = (data.get("classification") or {}).get("period")

    with get_soil() as soil:
        relations = soil.get_relations(kind=RECONCILE_KIND)

    # Edges pointing into this artifact, keyed by exact row target.
    prefix = f"stmt_row:{artifact_plain}#"
    links_by_target: dict[str, list[str]] = {}
    for rel in relations:
        if rel.target.startswith(prefix):
            links_by_target.setdefault(rel.target, []).append(rel.source)

    rows_result = []
    linked_rows = 0
    for table in tables:
        for row in table.get("rows") or []:
            target = _stmt_row_target(
                artifact_plain, table.get("table_fp"), row.get("row_key"))
            link_uuids = [
                uid.add_core_prefix(src)
                for src in links_by_target.get(target, [])
            ]
            if link_uuids:
                linked_rows += 1
            rows_result.append({
                "table_fp": table.get("table_fp"),
                "ord": row.get("ord"),
                "row_key": row.get("row_key"),
                "date": row.get("date"),
                "desc": row.get("desc"),
                "amount": row.get("amount"),
                "direction": row.get("direction"),
                "links": link_uuids,
            })

    total_rows = len(rows_result)
    unlinked_rows = total_rows - linked_rows
    return {
        "artifact": uid.add_core_prefix(artifact["uuid"]),
        "period": period,
        "total_rows": total_rows,
        "linked_rows": linked_rows,
        "unlinked_rows": unlinked_rows,
        "complete": unlinked_rows == 0,
        "rows": rows_result,
    }
