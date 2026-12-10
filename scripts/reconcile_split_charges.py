#!/usr/bin/env python3
"""Split-charge reconciliation linker (read-only dry plan by default,
agent-attributed apply via the /mg Semantic API).

Closes the "split-charge" gap in the reconciliation loop: a single
statement row whose amount is the SUM of N same-day Billy transactions
(confirmed live pattern: SPC petrol rows — row 54.90 = Raisins -1.80 +
Levo 95 -53.10, both 2026-10-16; row 48.82 = SPC -1.00 + Levo 95
-47.82, both 2026-10-23; both linked manually with match_method=manual,
artifact 1955daeb-cde3-4f40-ba56-ca27dcc387b7). The deployed matcher
(api/handlers/reconcile.py) is strictly 1:1 amount-equality and can
never see these; this sibling of scripts/reconcile_occurrences.py
reuses its corpus + apply plumbing byte-for-byte and replaces the 1:1
amount edge with a subset-sum over the row's same-day unconsumed pool.

Replicates from the deployed matcher (api/handlers/reconcile.py): the
corpus construction (live statement artifacts — doc_class='statement',
superseded_by NULL, >= 1 table, classification.period >= 2021-01;
rows not already the target of reconciled_by / explained_by edges and
not the source of a row-level superseded_by relation; txs live,
unconsumed, >= 2021), date parsing (_parse_date YYYY-MM-DD prefix),
and the direction hard filter — operator ruling 2026-12-10, "debit
should match debit and credit should match credit": a 'debit' row only
pools txs with amount < 0, a 'credit' row only amount > 0 (tx
direction IS the amount sign). It does NOT use the deployed ±7d
row-date window (operator ruling 2026-12-10, "rows and their
transactions should not be more than a week apart") — the split-charge
window is far tighter: same calendar day by default (--lag-days, i.e.
|tx_date - row_date| <= lag_days, capped at the deployed ±3 posting-lag
days — operator ruling 2026-12-09), because a subset-sum over a
week-wide pool is ambiguity-prone. The amount tolerance ±0.011
(operator ruling 2026-12-09) bounds display-rounding drift: in integer
cents a subset qualifies iff |sum(tx_cents) - row_cents| <= 1.

Split-charge ruling (operator, handoff 2026-12-10): a single card row
may be the SUM of N same-day txs (kiosk + fuel pattern); subset-sum
over unconsumed same-day txs, applied only when the subset is UNIQUE.

THE ALGORITHM — deterministic single pass, unique-subset rule:

  Rows: the occurrence corpus rows PLUS split-charge eligibility:
  the row date must parse (a same-day constraint is meaningless
  without a row date -> skipped_dateless) and row direction must be
  'debit' or 'credit' (an unconstrained direction is too risky for
  subset-sum -> skipped_no_direction). The --direction CLI flag
  additionally restricts the scan to rows of ONE direction; rows of
  the other direction are counted (skipped_direction_filter), not
  scanned.

  Per row (iterated in (period desc, artifact, table_fp, row_key)
  order — the same ordering the apply path uses; newest first):
    pool = unconsumed txs whose date parses, |tx_date - row_date|
    <= lag_days (0 = same calendar day), and whose amount sign
    matches the row direction (tx direction IS the amount sign).
    pool > 40 -> skipped_pool_too_big (2^40 subsets is not a plan);
    pool < 2 -> nothing to sum.

    Enumerate split subsets of size 2..max_parts of the pool
    (itertools.combinations over the uuid-sorted pool —
    deterministic). A subset qualifies iff |sum(tx_cents) -
    row_cents| <= 1 in integer cents (magnitude arithmetic: the
    direction filter pins every pool tx to one sign, so |sum| vs
    |row| is the subset-sum).

    Uniqueness is judged over ALL exact subsets INCLUDING exact
    singletons: a same-day tx equal to the full row amount makes the
    row a likely plain 1:1 match (the occurrence linker's domain —
    and possibly THIS row's true explanation), so it competes with
    any split subset. A singleton itself is never assigned (a split
    has >= 2 parts — --max-parts >= 2). Pinned by the ambiguity
    win-case: pool {-1.80, -53.10, -54.90} vs row 54.90 has two
    valid subsets ({-1.80, -53.10} and {-54.90}) -> ambiguous_subset.

    Exactly one distinct qualifying split subset AND no qualifying
    singleton -> ASSIGN. Any other >= 2 distinct qualifying subsets
    -> open (ambiguous_subset — never guess). 0 -> open (no_subset;
    a lone qualifying singleton is also no_subset — a 1:1 match is
    not a split).

  No iteration to fixpoint: pools are per-day and independent, so a
  single pass suffices. Consumption contention between TWO ROWS
  claiming overlapping subsets is NOT resolved by the algorithm —
  it is reported as cross_row_contention in the dry plan and
  resolved at apply time by consumption (first row to apply
  consumes; the later row's pre-POST re-verify skips it). Do NOT
  attempt cleverness here.

  STRICTLY never: guess an ambiguous subset (>= 2 distinct
  qualifying subsets -> open); assign a lone exact tx as a 1-part
  "split"; link txs of the wrong direction; span more than
  --lag-days (default same calendar day); link pre-2021 txs or
  sub-2021/unknown-period rows; touch reconciled, explained or
  row-superseded rows; assign one tx to two rows at apply time
  (every subset tx is re-verified unconsumed immediately before the
  row's POSTs); mutate any database (live DBs are opened read-only;
  writes go through the API only).

APPLY PHASE (--apply): agent-attributed HTTP writes, exactly the
established pattern (never direct DB writes):

  - credentials: MEMOGARDEN_URL / MEMOGARDEN_API_KEY from the
    environment or parsed from ~/.config/memogarden/agents.d/
    js-xiaomi-zcode.env.
  - frame discipline: POST {"op": "enter", "scope": FINANCES_SCOPE}
    first, then a canary {"op": "get", "target": CANARY_ENTITY} that
    MUST return ok (else abort), then one {"op": "reconcile", ...}
    POST PER TX of each subset with match_method "candidate", then
    restore the operator's working frame with {"op": "enter",
    "scope": TRIAGE_SCOPE} in a finally block (restore happens even
    on abort).
  - resume journal: every attempt appended as one JSONL line
    (--journal, default
    ~/.cache/memogarden-recon/split/split-apply-log.jsonl), flushed
    per line. Resume is keyed on (artifact, table_fp, row_key) and
    marks a row done ONLY when ALL POSTs of the row succeeded; a
    partial row (some POSTs landed before an abort) re-applies the
    FULL subset on resume — the reconcile op is idempotent per
    (tx, row) pair, so re-POSTing an already-linked tx is safe.
  - the corpus moves under you (hourly billy drain): immediately
    before a row's POSTs the script re-queries the local soil.db
    READ-ONLY (mode=ro + query_only — reads are safe alongside the
    live server; writes go through the API only) and skips +
    journal-logs the row if it got reconciled meanwhile or ANY of
    its subset txs got consumed meanwhile.
  - 5xx responses are retried exactly once after 2s; more than
    MAX_CONSECUTIVE_FAILURES consecutive failures abort the run
    (circuit breaker, frame still restored).

Standalone: stdlib only, no repo imports. Reads open via
`file:...?mode=ro` URIs + PRAGMA query_only. DRY RUN IS THE DEFAULT —
--apply is explicit and is gated behind the orchestrator's review of
the dry plan.

Usage:
  python3 scripts/reconcile_split_charges.py [--data-dir DIR]
          [--dry | --apply] [--lag-days INT] [--max-parts INT]
          [--direction {debit,credit}] [--json-out PATH]
          [--journal PATH]
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
import time
from collections import Counter
from datetime import date
from itertools import combinations
from urllib import error as urlerror
from urllib import request as urlrequest
from urllib.request import pathname2url

# byte-identical to reconcile_occurrences.py (standalone scripts convention)
AMOUNT_TOLERANCE = 0.011
# byte-identical to reconcile_occurrences.py (standalone scripts convention)
LOW_CONFIDENCE_FLOOR = 0.3
# byte-identical to reconcile_occurrences.py (standalone scripts convention)
POSTING_LAG_DAYS = 3
# byte-identical to reconcile_occurrences.py (standalone scripts convention)
DATE_WINDOW_DAYS = 7
# byte-identical to reconcile_occurrences.py (standalone scripts convention)
DIRECTION_DEBIT = "debit"
DIRECTION_CREDIT = "credit"

# byte-identical to reconcile_occurrences.py (standalone scripts convention)
MIN_PERIOD = "2021-01"

# byte-identical to reconcile_occurrences.py (standalone scripts convention)
FINANCES_SCOPE = "edaef650-8277-47d6-895c-0f200882535e"
# byte-identical to reconcile_occurrences.py (standalone scripts convention)
CANARY_ENTITY = "core_87d23192-3558-40e2-b480-c698f457a7fb"
# byte-identical to reconcile_occurrences.py (standalone scripts convention)
TRIAGE_SCOPE = "2d58e049-6202-4c57-beeb-83f71ada6a9b"

# byte-identical to reconcile_occurrences.py (standalone scripts convention)
AGENT_ENV_FILE = os.path.expanduser(
    "~/.config/memogarden/agents.d/js-xiaomi-zcode.env")
# byte-identical to reconcile_occurrences.py (standalone scripts convention)
DEFAULT_JOURNAL_DIR = os.path.expanduser(
    "~/.cache/memogarden-recon/occurrence")

# byte-identical to reconcile_occurrences.py (standalone scripts convention)
HTTP_TIMEOUT = 45
# byte-identical to reconcile_occurrences.py (standalone scripts convention)
RETRY_SLEEP_S = 2
# byte-identical to reconcile_occurrences.py (standalone scripts convention)
MAX_CONSECUTIVE_FAILURES = 20

# byte-identical to reconcile_occurrences.py (standalone scripts convention)
DEFAULT_DATA_DIR = os.environ.get("MEMOGARDEN_DATA_DIR") or os.path.expanduser(
    "~/.local/share/memogarden")

# Split-charge journal home (NOT the copied occurrence default above —
# this script's resume journal lives under the split/ recon dir).
DEFAULT_SPLIT_JOURNAL_DIR = os.path.expanduser(
    "~/.cache/memogarden-recon/split")

# A same-day (or small-lag) pool larger than this makes subset
# enumeration unreasonable — the row is skipped and counted
# (skipped_pool_too_big), never half-guessed.
SPLIT_POOL_CAP = 40

# byte-identical to reconcile_occurrences.py (standalone scripts convention)
TARGET_RE = re.compile(r"^stmt_row:([^#]+)#\^([^:]+):(.+)$")

# byte-identical to reconcile_occurrences.py (standalone scripts convention)
ARTIFACT_SQL = """
SELECT uuid, data
  FROM entity
 WHERE type = 'Artifact'
   AND superseded_by IS NULL
   AND json_extract(data, '$.doc_class') = 'statement'
   AND json_array_length(data, '$.tables') > 0
"""

# byte-identical to reconcile_occurrences.py (standalone scripts convention)
TX_SQL = """
SELECT uuid,
       json_extract(data, '$.transaction_date'),
       json_extract(data, '$.amount'),
       json_extract(data, '$.description')
  FROM entity
 WHERE type = 'Transaction'
   AND superseded_by IS NULL
 ORDER BY created_at DESC, uuid
"""


# ============================================================================
# Pure helpers (deployed matcher semantics)
# ============================================================================

# byte-identical to reconcile_occurrences.py (standalone scripts convention)
def parse_date(value: str | None) -> date | None:
    """Deployed `_parse_date`: YYYY-MM-DD prefix (len >= 10) via
    datetime.date; None when missing/short/unparseable."""
    if not value or len(value) < 10:
        return None
    try:
        return date.fromisoformat(value[:10])
    except (TypeError, ValueError):
        return None


# byte-identical to reconcile_occurrences.py (standalone scripts convention)
def near_date(row_date: str | None, tx_date: str | None,
              exact: bool) -> bool:
    """Deployed posting-lag signal (±3 days, never for exact; missing
    or unparseable dates are never near)."""
    if exact:
        return False
    if not row_date or not tx_date \
            or len(row_date) < 10 or len(tx_date) < 10:
        return False
    try:
        row_d = date.fromisoformat(row_date[:10])
        tx_d = date.fromisoformat(tx_date[:10])
    except (TypeError, ValueError):
        return False
    return abs((tx_d - row_d).days) <= POSTING_LAG_DAYS


# byte-identical to reconcile_occurrences.py (standalone scripts convention)
def desc_overlap(row_desc: str | None, tx_desc: str | None) -> float:
    """Deployed `_desc_overlap`: Jaccard token overlap, 0.0 when either
    side has no tokens."""
    row_tokens = set((row_desc or "").lower().split())
    tx_tokens = set((tx_desc or "").lower().split())
    if not row_tokens or not tx_tokens:
        return 0.0
    return len(row_tokens & tx_tokens) / len(row_tokens | tx_tokens)


def _cents(x: float) -> int:
    """Integer-cents arithmetic (spec: amt_cents = int(round(x*100)));
    display-rounding drift is bounded by AMOUNT_TOLERANCE (~1 cent)."""
    return int(round(x * 100))


def _plan_order_key(period: str | None, artifact: str, table_fp: str,
                    row_key: str) -> tuple:
    """(period desc, artifact, table_fp, row_key) — newest first; the
    subset-sum scan and the apply path use the SAME ordering (with
    sorted(..., reverse=True), exactly like the occurrence apply)."""
    return (period or "", artifact or "", table_fp or "", row_key or "")


# ============================================================================
# Pure core: per-day subset-sum with unique-subset rule
# ============================================================================

def find_split_charges(rows: dict, txs: dict, lag_days: int = 0,
                       max_parts: int = 3,
                       direction: str | None = None) -> tuple[dict, dict]:
    """Subset-sum assignment over same-day unconsumed pools. Pure —
    no DB, no network.

    direction: optional CLI direction filter (--direction debit|credit);
          when set, only rows of THAT direction are scanned — rows of
          the other direction go to open_rows with reason
          skipped_direction_filter (counted, never scanned). None
          (default) = both directions, the historical behavior.

    rows: {row_id: row dict} shaped exactly like load_corpus() returns
          (keys artifact, label, period, table_fp, row_key, date, desc,
          amount (float), meaning, direction ('debit'/'credit'), pointer);
          row_id is the (artifact, table_fp, row_key) address tuple.
    txs:  {tx_uuid: tx dict} — the ELIGIBLE pool as load_corpus() returns
          it: unconsumed, dated-or-not, >= 2021; keys {"transaction_date",
          "amount" (float), "description"}. Consumed txs never enter this
          dict, so uniqueness is judged over the eligible pool only.

    Returns (assignments, open_rows):
      assignments: {row_id: record} — rows with exactly ONE distinct
          qualifying split subset (size 2..max_parts) and NO exact
          singleton competitor. Record: {pointer, artifact, table_fp,
          row_key, period, row_date, row_amount, direction, txs (sorted
          uuids), tx_amounts, tx_dates, tx_descs, sum, diff_cents,
          parts, note}.
      open_rows: {row_id: {"reason", "pool", "n_subsets"}} — reason in
          skipped_dateless / skipped_no_direction / skipped_pool_too_big /
          ambiguous_subset / no_subset.
    """
    assignments: dict = {}
    open_rows: dict = {}
    ordered = sorted(rows, key=lambda rid: _plan_order_key(
        rows[rid].get("period"), rows[rid].get("artifact"),
        rows[rid].get("table_fp"), rows[rid].get("row_key")), reverse=True)
    for rid in ordered:
        row = rows[rid]
        row_d = parse_date(row.get("date"))
        if row_d is None:
            # A same-day constraint is meaningless without a row date.
            open_rows[rid] = {"reason": "skipped_dateless", "pool": None,
                              "n_subsets": 0}
            continue
        row_direction = row.get("direction")
        if row_direction not in (DIRECTION_DEBIT, DIRECTION_CREDIT):
            # Unconstrained direction is too risky for subset-sum.
            open_rows[rid] = {"reason": "skipped_no_direction",
                              "pool": None, "n_subsets": 0}
            continue
        if direction is not None and row_direction != direction:
            # --direction CLI filter: rows of the OTHER direction are
            # eligible but not scanned — counted, never guessed at.
            open_rows[rid] = {"reason": "skipped_direction_filter",
                              "pool": None, "n_subsets": 0}
            continue
        row_cents = abs(_cents(row["amount"]))

        # --- pool: unconsumed (by corpus construction), date-parseable,
        # within lag_days, direction-consistent; uuid-sorted so subset
        # enumeration is deterministic. ---
        pool = []
        for tid in sorted(txs):
            t = txs[tid]
            t_amount = t.get("amount")
            if t_amount is None:
                continue
            # Direction hard filter (deployed, ruling 2026-12-10):
            # debit row <-> negative tx, credit row <-> positive tx
            # (tx direction IS the amount sign).
            if row_direction == DIRECTION_DEBIT and t_amount >= 0:
                continue
            if row_direction == DIRECTION_CREDIT and t_amount <= 0:
                continue
            t_d = parse_date(t.get("transaction_date"))
            if t_d is None:
                continue
            if abs((t_d - row_d).days) > lag_days:
                continue
            pool.append(tid)
        if len(pool) > SPLIT_POOL_CAP:
            open_rows[rid] = {"reason": "skipped_pool_too_big",
                              "pool": len(pool), "n_subsets": 0}
            continue

        # --- enumerate split subsets of size 2..max_parts (spec step 2),
        # then judge uniqueness over qualifying splits PLUS exact
        # singletons (spec test (b): a same-day tx equal to the full row
        # amount is a competing 1:1 explanation and blocks the split;
        # the singleton itself is never assigned). ---
        qualifying: set = set()
        for k in range(2, max_parts + 1):
            for combo in combinations(pool, k):
                s = sum(_cents(txs[tid]["amount"]) for tid in combo)
                if abs(abs(s) - row_cents) <= 1:
                    qualifying.add(frozenset(combo))
        singletons = sum(
            1 for tid in pool
            if abs(abs(_cents(txs[tid]["amount"])) - row_cents) <= 1)
        if len(qualifying) == 1 and singletons == 0:
            subset = next(iter(qualifying))
            tx_ids = sorted(subset)
            tx_amounts = [txs[tid]["amount"] for tid in tx_ids]
            tx_dates = [txs[tid]["transaction_date"] for tid in tx_ids]
            tx_descs = [txs[tid]["description"] for tid in tx_ids]
            sum_cents = sum(_cents(txs[tid]["amount"]) for tid in tx_ids)
            total_f = round(sum(txs[tid]["amount"] for tid in tx_ids), 2)
            note = "split-charge %s: subset-sum n=%d (%s = %.2f)" % (
                row["date"][:10], len(tx_ids),
                " + ".join("%.2f" % a for a in tx_amounts), row["amount"])
            assignments[rid] = {
                "pointer": row["pointer"],
                "artifact": row["artifact"],
                "table_fp": row["table_fp"],
                "row_key": row["row_key"],
                "period": row.get("period"),
                "row_date": row["date"],
                "row_amount": row["amount"],
                "direction": row_direction,
                "txs": tx_ids,
                "tx_amounts": tx_amounts,
                "tx_dates": tx_dates,
                "tx_descs": tx_descs,
                "sum": total_f,
                "diff_cents": abs(sum_cents) - row_cents,
                "parts": len(tx_ids),
                "note": note,
            }
        elif len(qualifying) + singletons >= 2:
            open_rows[rid] = {"reason": "ambiguous_subset",
                              "pool": len(pool),
                              "n_subsets": len(qualifying) + singletons}
        else:
            # 0 qualifying subsets — or exactly one SINGLETON and no
            # split: a lone 1:1 match is not a split-charge (the
            # occurrence linker's domain).
            open_rows[rid] = {"reason": "no_subset", "pool": len(pool),
                              "n_subsets": len(qualifying) + singletons}
    return assignments, open_rows


def cross_row_contentions(assignments: dict) -> dict:
    """Rows whose assigned tx sets intersect another row's assigned tx
    set -> {row_id: [other row_ids]}. NOT resolved here — reported in
    the dry plan; resolved at apply time by consumption (first row to
    apply consumes; the later row's pre-POST re-verify skips it)."""
    rids = list(assignments)
    involved: dict = {}
    for i, rid in enumerate(rids):
        for other in rids[i + 1:]:
            if set(assignments[rid]["txs"]) & set(assignments[other]["txs"]):
                involved.setdefault(rid, []).append(other)
                involved.setdefault(other, []).append(rid)
    return involved


# ============================================================================
# DB plumbing (strictly read-only)
# ============================================================================

# byte-identical to reconcile_occurrences.py (standalone scripts convention)
def open_ro(db_path: str) -> sqlite3.Connection:
    """Open a SQLite file strictly read-only (URI mode=ro + query_only)."""
    if not os.path.exists(db_path):
        sys.exit(f"error: {db_path} does not exist")
    uri = "file:" + pathname2url(os.path.abspath(db_path)) + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.execute("PRAGMA query_only = ON")
    return conn


# adapted from reconcile_occurrences.py — byte-copy MINUS the
# family_of/label-institution decoration (standalone scripts convention;
# the split-charge report keys on pointers/dates/amounts, not merchant
# families, and family_of is NOT part of this script's byte-copy set).
def load_corpus(core_path: str, soil_path: str) -> tuple[dict, dict, dict, dict]:
    """Load the split-charge corpus from live core.db + soil.db.

    Returns (rows, txs, snapshot, stats):
      rows: {row_id: row dict} — the linkable corpus (same exclusions
            as the occurrence linker; split-charge-specific eligibility
            is applied in find_split_charges and counted there).
      txs: {tx_id: tx dict} — live unconsumed post-2021 txs.
      snapshot: edge snapshot from load_edges_snapshot().
      stats: counters for the report (exclusions at every stage).
    """
    core = open_ro(core_path)
    soil = open_ro(soil_path)
    stats = Counter()
    try:
        snapshot = load_edges_snapshot(soil)
        stats["reconciled_edges"] = len(snapshot["reconciled_rows"])
        stats["consumed_txs"] = len(snapshot["consumed_txs"])
        stats["bad_targets"] = snapshot["bad_targets"]

        # --- transactions ---
        txs: dict = {}
        for uuid, tx_date, tx_amount, tx_desc in core.execute(TX_SQL):
            stats["txs_live"] += 1
            if uuid in snapshot["consumed_txs"]:
                stats["txs_consumed"] += 1
                continue
            amount_f = None
            if tx_amount is not None:
                try:
                    amount_f = float(tx_amount)
                except (TypeError, ValueError):
                    amount_f = None
            if amount_f is None:
                stats["txs_amount_null"] += 1
                continue
            if tx_date and len(tx_date) >= 4 and tx_date[:4] < "2021":
                stats["txs_pre2021"] += 1
                continue
            if not tx_date:
                stats["txs_dateless"] += 1
            txs[uuid] = {
                "transaction_date": tx_date or "",
                "amount": amount_f,
                "description": tx_desc or "",
            }

        # --- statement rows ---
        rows: dict = {}
        for artifact_uuid, data_raw in core.execute(ARTIFACT_SQL):
            try:
                data = json.loads(data_raw)
            except Exception:
                stats["artifact_errors"] += 1
                continue
            cls = data.get("classification") or {}
            period = cls.get("period")
            stats["artifacts_scanned"] += 1
            old_period = (not period) or period < MIN_PERIOD
            if old_period:
                stats["artifacts_ignored_period"] += 1
            for table in data.get("tables") or []:
                table_fp = table.get("table_fp")
                for row in table.get("rows") or []:
                    stats["rows_scanned"] += 1
                    if row.get("amount") is None:
                        stats["rows_amount_null"] += 1
                        continue
                    try:
                        amount_f = float(row["amount"])
                    except (TypeError, ValueError):
                        stats["rows_amount_unparseable"] += 1
                        continue
                    addr = (artifact_uuid, table_fp, row.get("row_key"))
                    if addr in snapshot["reconciled_rows"]:
                        stats["rows_already_reconciled"] += 1
                        continue
                    if addr in snapshot["superseded_rows"]:
                        stats["rows_superseded"] += 1
                        continue
                    if addr in snapshot["explained_rows"]:
                        stats["rows_explained"] += 1
                        continue
                    if old_period:
                        stats["rows_old_period"] += 1
                        continue
                    rows[addr] = {
                        "artifact": artifact_uuid,
                        "label": data.get("label"),
                        "period": period,
                        "table_fp": table_fp,
                        "row_key": row.get("row_key"),
                        "date": row.get("date"),
                        "desc": row.get("desc"),
                        "amount": amount_f,
                        "meaning": row.get("meaning"),
                        "direction": row.get("direction"),
                        "pointer": "stmt_row:%s#^%s:%s" % addr,
                    }
    finally:
        core.close()
        soil.close()
    return rows, txs, snapshot, stats


# copied verbatim from reconcile_occurrences.py — the corpus contract
# (exclude reconciled / row-superseded / explained rows + consumed txs)
# needs this relation snapshot (standalone scripts convention)
def load_edges_snapshot(soil: sqlite3.Connection) -> dict:
    """Parse reconciled_by / explained_by / row-superseded_by relations.

    Returns {reconciled_rows, consumed_txs, explained_rows,
    superseded_rows, bad_targets} where row sets hold
    (artifact, table_fp, row_key) tuples and consumed_txs holds plain
    tx uuids."""
    recon_rows, recon_txs = set(), set()
    bad_targets = 0
    for target, source in soil.execute(
            "SELECT target, source FROM system_relation "
            "WHERE kind = 'reconciled_by'"):
        m = TARGET_RE.match(target or "")
        if m:
            recon_rows.add((m.group(1), m.group(2), m.group(3)))
        else:
            bad_targets += 1
        recon_txs.add(source)
    explained = set()
    for (target,) in soil.execute(
            "SELECT target FROM system_relation WHERE kind = 'explained_by'"):
        m = TARGET_RE.match(target or "")
        if m:
            explained.add((m.group(1), m.group(2), m.group(3)))
    superseded = set()
    for (source,) in soil.execute(
            "SELECT source FROM system_relation WHERE kind = 'superseded_by' "
            "AND source_type = 'stmt_row'"):
        m = TARGET_RE.match(source or "")
        if m:
            superseded.add((m.group(1), m.group(2), m.group(3)))
    return {
        "reconciled_rows": recon_rows,
        "consumed_txs": recon_txs,
        "explained_rows": explained,
        "superseded_rows": superseded,
        "bad_targets": bad_targets,
    }


# ============================================================================
# Dry-run report
# ============================================================================

def cmd_dry(args, stats, rows, txs, assignments, open_rows) -> None:
    total = len(rows)
    assigned = len(assignments)
    reason_counts = Counter(o["reason"] for o in open_rows.values())
    skips = (reason_counts.get("skipped_dateless", 0)
             + reason_counts.get("skipped_no_direction", 0)
             + reason_counts.get("skipped_pool_too_big", 0)
             + reason_counts.get("skipped_direction_filter", 0))
    contention = cross_row_contentions(assignments)

    def plan_sorted(rids):
        return sorted(rids, key=lambda rid: _plan_order_key(
            rows[rid].get("period"), rows[rid].get("artifact"),
            rows[rid].get("table_fp"), rows[rid].get("row_key")),
            reverse=True)

    print("== split-charge reconciliation linker — DRY PLAN ==")
    print(f"core.db   : {args.data_dir}/core.db  (read-only)")
    print(f"soil.db   : {args.data_dir}/soil.db  (read-only)")
    print(f"elapsed   : {stats['elapsed_s']:.2f}s")
    print(f"params    : --lag-days {args.lag_days} "
          f"(0 = same calendar day, cap {POSTING_LAG_DAYS}) | "
          f"--max-parts {args.max_parts} | "
          f"--direction {args.direction or 'both'}")
    print()
    print("-- corpus --")
    print(f"  statement artifacts scanned      : {stats['artifacts_scanned']}"
          f"  (pre-2021/no-period ignored: {stats['artifacts_ignored_period']},"
          f" parse errors: {stats['artifact_errors']})")
    print(f"  statement rows scanned           : {stats['rows_scanned']}"
          f"  (amount-null: {stats['rows_amount_null']})")
    print(f"  excluded: reconciled {stats['rows_already_reconciled']}"
          f" | row-superseded {stats['rows_superseded']}"
          f" | explained {stats['rows_explained']}"
          f" | pre-2021/none period {stats['rows_old_period']}")
    print(f"  split-charge skips               :"
          f" dateless {reason_counts.get('skipped_dateless', 0)}"
          f" | no-direction {reason_counts.get('skipped_no_direction', 0)}"
          f" | pool-too-big {reason_counts.get('skipped_pool_too_big', 0)}"
          f" | direction-filter "
          f"{reason_counts.get('skipped_direction_filter', 0)}")
    print(f"  ELIGIBLE ROWS (subset-sum scan)  : {total - skips}")
    print(f"  txs live                         : {stats['txs_live']}"
          f"  (consumed by reconciled_by: {stats['txs_consumed']},"
          f" amount-null: {stats['txs_amount_null']},"
          f" pre-2021: {stats['txs_pre2021']},"
          f" dateless: {stats['txs_dateless']})")
    print(f"  TX POOL (unconsumed)             : {len(txs)}")
    print()
    print(f"-- assignment plan -- {assigned} assignments")
    for rid in plan_sorted(assignments):
        a = assignments[rid]
        print(f"  [{a['artifact'][:8]}/{a['table_fp']}:{a['row_key']}] "
              f"p={a['period']} {a['row_date']} amt={a['row_amount']} "
              f"{a['direction']} parts={a['parts']}")
        for d, amt, desc in zip(a["tx_dates"], a["tx_amounts"],
                                a["tx_descs"]):
            print(f"      {d} {amt:>10.2f}  {(desc or '')[:48]}")
        print(f"      sum={a['sum']} diff_cents={a['diff_cents']}")
        print(f"      note: {a['note']}")
    print()
    print("-- open rows --")
    print(f"  total open: {len(open_rows)}"
          + " |".join(f"  {r}: {reason_counts.get(r, 0)}"
                      for r in ("ambiguous_subset", "no_subset")))
    ambiguous = plan_sorted(
        rid for rid, o in open_rows.items()
        if o["reason"] == "ambiguous_subset")
    print(f"  ambiguous examples (top {min(5, len(ambiguous))}):")
    for rid in ambiguous[:5]:
        row = rows[rid]
        print(f"    p={row['period']} {row['date']} amt={row['amount']} "
              f"n_subsets={open_rows[rid]['n_subsets']} "
              f"pool={open_rows[rid]['pool']} "
              f"{(row['desc'] or '')[:40]}")
    print()
    print("-- cross-row contention --")
    print(f"  rows involved: {len(contention)}"
          f"  (reported only; apply-time consumption resolves it:"
          f" first row to apply consumes, later rows re-verified pre-POST)")
    for rid in sorted(contention)[:5]:
        row = rows[rid]
        others = ", ".join(f"{rows[o]['table_fp']}:{rows[o]['row_key']}"
                           for o in contention[rid])
        print(f"    [{row['artifact'][:8]}/{row['table_fp']}:"
              f"{row['row_key']}] overlaps {others}")

    if args.json_out:
        report = {
            "meta": {
                "data_dir": args.data_dir,
                "mode": "dry",
                "elapsed_s": round(stats["elapsed_s"], 3),
                "lag_days": args.lag_days,
                "max_parts": args.max_parts,
                "direction": args.direction,
                "algorithm": "unique subset-sum over same-day "
                             "unconsumed tx pools",
            },
            "corpus_stats": {k: v for k, v in stats.items()
                             if k != "elapsed_s"},
            "assignments": [assignments[rid] for rid in
                            plan_sorted(assignments)],
            "open": [{
                "artifact": rows[rid]["artifact"],
                "table_fp": rows[rid]["table_fp"],
                "row_key": rows[rid]["row_key"],
                "period": rows[rid]["period"],
                "reason": o["reason"],
                "pool": o["pool"],
                "n_subsets": o["n_subsets"],
            } for rid, o in open_rows.items()],
            "cross_row_contention": {
                "rows": len(contention),
                "row_keys": [list(rid) for rid in
                             plan_sorted(contention)],
            },
        }
        with open(args.json_out, "w", encoding="utf-8") as fh:
            json.dump(report, fh, indent=2, ensure_ascii=False)
            fh.write("\n")
        print(f"\nfull plan -> {args.json_out}")


# ============================================================================
# Apply phase (agent-attributed HTTP writes)
# ============================================================================

# byte-identical to reconcile_occurrences.py (standalone scripts convention)
def load_credentials(env_path: str = AGENT_ENV_FILE) -> tuple[str, str]:
    """MEMOGARDEN_URL / MEMOGARDEN_API_KEY from env, else the agent
    env file."""
    url = os.environ.get("MEMOGARDEN_URL")
    key = os.environ.get("MEMOGARDEN_API_KEY")
    if url and key:
        return url, key
    if not os.path.exists(env_path):
        sys.exit(f"error: credentials not in env and {env_path} missing")
    with open(env_path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            k, v = k.strip(), v.strip()
            if k == "MEMOGARDEN_URL" and not url:
                url = v
            elif k == "MEMOGARDEN_API_KEY" and not key:
                key = v
    if not url or not key:
        sys.exit("error: MEMOGARDEN_URL / MEMOGARDEN_API_KEY not resolved")
    return url, key


# byte-identical to reconcile_occurrences.py (standalone scripts convention)
def mg_post(url: str, key: str, payload: dict,
            timeout: int = HTTP_TIMEOUT) -> tuple[int | None, str]:
    """One POST /mg -> (http_code|None, body_str). urllib, stdlib only."""
    req = urlrequest.Request(
        url.rstrip("/") + "/mg",
        data=json.dumps(payload).encode("utf-8"),
        headers={"X-API-Key": key, "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urlrequest.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urlerror.HTTPError as e:
        try:
            body = e.read().decode("utf-8", "replace")
        except Exception:
            body = ""
        return e.code, body
    except (urlerror.URLError, OSError, TimeoutError) as e:
        return None, str(e)


# byte-identical to reconcile_occurrences.py (standalone scripts convention)
class Journal:
    """Append-only JSONL resume journal (flush per line)."""

    def __init__(self, path: str):
        self.path = path
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self._fh = open(path, "a", encoding="utf-8")

    def done_keys(self) -> set:
        done = set()
        try:
            with open(self.path, encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        e = json.loads(line)
                    except Exception:
                        continue
                    if e.get("ok") is True and e.get("resume_key"):
                        done.add(tuple(e["resume_key"]))
        except FileNotFoundError:
            pass
        return done

    def write(self, entry: dict) -> None:
        self._fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        self._fh.flush()

    def close(self) -> None:
        self._fh.close()


# byte-identical to reconcile_occurrences.py (standalone scripts convention)
def tx_consumed_now(soil: sqlite3.Connection, tx_plain: str) -> bool:
    """Fresh read: has this tx become the source of a reconciled_by
    edge since the plan was computed? (corpus moves under you)"""
    cur = soil.execute(
        "SELECT 1 FROM system_relation WHERE kind = 'reconciled_by' "
        "AND source = ? LIMIT 1", (tx_plain,))
    return cur.fetchone() is not None


# byte-identical to reconcile_occurrences.py (standalone scripts convention)
def row_reconciled_now(soil: sqlite3.Connection, pointer: str) -> bool:
    cur = soil.execute(
        "SELECT 1 FROM system_relation WHERE kind = 'reconciled_by' "
        "AND target = ? LIMIT 1", (pointer,))
    return cur.fetchone() is not None


def _done_txs_by_key(journal_path: str) -> dict:
    """{resume_key_tuple: set of tx uuids with an ok:true POST entry}.

    Row-level resume: a row counts as done only when EVERY tx of its
    planned subset has an ok entry under its resume key; a partial row
    re-applies the full subset (see apply_assignments). Journal entries
    without a "tx" field (row-level skips) never enter these sets."""
    done: dict = {}
    try:
        with open(journal_path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    e = json.loads(line)
                except Exception:
                    continue
                if e.get("ok") is True and e.get("resume_key") \
                        and e.get("tx"):
                    done.setdefault(tuple(e["resume_key"]),
                                    set()).add(e["tx"])
    except FileNotFoundError:
        pass
    return done


def apply_assignments(assignments: dict, soil_path: str,
                      journal_path: str, log=print) -> dict:
    """Apply the plan via POST /mg with full frame discipline.

    Returns a stats dict. Never writes to any database: re-verification
    reads soil.db via open_ro(), writes go through the Semantic API so
    they are agent-attributed. One reconcile POST PER TX of each subset,
    in sorted-uuid order."""
    url, key = load_credentials()
    journal = Journal(journal_path)
    done_txs = _done_txs_by_key(journal_path)
    soil = open_ro(soil_path)
    stats = {"rows_applied": 0, "applied": 0, "created": 0,
             "skipped_done": 0, "skipped_consumed": 0,
             "skipped_reconciled": 0, "failed": 0, "aborted": False,
             "frame_ok": False}
    consecutive_failures = 0

    ordered = sorted(assignments, key=lambda rid: _plan_order_key(
        assignments[rid].get("period"), assignments[rid]["artifact"],
        assignments[rid]["table_fp"], assignments[rid]["row_key"]),
        reverse=True)

    frame_state = "not-entered"
    try:
        # --- frame discipline: enter Finances scope + canary ---
        code, body = mg_post(url, key, {"op": "enter",
                                        "scope": FINANCES_SCOPE})
        ok = code == 200 and json.loads(body or "{}").get("ok") is True
        if not ok:
            stats["failed"] += 1
            log(f"ABORT: frame enter failed http={code} body={body[:200]}")
            return stats
        frame_state = "finances"
        code, body = mg_post(url, key, {"op": "get", "target": CANARY_ENTITY})
        ok = code == 200 and json.loads(body or "{}").get("ok") is True
        if not ok:
            stats["failed"] += 1
            log(f"ABORT: canary get failed http={code} body={body[:200]}")
            return stats
        stats["frame_ok"] = True

        for rid in ordered:
            a = assignments[rid]
            resume_key = [a["artifact"], a["table_fp"], a["row_key"]]
            base = {
                "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "resume_key": resume_key,
                "txs": a["txs"],
            }
            # Resume is ROW-level: done ONLY when every planned tx of
            # the subset has an ok journal entry under this resume key.
            # A partial row (some POSTs landed before an abort) re-applies
            # the FULL subset — the reconcile op is idempotent per
            # (tx, row) pair, so the duplicate re-POSTs are safe.
            if set(a["txs"]) <= done_txs.get(tuple(resume_key), set()):
                stats["skipped_done"] += 1
                journal.write({**base, "ok": True,
                               "skip": "already applied (resume)"})
                continue
            # Fresh read-only re-verify (corpus moves under you): the row
            # must still be open and EVERY subset tx still unconsumed.
            if row_reconciled_now(soil, a["pointer"]):
                stats["skipped_reconciled"] += 1
                journal.write({**base, "ok": False,
                               "skip": "row reconciled"})
                continue
            consumed = [t for t in a["txs"] if tx_consumed_now(soil, t)]
            if consumed:
                stats["skipped_consumed"] += 1
                journal.write({**base, "ok": False, "skip": "tx consumed",
                               "tx_consumed": consumed})
                continue
            row_failed = False
            for tx in a["txs"]:  # sorted-uuid order (fixed at find time)
                payload = {
                    "op": "reconcile",
                    "tx": tx,
                    "artifact": a["artifact"],
                    "table_fp": a["table_fp"],
                    "row_key": a["row_key"],
                    "match_method": "candidate",
                    "note": a["note"],
                }
                result = None
                for attempt in (1, 2):
                    code, body = mg_post(url, key, payload)
                    try:
                        parsed = json.loads(body)
                    except Exception:
                        parsed = {}
                    ok = bool(parsed.get("ok")) and code == 200
                    result_inner = parsed.get("result")
                    result_inner = (result_inner
                                    if isinstance(result_inner, dict) else {})
                    result = {**base, "tx": tx, "http_code": code,
                              "ok": ok, "created": result_inner.get("created"),
                              "relation": result_inner.get("relation"),
                              "error": parsed.get("error"), "attempt": attempt}
                    if ok:
                        break
                    if attempt == 1 and code is not None and 500 <= code < 600:
                        time.sleep(RETRY_SLEEP_S)
                        continue
                    break  # 4xx / transport error: no retry
                journal.write(result)
                if result["ok"]:
                    stats["applied"] += 1
                    if result.get("created"):
                        stats["created"] += 1
                    consecutive_failures = 0
                else:
                    stats["failed"] += 1
                    row_failed = True
                    consecutive_failures += 1
                    log(f"FAIL {a['table_fp']}:{a['row_key']} tx={tx} "
                        f"http={result['http_code']} "
                        f"err={json.dumps(result['error'])[:120]}")
                    if consecutive_failures > MAX_CONSECUTIVE_FAILURES:
                        stats["aborted"] = True
                        log(f"ABORT: {consecutive_failures} consecutive "
                            f"failures; remaining assignments untouched")
                        break
            if not row_failed:
                stats["rows_applied"] += 1
            if stats["aborted"]:
                break
    finally:
        # --- restore the operator's working frame (Triage) ---
        if frame_state == "finances":
            code, body = mg_post(url, key, {"op": "enter",
                                            "scope": TRIAGE_SCOPE})
            frame_state = "triage" if code == 200 else f"restore-failed-{code}"
        stats["frame_state"] = frame_state
        soil.close()
        journal.close()
    return stats


# ============================================================================
# main
# ============================================================================

def compute_plan(args) -> dict:
    t0 = time.perf_counter()
    rows, txs, snapshot, stats = load_corpus(
        os.path.join(args.data_dir, "core.db"),
        os.path.join(args.data_dir, "soil.db"))
    assignments, open_rows = find_split_charges(
        rows, txs, lag_days=args.lag_days, max_parts=args.max_parts,
        direction=args.direction)
    stats["elapsed_s"] = time.perf_counter() - t0
    return {"rows": rows, "txs": txs, "snapshot": snapshot,
            "stats": stats, "assignments": assignments,
            "open_rows": open_rows}


def main(argv: list | None = None) -> None:
    ap = argparse.ArgumentParser(
        description="Split-charge reconciliation linker "
                    "(dry plan by default).")
    ap.add_argument("--data-dir", default=DEFAULT_DATA_DIR,
                    help="MemoGarden data dir holding core.db + soil.db")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--dry", action="store_true", default=True,
                   help="compute + print the plan only (default)")
    g.add_argument("--apply", action="store_true",
                   help="POST the plan via /mg reconcile (agent-attributed)")
    ap.add_argument("--lag-days", type=int, default=0,
                    help="max |tx_date - row_date| in days "
                         "(0 = same calendar day; cap %d, the deployed "
                         "posting-lag ruling)" % POSTING_LAG_DAYS)
    ap.add_argument("--max-parts", type=int, default=3,
                    help="largest subset size to enumerate (>= 2)")
    ap.add_argument("--direction",
                    choices=(DIRECTION_DEBIT, DIRECTION_CREDIT),
                    default=None,
                    help="only scan rows of this direction "
                         "(default: both)")
    ap.add_argument("--json-out", default=None,
                    help="dump the full dry plan as JSON")
    ap.add_argument("--journal",
                    default=os.path.join(DEFAULT_SPLIT_JOURNAL_DIR,
                                         "split-apply-log.jsonl"),
                    help="apply resume journal (JSONL)")
    args = ap.parse_args(argv)
    if args.lag_days < 0 or args.lag_days > POSTING_LAG_DAYS:
        ap.error(f"--lag-days must be 0..{POSTING_LAG_DAYS} "
                 f"(posting-lag ruling), got {args.lag_days}")
    if args.max_parts < 2:
        ap.error("--max-parts must be >= 2 (a split-charge has at least "
                 f"2 parts), got {args.max_parts}")

    plan = compute_plan(args)
    cmd_dry(args, plan["stats"], plan["rows"], plan["txs"],
            plan["assignments"], plan["open_rows"])

    if args.apply:
        if not plan["assignments"]:
            print("\n--apply: nothing to apply (0 assignments)")
            return
        n_posts = sum(a["parts"] for a in plan["assignments"].values())
        print(f"\n--apply: posting {n_posts} reconcile ops across "
              f"{len(plan['assignments'])} rows (frame: Finances -> "
              f"canary -> Triage restore)...")
        stats = apply_assignments(
            plan["assignments"],
            os.path.join(args.data_dir, "soil.db"), args.journal)
        print("apply stats: " + json.dumps(stats))
        if stats.get("aborted") or stats.get("failed"):
            sys.exit(1)


if __name__ == "__main__":
    main()
