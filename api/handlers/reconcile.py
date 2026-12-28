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

Row↔row (operator ruling 2026-12-11): transfer rails have no
Transaction entities — a row reconciles to its COUNTERPART row (the
sibling account statement's extracted row). Those edges ride
BIDIRECTIONALLY, one edge per direction per pair: source AND target
are both stmt_row addresses (source_type = target_type = 'stmt_row'),
so each direction is its own idempotent (source, kind, target)
triple and carries both sides' version pins in metadata.

Verbs:
- reconcile: create the edge (idempotent on the (tx, row) pair)
- unreconcile: remove the edge
- match.candidates: read-only proposal of candidate transactions per
  row — hard filters are the date window (row date ± 7 days; rows
  without a usable date fall back to the period ± 1 month window,
  operator ruling 2026-12-10: "rows and their transactions should not
  be more than a week apart"), the amount tolerance, and the row↔tx
  direction rule (operator ruling 2026-12-10: "debit should match debit
  and credit should match credit"); description overlap only ranks and
  low-confidence-flags candidates, it never
  excludes (operator ruling 2026-12-09) — NEVER links anything
- stmt.completeness: row-centric linked/unlinked rollup for one
  statement artifact (complete = every row linked or explained)
- stmt.meaning: set or clear one row's agent-curated `meaning` — the
  canonical interpretation of the statement line in the source's label
  vocabulary; match.candidates ranks with it (meaning-boost)
- stmt.explain: link a free-text explanation to one row — a soil Note
  fact + an `explained_by` system relation with the same stmt_row
  target grammar; idempotent per row (identical text is a no-op;
  changed text supersedes the old fact and mints a new one).
  Explanation is a kind of link, NOT reconciliation (operator ruling
  2026-12-09): an explained row is not a reconciled row.
- stmt.unexplain: remove one row's explained_by edge (the Note fact
  stays — facts are immutable); idempotent when already absent
"""

import datetime
import logging
import re

from system.core import get_core
from system.exceptions import ResourceNotFound, ValidationError
from system.soil import (
    Fact,
    SystemRelation,
    current_day,
    generate_soil_uuid,
    get_soil,
)
from utils import isodatetime, uid

from ..artifact_spans import content_version_of
from ..candidates_cache import invalidate_candidates
from ..matchers_tx_index import get_month_index
from ..schemas.semantic import (
    MatchCandidatesRequest,
    ReconcileRequest,
    StmtCompletenessRequest,
    StmtExplainRequest,
    StmtMeaningRequest,
    StmtUnexplainRequest,
    UnreconcileRequest,
)
from .decorators import with_audit

logger = logging.getLogger(__name__)

RECONCILE_KIND = "reconciled_by"

# stmt.explain's edge kind: source = the note fact's PLAIN uuid
# (source_type 'item' — the fact is a soil item), target = the same
# stmt_row pointer grammar reconcile uses.
EXPLAIN_KIND = "explained_by"

# Row-level supersession (operator ruling 2026-12-09, 29-Jul card
# migration): source = the SUPERSEDED row's stmt_row pointer
# (source_type 'stmt_row' — the first registry kind with a stmt_row
# source; both endpoints are content addresses, not entities), target =
# the SUPERSEDING (authoritative) row's stmt_row pointer. Reading:
# "source row is superseded by target row". Both artifacts stay LIVE —
# supersession is at ROW level, and the feature is live the moment such
# relations exist in the registry (absent kind = no superseded rows).
SUPERSEDED_BY_KIND = "superseded_by"

# Row↔row reconcile source grammar (operator ruling 2026-12-11): the
# counterpart row's stmt_row address rides the SAME pointer grammar the
# tx path uses as target — `stmt_row:<artifact uuid>#^<table_fp>:<row_key>`
# with a PLAIN 36-char artifact uuid (the address is a content address,
# not a prefixed entity ref). Matched strictly; anything else is a loud
# 400 (a malformed source must fail, not silently look like a tx uuid).
ROW_SOURCE_RE = re.compile(
    r"^stmt_row:([0-9a-f-]{36})#\^([0-9a-z]+):([0-9a-z]+)$"
)

# Amount tolerance: statement rows are display-rounded ("500.00"),
# entities carry full precision — 1 cent of drift is the same row.
AMOUNT_TOLERANCE = 0.011

# Description token-overlap scores below this mark a candidate
# low_confidence. Descriptions RANK candidates, they never gate them
# (operator ruling 2026-12-09): every hard-filter survivor is proposed,
# and an empty description on either side scores 0.0 → low confidence,
# not exclusion.
LOW_CONFIDENCE_FLOOR = 0.3

# A curated row meaning only claims a candidate (meaning_match: true)
# when its Jaccard overlap with the tx description clears this floor
# AND it drove the final score.
MEANING_MATCH_FLOOR = 0.5

# Posting lag (operator ruling 2026-12-09): "some transactions take up
# to 3 days to post" — a candidate whose full date sits within ±3 days
# of the row's date is flagged near_date (never for exact-date matches;
# missing or unparseable dates are never near).
POSTING_LAG_DAYS = 3

# Hard date window (operator ruling 2026-12-10): "rows and their
# transactions should not be more than a week apart" — when the row
# carries a parseable date, candidates must satisfy
# abs(tx_date − row_date) <= 7 days (a HARD filter, replacing the
# period-month window for dated rows). Rows without a usable date keep
# the period ± 1 month window (e.g. Cashline blanks). Inside the
# window, 0d is exact_date, ≤3d is near_date (posting lag), and the
# remaining 4–7d band is a plain candidate with no special flag.
DATE_WINDOW_DAYS = 7

# Direction hard filter (operator ruling 2026-12-10): "debit should
# match debit and credit should match credit." Statement rows carry a
# two-value `direction` vocabulary — exactly 'debit' or 'credit', set
# by the row extractor (providers/docling-extractor/row_extractor.py)
# from the source column headers — while a Billy tx's direction IS the
# sign of its `amount` (expenses NEGATIVE, income/credits POSITIVE). A
# `debit` row may only match a tx with amount < 0; a `credit` row only
# amount > 0; a row whose direction is missing or outside the
# vocabulary is unconstrained. Prevents the night-run bug class: a
# same-magnitude INCOME tx (e.g. a +6.00 Lazada reward) is never again
# proposed for a DEBIT purchase row.
#
# NOTE (future matcher, NOT built): row↔row NULLIFICATION matching
# pairs the OPPOSITE way — a credit row nullifies (cancels) a debit row
# of the same magnitude (refund/reversal semantics). When that matcher
# is built, invert this rule there: for nullification, credit pairs
# debit. Same-direction pairing stays the rule for row↔tx matching.
DIRECTION_DEBIT = "debit"
DIRECTION_CREDIT = "credit"

# Flood guard: candidates kept per row after the sorted hard-filter
# pool — a repetitive statement can match hundreds of transactions on
# amount+period alone; the response keeps the best slice and reports
# truncated: true on the row.
_CANDIDATE_POOL_CAP = 50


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


def _resolve_stmt_row_endpoint(core, artifact_plain: str, error_ref: str,
                               table_fp: str, row_key: str) -> tuple:
    """Resolve one statement-row endpoint inside an OPEN Core session.

    The row↔row branch's shared loud path (operator ruling 2026-12-11):
    the SAME failures as the tx branch's target side — not an Artifact
    → 404 "Entity 'X' is not an Artifact"; no tables → 400 "artifact
    has no extracted tables (unextracted)"; missing table_fp/row_key →
    404 "stmt_row not found in extracted tables". Runs in the CALLER's
    session so both endpoints of the edge read one Core snapshot
    (`_load_artifact_with_tables` would open its own). `error_ref` is
    what the not-an-Artifact message names — the caller's verbatim
    reference (row address for the source side, artifact ref for the
    target side). Returns (artifact entity, data, artifact_version,
    content_version).
    """
    artifact = core.entity.get_by_id(artifact_plain)
    if artifact.get("type") != "Artifact":
        raise ResourceNotFound(
            f"Entity '{error_ref}' is not an Artifact",
            {"uuid": error_ref, "type": artifact.get("type")},
        )
    data = artifact.get("data") or {}
    tables = data.get("tables")
    if not tables:
        raise ValidationError(
            "artifact has no extracted tables (unextracted)",
            {"uuid": uid.add_core_prefix(artifact["uuid"])},
        )
    table = _find_table(tables, table_fp)
    row = _find_row(table, row_key) if table is not None else None
    if table is None or row is None:
        raise ResourceNotFound(
            "stmt_row not found in extracted tables",
            {"table_fp": table_fp, "row_key": row_key},
        )
    return (artifact, data, artifact["version"],
            content_version_of(data.get("content") or ""))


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


def _desc_overlap(row_desc: str, tx_desc: str) -> float:
    """Token-overlap ratio (Jaccard) between row and tx descriptions."""
    row_tokens = set((row_desc or "").lower().split())
    tx_tokens = set((tx_desc or "").lower().split())
    if not row_tokens or not tx_tokens:
        return 0.0
    return len(row_tokens & tx_tokens) / len(row_tokens | tx_tokens)


def _parse_date(value: str | None) -> datetime.date | None:
    """Parse a date's YYYY-MM-DD prefix (len >= 10, datetime.date).

    None when the value is missing, shorter than a full date, or
    unparseable — the shared gate for every date-window decision (a
    row without a parseable date falls back to the period window; a
    tx without one can never sit inside a row's ±7d window).
    """
    if not value or len(value) < 10:
        return None
    try:
        return datetime.date.fromisoformat(value[:10])
    except (TypeError, ValueError):
        return None


def _adjacent_months(day: datetime.date) -> list[str]:
    """YYYY-MM keys for the day's month ± 1.

    The ±7d row window can cross at most one month boundary per side,
    so scanning the row-date month's bucket plus its two neighbours
    covers every in-window tx (and every tx the ±7d filter can accept
    is, by construction, inside one of these three buckets).
    """
    total = day.year * 12 + day.month - 1
    return [f"{(total + delta) // 12:04d}-{(total + delta) % 12 + 1:02d}"
            for delta in (-1, 0, 1)]


def _near_date(row_date: str | None, tx_date: str | None,
               exact_date: bool) -> bool:
    """± POSTING_LAG_DAYS posting-lag signal for one candidate.

    True only when the candidate is NOT an exact-date match and BOTH
    dates parse as YYYY-MM-DD prefixes (len >= 10): abs(day difference)
    <= POSTING_LAG_DAYS. Exact matches, missing dates and unparseable
    dates are never near.
    """
    if exact_date:
        return False
    row_d = _parse_date(row_date)
    tx_d = _parse_date(tx_date)
    if row_d is None or tx_d is None:
        return False
    return abs((tx_d - row_d).days) <= POSTING_LAG_DAYS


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


def _superseded_rows(soil, artifact_plain: str) -> dict[str, str]:
    """Map superseded row address → superseding row address for one artifact.

    Probes `superseded_by` edges whose SOURCE is a stmt_row pointer into
    this artifact (source_type 'stmt_row' — the superseded row; every
    other registry kind targets rows, this one sources them). The value
    is the SUPERSEDING (authoritative) row's full stmt_row address. An
    empty map = no supersession data (the feature is live the moment
    the relations exist).
    """
    prefix = f"stmt_row:{artifact_plain}#"
    return {
        rel.source: rel.target
        for rel in soil.get_relations(kind=SUPERSEDED_BY_KIND)
        if rel.source.startswith(prefix)
    }


# ============================================================================
# Verb Handlers
# ============================================================================

def _reconcile_row_row(request: ReconcileRequest, actor: str) -> dict:
    """row↔row reconcile — link one statement row to its COUNTERPART row.

    Operator ruling 2026-12-11: transfer rails have no Transaction
    entities — the row reconciles to its counterpart row (the sibling
    account statement's extracted row). `request.tx` carries the SOURCE
    row's stmt_row address (ROW_SOURCE_RE grammar, loud 400 when
    malformed); `request.artifact`/`table_fp`/`row_key` address the
    TARGET row exactly like the tx path.

    Both rows resolve through Core in ONE session with the SAME loud
    failures as the target side (not an Artifact → 404 "Entity 'X' is
    not an Artifact"; no tables → 400 "artifact has no extracted tables
    (unextracted)"; missing table_fp/row_key → 404 "stmt_row not found
    in extracted tables" — a reconcile against a hallucinated row must
    fail). A self-link (source address == target address) is a loud 400.

    metadata pins BOTH sides' versions: content_version /
    artifact_version of the SOURCE artifact and
    counterpart_content_version / counterpart_artifact_version of the
    TARGET artifact — either side's re-extraction (new content_version)
    stales the evidence, plus match_method, actor and note when present.

    The edge rides BIDIRECTIONALLY by convention (operator ruling
    2026-12-11): one edge per direction per pair, so the counterpart
    direction is a separate reconcile call whose (source, kind, target)
    triple is idempotent independently.
    """
    match = ROW_SOURCE_RE.match(request.tx)
    if not match:
        raise ValidationError(
            "malformed stmt_row source address",
            {"tx": request.tx,
             "grammar": "stmt_row:<artifact uuid>#^<table_fp>:<row_key>"},
        )
    source_artifact_plain, source_table_fp, source_row_key = match.groups()

    # --- Core reads (one session; closes before any Soil write) ---
    with get_core() as core:
        source_artifact, source_data, source_version, source_cv = \
            _resolve_stmt_row_endpoint(
                core, source_artifact_plain, request.tx,
                source_table_fp, source_row_key)
        target_artifact_plain = uid.strip_prefix(request.artifact)
        _target_artifact, target_data, target_version, target_cv = \
            _resolve_stmt_row_endpoint(
                core, target_artifact_plain, request.artifact,
                request.table_fp, request.row_key)

    source_addr = request.tx  # grammar-validated: already canonical
    target_addr = _stmt_row_target(
        target_artifact_plain, request.table_fp, request.row_key)
    if source_addr == target_addr:
        raise ValidationError(
            "a statement row cannot reconcile to itself",
            {"source": source_addr, "target": target_addr},
        )

    metadata = {
        "content_version": source_cv,
        "artifact_version": source_version,
        "counterpart_content_version": target_cv,
        "counterpart_artifact_version": target_version,
        "match_method": request.match_method,
        "actor": actor,
    }
    if request.note:
        metadata["note"] = request.note

    # --- Soil write (own context; commits on exit) ---
    with get_soil() as soil:
        existing = [
            rel for rel in soil.get_relations(source=source_addr,
                                              kind=RECONCILE_KIND)
            if rel.target == target_addr
        ]
        if existing:
            relation_uuid = existing[0].uuid
            created = False
        else:
            relation_uuid = soil.create_relation(SystemRelation(
                uuid=generate_soil_uuid(),
                kind=RECONCILE_KIND,
                source=source_addr,
                source_type="stmt_row",
                target=target_addr,
                target_type="stmt_row",
                created_at=current_day(),
                metadata=metadata,
            ))
            created = True

    # Console reads' candidates cache: eager invalidation for BOTH
    # artifacts (the tx branch's hygiene, extended to the pair).
    invalidate_candidates(source_artifact_plain)
    invalidate_candidates(target_artifact_plain)

    return {
        "relation": relation_uuid,
        "created": created,
        "source": source_addr,
        "source_type": "stmt_row",
        "target": target_addr,
        "target_type": "stmt_row",
        "content_version": source_cv,
        "artifact_version": source_version,
        "counterpart_content_version": target_cv,
        "counterpart_artifact_version": target_version,
        "tx_version": None,
        "match_method": request.match_method,
    }


@with_audit
def handle_reconcile(request: ReconcileRequest, actor: str) -> dict:
    """Handle reconcile verb — link one statement row to a Transaction.

    Row↔row (operator ruling 2026-12-11): transfer rails have no
    Transaction entities — when `tx` carries a stmt_row source address,
    the row reconciles to its COUNTERPART row via _reconcile_row_row
    (same edge kind, stmt_row source, both sides' version pins); the tx
    path below is unchanged (regression surface).

    Tx path: resolves both endpoints through Core (loud 404/400 on any
    dangling reference — including a row_key absent from the extracted
    tables: the dangle is by design, a reconcile against a hallucinated
    row must fail), then writes the `reconciled_by` edge in its own Soil
    context after the Core session has closed (split-store pattern).

    Idempotent: re-reconciling an existing (tx, row) pair returns the
    existing relation uuid with created: False instead of duplicating
    (the UNIQUE(kind, source, target) constraint backs this up).
    """
    if request.tx.startswith("stmt_row:"):
        return _reconcile_row_row(request, actor)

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

    # Console reads' candidates cache: eager invalidation for this
    # artifact (hygiene — proposals don't depend on link state, but the
    # write-paths keep the cache conservatively fresh).
    invalidate_candidates(artifact_plain)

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

    Row↔row sources (operator ruling 2026-12-11) ride verbatim — a
    stmt_row source address is a content address, not a prefixed entity
    ref, so no strip_prefix; the lookup triple is unchanged. The cache
    drop covers BOTH artifacts (the write path's hygiene, mirrored).
    """
    if request.tx.startswith("stmt_row:"):
        source_ref = request.tx
        cache_plains = [
            request.tx.split("#", 1)[0][len("stmt_row:"):],
            uid.strip_prefix(request.artifact),
        ]
    else:
        source_ref = uid.strip_prefix(request.tx)
        cache_plains = [uid.strip_prefix(request.artifact)]
    artifact_plain = uid.strip_prefix(request.artifact)
    target = _stmt_row_target(artifact_plain, request.table_fp,
                              request.row_key)

    with get_soil() as soil:
        existing = [
            rel for rel in soil.get_relations(source=source_ref,
                                              kind=RECONCILE_KIND)
            if rel.target == target
        ]
        if not existing:
            raise ResourceNotFound(
                "reconciled_by relation not found",
                {"source": source_ref, "target": target},
            )
        relation_uuid = existing[0].uuid
        soil._get_connection().execute(
            "DELETE FROM system_relation WHERE kind = ? AND source = ? "
            "AND target = ?",
            (RECONCILE_KIND, source_ref, target),
        )
        soil._get_connection().commit()

    for plain in cache_plains:
        invalidate_candidates(plain)
    return {"deleted": True, "relation": relation_uuid}


def handle_match_candidates(request: MatchCandidatesRequest,
                            actor: str) -> dict:
    """Handle match.candidates verb — propose transactions per row.

    Read-only (no audit fact — pure proposal, zero state change, and it
    may be called speculatively per row). For each requested row the
    candidates are the live Transaction entities that pass the hard
    filters — served from the process-local monthly tx index
    (api/matchers_tx_index.py: the full created_at DESC walk built once
    per Core change_log watermark move; each row scans only the three
    month buckets its window can touch):

    (a) fall inside the row's ± 7-day date window when the row carries
        a parseable date (operator ruling 2026-12-10: "rows and their
        transactions should not be more than a week apart" — a HARD
        filter; the tx date must itself be parseable, so dateless or
        malformed tx dates never pass a dated row's window; the ±7d
        range is always inside the row-date month ± 1, so the monthly
        index still serves it). Rows without a usable date fall back
        to the artifact `classification.period` month ± 1 window
        (month-prefix match; skipped entirely when the artifact has no
        period — date-less rows keep working, e.g. Cashline blanks),
    (b) match the row's amount magnitude within ± 0.011 (tx amounts are
        signed; statement rows are magnitudes),
    (c) agree with the row's `direction` (operator ruling 2026-12-10:
        "debit should match debit and credit should match credit" — a
        `debit` row only matches txs with amount < 0, a `credit` row
        only amount > 0; a row whose direction is missing or unknown is
        unconstrained — see DIRECTION_DEBIT/DIRECTION_CREDIT).

    Descriptions never gate (operator ruling 2026-12-09): the row/tx
    description token overlap (Jaccard) is a RANKING signal only —
    every hard-filter survivor is proposed, flagged `low_confidence`
    when the overlap is weak (< LOW_CONFIDENCE_FLOOR, which also covers
    an empty description on either side, where the score is 0.0). Each
    candidate carries date_match (row's DD == tx's DD; unknown row date
    counts as a match), exact_date (full date equality) and near_date
    (non-exact candidates whose full dates sit within ±3 days — the
    posting-lag signal: some transactions take up to 3 days to post,
    operator ruling 2026-12-09; missing or unparseable dates are never
    near). The remaining 4–7d band is a valid candidate with no
    special flag.

    Matcher v2 meaning-boost: when the row carries a curated `meaning`
    (written via stmt.meaning in the source's label vocabulary), the
    meaning/tx-description Jaccard is scored alongside the raw desc
    overlap and the candidate ranks by the better of the two
    (score = max(desc_score, meaning_score)). `meaning_match: true`
    marks candidates the meaning drove (meaning_score >= 0.5 and it
    set the final score); low_confidence keys off the FINAL score.

    Candidates sort by low_confidence ascending (confident first),
    date_match descending, exact_date descending, near_date descending
    (±3-day posting lag), score descending, transaction_date ascending.
    A row pool larger than
    _CANDIDATE_POOL_CAP keeps the best 50 by that order and reports
    truncated: true; the optional min_score request field then drops
    weak-score candidates from the final list (it never affects what
    was scanned), and `limit` caps the response. The response also
    carries the row's existing reconciled_by target pointers so the
    caller sees current link state, plus a `matcher` descriptor naming
    the mode (its `date_window` key spells the hard window: row±7d,
    dateless rows period±1mo). NEVER links anything.

    Row-level supersession: rows carrying a `superseded_by` relation
    (probed by SOURCE address — the superseded row) contribute nothing
    and are EXCLUDED from `rows` (their authoritative twins live in the
    superseding artifact and are matched there instead); the excluded
    count rides the response as `rows_superseded_skipped`.
    """
    artifact, tables = _load_artifact_with_tables(request.artifact)
    artifact_plain = uid.strip_prefix(artifact["uuid"])
    data = artifact.get("data") or {}
    period = (data.get("classification") or {}).get("period")
    window = _month_window(period)

    selected = _select_rows(tables, request.table_fp, request.row_key)

    # Monthly tx index (api/matchers_tx_index.py): ONE full created_at
    # DESC walk shared across calls (Core change_log watermark
    # invalidation) instead of a reload-everything per call. Each row's
    # scan list is THREE month buckets — the row-date month ± 1 for a
    # dated row (the ±7d window can cross at most one month boundary
    # per side, and every tx it can accept sits in one of those
    # buckets), or the period ± 1 buckets for a dateless row — or the
    # full ordered walk when there is no row date and no period.
    # Cross-month concatenation order cannot change results: each
    # bucketed candidate's transaction_date starts with its month's
    # "YYYY-MM-" prefix and the sort key below ends with
    # `transaction_date or ""`, so candidates from different months
    # never tie at that component and the stable sort never falls back
    # to scan order across months; within a month, bucket order == the
    # full walk restricted to that month (the deployed tie order).
    # Window-less rows iterate the full walk verbatim.
    with get_core() as core:
        month_index = get_month_index(core)

    def _scan_list(row_d: datetime.date | None) -> list[dict]:
        """The tx entries this row's window can possibly accept."""
        if row_d is not None:
            scan: list[dict] = []
            for m in _adjacent_months(row_d):
                scan.extend(month_index.by_month.get(m, []))
            return scan
        if window is None:
            return month_index.all_txs
        scan = []
        for m in window:
            scan.extend(month_index.by_month.get(m, []))
        return scan

    with get_soil() as soil:
        linked = _row_links(
            soil.get_relations(kind=RECONCILE_KIND), artifact_plain)
        superseded = _superseded_rows(soil, artifact_plain)

    rows_result = []
    rows_superseded_skipped = 0
    for table, row in selected:
        row_key = row.get("row_key")

        # Superseded rows are matched nowhere: their authoritative twin
        # lives in the superseding artifact (operator ruling 2026-12-09).
        row_addr = _stmt_row_target(
            artifact_plain, table.get("table_fp"), row_key)
        if row_addr in superseded:
            rows_superseded_skipped += 1
            continue
        row_amount = row.get("amount")
        row_date = row.get("date")
        # Direction hard filter input: exactly 'debit'/'credit' from the
        # extractor; anything else (missing/unknown) passes freely.
        row_direction = row.get("direction")
        row_day = row_date[8:10] if row_date and len(row_date) >= 10 else None
        # Hard date window: a parseable row date switches the row to
        # the ± DATE_WINDOW_DAYS filter (operator ruling 2026-12-10);
        # a missing/short/unparseable one keeps the period window.
        row_d = _parse_date(row_date)
        transactions = _scan_list(row_d)

        candidates = []
        if row_amount is not None:
            # `tx` entries are the index's matcher-field dicts (uuid
            # plain + the data fields) — same values the old per-call
            # entity reload exposed via tx.get("data"). Amount-None
            # entries are omitted at index build; the guard stays
            # (dead code under the index, live correctness standalone).
            for tx in transactions:
                tx_amount = tx.get("amount")
                if tx_amount is None:
                    continue
                try:
                    tx_f = float(tx_amount)
                    if abs(abs(tx_f) - float(row_amount)) \
                            > AMOUNT_TOLERANCE:
                        continue
                    # Direction hard filter (operator ruling
                    # 2026-12-10): "debit should match debit and credit
                    # should match credit" — tx direction is the amount
                    # SIGN (expenses negative, income/credits positive).
                    # A zero-amount tx matches neither direction.
                    if row_direction == DIRECTION_DEBIT and tx_f >= 0:
                        continue
                    if row_direction == DIRECTION_CREDIT and tx_f <= 0:
                        continue
                except (TypeError, ValueError):
                    continue

                tx_date = tx.get("transaction_date")
                if row_d is not None:
                    # ±7d hard window: the tx date must parse and sit
                    # within DATE_WINDOW_DAYS of the row's date.
                    tx_d = _parse_date(tx_date)
                    if tx_d is None \
                            or abs((tx_d - row_d).days) > DATE_WINDOW_DAYS:
                        continue
                elif window is not None:
                    if not tx_date or not any(
                            tx_date.startswith(f"{m}-") for m in window):
                        continue

                # Description overlap RANKS, it never gates (operator
                # ruling 2026-12-09): every hard-filter survivor stays a
                # candidate — weak overlap just marks low confidence
                # (an empty description on either side scores 0.0).
                desc_score = _desc_overlap(row.get("desc") or "",
                                           tx.get("description") or "")
                # Matcher v2 meaning-boost: the curated meaning scores
                # against the tx description too; the better signal wins.
                meaning = (row.get("meaning") or "").strip()
                meaning_score = (
                    _desc_overlap(meaning, tx.get("description") or "")
                    if meaning else 0.0
                )
                score = max(desc_score, meaning_score)
                meaning_match = (meaning_score >= MEANING_MATCH_FLOOR
                                 and meaning_score >= desc_score)
                low_confidence = score < LOW_CONFIDENCE_FLOOR

                tx_day = (tx_date[8:10]
                          if tx_date and len(tx_date) >= 10 else None)
                date_match = row_day is None or tx_day == row_day
                exact_date = bool(
                    row_date and tx_date and tx_date[:10] == row_date[:10])
                near_date = _near_date(row_date, tx_date, exact_date)

                candidates.append({
                    "uuid": uid.add_core_prefix(tx["uuid"]),
                    "transaction_date": tx_date,
                    "amount": tx_amount,
                    "description": tx.get("description"),
                    "account": tx.get("account"),
                    "category": tx.get("category"),
                    "date_match": date_match,
                    "exact_date": exact_date,
                    "near_date": near_date,
                    "score": score,
                    "low_confidence": low_confidence,
                    "meaning_match": meaning_match,
                })

        candidates.sort(key=lambda c: (
            c["low_confidence"],
            not c["date_match"],
            not c["exact_date"],
            not c["near_date"],
            -c["score"],
            c["transaction_date"] or "",
        ))

        # Flood guard: keep the best _CANDIDATE_POOL_CAP by the sort
        # order and tell the caller the pool was truncated.
        truncated = False
        if len(candidates) > _CANDIDATE_POOL_CAP:
            candidates = candidates[:_CANDIDATE_POOL_CAP]
            truncated = True

        if request.min_score > 0.0:
            candidates = [c for c in candidates
                          if c["score"] >= request.min_score]

        candidates = candidates[:request.limit]

        rows_result.append({
            "row_key": row_key,
            "table_fp": table.get("table_fp"),
            "ord": row.get("ord"),
            "date": row_date,
            "desc": row.get("desc"),
            "meaning": row.get("meaning"),
            "amount": row_amount,
            "direction": row.get("direction"),
            "candidates": candidates,
            "truncated": truncated,
        })

    return {
        "artifact": uid.add_core_prefix(artifact["uuid"]),
        "period": period,
        "rows": rows_result,
        "rows_superseded_skipped": rows_superseded_skipped,
        "linked": linked,
        "matcher": {"desc": "rank-only",
                    "meaning": "rank-boost",
                    "posting_lag": "3d",
                    "date_window": "row±7d (dateless: period±1mo)",
                    "direction": "enforced",
                    "supersession": "row-level",
                    "hard_filters": ["date_window", "amount", "direction"]},
    }


@with_audit
def handle_stmt_completeness(request: StmtCompletenessRequest,
                             actor: str) -> dict:
    """Handle stmt.completeness verb — row-centric link rollup.

    Every extracted row is linked (≥ 1 reconciled_by edge), explained
    (≥ 1 explained_by edge), superseded (a `superseded_by` relation
    probed by SOURCE address — the row's authoritative twin lives in
    the superseding artifact), or open (none of those); the statement
    is complete when zero rows are open — `linked OR explained OR
    superseded` covers a row (explained rows are NOT reconciled rows,
    operator ruling 2026-12-09). Both edge kinds are resolved from Soil
    edges whose target points into this artifact (`stmt_row:<uuid>#`
    prefix); links are reported as the linked tx uuids per row, and
    `rows_explained` counts the explained rows alongside `linked_rows`.

    Supersession takes precedence: a superseded row counts ONLY in
    `rows_superseded` — it is neither open nor linked nor explained for
    the rollup (even if stale reconciled_by edges from the superseded
    manifest still exist), and carries `"superseded": true` +
    `"superseded_by": "<target address>"` in its row entry.
    """
    artifact, tables = _load_artifact_with_tables(request.artifact)
    artifact_plain = uid.strip_prefix(artifact["uuid"])
    data = artifact.get("data") or {}
    period = (data.get("classification") or {}).get("period")

    with get_soil() as soil:
        relations = soil.get_relations(kind=RECONCILE_KIND)
        relations += soil.get_relations(kind=EXPLAIN_KIND)
        superseded = _superseded_rows(soil, artifact_plain)

    # Edges pointing into this artifact, keyed by exact row target.
    prefix = f"stmt_row:{artifact_plain}#"
    links_by_target: dict[str, list[str]] = {}
    explained_targets: set[str] = set()
    for rel in relations:
        if not rel.target.startswith(prefix):
            continue
        if rel.kind == EXPLAIN_KIND:
            explained_targets.add(rel.target)
        else:
            links_by_target.setdefault(rel.target, []).append(rel.source)

    rows_result = []
    linked_rows = 0
    explained_rows = 0
    superseded_rows = 0
    for table in tables:
        for row in table.get("rows") or []:
            target = _stmt_row_target(
                artifact_plain, table.get("table_fp"), row.get("row_key"))
            # Row↔row sources (operator ruling 2026-12-11) ride verbatim
            # — stmt_row addresses are content addresses, not entities,
            # so they never take the core_ prefix; entity (tx) sources
            # keep it.
            link_refs = [
                src if src.startswith("stmt_row:")
                else uid.add_core_prefix(src)
                for src in links_by_target.get(target, [])
            ]
            is_explained = target in explained_targets
            superseded_by = superseded.get(target)
            is_superseded = superseded_by is not None
            if is_superseded:
                superseded_rows += 1
            else:
                if link_refs:
                    linked_rows += 1
                if is_explained:
                    explained_rows += 1
            row_entry = {
                "table_fp": table.get("table_fp"),
                "ord": row.get("ord"),
                "row_key": row.get("row_key"),
                "date": row.get("date"),
                "desc": row.get("desc"),
                "amount": row.get("amount"),
                "direction": row.get("direction"),
                "links": link_refs,
                "explained": is_explained,
            }
            if is_superseded:
                row_entry["superseded"] = True
                row_entry["superseded_by"] = superseded_by
            rows_result.append(row_entry)

    total_rows = len(rows_result)
    open_rows = sum(
        1 for r in rows_result
        if not r["links"] and not r["explained"] and not r.get("superseded"))
    return {
        "artifact": uid.add_core_prefix(artifact["uuid"]),
        "period": period,
        "total_rows": total_rows,
        "linked_rows": linked_rows,
        "rows_explained": explained_rows,
        "rows_superseded": superseded_rows,
        "unlinked_rows": open_rows,
        "complete": open_rows == 0,
        "rows": rows_result,
    }


@with_audit
def handle_stmt_explain(request: StmtExplainRequest, actor: str) -> dict:
    """Handle stmt.explain verb — link a free-text explanation to one row.

    Resolves the row through the SAME path as reconcile (artifact exists
    and is an Artifact, tables extracted, table_fp/row_key present —
    loud 404/400 on any dangling reference), then mints ONE soil **Note
    fact** (`data: {description: <text>}` — the live fact precedent;
    `metadata.scopes` = the artifact's scope uuids, the fact metadata
    convention) and its two edges in the SAME soil transaction: an
    `explained_by` system relation (source = the PLAIN fact uuid,
    source_type 'item', target = `stmt_row:<artifact>#^<table_fp>:
    <row_key>` — reconcile's grammar) plus a `contained_by` edge
    parenting the fact to the statement Artifact (soil_-prefixed source
    → plain entity target, the item→entity grammar). NO core entity is
    minted. Attribution rides the with_audit Action this op writes,
    plus `metadata.actor` on both edges (reconcile's pattern).

    Facts are immutable, so re-explaining NEVER edits text (Q5 ruling):
    - identical text → no-op (the existing fact and edge are returned
      untouched — no writes at all);
    - changed text → mint a new fact, supersede the old one
      (`superseded_by`/`superseded_at`), and retarget the row's single
      explained_by edge at the new fact (raw SQL update — house
      precedent: unexplain's raw DELETE). The old fact keeps its
      contained_by edge (history); exactly ONE explained_by edge per
      row remains.
    Explaining is NOT reconciling: the edge does not satisfy
    reconciled_by lookups, and completeness treats explained rows as
    covered-but-unlinked.
    """
    artifact, tables = _load_artifact_with_tables(request.artifact)
    artifact_plain = uid.strip_prefix(artifact["uuid"])

    table = _find_table(tables, request.table_fp)
    row = _find_row(table, request.row_key) if table is not None else None
    if table is None or row is None:
        raise ResourceNotFound(
            "stmt_row not found in extracted tables",
            {"table_fp": request.table_fp, "row_key": request.row_key},
        )

    target = _stmt_row_target(artifact_plain, request.table_fp,
                              request.row_key)
    scopes = (artifact.get("data") or {}).get("scopes") or []

    # Idempotency probe: one explained_by edge per row, keyed by target.
    with get_soil() as soil:
        existing = [
            rel for rel in soil.get_relations(kind=EXPLAIN_KIND)
            if rel.target == target
        ]

    now = isodatetime.now()

    def _note_fact() -> Fact:
        """One immutable soil Note fact (re-explain supersedes, never edits)."""
        return Fact(
            uuid=generate_soil_uuid(),
            _type="Note",
            realized_at=now,
            canonical_at=now,
            fidelity="full",
            data={"description": request.note},
            metadata={"scopes": list(scopes), "source": "stmt-explain"},
        )

    def _contained_by(fact_uuid: str) -> SystemRelation:
        """The fact→artifact parenting edge (item→entity grammar)."""
        return SystemRelation(
            uuid=generate_soil_uuid(),
            kind="contained_by",
            source=uid.add_soil_prefix(fact_uuid),
            source_type="item",
            target=artifact_plain,
            target_type="entity",
            created_at=current_day(),
            metadata={"actor": actor},
        )

    if existing:
        relation_uuid = existing[0].uuid
        old_note_plain = uid.strip_prefix(existing[0].source)
        with get_soil() as soil:
            old_fact = soil.get_fact(old_note_plain)
        if old_fact is not None and \
                old_fact.data.get("description") == request.note:
            # Identical text: no-op — no writes at all, not even
            # touching the fact (Q5 ruling).
            note_ref = uid.add_soil_prefix(old_note_plain)
            created = False
        else:
            # Changed text: mint the new fact, supersede the old one,
            # retarget the edge — ONE soil txn. The old fact keeps its
            # contained_by edge (history); the new fact gets its own.
            with get_soil() as soil:
                fact = _note_fact()
                soil.create_fact(fact)
                soil.mark_superseded(old_note_plain, fact.uuid, now)
                conn = soil._get_connection()
                conn.execute(
                    "UPDATE system_relation SET source = ?, "
                    "source_type = 'item' WHERE uuid = ?",
                    (uid.strip_prefix(fact.uuid), relation_uuid),
                )
                soil.create_relation(_contained_by(fact.uuid))
            note_ref = uid.add_soil_prefix(fact.uuid)
            created = False
    else:
        # Fresh explain: ONE soil txn — the Note fact, the explained_by
        # edge (plain fact uuid source), and the contained_by parenting
        # edge. No core entity (Q5 ruling: notes are facts).
        with get_soil() as soil:
            fact = _note_fact()
            soil.create_fact(fact)
            relation_uuid = soil.create_relation(SystemRelation(
                uuid=generate_soil_uuid(),
                kind=EXPLAIN_KIND,
                source=uid.strip_prefix(fact.uuid),
                source_type="item",
                target=target,
                target_type="stmt_row",
                created_at=current_day(),
                metadata={"actor": actor},
            ))
            soil.create_relation(_contained_by(fact.uuid))
        note_ref = uid.add_soil_prefix(fact.uuid)
        created = True

    invalidate_candidates(artifact_plain)
    return {
        "relation": relation_uuid,
        "note": note_ref,
        "note_version": None,  # facts have no version
        "created": created,
        "source_type": "item",
        "target": target,
        "target_type": "stmt_row",
    }


@with_audit
def handle_stmt_unexplain(request: StmtUnexplainRequest, actor: str) -> dict:
    """Handle stmt.unexplain verb — remove one row's explained_by edge.

    Resolves the artifact loudly (404/400 on missing/unextracted), then
    deletes the `explained_by` edge whose target is that row's stmt_row
    pointer. The Note fact is deliberately KEPT — facts are immutable
    history; only the link goes. Idempotent-absent-ok: an already-absent
    edge reports `deleted: False` instead of 404ing (unlike
    unreconcile, whose missing edge is a loud caller error).
    """
    artifact, _tables = _load_artifact_with_tables(request.artifact)
    artifact_plain = uid.strip_prefix(artifact["uuid"])
    target = _stmt_row_target(artifact_plain, request.table_fp,
                              request.row_key)

    with get_soil() as soil:
        existing = [
            rel for rel in soil.get_relations(kind=EXPLAIN_KIND)
            if rel.target == target
        ]
        if not existing:
            return {"deleted": False, "relation": None, "target": target}
        relation_uuid = existing[0].uuid
        soil._get_connection().execute(
            "DELETE FROM system_relation WHERE kind = ? AND target = ?",
            (EXPLAIN_KIND, target),
        )
        soil._get_connection().commit()

    invalidate_candidates(artifact_plain)
    return {"deleted": True, "relation": relation_uuid, "target": target}


@with_audit
def handle_stmt_meaning(request: StmtMeaningRequest, actor: str) -> dict:
    """Handle stmt.meaning verb — set or clear one row's curated meaning.

    Resolves the row through the SAME path as reconcile (artifact exists
    and is an Artifact, tables extracted, table_fp/row_key present —
    loud 404/400 on any dangling reference, including a hallucinated
    row), then mutates the row inside the artifact's stored data:
    `meaning` is set to the given string, or popped (absent =
    uninterpreted) when None/empty. Everything else in data is
    preserved; the write rides core.entity.update_data so the hash
    chain refresh and version bump land as one edit. Provenance lives
    in the audit Action this op writes — the row itself carries only
    the interpretation.
    """
    artifact, tables = _load_artifact_with_tables(request.artifact)

    table = _find_table(tables, request.table_fp)
    row = _find_row(table, request.row_key) if table is not None else None
    if table is None or row is None:
        raise ResourceNotFound(
            "stmt_row not found in extracted tables",
            {"table_fp": request.table_fp, "row_key": request.row_key},
        )

    meaning = (request.meaning or "").strip() or None
    if meaning is None:
        row.pop("meaning", None)
    else:
        row["meaning"] = meaning

    data = artifact.get("data") or {}
    with get_core() as core:
        core.entity.update_data(artifact["uuid"], data)
        updated = core.entity.get_by_id(artifact["uuid"])

    # The meaning rides the matcher's ranking (meaning-boost): cached
    # proposals for this artifact are stale the moment it lands. The
    # cache key carries content_version, which the `content` field's
    # hash does NOT see — so the eager drop is the only correct one.
    invalidate_candidates(uid.strip_prefix(artifact["uuid"]))

    return {
        "artifact": uid.add_core_prefix(artifact["uuid"]),
        "table_fp": request.table_fp,
        "row_key": request.row_key,
        "meaning": meaning,
        "content_version": content_version_of(
            (updated.get("data") or {}).get("content") or ""),
        "artifact_version": updated["version"],
    }
