"""Tests for scripts/reconcile_occurrences.py — the occurrence-aware
reconciliation linker (S4 assignment).

Split, per the script's own contract:

- PURE algorithm tests exercise build_edges() + assign_occurrences()
  directly — no DB plumbing — covering the pinned win-cases from the
  live corpus patterns (re-based 2026-12-10 onto the deployed ±7d
  hard row-date window + direction hard filter, dateless rows falling
  back to the period ±1 month window):
    (a) Zero1 14.13 cross-artifact: each dated row's ±7d window holds
        only its OWN month's tx (the neighbours the old ±1-month
        window offered are no longer edges at all); occurrence-aware
        assigns each row its own occurrence, while the
        naive per-row argmax (deployed sort, oldest-first tiebreak)
        provably picks the wrong month for date-less rows.
    (b) Ya Kun 12.60 pool-of-5: a monthly same-amount pool where every
        row reduces to exactly one date-signaled candidate and gets its
        own occurrence — 1:1, no double-assignment.
    (c) Same-date collision precedence: two rows contending for one tx
        -> exact beats near; losers re-enter and stay open.
    (d) consumed-tx exclusion.
    (e) never link low-conf / amount-alone / pre-2021.
    (e2) direction hard filter: debit row ↔ negative tx, credit row ↔
        positive tx; missing/unknown row direction unconstrained.
    (f) fixpoint termination + determinism.
- DB/HTTP tests build synthetic fixture core.db/soil.db in tmp_path
  (minimal entity + system_relation schemas) and a stub /mg HTTP
  server, covering corpus loading filters, idempotent re-run
  (second plan assigns 0), frame discipline (Finances enter -> canary
  get -> reconcile -> Triage restore), resume journal, and 5xx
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
           / "reconcile_occurrences.py")
_spec = importlib.util.spec_from_file_location("reconcile_occurrences",
                                               _SCRIPT)
roc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(roc)


# ============================================================================
# helpers
# ============================================================================

def make_row(artifact, table_fp, row_key, period, date, amount,
             desc="X", meaning=None, direction=None):
    rid = (artifact, table_fp, row_key)
    return rid, {
        "artifact": artifact, "table_fp": table_fp, "row_key": row_key,
        "period": period, "date": date, "amount": amount,
        "desc": desc, "meaning": meaning, "direction": direction,
        "label": None, "family": "test", "pointer":
        f"stmt_row:{artifact}#^{table_fp}:{row_key}",
    }


def make_tx(tid, date, amount, desc="X"):
    return tid, {
        "transaction_date": date, "amount": amount, "description": desc,
    }


def naive_argmax_pick(row, row_edges):
    """Naive per-row argmax replicating the DEPLOYED candidate sort
    (low_conf asc, date_match desc, exact desc, near desc, score desc,
    tx_date ASC = oldest first) — the baseline the linker replaces."""
    if not row_edges:
        return None
    ranked = sorted(row_edges, key=lambda e: (
        e["score"] < roc.LOW_CONFIDENCE_FLOOR,
        not e["date_match"],
        not e["exact_date"],
        not e["near_date"],
        -e["score"],
        e["tx_date"] or "",
    ))
    return ranked[0]


def zero1_fixture():
    """The live Zero1 14.13 shape: two cross-artifact rows + three
    monthly txs (the Sep and Nov txs sit in the Oct row's OLD ±1-month
    window; under the ±7d rule only tx_oct is still an edge for it)."""
    rows = {}
    rid_oct, r = make_row("art_oct", "30b", "40p", "2026-10", "2026-10-07",
                          14.13, "ZERO1 PTE LTD SINGAPORE Ref No. : 74...",
                          meaning="Zero1", direction="debit")
    rows[rid_oct] = r
    rid_nov, r = make_row("art_nov", "h7d", "b6z", "2026-11", "2026-11-07",
                          14.13, "ZERO1 PTE LTD SINGAPORE Ref No. : 74...",
                          meaning="Zero1", direction="debit")
    rows[rid_nov] = r
    txs = {}
    for tid, d in (("tx_sep", "2026-09-08"), ("tx_oct", "2026-10-08"),
                   ("tx_nov", "2026-11-08")):
        tid_, t = make_tx(tid, d, -14.13, "Zero1")
        txs[tid_] = t
    return rows, txs


# ============================================================================
# pure helper semantics (deployed matcher primitives)
# ============================================================================

class TestDeployedPrimitives:
    def test_month_window(self):
        assert roc.month_window("2026-01") == ["2025-12", "2026-01",
                                               "2026-02"]
        assert roc.month_window("2026-12") == ["2026-11", "2026-12",
                                               "2027-01"]
        assert roc.month_window(None) is None
        assert roc.month_window("garbage") is None

    def test_near_date_boundaries(self):
        # ±3 inclusive; exact never near; garbage never near.
        assert roc.near_date("2026-11-07", "2026-11-10", False) is True
        assert roc.near_date("2026-11-07", "2026-11-04", False) is True
        assert roc.near_date("2026-11-07", "2026-11-11", False) is False
        assert roc.near_date("2026-11-07", "2026-11-07", True) is False
        assert roc.near_date(None, "2026-11-10", False) is False
        assert roc.near_date("2026-11-07", "junk", False) is False

    def test_desc_overlap_empty_side(self):
        assert roc.desc_overlap("", "x") == 0.0
        assert roc.desc_overlap("a b", "a b") == 1.0


# ============================================================================
# (a) Zero1 cross-artifact regression — THE test
# ============================================================================

class TestZero1CrossArtifact:
    def test_occurrence_aware_assigns_own_months(self):
        rows, txs = zero1_fixture()
        edges, pool = roc.build_edges(rows, txs)
        # Under the ±7d window the Oct row's only edge IS its own
        # month's tx (±1d posting lag); the Sep/Nov neighbours are
        # ~4 weeks away and no longer edges at all.
        oct_edges = [e["tx"] for e in edges[("art_oct", "30b", "40p")]]
        assert oct_edges == ["tx_oct"]
        oct_signals = [e["tx"] for e in edges[("art_oct", "30b", "40p")]
                       if e["near_date"] or e["exact_date"]]
        assert oct_signals == ["tx_oct"]
        assignments, open_rows, passes = roc.assign_occurrences(
            rows, edges, set())
        assert assignments[("art_oct", "30b", "40p")]["tx"] == "tx_oct"
        assert assignments[("art_nov", "h7d", "b6z")]["tx"] == "tx_nov"
        assert not open_rows
        # global uniqueness: one tx per row, no reuse
        assert len({a["tx"] for a in assignments.values()}) == 2

    def test_naive_argmax_picks_wrong_month_for_dateless_row(self):
        """The documented naive failure: a row with no date collapses the
        deployed sort to score-desc + tx_date-ASC (oldest first), so the
        argmax grabs the wrong month's tx. Occurrence-aware never guesses
        (no date signal -> stays open)."""
        rows, txs = zero1_fixture()
        rid, r = make_row("art_bare", "30b", "zz1", "2026-11", None,
                          14.13, "ZERO1 PTE LTD SINGAPORE Ref No. : 74...",
                          meaning="Zero1")
        rows[rid] = r
        edges, _ = roc.build_edges(rows, txs)
        naive = naive_argmax_pick(r, edges[rid])
        assert naive["tx"] == "tx_oct"  # oldest in-window tx: WRONG month
        assignments, open_rows, _ = roc.assign_occurrences(rows, edges, set())
        assert rid not in assignments
        assert open_rows[rid]["reason"] == "no_date_signal"
        # and the dated rows still resolve to their own months
        assert assignments[("art_oct", "30b", "40p")]["tx"] == "tx_oct"
        assert assignments[("art_nov", "h7d", "b6z")]["tx"] == "tx_nov"

    def test_first_pass_policy_refused_this_pool(self):
        """Re-expectated (±7d window, 2026-12-10): under the OLD ±1-month
        window both Zero1 rows were S4 (>= 2 confident candidates) and
        the naive pass-1 policy refused them outright. The ±7d window
        shrinks each dated row's pool to exactly its own month's tx,
        so this shape is no longer S4 — the assertion pins the new
        pool size AND that the linker still assigns both rows."""
        rows, txs = zero1_fixture()
        edges, pool = roc.build_edges(rows, txs)
        for rid in rows:
            assert pool[rid][0] == 1  # own month's tx only (was >= 2)
        assignments, _, _ = roc.assign_occurrences(rows, edges, set())
        assert len(assignments) == 2


# ============================================================================
# (b) Ya Kun pool-of-5 reduction
# ============================================================================

class TestYaKunPoolOf5:
    def test_pool_of_5_all_get_own_occurrence(self):
        rows, txs = {}, {}
        # 5 monthly 12.60 rows; own-month tx exact or within ±3d. Under
        # the ±7d window (2026-12-10) the neighbouring months' txs are
        # no longer edges at all (the old ±1-month window held them
        # unsignaled); each pool is a singleton.
        plan = [
            ("r1", "2026-02", "2026-02-22", "tx_0222", "2026-02-22"),
            ("r2", "2026-03", "2026-03-20", "tx_0321", "2026-03-21"),
            ("r3", "2026-04", "2026-04-12", "tx_0412", "2026-04-12"),
            ("r4", "2026-05", "2026-05-07", "tx_0508", "2026-05-08"),
            ("r5", "2026-06", "2026-06-03", "tx_0603", "2026-06-03"),
        ]
        for rk, period, rdate, tid, tdate in plan:
            rid, r = make_row("art_yk", "30b", rk, period, rdate, 12.60,
                              "YA KUN KAYA TOAST SINGAPORE Ref No. : 74...",
                              meaning="Ya Kun Kaya Toast")
            rows[rid] = r
            txs[tid] = make_tx(tid, tdate, -12.60, "Ya Kun")[1]
        # a gap-month row (no txs anywhere in its ±7d window) must
        # stay open
        rid_gap, r = make_row("art_yk2", "30b", "rg", "2026-09",
                              "2026-09-04", 12.60,
                              "YA KUN KAYA TOAST SINGAPORE Ref No. : 74...",
                              meaning="Ya Kun Kaya Toast")
        rows[rid_gap] = r

        edges, pool = roc.build_edges(rows, txs)
        # each dated row holds exactly its own month's tx (was 3 under
        # the ±1-month window — re-expectated 2026-12-10)
        assert pool[("art_yk", "30b", "r3")] == (1, 0)
        assignments, open_rows, passes = roc.assign_occurrences(
            rows, edges, set())
        assert len(assignments) == 5
        for rk, period, rdate, tid, tdate in plan:
            rid = ("art_yk", "30b", rk)
            assert assignments[rid]["tx"] == tid, (rid, assignments[rid])
        assert {a["tx"] for a in assignments.values()} == {
            p[3] for p in plan}
        assert open_rows[rid_gap]["reason"] == "no_candidates"
        assert passes == 1

    def test_consumed_breaks_the_chain_open(self):
        """Same pool but the June tx is already consumed: the June row
        must NOT grab a neighbour's occurrence."""
        rows, txs = {}, {}
        plan = [
            ("r4", "2026-05", "2026-05-07", "tx_0508", "2026-05-08"),
            ("r5", "2026-06", "2026-06-03", "tx_0603", "2026-06-03"),
        ]
        for rk, period, rdate, tid, tdate in plan:
            rid, r = make_row("art_yk", "30b", rk, period, rdate, 12.60,
                              "YA KUN ...", meaning="Ya Kun Kaya Toast")
            rows[rid] = r
            txs[tid] = make_tx(tid, tdate, -12.60, "Ya Kun")[1]
        edges, _ = roc.build_edges(rows, txs)
        assignments, open_rows, _ = roc.assign_occurrences(
            rows, edges, consumed_txs={"tx_0603"})
        assert ("art_yk", "30b", "r4") in assignments
        assert assignments[("art_yk", "30b", "r4")]["tx"] == "tx_0508"
        rid5 = ("art_yk", "30b", "r5")
        assert rid5 not in assignments
        assert open_rows[rid5]["reason"] == "no_date_signal"


# ============================================================================
# (c) same-date collision precedence
# ============================================================================

class TestCollisionPrecedence:
    def test_exact_row_wins_and_loser_stays_open(self):
        """Live pattern: 2022-09-21/22 McDonald's double contending for
        one tx — the exact-date row wins, the loser re-enters and stays
        open (never double-assign)."""
        rows = {}
        rid21, r = make_row("art_mcd", "lgs", "9a", "2022-09", "2022-09-21",
                            10.20, "MCDONALD'S (HG) SINGAPORE Ref No. ...",
                            meaning="McDonald's")
        rows[rid21] = r
        rid22, r = make_row("art_mcd", "lgs", "9b", "2022-09", "2022-09-22",
                            10.20, "MCDONALD'S (HG) SINGAPORE Ref No. ...",
                            meaning="McDonald's")
        rows[rid22] = r
        txs = {"tx_x": make_tx("tx_x", "2022-09-21", -10.20,
                               "McDonald's")[1]}
        edges, _ = roc.build_edges(rows, txs)
        assignments, open_rows, passes = roc.assign_occurrences(
            rows, edges, set())
        assert assignments[rid21]["tx"] == "tx_x"
        assert assignments[rid21]["exact_date"] is True
        assert rid22 not in assignments
        assert open_rows[rid22]["reason"] == "no_date_signal"
        assert open_rows[rid22]["unconsumed_signals"] == 0

    def test_period_desc_breaks_signal_ties(self):
        """Two near rows, one tx: the more recent period wins."""
        rows = {}
        rid_old, r = make_row("art_o", "t", "a", "2026-02", "2026-02-28",
                              5.00, "ACME fee")
        rows[rid_old] = r
        rid_new, r = make_row("art_n", "t", "b", "2026-03", "2026-03-01",
                              5.00, "ACME fee")
        rows[rid_new] = r
        txs = {"tx_m": make_tx("tx_m", "2026-03-01", -5.00, "ACME fee")[1]}
        edges, _ = roc.build_edges(rows, txs)
        assignments, _, _ = roc.assign_occurrences(rows, edges, set())
        assert assignments[rid_new]["tx"] == "tx_m"
        assert rid_old not in assignments

    def test_full_tie_deterministic_address(self):
        """Two identical rows (same period, same score, both exact) —
        the smallest address wins, deterministically across runs."""
        rows = {}
        for rk in ("b", "a"):
            rid, r = make_row("art", "t", rk, "2026-04", "2026-04-05",
                              3.00, "ACME")
            rows[rid] = r
        txs = {"tx_d": make_tx("tx_d", "2026-04-05", -3.00, "ACME")[1]}
        edges, _ = roc.build_edges(rows, txs)
        results = [roc.assign_occurrences(rows, edges, set())[0]
                   for _ in range(5)]
        assert all(r == results[0] for r in results)
        assert results[0][("art", "t", "a")]["tx"] == "tx_d"
        assert ("art", "t", "b") not in results[0]


# ============================================================================
# (d) consumed-tx exclusion
# ============================================================================

class TestConsumedExclusion:
    def test_consumed_tx_is_invisible(self):
        rows, txs = zero1_fixture()
        edges, _ = roc.build_edges(rows, txs)
        # The Oct tx was consumed by a prior pass — the Oct row must not
        # take it, and the Nov row still gets its own month.
        assignments, open_rows, _ = roc.assign_occurrences(
            rows, edges, consumed_txs={"tx_oct"})
        used = {a["tx"] for a in assignments.values()}
        assert "tx_oct" not in used
        assert assignments[("art_nov", "h7d", "b6z")]["tx"] == "tx_nov"
        assert ("art_oct", "30b", "40p") not in assignments
        assert open_rows[("art_oct", "30b", "40p")]["reason"] \
            == "no_date_signal"


# ============================================================================
# (e) never link low-conf / amount-alone / pre-2021
# ============================================================================

class TestNeverLink:
    def test_amount_alone_never_links(self):
        """Same amount, exact date even — but disjoint descriptions and
        no meaning -> score 0.0 -> no candidate edge at all."""
        rows = {}
        rid, r = make_row("art", "t", "rk", "2026-05", "2026-05-01", 9.90,
                          "TOTALLY UNRELATED WIDGET CO")
        rows[rid] = r
        txs = {"tx": make_tx("tx", "2026-05-01", -9.90,
                             "KLJM PROCESSING")[1]}
        edges, pool = roc.build_edges(rows, txs)
        assert edges[rid] == []
        assert pool[rid] == (0, 1)  # hard-filter pool hit, but the only
        # candidate is low-confidence and dropped from the edge set
        assignments, open_rows, _ = roc.assign_occurrences(rows, edges, set())
        assert not assignments
        assert open_rows[rid]["reason"] == "no_candidates"

    def test_exact_date_but_low_conf_stays_open(self):
        """Some token overlap but below the 0.3 floor: never linked even
        with an exact date + amount."""
        rows = {}
        rid, r = make_row("art", "t", "rk", "2026-05", "2026-05-01", 9.90,
                          "zz unrelated words qqq www eee rrr tt",
                          meaning=None)
        rows[rid] = r
        txs = {"tx": make_tx("tx", "2026-05-01", -9.90,
                             "zz qqq")[1]}
        # jaccard({zz,qqq}, {zz,qqq,unrelated,...}) is small but > 0;
        # must be < 0.3
        score = roc.desc_overlap(r["desc"], "zz qqq")
        assert 0.0 < score < 0.3
        edges, pool = roc.build_edges(rows, txs)
        assert edges[rid] == []
        assert pool[rid][1] == 1  # counted as low-conf pool hit
        assignments, _, _ = roc.assign_occurrences(rows, edges, set())
        assert not assignments

    def test_window_blocks_out_of_window_tx(self):
        """Same amount, matching desc — but beyond ±7d of the row date:
        NO edge at all (re-expectated 2026-12-10; the old ±1-month
        window offered +31d and +47d txs as edges)."""
        rows = {}
        rid, r = make_row("art", "t", "rk", "2026-05", "2026-05-01", 9.90,
                          "ACME", meaning="ACME")
        rows[rid] = r
        txs = {"tx_far": make_tx("tx_far", "2026-07-01", -9.90, "ACME")[1],
               "tx_old_near": make_tx("tx_old_near", "2026-06-01", -9.90,
                                      "ACME")[1],
               "tx_8d": make_tx("tx_8d", "2026-05-09", -9.90, "ACME")[1]}
        edges, _ = roc.build_edges(rows, txs)
        assert edges[rid] == []

    def test_seven_day_boundary_edges(self):
        """±7d is the edge boundary (operator rule 2026-12-10): a +7d
        tx and a −6d cross-month tx are edges; an +8d tx is not."""
        rows = {}
        rid, r = make_row("art", "t", "rk", "2026-05", "2026-05-01", 9.90,
                          "ACME", meaning="ACME")
        rows[rid] = r
        txs = {"tx_plus7": make_tx("tx_plus7", "2026-05-08", -9.90,
                                   "ACME")[1],
               "tx_minus6_crossmonth": make_tx("tx_minus6_crossmonth",
                                               "2026-04-25", -9.90,
                                               "ACME")[1],
               "tx_plus8": make_tx("tx_plus8", "2026-05-09", -9.90,
                                   "ACME")[1]}
        edges, _ = roc.build_edges(rows, txs)
        got = sorted(e["tx"] for e in edges[rid])
        assert got == ["tx_minus6_crossmonth", "tx_plus7"]
        # The cross-month edge rides the row-date month ± 1 buckets.
        plus7 = next(e for e in edges[rid] if e["tx"] == "tx_plus7")
        assert plus7["near_date"] is False  # 4–7d band: no signal

    def test_dateless_row_falls_back_to_period_window(self):
        """No row date → the period ± 1 month window governs edge
        construction (the ±7d rule is for dated rows): next-month and
        prev-month same-amount txs are confident edges with no date
        signal, so the linker never guesses."""
        rows = {}
        rid, r = make_row("art", "t", "rk", "2026-11", None, 14.13,
                          "ZERO1 PTE LTD", meaning="Zero1")
        rows[rid] = r
        txs = {"tx_oct": make_tx("tx_oct", "2026-10-08", -14.13,
                                 "Zero1")[1],
               "tx_nov": make_tx("tx_nov", "2026-11-08", -14.13,
                                 "Zero1")[1],
               "tx_dec": make_tx("tx_dec", "2026-12-20", -14.13,
                                 "Zero1")[1],
               "tx_jan": make_tx("tx_jan", "2027-01-08", -14.13,
                                 "Zero1")[1]}
        edges, pool = roc.build_edges(rows, txs)
        got = sorted(e["tx"] for e in edges[rid])
        # Oct..Dec in the period ± 1 window; Jan out.
        assert got == ["tx_dec", "tx_nov", "tx_oct"]
        assert all(not e["exact_date"] and not e["near_date"]
                   for e in edges[rid])
        assignments, open_rows, _ = roc.assign_occurrences(rows, edges, set())
        assert rid not in assignments
        assert open_rows[rid]["reason"] == "no_date_signal"


# ============================================================================
# (e2) direction hard filter (operator rule 2026-12-10)
# ============================================================================

class TestDirectionFilter:
    """build_edges replicates the deployed direction hard filter
    (operator rule 2026-12-10: "debit should match debit and credit
    should match credit"): a 'debit' row only edges txs with amount
    < 0, a 'credit' row only amount > 0; missing/unknown row direction
    is unconstrained. The tx direction IS the amount sign (expenses
    NEGATIVE, income/credits POSITIVE)."""

    def test_debit_row_rejects_income_tx(self):
        rows = {}
        rid, r = make_row("art", "t", "rk", "2026-05", "2026-05-01", 9.90,
                          "ACME", meaning="ACME", direction="debit")
        rows[rid] = r
        txs = {"tx_expense": make_tx("tx_expense", "2026-05-01", -9.90,
                                     "ACME")[1],
               "tx_income": make_tx("tx_income", "2026-05-01", 9.90,
                                    "ACME")[1]}
        edges, pool = roc.build_edges(rows, txs)
        assert [e["tx"] for e in edges[rid]] == ["tx_expense"]
        # Direction-rejected txs are hard-filtered — never even pool
        # hits (the low-conf counter only sees txs past the hard
        # filters, exactly like the deployed handler).
        assert pool[rid] == (1, 0)

    def test_credit_row_rejects_expense_tx(self):
        rows = {}
        rid, r = make_row("art", "t", "rk", "2026-05", "2026-05-01", 9.90,
                          "ACME", meaning="ACME", direction="credit")
        rows[rid] = r
        txs = {"tx_income": make_tx("tx_income", "2026-05-01", 9.90,
                                    "ACME")[1],
               "tx_expense": make_tx("tx_expense", "2026-05-01", -9.90,
                                     "ACME")[1]}
        edges, _ = roc.build_edges(rows, txs)
        assert [e["tx"] for e in edges[rid]] == ["tx_income"]

    def test_direction_less_row_edges_both_signs(self):
        rows = {}
        rid, r = make_row("art", "t", "rk", "2026-05", "2026-05-01", 9.90,
                          "ACME", meaning="ACME")
        rows[rid] = r
        txs = {"tx_expense": make_tx("tx_expense", "2026-05-01", -9.90,
                                     "ACME")[1],
               "tx_income": make_tx("tx_income", "2026-05-01", 9.90,
                                    "ACME")[1]}
        edges, _ = roc.build_edges(rows, txs)
        assert sorted(e["tx"] for e in edges[rid]) == \
            ["tx_expense", "tx_income"]

    def test_unknown_direction_value_unconstrained(self):
        rows = {}
        rid, r = make_row("art", "t", "rk", "2026-05", "2026-05-01", 9.90,
                          "ACME", meaning="ACME", direction="reversal")
        rows[rid] = r
        txs = {"tx_expense": make_tx("tx_expense", "2026-05-01", -9.90,
                                     "ACME")[1],
               "tx_income": make_tx("tx_income", "2026-05-01", 9.90,
                                    "ACME")[1]}
        edges, _ = roc.build_edges(rows, txs)
        assert sorted(e["tx"] for e in edges[rid]) == \
            ["tx_expense", "tx_income"]


# ============================================================================
# (f) fixpoint termination + determinism
# ============================================================================

class TestFixpoint:
    def test_multipass_cascade_terminates(self):
        """A row starting ambiguous (2 signals) resolves in pass 2 after
        the pass-1 winner consumes one of its signal txs."""
        rows = {}
        rid_x, r = make_row("art_x", "t", "x", "2026-10", "2026-10-02",
                            4.00, "ACME")
        rows[rid_x] = r
        rid_y, r = make_row("art_y", "t", "y", "2026-10", "2026-10-04",
                            4.00, "ACME")
        rows[rid_y] = r
        txs = {"tx_a": make_tx("tx_a", "2026-09-30", -4.00, "ACME")[1],
               "tx_b": make_tx("tx_b", "2026-10-04", -4.00, "ACME")[1]}
        edges, _ = roc.build_edges(rows, txs)
        assignments, open_rows, passes = roc.assign_occurrences(
            rows, edges, set())
        assert passes == 2
        assert assignments[rid_y]["tx"] == "tx_b"
        assert assignments[rid_y]["pass"] == 1
        assert assignments[rid_x]["tx"] == "tx_a"
        assert assignments[rid_x]["pass"] == 2
        assert not open_rows

    def test_stable_and_repeatable(self):
        """Whatever the outcome, re-running the pure core on the same
        inputs yields byte-identical results, and no tx is used twice."""
        rows, txs = zero1_fixture()
        rid, r = make_row("art_bare", "30b", "zz1", "2026-11", None,
                          14.13, "ZERO1 PTE LTD SINGAPORE Ref No. : 74...",
                          meaning="Zero1")
        rows[rid] = r
        edges, _ = roc.build_edges(rows, txs)
        results = [roc.assign_occurrences(rows, edges, {"tx_sep"})
                   for _ in range(4)]
        assert all(r == results[0] for r in results)
        assignments = results[0][0]
        assert len({a["tx"] for a in assignments.values()}) \
            == len(assignments)

    def test_no_infinite_loop_on_mutual_contention(self):
        """Many rows, one tx: exactly one winner, the rest open, and the
        loop stops immediately after."""
        rows, txs = {}, {}
        for i in range(8):
            rid, r = make_row("art", "t", f"r{i:02d}", "2026-05",
                              "2026-05-1%d" % i, 6.00, "ACME")
            rows[rid] = r
        txs["tx_single"] = make_tx("tx_single", "2026-05-12", -6.00,
                                   "ACME")[1]
        edges, _ = roc.build_edges(rows, txs)
        assignments, open_rows, passes = roc.assign_occurrences(
            rows, edges, set())
        assert len(assignments) == 1
        assert passes == 1
        winner_rid, = assignments.keys()
        winner_edge = next(e for e in edges[winner_rid]
                           if e["tx"] == "tx_single")
        # the winner must be the exact-date row
        assert winner_rid == ("art", "t", "r02")


# ============================================================================
# DB plumbing fixtures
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
    data = {"label": label, "doc_class": "statement",
            "classification": {"period": period, "institution": "DBS"},
            "tables": [{"table_fp": "t1", "rows": [
                {"row_key": rk, "date": d, "desc": ds, "amount": amt,
                 "meaning": mn, "ord": i}
                for i, (rk, d, ds, amt, mn) in enumerate(rows)]}]}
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
    """A synthetic corpus exercising every corpus filter."""
    core_p, soil_p, core, soil = make_dbs(tmp_path)

    # live artifact (2026-10) with: one open row, one amount-null row
    add_artifact(core, "art_live", "2026-10", "DBS Debit Card Statement Oct 2026",
                 [("r_open", "2026-10-07", "ZERO1 PTE LTD SINGAPORE", 14.13,
                   "Zero1"),
                  ("r_null", "2026-10-08", "BALANCE CARRY", None, None)])
    # pre-2021 artifact
    add_artifact(core, "art_old", "2019-05", "DBS Statement May 2019",
                 [("r_old", "2019-04-30", "MCDONALD'S SINGAPORE", 3.00,
                   None)])
    # superseded artifact
    add_artifact(core, "art_sup", "2026-09", "Old Scan Sep 2026",
                 [("r_sup", "2026-09-07", "ZERO1 PTE LTD SINGAPORE", 14.13,
                   "Zero1")])
    core.execute("UPDATE entity SET superseded_by = 'art_live'"
                 " WHERE uuid = 'art_sup'")
    # artifact whose only row is reconciled / superseded / explained
    add_artifact(core, "art_mix", "2026-09", "DBS Debit Card Statement Sep 2026",
                 [("r_rec", "2026-09-07", "ZERO1 PTE LTD SINGAPORE", 14.13,
                   "Zero1"),
                  ("r_sup_row", "2026-09-08", "ZERO1 PTE LTD SINGAPORE",
                   14.13, "Zero1"),
                  ("r_expl", "2026-09-09", "ZERO1 PTE LTD SINGAPORE", 14.13,
                   "Zero1")])
    add_rel(soil, "rel_rec", "reconciled_by", "tx_sept", "entity",
            "stmt_row:art_mix#^t1:r_rec", "stmt_row")
    add_rel(soil, "rel_sup", "superseded_by", "stmt_row:art_mix#^t1:r_sup_row",
            "stmt_row", "stmt_row:art_live#^t1:r_open", "stmt_row")
    add_rel(soil, "rel_expl", "explained_by", "note_1", "entity",
            "stmt_row:art_mix#^t1:r_expl", "stmt_row")

    # txs: free (Sep+Oct), consumed, pre-2021, dateless
    add_tx(core, "tx_sept", "2026-09-08", -14.13, "Zero1")
    add_tx(core, "tx_oct", "2026-10-08", -14.13, "Zero1")
    add_tx(core, "tx_consumed", "2026-10-09", -14.13, "Zero1")
    add_rel(soil, "rel_con", "reconciled_by", "tx_consumed", "entity",
            "stmt_row:elsewhere#^t1:x", "stmt_row")
    add_tx(core, "tx_2019", "2019-04-30", -3.00, "McDonald's")
    add_tx(core, "tx_nodate", None, -14.13, "Zero1")

    core.commit()
    soil.commit()
    core.close()
    soil.close()
    return core_p, soil_p


def load_with(core_p, soil_p):
    args = SimpleNamespace(data_dir=str(Path(core_p).parent),
                           journal=str(Path(core_p) / "journal.jsonl"))
    rows, txs, snapshot, stats = roc.load_corpus(core_p, soil_p)
    return rows, txs, snapshot, stats


# ============================================================================
# DB I/O tests
# ============================================================================

class TestCorpusLoading:
    def test_filters(self, fixture_dbs):
        core_p, soil_p = fixture_dbs
        rows, txs, snapshot, stats = load_with(core_p, soil_p)
        # only the open row of the live artifact survives
        assert set(rows) == {("art_live", "t1", "r_open")}
        assert rows[("art_live", "t1", "r_open")]["amount"] == 14.13
        assert stats["rows_already_reconciled"] == 1
        assert stats["rows_superseded"] == 1
        assert stats["rows_explained"] == 1
        assert stats["rows_amount_null"] == 1
        assert stats["rows_old_period"] == 1
        # txs: consumed (tx_consumed, tx_sept via rel_rec) / pre-2021 /
        # dateless excluded from matching; dateless stays in the pool
        # dict but can never pass a month-prefix window
        assert set(txs) == {"tx_oct", "tx_nodate"}
        assert stats["txs_consumed"] == 2
        assert stats["txs_pre2021"] == 1
        assert stats["txs_dateless"] == 1

    def test_plan_on_fixture(self, fixture_dbs):
        core_p, soil_p = fixture_dbs
        args = SimpleNamespace(data_dir=str(Path(core_p).parent),
                               json_out=None)
        plan = roc.compute_plan(args)
        # the open Sep row gets tx_sept (exact ±1d); the Oct row must
        # wait — its only unconsumed date-signaled candidate is tx_oct
        assert plan["assignments"][("art_live", "t1", "r_open")]["tx"] \
            in ("tx_sept", "tx_oct")

    def test_idempotent_rerun_assigns_zero(self, fixture_dbs):
        """(g) After the apply lands its edges, the SECOND plan run must
        assign nothing: reconciled rows leave the corpus and the used tx
        leaves the pool."""
        core_p, soil_p = fixture_dbs
        args = SimpleNamespace(data_dir=str(Path(core_p).parent),
                               json_out=None)
        plan1 = roc.compute_plan(args)
        assert len(plan1["assignments"]) == 1

        # simulate the server-side apply: insert the reconciled_by edge
        rid, a = next(iter(plan1["assignments"].items()))
        row = plan1["rows"][rid]
        soil = sqlite3.connect(soil_p)
        add_rel(soil, "rel_applied", "reconciled_by", a["tx"], "entity",
                row["pointer"], "stmt_row")
        soil.commit()
        soil.close()

        plan2 = roc.compute_plan(args)
        assert plan2["assignments"] == {}
        assert plan2["stats"]["rows_already_reconciled"] == 2
        # tx_consumed (pre-existing) + tx_sept (rel_rec) + tx_oct (new)
        assert plan2["stats"]["txs_consumed"] == 3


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
        self.canary = roc.CANARY_ENTITY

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
                         "timestamp": "2026-12-09T00:00:00Z",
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


def two_assignment_plan(tmp_path):
    """Fixture DB + plan with two assignable rows (both Zero1 months),
    plus pointers for the caller."""
    core_p, soil_p, core, soil = make_dbs(tmp_path)
    add_artifact(core, "art_oct", "2026-10", "Stmt Oct",
                 [("40p", "2026-10-07", "ZERO1 PTE LTD SINGAPORE", 14.13,
                   "Zero1")])
    add_artifact(core, "art_nov", "2026-11", "Stmt Nov",
                 [("b6z", "2026-11-07", "ZERO1 PTE LTD SINGAPORE", 14.13,
                   "Zero1")])
    add_tx(core, "tx_oct", "2026-10-08", -14.13, "Zero1")
    add_tx(core, "tx_nov", "2026-11-08", -14.13, "Zero1")
    core.commit()
    soil.commit()
    core.close()
    soil.close()
    args = SimpleNamespace(data_dir=str(tmp_path), json_out=None)
    plan = roc.compute_plan(args)
    assert len(plan["assignments"]) == 2
    return core_p, soil_p, plan


class TestApplyPhase:
    def test_frame_discipline_and_journal(self, tmp_path, stub_server,
                                          monkeypatch):
        stub, url = stub_server
        monkeypatch.setenv("MEMOGARDEN_URL", url)
        monkeypatch.setenv("MEMOGARDEN_API_KEY", "test-key")
        core_p, soil_p, plan = two_assignment_plan(tmp_path)
        journal = str(tmp_path / "occ" / "apply-log.jsonl")

        stats = roc.apply_assignments(
            plan["rows"], plan["assignments"], soil_p, journal)
        assert stats["applied"] == 2 and stats["failed"] == 0
        assert stats["frame_state"] == "triage"
        ops = [p["op"] for p in stub.requests]
        # enter -> canary get -> 2 reconciles -> Triage restore
        assert ops[0] == "enter"
        assert stub.requests[0]["scope"] == roc.FINANCES_SCOPE
        assert ops[1] == "get"
        assert stub.requests[1]["target"] == roc.CANARY_ENTITY
        reconciles = [p for p in stub.requests if p["op"] == "reconcile"]
        assert len(reconciles) == 2
        for p in reconciles:
            assert p["match_method"] == "candidate"
            assert "occurrence-aware" in p["note"]
            assert p["tx"] in ("tx_oct", "tx_nov")
        assert ops[-1] == "enter"
        assert stub.requests[-1]["scope"] == roc.TRIAGE_SCOPE
        # journal: resume keys recorded ok, created parsed from result
        entries = [json.loads(l) for l in open(journal, encoding="utf-8")]
        ok_entries = [e for e in entries if e.get("ok")]
        ok_keys = {tuple(e["resume_key"]) for e in ok_entries}
        assert len(ok_keys) == 2
        assert all(e["created"] is True for e in ok_entries)
        assert all((e["relation"] or "").startswith("rel_stub_")
                   for e in ok_entries)

    def test_resume_skips_second_run(self, tmp_path, stub_server,
                                     monkeypatch):
        stub, url = stub_server
        monkeypatch.setenv("MEMOGARDEN_URL", url)
        monkeypatch.setenv("MEMOGARDEN_API_KEY", "test-key")
        core_p, soil_p, plan = two_assignment_plan(tmp_path)
        journal = str(tmp_path / "apply-log.jsonl")
        roc.apply_assignments(plan["rows"], plan["assignments"], soil_p,
                              journal)
        before = len([p for p in stub.requests if p["op"] == "reconcile"])
        stats2 = roc.apply_assignments(plan["rows"], plan["assignments"],
                                       soil_p, journal)
        after = len([p for p in stub.requests if p["op"] == "reconcile"])
        assert stats2["skipped_done"] == 2 and stats2["applied"] == 0
        assert after == before  # zero new POSTs

    def test_consumed_midflight_skips(self, tmp_path, stub_server,
                                      monkeypatch):
        stub, url = stub_server
        monkeypatch.setenv("MEMOGARDEN_URL", url)
        monkeypatch.setenv("MEMOGARDEN_API_KEY", "test-key")
        core_p, soil_p, plan = two_assignment_plan(tmp_path)
        # the Oct tx gets consumed by the hourly billy drain between
        # plan and apply: an edge exists BEFORE the run
        soil = sqlite3.connect(soil_p)
        add_rel(soil, "rel_race", "reconciled_by", "tx_oct", "entity",
                "stmt_row:somewhere_else#^t1:zz", "stmt_row")
        soil.commit()
        soil.close()
        journal = str(tmp_path / "apply-log.jsonl")
        stats = roc.apply_assignments(plan["rows"], plan["assignments"],
                                      soil_p, journal)
        assert stats["skipped_consumed"] == 1
        assert stats["applied"] == 1  # only the Nov tx goes through
        reconciles = [p for p in stub.requests if p["op"] == "reconcile"]
        assert [p["tx"] for p in reconciles] == ["tx_nov"]

    def test_5xx_retried_once(self, tmp_path, stub_server, monkeypatch):
        stub, url = stub_server
        monkeypatch.setenv("MEMOGARDEN_URL", url)
        monkeypatch.setenv("MEMOGARDEN_API_KEY", "test-key")
        stub.reconcile_status_fn = lambda n: 503 if n == 1 else 200
        core_p, soil_p, plan = two_assignment_plan(tmp_path)
        journal = str(tmp_path / "apply-log.jsonl")
        stats = roc.apply_assignments(plan["rows"], plan["assignments"],
                                      soil_p, journal)
        assert stats["applied"] == 2 and stats["failed"] == 0
        entries = [json.loads(l) for l in open(journal, encoding="utf-8")]
        attempts = sorted(e["attempt"] for e in entries if e["ok"])
        assert 2 in attempts  # one entry needed a second attempt
        assert len([p for p in stub.requests
                    if p["op"] == "reconcile"]) == 3  # 2 ok + 1 retried

    def test_canary_failure_aborts_and_restores(self, tmp_path,
                                                stub_server, monkeypatch):
        stub, url = stub_server
        monkeypatch.setenv("MEMOGARDEN_URL", url)
        monkeypatch.setenv("MEMOGARDEN_API_KEY", "test-key")
        core_p, soil_p, plan = two_assignment_plan(tmp_path)
        # break the canary: an unexpected target uuid
        orig_canary = roc.CANARY_ENTITY
        roc.CANARY_ENTITY = "core_not_the_canary"
        try:
            stats = roc.apply_assignments(plan["rows"],
                                          plan["assignments"], soil_p,
                                          str(tmp_path / "j.jsonl"))
        finally:
            roc.CANARY_ENTITY = orig_canary
        assert stats["applied"] == 0
        assert stats["frame_state"] == "triage"  # restored anyway
        assert not [p for p in stub.requests if p["op"] == "reconcile"]

    def test_circuit_breaker(self, tmp_path, stub_server, monkeypatch):
        stub, url = stub_server
        monkeypatch.setenv("MEMOGARDEN_URL", url)
        monkeypatch.setenv("MEMOGARDEN_API_KEY", "test-key")
        stub.reconcile_status_fn = lambda n: 500
        core_p, soil_p, plan = two_assignment_plan(tmp_path)
        # many assignments so the breaker can trip: reuse the fixture
        # with duplicates is overkill — two assignments + breaker > 20
        # never trips here; assert both failed and frame restored.
        journal = str(tmp_path / "j.jsonl")
        stats = roc.apply_assignments(plan["rows"], plan["assignments"],
                                      soil_p, journal)
        assert stats["failed"] == 2 and stats["aborted"] is False
        assert stats["frame_state"] == "triage"
