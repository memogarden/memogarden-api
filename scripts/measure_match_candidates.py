#!/usr/bin/env python3
"""Corpus-wide match.candidates cohort measurement (read-only, standalone).

Replicates the deployed match.candidates matcher v2 (meaning-boost +
±3d posting-lag near_date + ±7d hard row-date window, dateless rows
period±1mo + row↔tx direction hard filter; api/handlers/reconcile.py::
handle_match_candidates) over EVERY live
statement Artifact row in core.db, classifies each row into a cohort,
and aggregates. One-shot: opens the DBs read-only, streams artifacts,
prints a report, optionally dumps full JSON (--json-out). NEVER writes
to any database.

Cohorts (the point of the measurement):

  no_candidates    hard-filter pool is empty
  unique_exact     exactly 1 candidate, exact_date True, not
                   low_confidence  -> the auto-linkable cohort
  multi_confident  >= 1 confident candidate (but not unique_exact)
  low_conf_only    candidates exist but every one is low_confidence

Matcher replication contract (must match the deployed handler exactly):

- Hard filter (a) date: when the ROW carries a parseable date (len
  >= 10, datetime.date.fromisoformat of the 10-char prefix — deployed
  `_parse_date`), the tx `transaction_date` must itself parse and
  satisfy abs(tx_date - row_date) <= 7 days (DATE_WINDOW_DAYS, hard —
  operator ruling 2026-12-10: "rows and their transactions should not
  be more than a week apart"; dateless or malformed tx dates never
  pass). Rows without a parseable date fall back to the period
  window: tx date must start with "<YYYY-MM>-" for one of period-1 /
  period / period+1 (month-prefix comparison); `classification.period`
  None or unparseable -> NO date filter (deployed `_month_window`
  returns None).
- Hard filter (b) amount: abs(abs(float(tx.amount)) - float(row.amount))
  <= 0.011. row.amount None -> zero candidates (deployed never enters
  the loop); tx amount None or unparseable -> skipped.
- Hard filter (c) direction (operator ruling 2026-12-10: "debit should
  match debit and credit should match credit"): the row's `direction`
  vocabulary is exactly 'debit'/'credit' (set by the row extractor
  from the source column headers) and the tx direction IS the amount
  SIGN (expenses negative, income/credits positive). Row 'debit' ->
  tx amount must be < 0; row 'credit' -> tx amount must be > 0; a row
  whose direction is missing or outside the vocabulary is
  unconstrained. A zero-amount tx matches neither direction.
- desc_score = Jaccard token overlap of row desc vs tx description
  (empty token set on either side -> 0.0).
- Matcher v2 meaning-boost: when the row carries a non-empty
  `meaning` (stripped), meaning_score = Jaccard(meaning tokens,
  tx description tokens) via the same overlap function and
  score = max(desc_score, meaning_score); meaning_match =
  meaning_score >= 0.5 (MEANING_MATCH_FLOOR) AND meaning_score
  >= desc_score. Rows without a meaning keep meaning_score 0.0 /
  meaning_match False and rank on the raw desc score (v1 behavior).
- low_confidence = score < 0.3 (LOW_CONFIDENCE_FLOOR), keyed off
  the FINAL score.
- date_match = row_day is None or tx_day == row_day, where day is
  date[8:10] when the date is present and >= 10 chars (deployed
  semantics: an unknown row date COUNTS as a match).
- exact_date = bool(row_date and tx_date and tx_date[:10] == row_date[:10]).
- near_date (posting-lag signal, POSTING_LAG_DAYS = 3): False for
  exact_date candidates; otherwise True only when BOTH dates are
  present (>= 10 chars) and their YYYY-MM-DD prefixes parse via
  datetime.date with abs(day difference) <= 3 — "some transactions
  take up to 3 days to post" (operator ruling 2026-12-09). Missing or
  unparseable dates are never near (deployed `_near_date`). The
  remaining 4–7d band is a valid candidate with no special flag
  (inside the ±7d hard window, ranked below near_date).
- Sort per row: low_confidence asc, date_match desc, exact_date desc,
  near_date desc, score desc, transaction_date asc (empty string
  first) — the deployed key tuple, with the tx enumeration index
  appended to reproduce the deployed stable-sort tie order (deployed
  scans transactions in `ORDER BY created_at DESC`).
- Pool cap 50 with `truncated` flag when the full pool exceeded 50
  (deployed _CANDIDATE_POOL_CAP). Cohorts are classified on the capped
  pool — provably identical to classifying on the full pool because
  confident candidates sort first.

Standalone: stdlib only, no repo imports. Read-only access via
`file:...?mode=ro` URIs + `PRAGMA query_only`.

Usage:
  python3 scripts/measure_match_candidates.py [--data-dir DIR]
                                              [--json-out PATH]
                                              [--sample N]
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
from urllib.request import pathname2url

# --- deployed constants (api/handlers/reconcile.py) ---
AMOUNT_TOLERANCE = 0.011
LOW_CONFIDENCE_FLOOR = 0.3
# Meaning-boost floor (matcher v2): a candidate is meaning_match only
# when the meaning Jaccard clears this floor AND drove the final score.
MEANING_MATCH_FLOOR = 0.5
# Posting-lag window (near_date): a non-exact candidate whose full
# dates sit within ±3 days of the row date is near_date True.
POSTING_LAG_DAYS = 3
# Hard date window (dated rows): candidates must sit within ±7 days of
# the row date; dateless rows fall back to the period ± 1 month window.
DATE_WINDOW_DAYS = 7
CANDIDATE_POOL_CAP = 50

DEFAULT_DATA_DIR = os.environ.get("MEMOGARDEN_DATA_DIR") or os.path.expanduser(
    "~/.local/share/memogarden"
)

COHORTS = ("unique_exact", "multi_confident", "low_conf_only", "no_candidates")

ARTIFACT_SQL = """
SELECT uuid, data
  FROM entity
 WHERE type = 'Artifact'
   AND superseded_by IS NULL
   AND json_extract(data, '$.doc_class') = 'statement'
   AND json_array_length(data, '$.tables') > 0
"""

# Deployed scan order is `ORDER BY created_at DESC, uuid DESC`
# (system/core/entity.py query_with_filters — slice 7 folded the uuid
# tiebreak into the deployed contract, so equal-created_at rows walk
# deterministically); this script mirrors it for measurement fidelity.
TX_SQL = """
SELECT uuid, created_at,
       json_extract(data, '$.transaction_date'),
       json_extract(data, '$.amount'),
       json_extract(data, '$.description')
  FROM entity
 WHERE type = 'Transaction'
   AND superseded_by IS NULL
 ORDER BY created_at DESC, uuid DESC
"""

# --- product-family heuristic: strip trailing dates/numbers from the
# artifact label stem ("Cashline Statement_201904.pdf" -> "Cashline
# Statement", "ACU Statement Nov 2026.pdf" -> "ACU Statement"). ---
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


def family_of(label: str | None) -> str:
    """Label stem with trailing dates/numbers stripped (heuristic)."""
    if not label:
        return "<no-label>"
    stem = label.strip()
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


def month_window(period) -> list[str] | None:
    """Deployed `_month_window`: YYYY-MM for period-1/period/period+1.

    None (or unparseable) -> no date filtering at all.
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


def parse_date(value):
    """Deployed `_parse_date`: YYYY-MM-DD prefix (len >= 10) via
    datetime.date; None when missing/short/unparseable."""
    if not value or len(value) < 10:
        return None
    try:
        return date.fromisoformat(value[:10])
    except (TypeError, ValueError):
        return None


def row_month_buckets(day) -> list[tuple[int, int]]:
    """Deployed `_adjacent_months` as (year, month) keys: the day's
    month ± 1 — the three buckets a ±7d window can possibly touch."""
    total = day.year * 12 + day.month - 1
    return [((total + delta) // 12, (total + delta) % 12 + 1)
            for delta in (-1, 0, 1)]


def desc_overlap(row_desc, tx_desc) -> float:
    """Deployed `_desc_overlap`: Jaccard token overlap, 0.0 when either
    side has no tokens."""
    row_tokens = set((row_desc or "").lower().split())
    tx_tokens = set((tx_desc or "").lower().split())
    if not row_tokens or not tx_tokens:
        return 0.0
    return len(row_tokens & tx_tokens) / len(row_tokens | tx_tokens)


def open_ro(db_path: str) -> sqlite3.Connection:
    """Open a SQLite file strictly read-only (URI mode=ro + query_only)."""
    if not os.path.exists(db_path):
        sys.exit(f"error: {db_path} does not exist")
    uri = "file:" + pathname2url(os.path.abspath(db_path)) + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.execute("PRAGMA query_only = ON")
    return conn


def load_transactions(conn: sqlite3.Connection):
    """Load ALL live transactions once.

    Returns (full, by_month):
      full     list of tx tuples in deployed scan order
               (created_at DESC): (idx, uuid, tx_date, amount_f, desc)
               amount_f is the pre-parsed float(tx.amount) or None when
               absent/unparseable (deployed skips those).
      by_month dict {(year, month): [tx tuples]} for the period ± 1 /
               row-month ± 1 window lookup — only txs whose date is
               startswith-able by a "YYYY-MM-" prefix are bucketed
               (exactly the txs that can pass either deployed window
               filter's bucket scan).
    """
    full: list = []
    by_month: dict = {}
    for idx, (uuid, _created, tx_date, tx_amount, tx_desc) in enumerate(
        conn.execute(TX_SQL)
    ):
        amount_f = None
        if tx_amount is not None:
            try:
                amount_f = float(tx_amount)
            except (TypeError, ValueError):
                amount_f = None
        tx = (idx, uuid, tx_date, amount_f, tx_desc or "")
        full.append(tx)
        if tx_date and len(tx_date) >= 8 and tx_date[7] == "-":
            try:
                key = (int(tx_date[:4]), int(tx_date[5:7]))
            except ValueError:
                continue
            by_month.setdefault(key, []).append(tx)
    return full, by_month


def match_row(row, window, full_txs, by_month):
    """Replicate handle_match_candidates for ONE extracted row.

    Returns (full_pool_size, capped_candidates, truncated, cohort) where
    capped_candidates is the sorted, capped list of candidate dicts.
    """
    row_amount = row.get("amount")
    row_date = row.get("date")
    row_direction = row.get("direction")
    row_day = row_date[8:10] if row_date and len(row_date) >= 10 else None
    # Hard date window: a parseable row date switches the row to the
    # ± DATE_WINDOW_DAYS filter (scan = row-date month ± 1 buckets);
    # a missing/short/unparseable one keeps the period window.
    row_d = parse_date(row_date)

    candidates = []
    if row_amount is not None:
        try:
            row_f = float(row_amount)
        except (TypeError, ValueError):
            row_f = None
        # Deployed parses float(row_amount) per tx inside the same
        # try that gates each tx; an unparseable row amount raises for
        # EVERY tx -> empty pool. Skip the scan entirely here.
        if row_f is not None:
            if row_d is not None:
                scan = []
                for key in row_month_buckets(row_d):
                    scan.extend(by_month.get(key, ()))
            elif window is None:
                scan = full_txs
            else:
                scan = []
                for m in window:
                    scan.extend(by_month.get(
                        (int(m[:4]), int(m[5:7])), ()))

            for idx, t_uuid, tx_date, tx_f, tx_desc in scan:
                if tx_f is None:
                    continue
                if abs(abs(tx_f) - row_f) > AMOUNT_TOLERANCE:
                    continue
                # Hard filter (c) direction: debit row ↔ negative tx,
                # credit row ↔ positive tx (missing/unknown row
                # direction: no constraint).
                if row_direction == "debit" and tx_f >= 0:
                    continue
                if row_direction == "credit" and tx_f <= 0:
                    continue
                if row_d is not None:
                    tx_d = parse_date(tx_date)
                    if tx_d is None or abs(
                            (tx_d - row_d).days) > DATE_WINDOW_DAYS:
                        continue
                elif window is not None:
                    if not tx_date or not any(
                        tx_date.startswith(f"{m}-") for m in window
                    ):
                        continue

                desc_score = desc_overlap(row.get("desc"), tx_desc)
                # Matcher v2 meaning-boost: the curated meaning scores
                # against the tx description too; the better signal wins.
                meaning = (row.get("meaning") or "").strip()
                meaning_score = (
                    desc_overlap(meaning, tx_desc) if meaning else 0.0
                )
                score = max(desc_score, meaning_score)
                meaning_match = (meaning_score >= MEANING_MATCH_FLOOR
                                 and meaning_score >= desc_score)
                low_confidence = score < LOW_CONFIDENCE_FLOOR
                tx_day = (
                    tx_date[8:10]
                    if tx_date and len(tx_date) >= 10
                    else None
                )
                date_match = row_day is None or tx_day == row_day
                exact_date = bool(
                    row_date and tx_date and tx_date[:10] == row_date[:10]
                )
                near_date = False
                if not exact_date and row_date and tx_date \
                        and len(row_date) >= 10 and len(tx_date) >= 10:
                    try:
                        lag = (date.fromisoformat(tx_date[:10])
                               - date.fromisoformat(row_date[:10])).days
                        near_date = abs(lag) <= POSTING_LAG_DAYS
                    except (TypeError, ValueError):
                        near_date = False
                candidates.append({
                    "uuid": t_uuid,
                    "idx": idx,
                    "transaction_date": tx_date,
                    "score": score,
                    "low_confidence": low_confidence,
                    "meaning_match": meaning_match,
                    "date_match": date_match,
                    "exact_date": exact_date,
                    "near_date": near_date,
                    "desc": tx_desc,
                })

    # Deployed sort key + tx enumeration index (reproduces the deployed
    # stable-sort tie order over the created_at DESC scan).
    candidates.sort(key=lambda c: (
        c["low_confidence"],
        not c["date_match"],
        not c["exact_date"],
        not c["near_date"],
        -c["score"],
        c["transaction_date"] or "",
        c["idx"],
    ))

    full_pool = len(candidates)
    truncated = False
    if full_pool > CANDIDATE_POOL_CAP:
        candidates = candidates[:CANDIDATE_POOL_CAP]
        truncated = True

    n = len(candidates)
    if n == 0:
        cohort = "no_candidates"
    else:
        first = candidates[0]
        if (n == 1 and first["exact_date"]
                and not first["low_confidence"]):
            cohort = "unique_exact"
        elif any(not c["low_confidence"] for c in candidates):
            cohort = "multi_confident"
        else:
            cohort = "low_conf_only"

    return full_pool, candidates, truncated, cohort


def bucket_label(n: int) -> str:
    if n == 0:
        return "0"
    if n == 1:
        return "1"
    if n <= 5:
        return "2-5"
    if n <= 10:
        return "6-10"
    if n <= 20:
        return "11-20"
    if n <= 50:
        return "21-50"
    return ">50 (truncated)"


def main() -> None:
    ap = argparse.ArgumentParser(
        description="Corpus-wide match.candidates cohort measurement "
                    "(read-only)."
    )
    ap.add_argument("--data-dir", default=DEFAULT_DATA_DIR,
                    help="MemoGarden data dir holding core.db "
                         "(default: $MEMOGARDEN_DATA_DIR or "
                         "~/.local/share/memogarden)")
    ap.add_argument("--json-out", default=None,
                    help="write the full report (incl. the complete "
                         "unique_exact listing) as formatted JSON")
    ap.add_argument("--sample", type=int, default=40,
                    help="unique_exact rows printed to stdout (default 40)")
    args = ap.parse_args()

    core_path = os.path.join(args.data_dir, "core.db")
    t0 = time.perf_counter()

    conn = open_ro(core_path)
    try:
        t1 = time.perf_counter()
        full_txs, by_month = load_transactions(conn)
        t2 = time.perf_counter()

        rows_out = []
        artifacts_scanned = 0
        artifact_errors = 0
        tables_scanned = 0
        confident = 0
        low_conf = 0
        meaning_by_cohort = Counter()

        for artifact_uuid, data_raw in conn.execute(ARTIFACT_SQL):
            try:
                data = json.loads(data_raw)
                period = (data.get("classification") or {}).get("period")
                window = month_window(period)
                label = data.get("label")
                family = family_of(label)
            except Exception:
                artifact_errors += 1
                print(f"warning: unparseable artifact {artifact_uuid}",
                      file=sys.stderr)
                continue
            artifacts_scanned += 1

            for table in data.get("tables") or []:
                tables_scanned += 1
                table_fp = table.get("table_fp")
                for row in table.get("rows") or []:
                    full_pool, cands, truncated, cohort = match_row(
                        row, window, full_txs, by_month)
                    confident += sum(
                        1 for c in cands if not c["low_confidence"])
                    low_conf += sum(1 for c in cands if c["low_confidence"])
                    meaning_by_cohort[cohort] += sum(
                        1 for c in cands if c["meaning_match"])
                    rows_out.append({
                        "artifact": artifact_uuid,
                        "label": label,
                        "family": family,
                        "period": period,
                        "table_fp": table_fp,
                        "row_key": row.get("row_key"),
                        "ord": row.get("ord"),
                        "date": row.get("date"),
                        "desc": row.get("desc"),
                        "amount": row.get("amount"),
                        "direction": row.get("direction"),
                        "cohort": cohort,
                        "n_candidates": len(cands),
                        "full_pool": full_pool,
                        "truncated": truncated,
                        "best": ({
                            "score": cands[0]["score"],
                            "date_match": cands[0]["date_match"],
                            "exact_date": cands[0]["exact_date"],
                            "tx": cands[0]["uuid"],
                            "tx_desc": (cands[0]["desc"] or "")[:60],
                        } if cands else None),
                    })
    finally:
        conn.close()

    t3 = time.perf_counter()
    elapsed = t3 - t0
    load_s = t2 - t1
    scan_s = t3 - t2

    # ---------------- aggregation ----------------
    total_rows = len(rows_out)
    cohort_counts = Counter(r["cohort"] for r in rows_out)

    unique_exact_rows = [r for r in rows_out if r["cohort"] == "unique_exact"]
    truncated_rows = sum(1 for r in rows_out if r["truncated"])

    # True pool size (pre-cap) — the deployed caller sees the capped
    # n_candidates, but the distribution is measured on the real pool.
    pool_dist = Counter(bucket_label(r["full_pool"]) for r in rows_out)
    pool_order = ["0", "1", "2-5", "6-10", "11-20", "21-50",
                  ">50 (truncated)"]

    by_family: dict = {}
    for r in rows_out:
        f = by_family.setdefault(r["family"], Counter())
        f["rows"] += 1
        f[r["cohort"]] += 1

    by_year: dict = {}
    for r in rows_out:
        year = r["period"][:4] if r["period"] else "none"
        y = by_year.setdefault(year, Counter())
        y["rows"] += 1
        y[r["cohort"]] += 1

    top_heavy = sorted(rows_out, key=lambda r: -r["full_pool"])[:10]

    ue_listing = [{
        "artifact": r["artifact"],
        "label": r["label"],
        "family": r["family"],
        "period": r["period"],
        "table_fp": r["table_fp"],
        "row_key": r["row_key"],
        "date": r["date"],
        "amount": r["amount"],
        "desc": (r["desc"] or "")[:50],
        "tx": r["best"]["tx"],
        "tx_desc": r["best"]["tx_desc"],
        "score": r["best"]["score"],
    } for r in unique_exact_rows]

    report = {
        "meta": {
            "data_dir": args.data_dir,
            "core_db": core_path,
            "access": "read-only (mode=ro URI + query_only)",
            "elapsed_s": round(elapsed, 3),
            "load_tx_s": round(load_s, 3),
            "scan_s": round(scan_s, 3),
            "transactions_loaded": len(full_txs),
            "transactions_bucketed": sum(len(v) for v in by_month.values()),
            "artifacts_scanned": artifacts_scanned,
            "artifact_errors": artifact_errors,
            "tables_scanned": tables_scanned,
            "rows_scanned": total_rows,
        },
        "totals": {
            "rows": total_rows,
            "cohorts": {
                c: {
                    "count": cohort_counts.get(c, 0),
                    "pct": round(
                        100.0 * cohort_counts.get(c, 0) / total_rows, 2)
                    if total_rows else 0.0,
                }
                for c in COHORTS
            },
        },
        "confidence_split": {
            "confident_candidates": confident,
            "low_confidence_candidates": low_conf,
            "meaning_match_candidates": {
                c: meaning_by_cohort.get(c, 0) for c in COHORTS
            },
        },
        "pool": {
            "truncated_rows": truncated_rows,
            "distribution": {k: pool_dist.get(k, 0) for k in pool_order},
        },
        "by_family": {
            fam: dict(cnt) for fam, cnt in sorted(
                by_family.items(), key=lambda kv: -kv[1]["rows"])
        },
        "by_period_year": {
            yr: dict(cnt) for yr, cnt in sorted(by_year.items())
        },
        "unique_exact": ue_listing,
        "top_candidate_heavy": [{
            "artifact": r["artifact"],
            "label": r["label"],
            "family": r["family"],
            "period": r["period"],
            "table_fp": r["table_fp"],
            "row_key": r["row_key"],
            "desc": (r["desc"] or "")[:50],
            "full_pool": r["full_pool"],
            "n_candidates": r["n_candidates"],
            "truncated": r["truncated"],
            "cohort": r["cohort"],
        } for r in top_heavy],
    }

    # ---------------- stdout report ----------------
    pct = lambda n: (100.0 * n / total_rows) if total_rows else 0.0
    print("== match.candidates corpus measurement ==")
    print(f"core.db   : {core_path}  (read-only)")
    print(f"elapsed   : {elapsed:.2f}s  (tx load {load_s:.2f}s, "
          f"scan {scan_s:.2f}s)")
    print(f"transactions loaded: {len(full_txs)}  "
          f"(month-bucketed: {sum(len(v) for v in by_month.values())})")
    print(f"artifacts : {artifacts_scanned} scanned, "
          f"{artifact_errors} parse errors")
    print(f"tables    : {tables_scanned}")
    print(f"rows      : {total_rows}")
    print()
    print("-- cohort totals --")
    for c in COHORTS:
        n = cohort_counts.get(c, 0)
        print(f"  {c:<16} {n:>6}  {pct(n):5.1f}%")
    print()
    print("-- candidate pool sizes --")
    print(f"  truncated rows (pool > {CANDIDATE_POOL_CAP}, capped): "
          f"{truncated_rows}")
    print("  " + " | ".join(
        f"{k}: {pool_dist.get(k, 0)}" for k in pool_order))
    print()
    print("-- confidence split (capped pools) --")
    print(f"  confident candidates: {confident}  "
          f"low_confidence: {low_conf}")
    print("  meaning_match candidates by cohort: "
          + ", ".join(f"{c}={meaning_by_cohort.get(c, 0)}"
                      for c in COHORTS))
    print()
    print("-- by product family (label stem heuristic) --")
    for fam, cnt in sorted(by_family.items(),
                           key=lambda kv: -kv[1]["rows"]):
        print(f"  {fam:<40} rows={cnt['rows']:>5}  "
              f"ue={cnt['unique_exact']:>4}  mc={cnt['multi_confident']:>4}  "
              f"lc={cnt['low_conf_only']:>4}  nc={cnt['no_candidates']:>4}")
    print()
    print("-- by period year --")
    for yr, cnt in sorted(by_year.items()):
        print(f"  {yr:<8} rows={cnt['rows']:>5}  "
              f"ue={cnt['unique_exact']:>4}  mc={cnt['multi_confident']:>4}  "
              f"lc={cnt['low_conf_only']:>4}  nc={cnt['no_candidates']:>4}")
    print()
    print(f"-- unique_exact sample (first {min(args.sample, len(ue_listing))} "
          f"of {len(ue_listing)}) --")
    for r in ue_listing[:args.sample]:
        print(f"  {r['artifact'][:13]} {r['family'][:24]:<24} "
              f"{r['table_fp']}/{r['row_key']} {r['date']} "
              f"amt={r['amount']} | tx {r['tx'][:13]} "
              f"score={r['score']:.2f} {r['tx_desc'][:40]}")
    print()
    print("-- top-10 most candidate-heavy rows (full pool, pre-cap) --")
    for r in top_heavy:
        print(f"  pool={r['full_pool']:>5} capped={r['n_candidates']:>2} "
              f"trunc={int(r['truncated'])} {r['cohort']:<14} "
              f"{r['artifact'][:13]} {r['family'][:24]:<24} "
              f"{r['table_fp']}/{r['row_key']} {(r['desc'] or '')[:36]}")

    if args.json_out:
        with open(args.json_out, "w", encoding="utf-8") as fh:
            json.dump(report, fh, indent=2, ensure_ascii=False)
            fh.write("\n")
        print(f"\nfull report -> {args.json_out}")


if __name__ == "__main__":
    main()
