#!/usr/bin/env python3
"""Occurrence-aware reconciliation linker (S4 assignment; read-only dry
plan by default, agent-attributed apply via the /mg Semantic API).

Replicates the deployed match.candidates hard filters exactly
(api/handlers/reconcile.py: amount ±0.011, date window = row date ±7
days when the row date parses — operator ruling 2026-12-10, "rows and
their transactions should not be more than a week apart"; dateless
rows fall back to the classification.period ±1 month window on month
prefixes —, direction hard filter — operator ruling 2026-12-10, "debit
should match debit and credit should match credit": a 'debit' row only
matches txs with amount < 0, a 'credit' row only amount > 0, unknown
row direction unconstrained —, score = max(desc Jaccard, meaning
Jaccard vs tx description), low_confidence < 0.3, exact_date = full
date equality, near_date = ±3 posting-lag days never for exact and
never for missing/unparseable dates) — then fixes the flaw that made
the first auto-link pass (S1∪S2 argmax + collision guard,
~/.cache/memogarden-recon/) refuse every recurring same-amount pool:
per-row argmax is blind to GLOBAL tx consumption. Recurring merchants
(Zero1 14.13 monthly, Ya Kun 12.60, McDonald's doubles) put 2-3
same-amount confident candidates in every row's window, so every such
row was classified S4 (>= 2 confident candidates) and left open.

THE ALGORITHM — iterated unique-assignment to fixpoint (deterministic):

  Corpus rows: live statement artifact rows (doc_class='statement',
  artifact superseded_by NULL, >= 1 table) with amount != null
  (parseable float), artifact classification.period >= 2021-01
  (missing/unparseable period is ignored like the first pass did:
  `old_period = (not period) or period < MIN_PERIOD`), the row pointer
  NOT already the target of a reconciled_by edge, NOT the target of an
  explained_by edge, and NOT the source of a row-level superseded_by
  relation (source_type 'stmt_row').

  Txs: live Transaction entities (superseded_by NULL) with parseable
  amount, NOT already the source of any reconciled_by edge (consumed —
  one tx may serve at most one row), transaction_date year >= 2021
  (pre-2021 txs excluded from matching; date-less txs can never pass a
  month-prefix window and are excluded de facto, reported separately).

  Candidate edge (row, tx): |abs(tx.amount) - row.amount| <= 0.011
  AND tx_date within ± 7 days of the row date when the row date
  parses (deployed hard window; a tx >7d from the row is NO edge at
  all — dateless or malformed tx dates never pass), or for dateless
  rows tx_date month within the row period ± 1 month (deployed
  month-prefix fallback) AND the row↔tx direction rule (row 'debit' ->
  tx amount < 0, row 'credit' -> tx amount > 0; missing/unknown row
  direction unconstrained; tx direction IS the amount sign) AND
  confident (score >= 0.3). Per edge:
  exact_date, near_date (±3d, both dates parseable, never for exact),
  date_match (DD equality; missing row day counts as match).

  Assignment loop (this is the pinned rule, with its interpretation
  spelled out):

    A row is ASSIGNED its tx X when, among its candidate edges
    filtered to UNCONSUMED txs, exactly ONE candidate carries the
    date signal (exact_date OR near_date) — and that candidate is
    confident, which is true by edge construction.

    Interpretation note (reviewed against the spec's win-cases): the
    spec's rule 2 reads "if exactly ONE [unconsumed candidate] remains
    AND (exact_date OR near_date) AND confident -> ASSIGN". Under the
    strict-count reading (exactly one unconsumed candidate at all) the
    pinned win-cases cannot fire: a monthly-recurring pool has 2-3
    unconsumed same-amount candidates in every interior row's ±1-month
    window, and nothing ever assigns (mutual deadlock). Under the
    date-signal-singleton reading used here, the spec's own Zero1
    narrative works exactly as written: the Oct row's three unconsumed
    candidates contain exactly one near candidate (its own month, ±1d
    posting lag) -> assign -> the Nov row's pool then contains exactly
    one date-signaled unconsumed candidate (11-08) -> assign. Rule 3's
    "rows still having >= 2 unconsumed candidates stay OPEN" is kept
    as: >= 2 DATE-SIGNALED unconsumed candidates -> open (true
    recurring ambiguity — e.g. two txs inside the ±3d lag window both
    matching one row — never guess). Candidates without a date signal
    are never linked on (amount alone never links).

    Per pass: every unassigned row computes its unconsumed
    date-signaled set S.
      |S| == 1  -> the row claims that tx.
      |S| >= 2  -> stays open (ambiguous_dates).
      |S| == 0  -> stays open (no_candidates / no_date_signal).
    Multiple rows claiming the SAME tx in one pass (contention):
    resolve by (exact_date desc, near_date desc, score desc,
    period desc, then smallest (artifact, table_fp, row_key) for
    determinism) — one winner; losers re-enter the next pass with the
    tx consumed (they then have 0 unconsumed signaled candidates ->
    stay open). Repeat passes until no assignment lands (fixpoint);
    every pass assigns >= 1 or the loop ends, so termination is
    bounded by min(#rows, #txs).

  STRICTLY never: link on amount alone (no date signal -> no assign);
  link low_confidence (< 0.3 is not even a candidate edge); link
  pre-2021 txs or sub-2021/unknown-period rows; touch reconciled,
  explained or row-superseded rows; assign one tx to two rows
  (consumption is checked at claim time and again immediately before
  each apply POST).

APPLY PHASE (--apply): agent-attributed HTTP writes, exactly the
established pattern (never direct DB writes):

  - credentials: MEMOGARDEN_URL / MEMOGARDEN_API_KEY from the
    environment or parsed from ~/.config/memogarden/agents.d/
    js-xiaomi-zcode.env.
  - frame discipline: POST {"op": "enter", "scope": FINANCES_SCOPE}
    first, then a canary {"op": "get", "target": CANARY_ENTITY} that
    MUST return ok (else abort), then one {"op": "reconcile", ...}
    POST per assignment with match_method "candidate", then restore
    the operator's working frame with {"op": "enter", "scope":
    TRIAGE_SCOPE} in a finally block (restore happens even on abort).
  - resume journal: every attempt appended as one JSONL line
    (--journal, default
    ~/.cache/memogarden-recon/occurrence/occurrence-apply-log.jsonl),
    flushed per line; resume keys (artifact, table_fp, row_key) with a
    prior ok:true entry are skipped on re-run.
  - the corpus moves under you (hourly billy drain): immediately
    before each POST the script re-queries the local soil.db
    READ-ONLY (mode=ro + query_only — reads are safe alongside the
    live server; writes go through the API only) and skips + journal-
    logs the assignment if the tx got consumed meanwhile or the row
    got reconciled meanwhile.
  - 5xx responses are retried exactly once after 2s; more than
    MAX_CONSECUTIVE_FAILURES consecutive failures abort the run
    (circuit breaker, frame still restored).

Standalone: stdlib only, no repo imports. Reads open via
`file:...?mode=ro` URIs + PRAGMA query_only. DRY RUN IS THE DEFAULT —
--apply is explicit and is gated behind the orchestrator's review of
the dry plan.

Usage:
  python3 scripts/reconcile_occurrences.py [--data-dir DIR]
          [--dry | --apply] [--json-out PATH] [--journal PATH]
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
import time
from collections import Counter, defaultdict
from datetime import date
from urllib import error as urlerror
from urllib import request as urlrequest
from urllib.request import pathname2url

# --- deployed constants (api/handlers/reconcile.py) ---
AMOUNT_TOLERANCE = 0.011
LOW_CONFIDENCE_FLOOR = 0.3
POSTING_LAG_DAYS = 3
# Hard date window for dated rows (operator ruling 2026-12-10); txs
# further than this from the row date are not edges at all. Dateless
# rows keep the period ± 1 month window.
DATE_WINDOW_DAYS = 7
# Row `direction` vocabulary (row extractor; tx direction = amount
# sign). NOTE: the FUTURE row↔row nullification matcher (not built)
# pairs the OPPOSITE way — credit nullifies debit — while this
# row↔tx filter is same-direction (see reconcile.py).
DIRECTION_DEBIT = "debit"
DIRECTION_CREDIT = "credit"

# Corpus bounds (operator ruling: statements and txs before 2021-01
# are out of the reconciliation program's scope).
MIN_PERIOD = "2021-01"

# Apply-phase frame discipline (established reconciliation pattern).
FINANCES_SCOPE = "edaef650-8277-47d6-895c-0f200882535e"
CANARY_ENTITY = "core_87d23192-3558-40e2-b480-c698f457a7fb"
TRIAGE_SCOPE = "2d58e049-6202-4c57-beeb-83f71ada6a9b"

AGENT_ENV_FILE = os.path.expanduser(
    "~/.config/memogarden/agents.d/js-xiaomi-zcode.env")
DEFAULT_JOURNAL_DIR = os.path.expanduser(
    "~/.cache/memogarden-recon/occurrence")

HTTP_TIMEOUT = 45
RETRY_SLEEP_S = 2
MAX_CONSECUTIVE_FAILURES = 20

DEFAULT_DATA_DIR = os.environ.get("MEMOGARDEN_DATA_DIR") or os.path.expanduser(
    "~/.local/share/memogarden")

TARGET_RE = re.compile(r"^stmt_row:([^#]+)#\^([^:]+):(.+)$")

ARTIFACT_SQL = """
SELECT uuid, data
  FROM entity
 WHERE type = 'Artifact'
   AND superseded_by IS NULL
   AND json_extract(data, '$.doc_class') = 'statement'
   AND json_array_length(data, '$.tables') > 0
"""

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

# --- product-family heuristic on row desc/meaning (ported from the
# first reconciliation pass's recount.py so family names line up across
# reports). ---
FAMILY_RULES = [
    ("lazada", "Lazada order"),
    ("cold storage", "Cold Storage groceries"),
    ("prime supermarket", "Prime Supermarket"),
    ("ntuc|fairprice", "NTUC FairPrice groceries"),
    ("ya kun", "Ya Kun Kaya Toast"),
    ("^spc-", "SPC petrol station"),
    ("mcdonald|mc donald", "McDonald's"),
    ("m1ltd", "M1 recurring bill"),
    ("starhub", "StarHub Happy SIM top-up"),
    ("singtel", "Singtel fixed line"),
    ("senoko", "Senoko Power"),
    ("sp services|sps", "SP Services"),
    ("sp digital", "SP Digital bill"),
    ("shopee", "Shopee order"),
    ("qoo", "Qoo10 order"),
    ("patreon", "Patreon membership"),
    ("helpling", "Helpling"),
    ("zero1", "Zero1"),
    ("^grab ecom|^grab ", "Grab"),
    ("bus/mrt", "Bus/MRT fare"),
    ("ez-link motoring", "EZ-Link Motoring top-up"),
    ("starbucks", "Starbucks"),
    ("guardian", "Guardian pharmacy"),
    ("paymt thru e-bank", "Card bill payment"),
    ("dbs vpp|visa direct", "DBS Visa Direct"),
    ("bing wen", "BW transfer"),
    ("bill payment mbk-uob", "UOB card bill payment"),
    ("interest credit", "Interest credit"),
    ("one bonus interest", "One bonus interest"),
    ("giro taxs sa iras", "IRAS tax GIRO"),
    ("hdb - sps", "HDB S&CC GIRO"),
    ("service charge", "Service charge"),
    ("gst", "GST"),
    ("transfer (from|to) cpf|trf to cpf", "CPF transfer"),
    ("withdraw insurance aia", "AIA insurance withdrawal"),
    ("transaction fee", "Transaction fee"),
]

FAMILY_ACCOUNT_PATTERNS = [
    (r"personal credit card", "UOB-CC"),
    (r"one account", "UOB-ONE"),
    (r"combine", "UOB-COMBINE"),
    (r"cashline", "DBS-CASHLINE"),
    (r"consolidated", "DBS-CONSOL"),
    (r"debit card", "DBS-DEBIT"),
]

_FAMILY_STRIP = [
    re.compile(r"\.(pdf|csv|xls|xlsx|png|jpg|jpeg|txt)$", re.IGNORECASE),
    re.compile(
        r"[\s_-]+(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)"
        r"[a-z]*[\s_-]+\d{4}$",
        re.IGNORECASE,
    ),
    re.compile(r"[\s_-]+\d{4}[-_]\d{2}([-_]\d{2})?$"),
    re.compile(r"[\s_-]+\d{6}$"),
    re.compile(r"[\s_-]+\d{4}$"),
    re.compile(r"[\s_-]+\d+$"),
]


# ============================================================================
# Pure helpers (deployed matcher semantics)
# ============================================================================

def family_of(label: str | None, institution: str | None = None,
              desc: str | None = None, meaning: str | None = None) -> str:
    """Merchant family from row desc/meaning patterns, then the
    account/statement-label stem heuristic."""
    for text in (desc, meaning):
        if not text:
            continue
        low = text.lower()
        for pat, fam in FAMILY_RULES:
            if re.search(pat, low):
                return fam
    text = f"{institution or ''} {label or ''}".lower()
    for pat, fam in FAMILY_ACCOUNT_PATTERNS:
        if re.search(pat, text):
            return fam
    stem = (label or "").strip()
    changed = True
    while changed and stem:
        changed = False
        for pat in _FAMILY_STRIP:
            stripped = pat.sub("", stem)
            if stripped != stem:
                stem = stripped.rstrip()
                changed = True
    stem = stem.strip(" _-")
    return stem or "<no-label>"


def month_window(period: str | None) -> list[str] | None:
    """Deployed `_month_window`: YYYY-MM for period-1/period/period+1.
    None (or unparseable) -> no date filtering at all."""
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


def parse_date(value: str | None) -> date | None:
    """Deployed `_parse_date`: YYYY-MM-DD prefix (len >= 10) via
    datetime.date; None when missing/short/unparseable."""
    if not value or len(value) < 10:
        return None
    try:
        return date.fromisoformat(value[:10])
    except (TypeError, ValueError):
        return None


def row_month_keys(day: date) -> list[tuple[int, int]]:
    """Deployed `_adjacent_months` as (year, month) keys (this script's
    by_month bucket keys): the day's month ± 1 — the three buckets a
    ±7d window can possibly touch."""
    total = day.year * 12 + day.month - 1
    return [((total + delta) // 12, (total + delta) % 12 + 1)
            for delta in (-1, 0, 1)]


def desc_overlap(row_desc: str | None, tx_desc: str | None) -> float:
    """Deployed `_desc_overlap`: Jaccard token overlap, 0.0 when either
    side has no tokens."""
    row_tokens = set((row_desc or "").lower().split())
    tx_tokens = set((tx_desc or "").lower().split())
    if not row_tokens or not tx_tokens:
        return 0.0
    return len(row_tokens & tx_tokens) / len(row_tokens | tx_tokens)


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


# ============================================================================
# Pure core: candidate edges + iterated unique-assignment
# ============================================================================

def build_edges(rows: dict, txs: dict) -> tuple[dict, dict]:
    """Candidate edges between corpus rows and unconsumable-so-far txs.

    rows: {row_id: row dict} with keys artifact, table_fp, row_key,
          period (str|None), date, desc, amount (float|None), meaning,
          direction ('debit'/'credit'|None — the row↔tx direction hard
          filter; None/unknown = unconstrained).
    txs:  {tx_id: tx dict} with keys transaction_date, amount
          (float|None), description.

    Returns (edges, pool_stats):
      edges: {row_id: [edge dicts]} — CONFIDENT edges only
             (score >= LOW_CONFIDENCE_FLOOR; low-confidence candidates
             are never built, so amount alone can never link). Edge:
             {tx, score, exact_date, near_date, date_match}.
      pool_stats: {row_id: (n_confident, n_low_conf)} — hard-filter
             pool split, for the S4-class report (S4 = >= 2 confident).
    """
    by_month: dict = defaultdict(list)
    for tid, t in txs.items():
        td = t.get("transaction_date")
        if td and len(td) >= 8 and td[7] == "-":
            try:
                key = (int(td[:4]), int(td[5:7]))
            except ValueError:
                continue
            by_month[key].append(tid)

    edges: dict = {}
    pool_stats: dict = {}
    for rid, r in rows.items():
        row_amount = r.get("amount")
        if row_amount is None:
            pool_stats[rid] = (0, 0)
            continue
        window = month_window(r.get("period"))
        row_date = r.get("date")
        # Hard date window (deployed): a parseable row date switches
        # the row to the ± DATE_WINDOW_DAYS filter, scanned over the
        # row-date month ± 1 buckets; a missing/short/unparseable one
        # keeps the period ± 1 month window (or the full tx dict when
        # there is no period at all).
        row_d = parse_date(row_date)
        if row_d is not None:
            scan: list = []
            for key in row_month_keys(row_d):
                scan.extend(by_month.get(key, ()))
        elif window is None:
            scan = list(txs)
        else:
            scan = []
            for m in window:
                scan.extend(by_month.get((int(m[:4]), int(m[5:7])), ()))
        row_day = row_date[8:10] if row_date and len(row_date) >= 10 else None
        meaning = (r.get("meaning") or "").strip()
        row_direction = r.get("direction")
        conf, low = [], 0
        for tid in scan:
            t = txs[tid]
            t_amount = t.get("amount")
            if t_amount is None:
                continue
            if abs(abs(t_amount) - abs(float(row_amount))) > AMOUNT_TOLERANCE:
                continue
            # Direction hard filter (deployed): debit row ↔ negative
            # tx, credit row ↔ positive tx (tx direction IS the amount
            # sign; missing/unknown row direction: no constraint).
            if row_direction == DIRECTION_DEBIT and t_amount >= 0:
                continue
            if row_direction == DIRECTION_CREDIT and t_amount <= 0:
                continue
            t_date = t.get("transaction_date")
            if row_d is not None:
                t_d = parse_date(t_date)
                if t_d is None or abs(
                        (t_d - row_d).days) > DATE_WINDOW_DAYS:
                    continue
            elif window is not None:
                if not t_date or not any(
                        t_date.startswith(f"{m}-") for m in window):
                    continue
            desc_score = desc_overlap(r.get("desc"), t.get("description"))
            meaning_score = desc_overlap(meaning, t.get("description")) \
                if meaning else 0.0
            score = max(desc_score, meaning_score)
            if score < LOW_CONFIDENCE_FLOOR:
                low += 1
                continue
            exact = bool(row_date and t_date and t_date[:10] == row_date[:10])
            near = near_date(row_date, t_date, exact)
            t_day = t_date[8:10] if t_date and len(t_date) >= 10 else None
            conf.append({
                "tx": tid,
                "score": score,
                "exact_date": exact,
                "near_date": near,
                "date_match": row_day is None or t_day == row_day,
                "tx_date": t_date,
            })
        edges[rid] = conf
        pool_stats[rid] = (len(conf), low)
    return edges, pool_stats


def _period_desc_key(period: str | None) -> tuple:
    """Sort key giving MORE RECENT periods first (contention rule)."""
    if period and len(period) >= 7:
        try:
            return (-int(period[:4]), -int(period[5:7]))
        except ValueError:
            pass
    return (0, 0)


def _contention_key(row: dict, edge: dict) -> tuple:
    """Contention precedence: exact_date desc, near_date desc, score
    desc, period desc, then smallest row address for determinism."""
    return (
        not edge["exact_date"],
        not edge["near_date"],
        -edge["score"],
        _period_desc_key(row.get("period")),
        row.get("artifact", ""),
        row.get("table_fp", ""),
        row.get("row_key", ""),
    )


def assign_occurrences(rows: dict, edges: dict,
                       consumed_txs: set | None = None) -> tuple[dict, dict, int]:
    """Iterated unique-assignment to fixpoint over confident candidate
    edges. THE core of this script; pure — no DB, no network.

    rows: {row_id: row dict} (needs artifact/table_fp/row_key/period
          for the contention key and deterministic tiebreak).
    edges: {row_id: [edge dicts]} from build_edges().
    consumed_txs: tx ids already consumed by prior reconciled_by edges.

    Returns (assignments, open_rows, passes):
      assignments: {row_id: {"tx", "score", "exact_date", "near_date",
                   "tx_date", "pass"}}
      open_rows: {row_id: {"reason", "pool_confident",
                   "unconsumed_signals", "unconsumed_candidates"}}
      passes: number of assignment passes run (0 when nothing assigned).
    """
    consumed = set(consumed_txs or set())
    unassigned = [rid for rid in rows if edges.get(rid)]
    # Deterministic row order for claim enumeration.
    unassigned.sort(key=lambda rid: (
        rows[rid].get("artifact", ""), rows[rid].get("table_fp", ""),
        rows[rid].get("row_key", ""), rid if isinstance(rid, str) else ""))

    def signals(rid):
        return [c for c in edges.get(rid, ())
                if c["tx"] not in consumed and (c["exact_date"]
                                                or c["near_date"])]

    assignments: dict = {}
    passes = 0
    while True:
        claims: dict = defaultdict(list)
        for rid in unassigned:
            if rid in assignments:
                continue
            sig = signals(rid)
            if len(sig) == 1:
                claims[sig[0]["tx"]].append(rid)
        if not claims:
            break
        landed = []
        for tx, claimants in sorted(claims.items()):
            if len(claimants) == 1:
                winner = claimants[0]
            else:
                winner = min(claimants, key=lambda rid: _contention_key(
                    rows[rid],
                    next(c for c in edges[rid]
                         if c["tx"] == tx)))
            edge = next(c for c in edges[winner] if c["tx"] == tx)
            assignments[winner] = {
                "tx": tx,
                "score": edge["score"],
                "exact_date": edge["exact_date"],
                "near_date": edge["near_date"],
                "date_match": edge["date_match"],
                "tx_date": edge["tx_date"],
                "pass": passes + 1,
            }
            consumed.add(tx)
            landed.append(winner)
        if not landed:
            break
        passes += 1

    open_rows: dict = {}
    for rid in rows:
        if rid in assignments:
            continue
        all_c = edges.get(rid, [])
        unconsumed = [c for c in all_c if c["tx"] not in consumed]
        sig = [c for c in unconsumed if c["exact_date"] or c["near_date"]]
        if not all_c:
            reason = "no_candidates"
        elif len(sig) >= 2:
            reason = "ambiguous_dates"
        else:
            reason = "no_date_signal"
        open_rows[rid] = {
            "reason": reason,
            "pool_confident": len(all_c),
            "unconsumed_signals": len(sig),
            "unconsumed_candidates": len(unconsumed),
        }
    return assignments, open_rows, passes


# ============================================================================
# DB plumbing (strictly read-only)
# ============================================================================

def open_ro(db_path: str) -> sqlite3.Connection:
    """Open a SQLite file strictly read-only (URI mode=ro + query_only)."""
    if not os.path.exists(db_path):
        sys.exit(f"error: {db_path} does not exist")
    uri = "file:" + pathname2url(os.path.abspath(db_path)) + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.execute("PRAGMA query_only = ON")
    return conn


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


def load_corpus(core_path: str, soil_path: str) -> tuple[dict, dict, dict, dict]:
    """Load the occurrence corpus from live core.db + soil.db.

    Returns (rows, txs, snapshot, stats):
      rows: {row_id: row dict} — the linkable corpus.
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
            label = data.get("label")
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
                        "label": label,
                        "family": family_of(
                            label, cls.get("institution"),
                            row.get("desc"), row.get("meaning")),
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


# ============================================================================
# Dry-run report
# ============================================================================

POOL_BUCKETS = ("0", "1", "2", "3", "4", "5-10", "11+")


def bucket_pool(n: int) -> str:
    if n <= 4:
        return str(n)
    if n <= 10:
        return "5-10"
    return "11+"


def score_band(score: float) -> str:
    if score >= 0.8:
        return "high"
    if score >= 0.5:
        return "mid"
    return "low"


def cmd_dry(args, stats, rows, txs, snapshot, edges, pool_stats,
            assignments, open_rows, passes) -> None:
    total = len(rows)
    assigned = len(assignments)
    reason_counts = Counter(o["reason"] for o in open_rows.values())

    pool_dist = Counter(bucket_pool(pool_stats.get(rid, (0, 0))[0])
                        for rid in rows)
    s4_rows = [rid for rid in rows if pool_stats.get(rid, (0, 0))[0] >= 2]

    plan_matrix: dict = defaultdict(lambda: Counter())
    for rid, a in assignments.items():
        fam = rows[rid]["family"]
        period = rows[rid]["period"] or "none"
        plan_matrix[fam][(period, score_band(a["score"]),
                          "exact" if a["exact_date"]
                          else ("near" if a["near_date"] else "nosig"))] += 1

    open_by_family: dict = defaultdict(Counter)
    for rid, o in open_rows.items():
        open_by_family[rows[rid]["family"]][o["reason"]] += 1

    print("== occurrence-aware reconciliation linker — DRY PLAN ==")
    print(f"core.db   : {args.data_dir}/core.db  (read-only)")
    print(f"soil.db   : {args.data_dir}/soil.db  (read-only)")
    print(f"elapsed   : {stats['elapsed_s']:.2f}s")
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
    print(f"  CORPUS (linkable rows)           : {total}")
    print(f"  txs live                         : {stats['txs_live']}"
          f"  (consumed by reconciled_by: {stats['txs_consumed']},"
          f" amount-null: {stats['txs_amount_null']},"
          f" pre-2021: {stats['txs_pre2021']},"
          f" dateless: {stats['txs_dateless']})")
    print(f"  TX MATCHING POOL                 : {len(txs)}")
    print()
    print("-- confident candidate pool sizes (S4-class view) --")
    print("  " + " | ".join(f"{b}: {pool_dist.get(b, 0)}"
                             for b in POOL_BUCKETS))
    print(f"  S4 rows (>= 2 confident candidates): {len(s4_rows)}")
    low_only = sum(1 for rid in rows
                   if pool_stats.get(rid, (0, 0))[0] == 0
                   and pool_stats.get(rid, (0, 0))[1] > 0)
    print(f"  low-conf-only pools (never linked): {low_only}")
    print()
    print(f"-- assignment plan -- {assigned} assignments "
          f"in {passes} pass(es)")
    for fam in sorted(plan_matrix,
                      key=lambda f: -sum(plan_matrix[f].values())):
        cells = plan_matrix[fam]
        total_f = sum(cells.values())
        bands = Counter()
        periods = Counter()
        for (period, band, sig), n in cells.items():
            bands[band] += n
            periods[period] += n
        print(f"  {fam:<28} n={total_f:>4}  bands={dict(bands)}  "
              f"periods={dict(sorted(periods.items(), reverse=True))}")
    print()
    print("-- open rows --")
    print(f"  total open: {len(open_rows)}"
          + " | ".join(f"  {r}: {reason_counts.get(r, 0)}"
                       for r in ("no_candidates", "no_date_signal",
                                 "ambiguous_dates")))
    for fam in sorted(open_by_family, key=lambda f: -sum(
            open_by_family[f].values()))[:12]:
        print(f"  {fam:<28} {dict(open_by_family[fam])}")
    ambiguous = sorted(
        (rid for rid, o in open_rows.items()
         if o["reason"] == "ambiguous_dates"),
        key=lambda rid: -open_rows[rid]["unconsumed_signals"])
    print(f"  ambiguous examples (top {min(5, len(ambiguous))}):")
    for rid in ambiguous[:5]:
        row = rows[rid]
        print(f"    {row['family'][:22]:<22} p={row['period']} "
              f"{row['date']} amt={row['amount']} "
              f"unconsumed_signals={open_rows[rid]['unconsumed_signals']} "
              f"{(row['desc'] or '')[:40]}")

    print()
    print(f"-- plan examples (10 of {assigned}; Zero1/Ya Kun/McDonald's "
          f"first) --")
    priority = ("zero1", "ya kun", "mcdonald")
    rid_list = list(assignments)
    rid_list.sort(key=lambda rid: (
        0 if any(p in rows[rid]["family"].lower() for p in priority) else 1,
        -(assignments[rid]["score"])))
    for rid in rid_list[:10]:
        row, a = rows[rid], assignments[rid]
        sig = "exact" if a["exact_date"] else ("near" if a["near_date"]
                                               else "?")
        print(f"  {row['family'][:22]:<22} p={row['period']} "
              f"{row['date']} amt={row['amount']} -> tx {a['tx_date']} "
              f"{sig} score={a['score']:.2f} pass={a['pass']} "
              f"[{row['artifact'][:8]}/{row['table_fp']}:{row['row_key']}]")

    if args.json_out:
        report = {
            "meta": {
                "data_dir": args.data_dir,
                "mode": "dry",
                "elapsed_s": round(stats["elapsed_s"], 3),
                "algorithm": "iterated unique-assignment to fixpoint "
                             "(date-signal singleton rule)",
            },
            "corpus_stats": {k: v for k, v in stats.items()
                             if k != "elapsed_s"},
            "pool_distribution": {b: pool_dist.get(b, 0)
                                  for b in POOL_BUCKETS},
            "s4_rows": len(s4_rows),
            "assignments": [{
                "artifact": rows[rid]["artifact"],
                "table_fp": rows[rid]["table_fp"],
                "row_key": rows[rid]["row_key"],
                "period": rows[rid]["period"],
                "family": rows[rid]["family"],
                "row_date": rows[rid]["date"],
                "row_amount": rows[rid]["amount"],
                "row_desc": (rows[rid]["desc"] or "")[:80],
                "tx": a["tx"],
                "tx_date": a["tx_date"],
                "score": round(a["score"], 4),
                "exact_date": a["exact_date"],
                "near_date": a["near_date"],
                "pass": a["pass"],
                "band": score_band(a["score"]),
            } for rid, a in sorted(assignments.items(), key=lambda kv: (
                _period_desc_key(rows[kv[0]].get("period")),
                rows[kv[0]]["artifact"], rows[kv[0]]["table_fp"],
                rows[kv[0]]["row_key"]))],
            "open": [{
                "artifact": rows[rid]["artifact"],
                "table_fp": rows[rid]["table_fp"],
                "row_key": rows[rid]["row_key"],
                "period": rows[rid]["period"],
                "family": rows[rid]["family"],
                "reason": o["reason"],
                "pool_confident": o["pool_confident"],
                "unconsumed_signals": o["unconsumed_signals"],
            } for rid, o in open_rows.items()],
        }
        with open(args.json_out, "w", encoding="utf-8") as fh:
            json.dump(report, fh, indent=2, ensure_ascii=False)
            fh.write("\n")
        print(f"\nfull plan -> {args.json_out}")


# ============================================================================
# Apply phase (agent-attributed HTTP writes)
# ============================================================================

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


def tx_consumed_now(soil: sqlite3.Connection, tx_plain: str) -> bool:
    """Fresh read: has this tx become the source of a reconciled_by
    edge since the plan was computed? (corpus moves under you)"""
    cur = soil.execute(
        "SELECT 1 FROM system_relation WHERE kind = 'reconciled_by' "
        "AND source = ? LIMIT 1", (tx_plain,))
    return cur.fetchone() is not None


def row_reconciled_now(soil: sqlite3.Connection, pointer: str) -> bool:
    cur = soil.execute(
        "SELECT 1 FROM system_relation WHERE kind = 'reconciled_by' "
        "AND target = ? LIMIT 1", (pointer,))
    return cur.fetchone() is not None


def apply_assignments(rows: dict, assignments: dict,
                      soil_path: str, journal_path: str,
                      log=print) -> dict:
    """Apply the plan via POST /mg with full frame discipline.

    Returns a stats dict. Never writes to any database: re-verification
    reads soil.db via open_ro(), writes go through the Semantic API so
    they are agent-attributed."""
    url, key = load_credentials()
    journal = Journal(journal_path)
    done = journal.done_keys()
    soil = open_ro(soil_path)
    stats = {"applied": 0, "created": 0, "skipped_done": 0,
             "skipped_consumed": 0, "skipped_reconciled": 0,
             "failed": 0, "aborted": False, "frame_ok": False}
    consecutive_failures = 0

    def ordered_items():
        return sorted(assignments.items(), key=lambda kv: (
            rows[kv[0]].get("period") or "", rows[kv[0]]["artifact"],
            rows[kv[0]]["table_fp"], rows[kv[0]]["row_key"]),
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

        for rid, a in ordered_items():
            row = rows[rid]
            resume_key = [row["artifact"], row["table_fp"], row["row_key"]]
            base = {
                "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "resume_key": resume_key,
                "tx": a["tx"],
            }
            if tuple(resume_key) in done:
                stats["skipped_done"] += 1
                journal.write({**base, "ok": True,
                               "skip": "already applied (resume)"})
                continue
            if tx_consumed_now(soil, a["tx"]):
                stats["skipped_consumed"] += 1
                journal.write({**base, "ok": False,
                               "skip": "tx consumed meanwhile"})
                continue
            if row_reconciled_now(soil, row["pointer"]):
                stats["skipped_reconciled"] += 1
                journal.write({**base, "ok": False,
                               "skip": "row reconciled meanwhile"})
                continue
            payload = {
                "op": "reconcile",
                "tx": a["tx"],
                "artifact": row["artifact"],
                "table_fp": row["table_fp"],
                "row_key": row["row_key"],
                "match_method": "candidate",
                "note": f"occurrence-aware {a['tx_date']}: "
                        f"unique after consumption",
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
                result = {**base, "http_code": code, "ok": ok,
                          "created": result_inner.get("created"),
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
                consecutive_failures += 1
                log(f"FAIL {row['table_fp']}:{row['row_key']} "
                    f"http={result['http_code']} "
                    f"err={json.dumps(result['error'])[:120]}")
                if consecutive_failures > MAX_CONSECUTIVE_FAILURES:
                    stats["aborted"] = True
                    log(f"ABORT: {consecutive_failures} consecutive "
                        f"failures; remaining assignments untouched")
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
    edges, pool_stats = build_edges(rows, txs)
    assignments, open_rows, passes = assign_occurrences(
        rows, edges, snapshot["consumed_txs"])
    stats["elapsed_s"] = time.perf_counter() - t0
    return {"rows": rows, "txs": txs, "snapshot": snapshot,
            "stats": stats, "edges": edges, "pool_stats": pool_stats,
            "assignments": assignments, "open_rows": open_rows,
            "passes": passes}


def main(argv: list | None = None) -> None:
    ap = argparse.ArgumentParser(
        description="Occurrence-aware reconciliation linker "
                    "(dry plan by default).")
    ap.add_argument("--data-dir", default=DEFAULT_DATA_DIR,
                    help="MemoGarden data dir holding core.db + soil.db")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--dry", action="store_true", default=True,
                   help="compute + print the plan only (default)")
    g.add_argument("--apply", action="store_true",
                   help="POST the plan via /mg reconcile (agent-attributed)")
    ap.add_argument("--json-out", default=None,
                    help="dump the full dry plan as JSON")
    ap.add_argument("--journal",
                    default=os.path.join(DEFAULT_JOURNAL_DIR,
                                         "occurrence-apply-log.jsonl"),
                    help="apply resume journal (JSONL)")
    args = ap.parse_args(argv)

    plan = compute_plan(args)
    cmd_dry(args, plan["stats"], plan["rows"], plan["txs"],
            plan["snapshot"], plan["edges"], plan["pool_stats"],
            plan["assignments"], plan["open_rows"], plan["passes"])

    if args.apply:
        if not plan["assignments"]:
            print("\n--apply: nothing to apply (0 assignments)")
            return
        print(f"\n--apply: posting {len(plan['assignments'])} "
              f"reconcile ops (frame: Finances -> canary -> Triage "
              f"restore)...")
        stats = apply_assignments(
            plan["rows"], plan["assignments"],
            os.path.join(args.data_dir, "soil.db"), args.journal)
        print("apply stats: " + json.dumps(stats))
        if stats.get("aborted") or stats.get("failed"):
            sys.exit(1)


if __name__ == "__main__":
    main()
