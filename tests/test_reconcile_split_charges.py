"""Tests for scripts/reconcile_split_charges.py — the split-charge
reconciliation linker (subset-sum sibling of the occurrence linker).

Split, per the script's own contract:

- PURE algorithm tests exercise find_split_charges() directly with
  synthetic rows/txs dicts shaped exactly like load_corpus() returns
  them (row keys artifact/label/period/table_fp/row_key/date/desc/
  amount/meaning/direction/pointer; tx keys transaction_date/amount/
  description), covering:
    (a) the two confirmed live win-cases (SPC petrol pattern): row
        54.90 debit = -1.80 + -53.10 same-day; row 48.82 debit =
        -1.00 + -47.82 same-day.
    (b) ambiguity: same-day pool {-1.80, -53.10, -54.90} vs row 54.90
        has two valid subsets ({-1.80, -53.10} and the {-54.90}
        singleton) -> ambiguous_subset, no assign.
    (c) direction: credit txs never enter a debit row's pool (and
        vice versa); unknown-direction rows are skipped
        (skipped_no_direction).
    (d) integer-cents tolerance: sum off by exactly 1 cent qualifies,
        2 cents does not.
    (e) consumed-tx exclusion: the eligible pool IS the uniqueness
        domain — a coincidental second subset among consumed txs
        (excluded by load_corpus) cannot block a unique eligible one.
    (f) dateless rows -> skipped_dateless; tx 1 day off with lag 0 ->
        no subset; lag 3 -> the subset may span 4 days, assigns.
    (g) max-parts: a sum needing 4 parts stays open at max-parts=3.
    (h) deterministic output ordering (repeated calls, equal plans).
    plus: pool cap (40 -> scans, 41 -> skipped_pool_too_big), lone
    exact singleton is no_subset (a 1:1 match is not a split),
    cross-row contention reporting, and the --direction CLI filter
    (rows of the other direction -> skipped_direction_filter;
    default None scans both directions).
- DB/HTTP tests build synthetic fixture core.db/soil.db in tmp_path
  (minimal entity + system_relation schemas) and a stub /mg HTTP
  server, mirroring test_occurrence_linker.py's DB/HTTP suite:
  corpus load filters honored (pre-2021 rows/txs never surface,
  consumed txs leave the pool, dateless/no-direction split skips),
  dry->apply happy path (one reconcile POST per tx with the
  split-charge note), idempotent re-run (resume: 0 posts), partial-row
  resume (re-applies the FULL subset), frame discipline (Finances
  enter -> canary get -> reconcile -> Triage restore even on abort),
  pre-POST re-verify (tx consumed / row reconciled mid-run), and 5xx
  retry-once.

The script is stdlib-only and imports nothing from the repo; these
tests import it by file path and never touch the live databases.
"""

import importlib.util
import json
import sqlite3
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace

import pytest

from pathlib import Path

_SCRIPT = (Path(__file__).resolve().parent.parent / "scripts"
           / "reconcile_split_charges.py")
_spec = importlib.util.spec_from_file_location("reconcile_split_charges",
                                               _SCRIPT)
rsc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rsc)


# ============================================================================
# helpers — dicts shaped exactly like load_corpus() returns them
# ============================================================================

def make_row(artifact, table_fp, row_key, period, date, amount,
             desc="X", meaning=None, direction=None):
    """(rid, row dict) — the adapted load_corpus() row shape (the
    occurrence linker's family decoration is dropped)."""
    rid = (artifact, table_fp, row_key)
    return rid, {
        "artifact": artifact, "table_fp": table_fp, "row_key": row_key,
        "period": period, "date": date, "amount": amount,
        "desc": desc, "meaning": meaning, "direction": direction,
        "label": None,
        "pointer": f"stmt_row:{artifact}#^{table_fp}:{row_key}",
    }


def make_tx(tid, date, amount, desc="X"):
    return tid, {
        "transaction_date": date, "amount": amount, "description": desc,
    }


def spc_win_case_a():
    """Live win-case 1: statement row 54.90 on 2026-10-16 = Raisins
    -1.80 + Levo 95 -53.10, both same-day (manual links today)."""
    rows = {}
    rid, r = make_row("art_spc", "30b", "r54", "2026-10", "2026-10-16",
                      54.90, "SPC PETROL STATION SINGAPORE",
                      direction="debit")
    rows[rid] = r
    txs = {}
    for tid, d, amt, desc in (("tx_raisins", "2026-10-16", -1.80, "Raisins"),
                              ("tx_levo95", "2026-10-16", -53.10, "Levo 95")):
        txs[tid] = make_tx(tid, d, amt, desc)[1]
    return rid, rows, txs


# ============================================================================
# (a) the two confirmed live win-cases — THE tests
# ============================================================================

class TestLiveWinCases:
    def test_spc_row_54_90_is_two_txs(self):
        rid, rows, txs = spc_win_case_a()
        assignments, open_rows = rsc.find_split_charges(rows, txs)
        assert rid in assignments
        assert not open_rows
        a = assignments[rid]
        assert a["txs"] == ["tx_levo95", "tx_raisins"]  # sorted-uuid order
        assert a["tx_amounts"] == [-53.10, -1.80]
        assert a["tx_dates"] == ["2026-10-16", "2026-10-16"]
        assert a["parts"] == 2
        assert a["diff_cents"] == 0
        assert a["sum"] == -54.9
        assert a["direction"] == "debit"
        assert a["row_amount"] == 54.90
        assert a["pointer"] == "stmt_row:art_spc#^30b:r54"
        assert a["note"] == ("split-charge 2026-10-16: subset-sum n=2 "
                             "(-53.10 + -1.80 = 54.90)")

    def test_spc_row_48_82_is_two_txs(self):
        rid, r = make_row("art_spc", "30b", "r48", "2026-10", "2026-10-23",
                          48.82, "SPC PETROL STATION SINGAPORE",
                          direction="debit")
        rows = {rid: r}
        txs = dict([make_tx("tx_kiosk", "2026-10-23", -1.00, "SPC kiosk"),
                    make_tx("tx_levo95b", "2026-10-23", -47.82, "Levo 95")])
        assignments, open_rows = rsc.find_split_charges(rows, txs)
        assert rid in assignments and not open_rows
        a = assignments[rid]
        assert a["txs"] == ["tx_kiosk", "tx_levo95b"]
        assert a["parts"] == 2
        assert a["diff_cents"] == 0
        assert a["note"] == ("split-charge 2026-10-23: subset-sum n=2 "
                             "(-1.00 + -47.82 = 48.82)")
        assert not rsc.cross_row_contentions(assignments)


# ============================================================================
# (b) ambiguity — never guess
# ============================================================================

class TestAmbiguity:
    def test_singleton_competitor_blocks_the_split(self):
        """Pinned ambiguity win-case: same-day pool {-1.80, -53.10,
        -54.90} vs row 54.90 — two valid subsets ({-1.80,-53.10} and
        the exact {-54.90} singleton) -> open, no assign."""
        rid, r = make_row("art", "t", "rk", "2026-10", "2026-10-16", 54.90,
                          "SPC PETROL", direction="debit")
        rows = {rid: r}
        txs = dict([make_tx("tx_a", "2026-10-16", -1.80),
                    make_tx("tx_b", "2026-10-16", -53.10),
                    make_tx("tx_c", "2026-10-16", -54.90)])
        assignments, open_rows = rsc.find_split_charges(rows, txs)
        assert rid not in assignments
        assert open_rows[rid]["reason"] == "ambiguous_subset"
        assert open_rows[rid]["n_subsets"] == 2

    def test_pool_that_cannot_sum_stays_open(self):
        rid, r = make_row("art", "t", "rk", "2026-10", "2026-10-16", 54.90,
                          "SPC PETROL", direction="debit")
        rows = {rid: r}
        txs = dict([make_tx("tx_a", "2026-10-16", -5.00),
                    make_tx("tx_b", "2026-10-16", -3.00)])
        assignments, open_rows = rsc.find_split_charges(rows, txs)
        assert rid not in assignments
        assert open_rows[rid]["reason"] == "no_subset"
        assert open_rows[rid]["pool"] == 2


# ============================================================================
# (c) direction hard filter (operator ruling 2026-12-10)
# ============================================================================

class TestDirectionFilter:
    def test_credit_tx_never_enters_a_debit_pool(self):
        """Row 3.60 debit: the +3.60 income tx is invisible to the
        pool; the two -1.80 debits form the unique subset."""
        rid, r = make_row("art", "t", "rk", "2026-10", "2026-10-16", 3.60,
                          "SPLIT FEE", direction="debit")
        rows = {rid: r}
        txs = dict([make_tx("tx_d1", "2026-10-16", -1.80),
                    make_tx("tx_d2", "2026-10-16", -1.80),
                    make_tx("tx_income", "2026-10-16", 3.60)])
        assignments, _ = rsc.find_split_charges(rows, txs)
        assert assignments[rid]["txs"] == ["tx_d1", "tx_d2"]
        assert assignments[rid]["direction"] == "debit"

    def test_debit_tx_never_enters_a_credit_pool(self):
        rid, r = make_row("art", "t", "rk", "2026-10", "2026-10-16", 3.60,
                          "REFUND SPLIT", direction="credit")
        rows = {rid: r}
        txs = dict([make_tx("tx_c1", "2026-10-16", 1.80),
                    make_tx("tx_c2", "2026-10-16", 1.80),
                    make_tx("tx_expense", "2026-10-16", -3.60)])
        assignments, _ = rsc.find_split_charges(rows, txs)
        assert assignments[rid]["txs"] == ["tx_c1", "tx_c2"]

    def test_unknown_direction_row_skipped(self):
        for direction in (None, "reversal", ""):
            rid, r = make_row("art", "t", "rk", "2026-10", "2026-10-16",
                              3.60, "MYSTERY", direction=direction)
            rows = {rid: r}
            txs = dict([make_tx("tx_a", "2026-10-16", -1.80),
                        make_tx("tx_b", "2026-10-16", -1.80)])
            assignments, open_rows = rsc.find_split_charges(rows, txs)
            assert rid not in assignments, direction
            assert open_rows[rid]["reason"] == "skipped_no_direction"


# ============================================================================
# --direction CLI filter (skipped_direction_filter)
# ============================================================================

class TestCLIDirectionFilter:
    """The --direction flag restricts the SCAN to rows of one
    direction; rows of the other direction stay in open_rows with
    reason skipped_direction_filter (counted, never scanned)."""

    def two_direction_fixture(self):
        """One debit split row and one credit split row, each on its
        OWN day so their pools stay independent."""
        rows = {}
        rid_d, r_d = make_row("art_d", "t", "rd", "2026-10", "2026-10-16",
                              3.60, "DEBIT SPLIT", direction="debit")
        rows[rid_d] = r_d
        rid_c, r_c = make_row("art_c", "t", "rc", "2026-10", "2026-10-23",
                              3.60, "CREDIT SPLIT", direction="credit")
        rows[rid_c] = r_c
        txs = dict([make_tx("tx_dd1", "2026-10-16", -1.80),
                    make_tx("tx_dd2", "2026-10-16", -1.80),
                    make_tx("tx_cc1", "2026-10-23", 1.80),
                    make_tx("tx_cc2", "2026-10-23", 1.80)])
        return rid_d, rid_c, rows, txs

    def test_direction_debit_leaves_credit_rows_open(self):
        rid_d, rid_c, rows, txs = self.two_direction_fixture()
        assignments, open_rows = rsc.find_split_charges(rows, txs,
                                                        direction="debit")
        assert assignments[rid_d]["txs"] == ["tx_dd1", "tx_dd2"]
        assert rid_c not in assignments
        assert open_rows[rid_c]["reason"] == "skipped_direction_filter"
        # and the mirror: --direction credit keeps only the credit row
        assignments, open_rows = rsc.find_split_charges(rows, txs,
                                                        direction="credit")
        assert assignments[rid_c]["txs"] == ["tx_cc1", "tx_cc2"]
        assert rid_d not in assignments
        assert open_rows[rid_d]["reason"] == "skipped_direction_filter"

    def test_default_none_assigns_both(self):
        rid_d, rid_c, rows, txs = self.two_direction_fixture()
        assignments, open_rows = rsc.find_split_charges(rows, txs)
        assert set(assignments) == {rid_d, rid_c}
        assert assignments[rid_d]["txs"] == ["tx_dd1", "tx_dd2"]
        assert assignments[rid_c]["txs"] == ["tx_cc1", "tx_cc2"]
        assert not open_rows


# ============================================================================
# (d) integer-cents tolerance (AMOUNT_TOLERANCE ~ 1 cent)
# ============================================================================

class TestTolerance:
    def test_one_cent_off_qualifies(self):
        rid, r = make_row("art", "t", "rk", "2026-10", "2026-10-01", 10.00,
                          "ACME", direction="debit")
        rows = {rid: r}
        txs = dict([make_tx("tx_a", "2026-10-01", -5.00),
                    make_tx("tx_b", "2026-10-01", -5.01)])
        assignments, open_rows = rsc.find_split_charges(rows, txs)
        assert rid in assignments and not open_rows
        assert assignments[rid]["diff_cents"] == 1

    def test_two_cents_off_does_not(self):
        rid, r = make_row("art", "t", "rk", "2026-10", "2026-10-01", 10.00,
                          "ACME", direction="debit")
        rows = {rid: r}
        txs = dict([make_tx("tx_a", "2026-10-01", -5.00),
                    make_tx("tx_b", "2026-10-01", -5.02)])
        assignments, open_rows = rsc.find_split_charges(rows, txs)
        assert rid not in assignments
        assert open_rows[rid]["reason"] == "no_subset"


# ============================================================================
# (e) consumed-tx exclusion — eligible pool IS the uniqueness domain
# ============================================================================

class TestConsumedPool:
    def test_unique_eligible_subset_assigns(self):
        """tx_c (-54.90, consumed by an earlier reconciled_by edge) is
        absent from the txs dict load_corpus returns — had it been
        eligible it would be an exact singleton competitor blocking
        the {-1.80, -53.10} subset; its absence must NOT block."""
        rid, r = make_row("art", "t", "rk", "2026-10", "2026-10-16", 54.90,
                          "SPC PETROL", direction="debit")
        rows = {rid: r}
        txs = dict([make_tx("tx_a", "2026-10-16", -1.80),
                    make_tx("tx_b", "2026-10-16", -53.10)])
        assignments, open_rows = rsc.find_split_charges(rows, txs)
        assert rid in assignments
        assert assignments[rid]["txs"] == ["tx_a", "tx_b"]
        assert not open_rows

    def test_lone_exact_singleton_is_not_a_split(self):
        """A single exact tx in the pool is the 1:1 matchers' domain —
        never assigned as a 1-part 'split'."""
        rid, r = make_row("art", "t", "rk", "2026-10", "2026-10-16", 54.90,
                          "SPC PETROL", direction="debit")
        rows = {rid: r}
        txs = dict([make_tx("tx_c", "2026-10-16", -54.90)])
        assignments, open_rows = rsc.find_split_charges(rows, txs)
        assert rid not in assignments
        assert open_rows[rid]["reason"] == "no_subset"


# ============================================================================
# (f) dateless rows + lag-days gating
# ============================================================================

class TestDates:
    def test_dateless_row_skipped(self):
        for date in (None, "garbage", "2026-1"):
            rid, r = make_row("art", "t", "rk", "2026-10", date, 54.90,
                              "SPC PETROL", direction="debit")
            rows = {rid: r}
            txs = dict([make_tx("tx_a", "2026-10-16", -1.80),
                        make_tx("tx_b", "2026-10-16", -53.10)])
            assignments, open_rows = rsc.find_split_charges(rows, txs)
            assert rid not in assignments, date
            assert open_rows[rid]["reason"] == "skipped_dateless"

    def test_one_day_off_lag0_no_subset_lag3_spans_four_days(self):
        """tx_k sits 3 days BEFORE the row, tx_l same-day, tx_far 4
        days before (out of even the ±3 posting-lag cap). lag 0: pool
        is a lone non-matching tx -> no_subset. lag 3: the subset may
        span 4 calendar days (10-13..10-16) -> assigns; tx_far never
        enters."""
        rid, r = make_row("art", "t", "rk", "2026-10", "2026-10-16", 54.90,
                          "SPC PETROL", direction="debit")
        rows = {rid: r}
        txs = dict([make_tx("tx_k", "2026-10-13", -1.80),
                    make_tx("tx_l", "2026-10-16", -53.10),
                    make_tx("tx_far", "2026-10-12", -1.80)])
        assignments, open_rows = rsc.find_split_charges(rows, txs,
                                                        lag_days=0)
        assert rid not in assignments
        assert open_rows[rid]["reason"] == "no_subset"
        assert open_rows[rid]["pool"] == 1  # same-day tx only

        assignments, open_rows = rsc.find_split_charges(rows, txs,
                                                        lag_days=3)
        assert rid in assignments
        assert assignments[rid]["txs"] == ["tx_k", "tx_l"]
        assert "tx_far" not in assignments[rid]["txs"]


# ============================================================================
# (g) max-parts bound
# ============================================================================

class TestMaxParts:
    def four_tx_fixture(self):
        rid, r = make_row("art", "t", "rk", "2026-10", "2026-10-01", 10.00,
                          "FOUR PARTS", direction="debit")
        rows = {rid: r}
        txs = dict([make_tx("tx_1", "2026-10-01", -1.00),
                    make_tx("tx_2", "2026-10-01", -2.00),
                    make_tx("tx_3", "2026-10-01", -3.00),
                    make_tx("tx_4", "2026-10-01", -4.00)])
        return rid, rows, txs

    def test_needs_four_parts_stays_open_at_max3(self):
        rid, rows, txs = self.four_tx_fixture()
        assignments, open_rows = rsc.find_split_charges(rows, txs,
                                                        max_parts=3)
        assert rid not in assignments
        assert open_rows[rid]["reason"] == "no_subset"

    def test_max_parts_4_assigns(self):
        rid, rows, txs = self.four_tx_fixture()
        assignments, open_rows = rsc.find_split_charges(rows, txs,
                                                        max_parts=4)
        assert rid in assignments
        assert assignments[rid]["parts"] == 4
        assert assignments[rid]["txs"] == ["tx_1", "tx_2", "tx_3", "tx_4"]


# ============================================================================
# pool cap: 40 scans, 41 skipped
# ============================================================================

class TestPoolCap:
    def make_pool(self, n):
        rid, r = make_row("art", "t", "rk", "2026-10", "2026-10-16", 2.00,
                          "TWO DOLLARS", direction="debit")
        rows = {rid: r}
        txs = dict(make_tx("tx_%03d" % i, "2026-10-16", -1.00)
                   for i in range(n))
        return rid, rows, txs

    def test_41_txs_skipped_pool_too_big(self):
        rid, rows, txs = self.make_pool(41)
        assignments, open_rows = rsc.find_split_charges(rows, txs)
        assert rid not in assignments
        assert open_rows[rid]["reason"] == "skipped_pool_too_big"
        assert open_rows[rid]["pool"] == 41

    def test_40_txs_still_scanned(self):
        """Boundary: pool == 40 is scanned (780 same-sum pairs ->
        ambiguous, proving enumeration ran)."""
        rid, rows, txs = self.make_pool(40)
        assignments, open_rows = rsc.find_split_charges(rows, txs)
        assert rid not in assignments
        assert open_rows[rid]["reason"] == "ambiguous_subset"
        assert open_rows[rid]["pool"] == 40


# ============================================================================
# (h) determinism
# ============================================================================

class TestDeterminism:
    def test_repeated_calls_identical_plans(self):
        """Mixed corpus (a win row, an ambiguous row, a no-subset row,
        each on its OWN day so pools stay independent): repeated runs
        give byte-identical results AND the same insertion order."""
        rid_win, rows, txs = spc_win_case_a()
        rid_amb, r = make_row("art_amb", "t", "amb", "2026-10",
                              "2026-10-17", 54.90, "SPC", direction="debit")
        rows[rid_amb] = r
        for tid, d, amt in (("tx_d", "2026-10-17", -1.80),
                            ("tx_e", "2026-10-17", -53.10),
                            ("tx_f", "2026-10-17", -54.90)):
            txs[tid] = make_tx(tid, d, amt)[1]
        rid_none, r = make_row("art_none", "t", "nd", "2026-09",
                               "2026-09-02", 7.77, "NOTHING",
                               direction="debit")
        rows[rid_none] = r
        txs["tx_g"] = make_tx("tx_g", "2026-09-02", -3.00)[1]
        txs["tx_h"] = make_tx("tx_h", "2026-09-02", -4.00)[1]
        results = [rsc.find_split_charges(rows, txs) for _ in range(4)]
        first = results[0]
        for other in results[1:]:
            assert other == first
            # insertion order (scan order) identical across runs too
            assert list(other[0]) == list(first[0])
            assert list(other[1]) == list(first[1])
        assert rid_win in first[0]
        assert rid_amb not in first[0]
        assert rid_none not in first[0]


# ============================================================================
# cross-row contention (reported, not resolved)
# ============================================================================

class TestCrossRowContention:
    def test_overlapping_unique_subsets_flagged(self):
        """Pool {-1.80, -53.10, -2.00}: row 54.90 uniquely gets
        {-1.80,-53.10}; row 55.10 uniquely gets {-53.10,-2.00}. Both
        assign, the shared tx_b is cross-row contention — resolved at
        apply time by consumption, never by the algorithm."""
        rid_x, r_x = make_row("art_x", "t", "rx", "2026-10", "2026-10-16",
                              54.90, "SPC X", direction="debit")
        rid_y, r_y = make_row("art_y", "t", "ry", "2026-10", "2026-10-16",
                              55.10, "SPC Y", direction="debit")
        rows = {rid_x: r_x, rid_y: r_y}
        txs = dict([make_tx("tx_a", "2026-10-16", -1.80),
                    make_tx("tx_b", "2026-10-16", -53.10),
                    make_tx("tx_c", "2026-10-16", -2.00)])
        assignments, open_rows = rsc.find_split_charges(rows, txs)
        assert set(assignments) == {rid_x, rid_y}
        assert assignments[rid_x]["txs"] == ["tx_a", "tx_b"]
        assert assignments[rid_y]["txs"] == ["tx_b", "tx_c"]
        assert not open_rows
        contention = rsc.cross_row_contentions(assignments)
        assert set(contention) == {rid_x, rid_y}
        assert contention[rid_x] == [rid_y] and contention[rid_y] == [rid_x]

    def test_disjoint_subsets_no_contention(self):
        rid_a, r_a = make_row("art", "t", "ra", "2026-10", "2026-10-16",
                              54.90, "A", direction="debit")
        rid_b, r_b = make_row("art", "t", "rb", "2026-10", "2026-10-23",
                              48.82, "B", direction="debit")
        rows = {rid_a: r_a, rid_b: r_b}
        txs = dict([make_tx("tx_1", "2026-10-16", -1.80),
                    make_tx("tx_2", "2026-10-16", -53.10),
                    make_tx("tx_3", "2026-10-23", -1.00),
                    make_tx("tx_4", "2026-10-23", -47.82)])
        assignments, _ = rsc.find_split_charges(rows, txs)
        assert len(assignments) == 2
        assert rsc.cross_row_contentions(assignments) == {}


# ============================================================================
# DB plumbing fixtures (mirroring test_occurrence_linker.py)
# ============================================================================

CORE_SCHEMA = """
CREATE TABLE entity (
    uuid TEXT PRIMARY KEY, type TEXT NOT NULL, hash TEXT NOT NULL,
    previous_hash TEXT, version INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
    group_id TEXT, superseded_by TEXT, superseded_at TEXT,
    derived_from TEXT, data JSON NOT NULL);
"""

SOIL_SCHEMA = """
CREATE TABLE system_relation (
    uuid TEXT PRIMARY KEY, kind TEXT NOT NULL, source TEXT NOT NULL,
    source_type TEXT NOT NULL, target TEXT NOT NULL,
    target_type TEXT NOT NULL, created_at INTEGER NOT NULL,
    evidence JSON, metadata JSON, UNIQUE(kind, source, target));
"""


def make_dbs(tmp_path):
    core_p = str(tmp_path / "core.db")
    soil_p = str(tmp_path / "soil.db")
    core = sqlite3.connect(core_p)
    core.execute(CORE_SCHEMA)
    soil = sqlite3.connect(soil_p)
    soil.execute(SOIL_SCHEMA)
    return core_p, soil_p, core, soil


def add_artifact(core, uuid, period, label, rows):
    """rows: (row_key, date, desc, amount, meaning, direction) tuples."""
    data = {"label": label, "doc_class": "statement",
            "classification": {"period": period, "institution": "DBS"},
            "tables": [{"table_fp": "t1", "rows": [
                {"row_key": rk, "date": d, "desc": ds, "amount": amt,
                 "meaning": mn, "direction": dr, "ord": i}
                for i, (rk, d, ds, amt, mn, dr) in enumerate(rows)]}]}
    core.execute("INSERT INTO entity (uuid, type, hash, created_at,"
                 " updated_at, data) VALUES (?,?,?,?,?,?)",
                 (uuid, "Artifact", "h" + uuid[1:],
                  "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z",
                  json.dumps(data)))


def add_tx(core, uuid, date, amount, desc, created_at="2026-01-01T00:00:00Z"):
    data = {"transaction_date": date, "amount": amount,
            "description": desc}
    core.execute("INSERT INTO entity (uuid, type, hash, created_at,"
                 " updated_at, data) VALUES (?,?,?,?,?,?)",
                 (uuid, "Transaction", "h" + uuid[1:], created_at,
                  created_at, json.dumps(data)))


def add_rel(soil, uuid, kind, source, source_type, target, target_type):
    soil.execute("INSERT INTO system_relation (uuid, kind, source,"
                 " source_type, target, target_type, created_at)"
                 " VALUES (?,?,?,?,?,?,1)",
                 (uuid, kind, source, source_type, target, target_type))


@pytest.fixture()
def fixture_dbs(tmp_path):
    """A synthetic corpus exercising every corpus + split-charge filter."""
    core_p, soil_p, core, soil = make_dbs(tmp_path)

    # live artifact (2026-10) with: the split row, a dateless row, a
    # no-direction row, an amount-null row
    add_artifact(core, "art_live", "2026-10",
                 "DBS Debit Card Statement Oct 2026",
                 [("r_spc", "2026-10-16", "SPC PETROL STATION SINGAPORE",
                   54.90, None, "debit"),
                  ("r_nodate", None, "MYSTERY ROW", 5.00, None, "debit"),
                  ("r_nodir", "2026-10-17", "NO DIRECTION ROW", 9.90,
                   None, None),
                  ("r_null", "2026-10-18", "BALANCE CARRY", None, None,
                   None)])
    # pre-2021 artifact
    add_artifact(core, "art_old", "2019-05", "DBS Statement May 2019",
                 [("r_old", "2019-04-30", "MCDONALD'S SINGAPORE", 3.00,
                   None, "debit")])
    # superseded artifact
    add_artifact(core, "art_sup", "2026-09", "Old Scan Sep 2026",
                 [("r_sup", "2026-09-07", "SPC PETROL STATION SINGAPORE",
                   54.90, None, "debit")])
    core.execute("UPDATE entity SET superseded_by = 'art_live'"
                 " WHERE uuid = 'art_sup'")
    # artifact whose rows are reconciled / row-superseded / explained
    add_artifact(core, "art_mix", "2026-09",
                 "DBS Debit Card Statement Sep 2026",
                 [("r_rec", "2026-09-07", "SPC PETROL STATION SINGAPORE",
                   54.90, None, "debit"),
                  ("r_sup_row", "2026-09-08", "SPC PETROL STATION SINGAPORE",
                   54.90, None, "debit"),
                  ("r_expl", "2026-09-09", "SPC PETROL STATION SINGAPORE",
                   54.90, None, "debit")])
    add_rel(soil, "rel_rec", "reconciled_by", "tx_sept", "entity",
            "stmt_row:art_mix#^t1:r_rec", "stmt_row")
    add_rel(soil, "rel_sup", "superseded_by",
            "stmt_row:art_mix#^t1:r_sup_row", "stmt_row",
            "stmt_row:art_live#^t1:r_spc", "stmt_row")
    add_rel(soil, "rel_expl", "explained_by", "note_1", "entity",
            "stmt_row:art_mix#^t1:r_expl", "stmt_row")

    # txs: the split pair, an exact-same-amount consumed tx, a
    # pre-2021 tx, a dateless tx
    add_tx(core, "tx_sept", "2026-09-08", -14.13, "Zero1")
    add_tx(core, "tx_a", "2026-10-16", -1.80, "Raisins")
    add_tx(core, "tx_b", "2026-10-16", -53.10, "Levo 95")
    add_tx(core, "tx_c", "2026-10-16", -54.90, "SPC whole")
    add_rel(soil, "rel_con", "reconciled_by", "tx_c", "entity",
            "stmt_row:elsewhere#^t1:x", "stmt_row")
    add_tx(core, "tx_2019", "2019-04-30", -3.00, "McDonald's")
    add_tx(core, "tx_nodate", None, -5.00, "Mystery")

    core.commit()
    soil.commit()
    core.close()
    soil.close()
    return core_p, soil_p


def load_with(core_p, soil_p):
    rows, txs, snapshot, stats = rsc.load_corpus(core_p, soil_p)
    return rows, txs, snapshot, stats


def make_args(data_dir, **kw):
    base = {"data_dir": str(data_dir), "json_out": None,
            "lag_days": 0, "max_parts": 3, "direction": None}
    base.update(kw)
    return SimpleNamespace(**base)


# ============================================================================
# DB I/O tests
# ============================================================================

class TestCorpusLoading:
    def test_filters(self, fixture_dbs):
        core_p, soil_p = fixture_dbs
        rows, txs, snapshot, stats = load_with(core_p, soil_p)
        # only the open rows of the live artifact survive (amount-null
        # dropped by the corpus; dateless/no-direction rows are IN the
        # corpus and skipped later by find_split_charges)
        assert set(rows) == {("art_live", "t1", "r_spc"),
                             ("art_live", "t1", "r_nodate"),
                             ("art_live", "t1", "r_nodir")}
        assert rows[("art_live", "t1", "r_spc")]["amount"] == 54.90
        assert stats["rows_already_reconciled"] == 1
        assert stats["rows_superseded"] == 1
        assert stats["rows_explained"] == 1
        assert stats["rows_amount_null"] == 1
        assert stats["rows_old_period"] == 1
        # txs: consumed (tx_c via rel_con, tx_sept via rel_rec) /
        # pre-2021 / dateless handling as in the occurrence linker
        assert set(txs) == {"tx_a", "tx_b", "tx_nodate"}
        assert stats["txs_consumed"] == 2
        assert stats["txs_pre2021"] == 1
        assert stats["txs_dateless"] == 1

    def test_pre2021_never_surfaces(self, fixture_dbs):
        """(i) corpus-level: pre-2021 rows/txs never enter the corpus."""
        core_p, soil_p = fixture_dbs
        rows, txs, _, stats = load_with(core_p, soil_p)
        assert ("art_old", "t1", "r_old") not in rows
        assert "tx_2019" not in txs
        assert stats["rows_old_period"] == 1
        assert stats["txs_pre2021"] == 1
        assert all((r["period"] or "0000") >= "2021-01" for r in rows.values())

    def test_split_skips_counted_in_open_rows(self, fixture_dbs):
        core_p, soil_p = fixture_dbs
        rows, txs, _, _ = load_with(core_p, soil_p)
        assignments, open_rows = rsc.find_split_charges(rows, txs)
        # the consumed tx_c (-54.90) is absent from the pool, so the
        # split row's {-1.80,-53.10} subset is unique and assigns
        assert set(assignments) == {("art_live", "t1", "r_spc")}
        assert assignments[("art_live", "t1", "r_spc")]["txs"] \
            == ["tx_a", "tx_b"]
        assert open_rows[("art_live", "t1", "r_nodate")]["reason"] \
            == "skipped_dateless"
        assert open_rows[("art_live", "t1", "r_nodir")]["reason"] \
            == "skipped_no_direction"

    def test_plan_on_fixture(self, fixture_dbs):
        core_p, soil_p = fixture_dbs
        plan = rsc.compute_plan(make_args(Path(core_p).parent))
        assert set(plan["assignments"]) == {("art_live", "t1", "r_spc")}
        assert plan["assignments"][("art_live", "t1", "r_spc")]["parts"] == 2

    def test_db_idempotent_after_apply_edges(self, fixture_dbs):
        """After the apply lands its edges (simulated server-side), the
        SECOND plan assigns nothing: the row left the corpus and both
        txs left the pool."""
        core_p, soil_p = fixture_dbs
        args = make_args(Path(core_p).parent)
        plan1 = rsc.compute_plan(args)
        rid, a = next(iter(plan1["assignments"].items()))
        assert len(plan1["assignments"]) == 1

        soil = sqlite3.connect(soil_p)
        for i, tx in enumerate(a["txs"]):
            add_rel(soil, "rel_applied_%d" % i, "reconciled_by", tx,
                    "entity", a["pointer"], "stmt_row")
        soil.commit()
        soil.close()

        plan2 = rsc.compute_plan(args)
        assert plan2["assignments"] == {}
        assert plan2["stats"]["rows_already_reconciled"] == 2
        # tx_c + tx_sept (pre-existing) + tx_a + tx_b (new)
        assert plan2["stats"]["txs_consumed"] == 4


# ============================================================================
# apply phase: frame discipline, resume, retry (stub /mg server)
# ============================================================================

class StubMG:
    """Minimal /mg stub recording payloads; scriptable per-op status."""

    def __init__(self, reconcile_status_fn=None):
        self.requests = []          # (path, payload dict)
        self.reconcile_status_fn = reconcile_status_fn or (
            lambda n: 200)
        self._reconcile_count = 0
        # captured at construction so a test that moves the module
        # constant can't move the stub's expectation with it
        self.canary = rsc.CANARY_ENTITY

    def handle(self, payload):
        op = payload.get("op")
        self.requests.append(payload)
        if op == "enter":
            return 200, {"ok": True, "result": {"active_scope":
                                                payload.get("scope")}}
        if op == "get":
            if payload.get("target") == self.canary:
                return 200, {"ok": True, "result": {"uuid":
                                                    payload.get("target")}}
            return 404, {"ok": False,
                         "error": {"type": "ResourceNotFound",
                                   "message": "nope"}}
        if op == "reconcile":
            self._reconcile_count += 1
            code = self.reconcile_status_fn(self._reconcile_count)
            if code != 200:
                return code, {"ok": False,
                              "error": {"type": "ServerError",
                                        "message": "boom"}}
            return 200, {"ok": True, "actor": "core_agent",
                         "timestamp": "2026-12-10T00:00:00Z",
                         "result": {"created": True,
                                    "relation": "rel_stub_%d"
                                    % self._reconcile_count}}
        return 400, {"ok": False,
                     "error": {"type": "ValidationError",
                               "message": "unsupported op"}}


@pytest.fixture()
def stub_server():
    stub = StubMG()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(length)
            try:
                payload = json.loads(body or b"{}")
            except Exception:
                payload = {}
            code, resp = stub.handle(payload)
            data = json.dumps(resp).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *a):  # silence
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield stub, f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    thread.join(timeout=5)


def one_split_plan(tmp_path):
    """Fixture DB + plan with ONE assignable split row (54.90 =
    tx_a -1.80 + tx_b -53.10, same day)."""
    core_p, soil_p, core, soil = make_dbs(tmp_path)
    add_artifact(core, "art_spc", "2026-10", "Stmt Oct",
                 [("r1", "2026-10-16", "SPC PETROL STATION SINGAPORE",
                   54.90, None, "debit")])
    add_tx(core, "tx_a", "2026-10-16", -1.80, "Raisins")
    add_tx(core, "tx_b", "2026-10-16", -53.10, "Levo 95")
    core.commit()
    soil.commit()
    core.close()
    soil.close()
    plan = rsc.compute_plan(make_args(tmp_path))
    assert len(plan["assignments"]) == 1
    return core_p, soil_p, plan


class TestApplyPhase:
    def test_frame_discipline_and_journal(self, tmp_path, stub_server,
                                          monkeypatch):
        stub, url = stub_server
        monkeypatch.setenv("MEMOGARDEN_URL", url)
        monkeypatch.setenv("MEMOGARDEN_API_KEY", "test-key")
        core_p, soil_p, plan = one_split_plan(tmp_path)
        journal = str(tmp_path / "split" / "apply-log.jsonl")

        stats = rsc.apply_assignments(plan["assignments"], soil_p, journal)
        assert stats["applied"] == 2 and stats["rows_applied"] == 1
        assert stats["failed"] == 0
        assert stats["frame_state"] == "triage"
        ops = [p["op"] for p in stub.requests]
        # enter -> canary get -> 2 reconciles -> Triage restore
        assert ops[0] == "enter"
        assert stub.requests[0]["scope"] == rsc.FINANCES_SCOPE
        assert ops[1] == "get"
        assert stub.requests[1]["target"] == rsc.CANARY_ENTITY
        reconciles = [p for p in stub.requests if p["op"] == "reconcile"]
        assert len(reconciles) == 2
        # one reconcile PER TX, sorted-uuid order
        assert [p["tx"] for p in reconciles] == ["tx_a", "tx_b"]
        for p in reconciles:
            assert p["match_method"] == "candidate"
            assert p["note"].startswith("split-charge 2026-10-16:")
            assert p["artifact"] == "art_spc"
            assert p["table_fp"] == "t1"
            assert p["row_key"] == "r1"
        assert ops[-1] == "enter"
        assert stub.requests[-1]["scope"] == rsc.TRIAGE_SCOPE
        # journal: one ok entry PER POST, same resume key, tx recorded
        entries = [json.loads(l) for l in open(journal, encoding="utf-8")]
        ok_entries = [e for e in entries if e.get("ok")]
        assert len(ok_entries) == 2
        assert sorted(e["tx"] for e in ok_entries) == ["tx_a", "tx_b"]
        assert all(tuple(e["resume_key"]) == ("art_spc", "t1", "r1")
                   for e in ok_entries)
        assert all(e["created"] is True for e in ok_entries)
        assert all((e["relation"] or "").startswith("rel_stub_")
                   for e in ok_entries)

    def test_resume_skips_second_run(self, tmp_path, stub_server,
                                     monkeypatch):
        stub, url = stub_server
        monkeypatch.setenv("MEMOGARDEN_URL", url)
        monkeypatch.setenv("MEMOGARDEN_API_KEY", "test-key")
        core_p, soil_p, plan = one_split_plan(tmp_path)
        journal = str(tmp_path / "apply-log.jsonl")
        rsc.apply_assignments(plan["assignments"], soil_p, journal)
        before = len([p for p in stub.requests if p["op"] == "reconcile"])
        stats2 = rsc.apply_assignments(plan["assignments"], soil_p, journal)
        after = len([p for p in stub.requests if p["op"] == "reconcile"])
        assert stats2["skipped_done"] == 1 and stats2["applied"] == 0
        assert after == before  # zero new POSTs

    def test_partial_row_resume_reapplies_full_subset(self, tmp_path,
                                                      stub_server,
                                                      monkeypatch):
        """Row-level resume: the journal holds an ok entry for tx_a
        only (crash after the first POST) — the row is NOT done; the
        FULL subset is re-POSTed (idempotent per (tx, row) pair)."""
        stub, url = stub_server
        monkeypatch.setenv("MEMOGARDEN_URL", url)
        monkeypatch.setenv("MEMOGARDEN_API_KEY", "test-key")
        core_p, soil_p, plan = one_split_plan(tmp_path)
        journal = str(tmp_path / "apply-log.jsonl")
        rid, a = next(iter(plan["assignments"].items()))
        partial = {"ts": "2026-12-10T00:00:00Z",
                   "resume_key": [a["artifact"], a["table_fp"],
                                  a["row_key"]],
                   "tx": "tx_a", "http_code": 200, "ok": True,
                   "created": True, "relation": "rel_manual",
                   "error": None, "attempt": 1}
        with open(journal, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(partial) + "\n")

        stats = rsc.apply_assignments(plan["assignments"], soil_p, journal)
        reconciles = [p for p in stub.requests if p["op"] == "reconcile"]
        assert stats["skipped_done"] == 0
        assert stats["applied"] == 2
        assert [p["tx"] for p in reconciles] == ["tx_a", "tx_b"]

    def test_consumed_midrun_skips_row(self, tmp_path, stub_server,
                                       monkeypatch):
        """A subset tx consumed between plan and apply (hourly billy
        drain): the WHOLE row skips — every tx must be unconsumed."""
        stub, url = stub_server
        monkeypatch.setenv("MEMOGARDEN_URL", url)
        monkeypatch.setenv("MEMOGARDEN_API_KEY", "test-key")
        core_p, soil_p, plan = one_split_plan(tmp_path)
        soil = sqlite3.connect(soil_p)
        add_rel(soil, "rel_race", "reconciled_by", "tx_b", "entity",
                "stmt_row:somewhere_else#^t1:zz", "stmt_row")
        soil.commit()
        soil.close()
        journal = str(tmp_path / "apply-log.jsonl")
        stats = rsc.apply_assignments(plan["assignments"], soil_p, journal)
        assert stats["skipped_consumed"] == 1
        assert stats["applied"] == 0
        assert not [p for p in stub.requests if p["op"] == "reconcile"]
        entries = [json.loads(l) for l in open(journal, encoding="utf-8")]
        assert entries[-1]["skip"] == "tx consumed"
        assert entries[-1]["ok"] is False

    def test_row_reconciled_midrun_skips(self, tmp_path, stub_server,
                                         monkeypatch):
        stub, url = stub_server
        monkeypatch.setenv("MEMOGARDEN_URL", url)
        monkeypatch.setenv("MEMOGARDEN_API_KEY", "test-key")
        core_p, soil_p, plan = one_split_plan(tmp_path)
        soil = sqlite3.connect(soil_p)
        add_rel(soil, "rel_rowdone", "reconciled_by", "tx_other", "entity",
                "stmt_row:art_spc#^t1:r1", "stmt_row")
        soil.commit()
        soil.close()
        journal = str(tmp_path / "apply-log.jsonl")
        stats = rsc.apply_assignments(plan["assignments"], soil_p, journal)
        assert stats["skipped_reconciled"] == 1
        assert stats["applied"] == 0
        assert not [p for p in stub.requests if p["op"] == "reconcile"]
        entries = [json.loads(l) for l in open(journal, encoding="utf-8")]
        assert entries[-1]["skip"] == "row reconciled"

    def test_canary_failure_aborts_and_restores(self, tmp_path,
                                                stub_server, monkeypatch):
        stub, url = stub_server
        monkeypatch.setenv("MEMOGARDEN_URL", url)
        monkeypatch.setenv("MEMOGARDEN_API_KEY", "test-key")
        core_p, soil_p, plan = one_split_plan(tmp_path)
        # break the canary: an unexpected target uuid
        orig_canary = rsc.CANARY_ENTITY
        rsc.CANARY_ENTITY = "core_not_the_canary"
        try:
            stats = rsc.apply_assignments(plan["assignments"], soil_p,
                                          str(tmp_path / "j.jsonl"))
        finally:
            rsc.CANARY_ENTITY = orig_canary
        assert stats["applied"] == 0
        assert stats["frame_state"] == "triage"  # restored anyway
        assert not [p for p in stub.requests if p["op"] == "reconcile"]

    def test_5xx_retried_once(self, tmp_path, stub_server, monkeypatch):
        stub, url = stub_server
        monkeypatch.setenv("MEMOGARDEN_URL", url)
        monkeypatch.setenv("MEMOGARDEN_API_KEY", "test-key")
        stub.reconcile_status_fn = lambda n: 503 if n == 1 else 200
        core_p, soil_p, plan = one_split_plan(tmp_path)
        journal = str(tmp_path / "apply-log.jsonl")
        stats = rsc.apply_assignments(plan["assignments"], soil_p, journal)
        assert stats["applied"] == 2 and stats["failed"] == 0
        assert stats["rows_applied"] == 1
        entries = [json.loads(l) for l in open(journal, encoding="utf-8")]
        attempts = sorted(e["attempt"] for e in entries if e["ok"])
        assert 2 in attempts  # one entry needed a second attempt
        assert len([p for p in stub.requests
                    if p["op"] == "reconcile"]) == 3  # 2 ok + 1 retried


# ============================================================================
# dry report (stdout + --json-out)
# ============================================================================

class TestDryReport:
    def test_json_out_and_stdout(self, tmp_path, fixture_dbs, capsys):
        core_p, soil_p = fixture_dbs
        json_out = str(tmp_path / "plan.json")
        args = make_args(Path(core_p).parent, json_out=json_out)
        plan = rsc.compute_plan(args)
        rsc.cmd_dry(args, plan["stats"], plan["rows"], plan["txs"],
                    plan["assignments"], plan["open_rows"])
        out = capsys.readouterr().out
        assert "== split-charge reconciliation linker — DRY PLAN ==" in out
        assert "--lag-days 0" in out and "--max-parts 3" in out
        assert "--direction both" in out
        assert "ELIGIBLE ROWS (subset-sum scan)  : 1" in out
        assert "split-charge 2026-10-16" in out

        report = json.load(open(json_out, encoding="utf-8"))
        assert report["meta"]["lag_days"] == 0
        assert report["meta"]["max_parts"] == 3
        assert len(report["assignments"]) == 1
        assert report["assignments"][0]["txs"] == ["tx_a", "tx_b"]
        reasons = {o["row_key"]: o["reason"] for o in report["open"]}
        assert reasons["r_nodate"] == "skipped_dateless"
        assert reasons["r_nodir"] == "skipped_no_direction"
        assert report["cross_row_contention"]["rows"] == 0
