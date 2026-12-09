"""Differential + invalidation tests for the matcher monthly tx index.

api/matchers_tx_index.py replaced match.candidates' reload-everything
per call with ONE full created_at DESC walk bucketed by "YYYY-MM",
invalidated by the Core change_log watermark. The handler must behave
EXACTLY as before — same hard filters, same scores, same sort order
including the stable-sort tie order (tx enumeration order).

These tests run BOTH paths over a synthetic multi-month fixture:

- old path: an inline reimplementation of the deployed matcher loop
  (entity-dict scan over the full walk, exactly the replication
  contract scripts/measure_match_candidates.py documents — updated
  2026-12-10 to the ±7d hard row-date window + direction hard filter,
  dateless rows falling back to the period ± 1 month window);
- new path: handle_match_candidates itself (index-served).

and assert IDENTICAL candidate lists (uuid, score, sort order, tie
order, truncated flag). Edge coverage: same-amount ties within and
across months, month-boundary dates, ±7d window boundaries incl.
cross-month candidates via adjacent-month buckets, FX-ish float
amounts at the tolerance edge, amount-None / unparseable amounts,
missing or malformed transaction_date values, meaning-boost rows, a
>50 pool (flood guard), and the window-less path (artifact without a
period; dated rows still filter by their row-date window).

Plus the index's own contract: watermark invalidation (new tx →
rebuild), TTL rebuild (age expiry without a watermark move), the
six-field entry shape, and a concurrent-get thread smoke.
"""

import threading

import pytest
from pydantic import ValidationError as PydanticValidationError

from api.handlers.reconcile import (
    AMOUNT_TOLERANCE,
    DATE_WINDOW_DAYS,
    _CANDIDATE_POOL_CAP,
    _adjacent_months,
    _desc_overlap,
    _month_window,
    _near_date,
    _parse_date,
    _select_rows,
    handle_match_candidates,
)
from api.matchers_tx_index import (
    REBUILD_MAX_AGE,
    get_month_index,
    live_transactions,
    reset_month_index,
)
from api.schemas.semantic import MatchCandidatesRequest
from system.core import get_core
from utils import uid

# ---------------------------------------------------------------------------
# Fixtures: entity creation with controlled enumeration order
# ---------------------------------------------------------------------------

# The matcher's tie order = tx enumeration order = created_at DESC.
# Entity creation stamps created_at=now (near-identical within a test),
# so the fixture pins explicit created_at values: higher n = later
# write = enumerated EARLIER in the created_at DESC walk.
def _ts(n: int) -> str:
    """Distinct ISO created_at for walk-order control (0 <= n <= 1439)."""
    return f"2026-06-01T00:{n // 60:02d}:{n % 60:02d}"


def _create_entity(core, entity_type, data, created_at=None):
    entity_uuid = core.entity.create(entity_type, data=data)
    if created_at is not None:
        core._conn.execute(
            "UPDATE entity SET created_at = ? WHERE uuid = ?",
            (created_at, entity_uuid),
        )
    core._conn.commit()
    return entity_uuid


def _create_tx(core, data, n):
    return _create_entity(core, "Transaction", data, created_at=_ts(n))


def _table(rows):
    return {
        "table_fp": "a7k",
        "ord": 0,
        "page": 1,
        "rows": rows,
    }


def _artifact(core, rows, period="2026-03"):
    classification = {"period": period} if period is not None else {}
    data = {
        "content": "statement of account for the fixture period",
        "doc_class": "statement",
        "classification": classification,
        "tables": [_table(rows)],
    }
    return _create_entity(core, "Artifact", data)


def _row(row_key, amount, date, desc, meaning=None, ord=0):
    row = {
        "row_key": row_key,
        "ord": ord,
        "date": date,
        "desc": desc,
        "amount": amount,
        "direction": "debit",
    }
    if meaning is not None:
        row["meaning"] = meaning
    return row


@pytest.fixture
def match_fixture(core):
    """The differential fixture: multi-month txs exercising every edge.

    Enumeration order is pinned via created_at (_ts): the walk is
    created_at DESC, so later n = earlier in the scan. Dateless rows
    scan the period ± 1 buckets ("2026-02".."2026-04" for period
    "2026-03"); dated rows scan their row-date month ± 1 (r5l at
    2026-03-31 reaches the April bucket — lag_after 2026-04-02 is a
    ±7d candidate).

    Corpus-shaped for the direction hard filter (2026-12-10): the rows
    are all 'debit', so every tx amount is NEGATIVE (expenses) — the
    direction filter passes everything here and the differential
    keeps covering the other hard filters; the direction rule itself
    has dedicated tests in test_reconcile.py
    (TestMatchCandidatesDirection).
    """
    txs = {}
    # Same-amount FULL-tie pair inside one month (same date, same
    # score for a row desc "alpha") — stable-sort tie order is what
    # the differential must catch.
    txs["tie_first_scanned"] = _create_tx(core, {
        "amount": -500.0, "transaction_date": "2026-03-05",
        "description": "alpha beta", "account": "A", "category": "C",
    }, n=10)
    txs["tie_second_scanned"] = _create_tx(core, {
        "amount": -500.0, "transaction_date": "2026-03-05",
        "description": "alpha gamma", "account": "A", "category": "C",
    }, n=11)
    # Month-boundary + outside-window same-amount txs.
    txs["prev_month"] = _create_tx(core, {
        "amount": -500.0, "transaction_date": "2026-02-28",
        "description": "alpha delta", "account": "B", "category": "C",
    }, n=12)
    txs["next_month"] = _create_tx(core, {
        "amount": -500.0, "transaction_date": "2026-04-01",
        "description": "alpha eps", "account": "B", "category": "C",
    }, n=13)
    txs["far_month"] = _create_tx(core, {
        "amount": -500.0, "transaction_date": "2026-01-15",
        "description": "alpha zeta", "account": "B", "category": "C",
    }, n=14)
    # Malformed dates: len-7 "YYYY-MM" (fails the window startswith,
    # window-less scans still see it) and a missing date entirely.
    txs["short_date"] = _create_tx(core, {
        "amount": -500.0, "transaction_date": "2026-03",
        "description": "weird date", "account": "B", "category": "C",
    }, n=15)
    txs["no_date"] = _create_tx(core, {
        "amount": -500.0, "transaction_date": None,
        "description": "no date", "account": "B", "category": "C",
    }, n=18)
    # Amount holes: None (index omits; matcher skips unconditionally)
    # and unparseable (matcher's in-loop except skips).
    txs["none_amount"] = _create_tx(core, {
        "amount": None, "transaction_date": "2026-03-05",
        "description": "none amount", "account": "B", "category": "C",
    }, n=16)
    txs["bad_amount"] = _create_tx(core, {
        "amount": "abc", "transaction_date": "2026-03-06",
        "description": "string amount", "account": "B", "category": "C",
    }, n=17)
    # FX-ish floats at the ±0.011 tolerance edge for row 123.456.
    txs["fx_in"] = _create_tx(core, {
        "amount": -123.45, "transaction_date": "2026-03-10",
        "description": "fx euro", "account": "F", "category": "FX",
    }, n=19)
    txs["fx_edge"] = _create_tx(core, {
        "amount": -123.446, "transaction_date": "2026-03-11",
        "description": "fx edge", "account": "F", "category": "FX",
    }, n=20)
    txs["fx_out"] = _create_tx(core, {
        "amount": -123.44, "transaction_date": "2026-03-12",
        "description": "fx out", "account": "F", "category": "FX",
    }, n=21)
    # Posting-lag (near_date) spread around a 2026-03-31 row date.
    txs["lag_before"] = _create_tx(core, {
        "amount": -77.77, "transaction_date": "2026-03-30",
        "description": "lag before", "account": "L", "category": "N",
    }, n=22)
    txs["lag_after"] = _create_tx(core, {
        "amount": -77.77, "transaction_date": "2026-04-02",
        "description": "lag after", "account": "L", "category": "N",
    }, n=23)
    txs["lag_beyond"] = _create_tx(core, {
        "amount": -77.77, "transaction_date": "2026-04-04",
        "description": "lag beyond", "account": "L", "category": "N",
    }, n=24)
    # Meaning-boost fuel: a tx whose description carries the meaning
    # tokens a curated row will score against.
    txs["meaning_target"] = _create_tx(core, {
        "amount": -500.0, "transaction_date": "2026-03-20",
        "description": "grocery budget weekly", "account": "G",
        "category": "Food",
    }, n=25)
    # Unique amount for the flood rows (isolation from the set above).
    for i in range(55):
        txs[f"flood_{i:02d}"] = _create_tx(core, {
            "amount": -66.66, "transaction_date": "2026-03-09",
            "description": f"flood {i:02d}", "account": "D",
            "category": "F",
        }, n=100 + i)

    rows = [
        _row("r1t", 500.0, "2026-03-05", "alpha"),
        _row("r2m", 500.0, "2026-03-18", "x", meaning="grocery budget"),
        _row("r3f", 123.456, "2026-03-10", "fx"),
        _row("r4b", "abc", "2026-03-06", "broken amount"),
        _row("r5l", 77.77, "2026-03-31", ""),
        _row("r6n", None, "2026-03-05", "no row amount"),
        _row("r7n", 77.77, None, "no row date"),
        _row("r8f", 66.66, "2026-03-09", ""),
        # Dateless 500-row: under the ±7d rule (2026-12-10) this is
        # the only row whose no-period scan still reaches the whole
        # walk (far_month / short_date / no_date) — dated rows now
        # filter by their row-date window even without a period.
        _row("r9d", 500.0, None, "alpha"),
    ]
    artifact = _artifact(core, rows, period="2026-03")
    # Same rows, NO period → the window-less path (full ordered scan;
    # far_month / short_date / no_date become reachable).
    artifact_noperiod = _artifact(core, rows, period=None)
    return {
        "txs": txs,
        "artifact": artifact,
        "artifact_noperiod": artifact_noperiod,
        "rows": rows,
    }


# ---------------------------------------------------------------------------
# OLD path: inline reimplementation of the pre-index deployed matcher
# ---------------------------------------------------------------------------

def _reference_candidates(core, artifact_uuid, limit=100, min_score=0.0):
    """The deployed matcher loop, verbatim in spirit.

    Replicates the deployed predicates over the FULL entity-dict walk
    (the exact enumeration _live_transactions produced, now
    matchers_tx_index.live_transactions) — hard filters (±7d row-date
    window for dated rows, period ± 1 month fallback for dateless
    rows; amount; direction — debit row ↔ negative tx, credit row ↔
    positive tx, unknown row direction unconstrained), scoring, sort
    key, pool cap, min_score, limit. The differential compares this
    against the index-served handler.
    """
    artifact = core.entity.get_by_id(artifact_uuid)
    data = artifact.get("data") or {}
    period = (data.get("classification") or {}).get("period")
    window = _month_window(period)
    tables = data.get("tables")
    selected = _select_rows(tables, None, None)
    transactions = live_transactions(core)

    rows_result = []
    for table, row in selected:
        row_amount = row.get("amount")
        row_date = row.get("date")
        row_direction = row.get("direction")
        row_day = row_date[8:10] if row_date and len(row_date) >= 10 else None
        row_d = _parse_date(row_date)

        candidates = []
        if row_amount is not None:
            for tx in transactions:
                tdata = tx.get("data") or {}
                tx_amount = tdata.get("amount")
                if tx_amount is None:
                    continue
                try:
                    tx_f = float(tx_amount)
                    if abs(abs(tx_f) - float(row_amount)) \
                            > AMOUNT_TOLERANCE:
                        continue
                    # Direction hard filter (deployed 2026-12-10): the
                    # tx direction IS the amount sign; unknown row
                    # direction unconstrained.
                    if row_direction == "debit" and tx_f >= 0:
                        continue
                    if row_direction == "credit" and tx_f <= 0:
                        continue
                except (TypeError, ValueError):
                    continue

                tx_date = tdata.get("transaction_date")
                if row_d is not None:
                    tx_d = _parse_date(tx_date)
                    if tx_d is None \
                            or abs((tx_d - row_d).days) > DATE_WINDOW_DAYS:
                        continue
                elif window is not None:
                    if not tx_date or not any(
                            tx_date.startswith(f"{m}-") for m in window):
                        continue

                desc_score = _desc_overlap(row.get("desc") or "",
                                           tdata.get("description") or "")
                meaning = (row.get("meaning") or "").strip()
                meaning_score = (
                    _desc_overlap(meaning, tdata.get("description") or "")
                    if meaning else 0.0
                )
                score = max(desc_score, meaning_score)
                meaning_match = (meaning_score >= 0.5
                                 and meaning_score >= desc_score)
                low_confidence = score < 0.3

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
                    "description": tdata.get("description"),
                    "account": tdata.get("account"),
                    "category": tdata.get("category"),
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

        truncated = False
        if len(candidates) > _CANDIDATE_POOL_CAP:
            candidates = candidates[:_CANDIDATE_POOL_CAP]
            truncated = True
        if min_score > 0.0:
            candidates = [c for c in candidates
                          if c["score"] >= min_score]
        candidates = candidates[:limit]

        rows_result.append({
            "row_key": row.get("row_key"),
            "candidates": candidates,
            "truncated": truncated,
        })
    return rows_result


def _handler_rows(artifact_uuid):
    result = handle_match_candidates(
        MatchCandidatesRequest(artifact=uid.add_core_prefix(artifact_uuid),
                               limit=100),
        actor="test",
    )
    return result["rows"]


def _assert_identical(ref_rows, got_rows):
    """Candidate lists must match exactly: same rows, same order, same
    candidate values, same truncation."""
    assert [r["row_key"] for r in got_rows] == \
        [r["row_key"] for r in ref_rows]
    by_key = {r["row_key"]: r for r in ref_rows}
    for got in got_rows:
        ref = by_key[got["row_key"]]
        assert got["truncated"] == ref["truncated"], got["row_key"]
        got_c = got["candidates"]
        ref_c = ref["candidates"]
        assert len(got_c) == len(ref_c), got["row_key"]
        for i, (g, r) in enumerate(zip(got_c, ref_c)):
            assert g == r, (
                f"row {got['row_key']} candidate #{i} differs: "
                f"new={g} old={r}")


# ---------------------------------------------------------------------------
# Differential: old full-scan vs new index-served handler
# ---------------------------------------------------------------------------

class TestDifferentialOldVsNew:
    """handle_match_candidates (index) == pre-index full scan."""

    def test_windowed_rows_identical(self, client, auth_headers, core,
                                     match_fixture):
        ref = _reference_candidates(core, match_fixture["artifact"])
        got = _handler_rows(match_fixture["artifact"])
        _assert_identical(ref, got)

        # Sanity: the fixture actually exercised the interesting edges
        # (an empty assertion set would prove nothing).
        by_key = {r["row_key"]: r for r in got}
        # Full-tie pair scanned newest-created first (tie order proof).
        tie_uuids = [c["uuid"] for c in by_key["r1t"]["candidates"]]
        assert tie_uuids[:2] == [
            uid.add_core_prefix(match_fixture["txs"]["tie_second_scanned"]),
            uid.add_core_prefix(match_fixture["txs"]["tie_first_scanned"]),
        ]
        # ±7d hard window: r1t (row 2026-03-05) no longer sees the
        # +15d meaning_target or the +27d next_month tx (both inside
        # the old period window — re-expectated 2026-12-10); the −5d
        # prev_month tx stays (4–7d band, no flag).
        r1t_uuids = set(tie_uuids)
        assert uid.add_core_prefix(match_fixture["txs"]["meaning_target"]) \
            not in r1t_uuids
        assert uid.add_core_prefix(match_fixture["txs"]["next_month"]) \
            not in r1t_uuids
        assert uid.add_core_prefix(match_fixture["txs"]["prev_month"]) \
            in r1t_uuids
        # Meaning-boost drove r2's top candidate (2026-03-20 is +2d
        # from the row — inside the ±7d window).
        assert by_key["r2m"]["candidates"][0]["meaning_match"] is True
        # Cross-month ±7d via adjacent-month buckets: r5l (row
        # 2026-03-31) sees the +2d April tx as near and the +4d one as
        # a plain candidate.
        r5l = {c["uuid"]: c for c in by_key["r5l"]["candidates"]}
        lag_after = r5l[uid.add_core_prefix(match_fixture["txs"]["lag_after"])]
        assert lag_after["near_date"] is True
        assert r5l[uid.add_core_prefix(
            match_fixture["txs"]["lag_beyond"])]["near_date"] is False
        # Unparseable row amount -> loud empty pool, no crash.
        assert by_key["r4b"]["candidates"] == []
        # Row without amount -> no candidates at all.
        assert by_key["r6n"]["candidates"] == []
        # Flood pool exceeded the cap and flagged truncation.
        assert by_key["r8f"]["truncated"] is True
        assert len(by_key["r8f"]["candidates"]) == _CANDIDATE_POOL_CAP
        # Tolerance edge: fx_in (0.006) and fx_edge (123.446 -> 0.010
        # in float space) are candidates for the 123.456 row; fx_out
        # (0.016) is not. (A decimal-exact 0.011 delta — 123.445 —
        # lands ABOVE the tolerance in binary float space: deployed
        # behavior, kept.)
        fx_uuids = {c["uuid"] for c in by_key["r3f"]["candidates"]}
        assert uid.add_core_prefix(match_fixture["txs"]["fx_in"]) in fx_uuids
        assert uid.add_core_prefix(match_fixture["txs"]["fx_edge"]) in fx_uuids
        assert uid.add_core_prefix(match_fixture["txs"]["fx_out"]) not in fx_uuids

    def test_flood_tie_order_is_enumeration_order(self, client, auth_headers,
                                                  core, match_fixture):
        """55 same-shape txs > cap 50: every sort component ties, so the
        kept order IS the created_at DESC walk order — newest first."""
        got = _handler_rows(match_fixture["artifact"])
        flood = next(r for r in got if r["row_key"] == "r8f")
        expected = [
            uid.add_core_prefix(match_fixture["txs"][f"flood_{i:02d}"])
            for i in range(54, 4, -1)  # newest created_at first, cap 50
        ]
        assert [c["uuid"] for c in flood["candidates"]] == expected

    def test_window_less_rows_identical(self, client, auth_headers, core,
                                        match_fixture):
        """No classification.period → DATELESS rows scan the full
        ordered walk (no date filter; short_date/no_date/far_month
        reachable) while DATED rows still filter by their ±7d row-date
        window; both paths must agree everywhere."""
        ref = _reference_candidates(core, match_fixture["artifact_noperiod"])
        got = _handler_rows(match_fixture["artifact_noperiod"])
        _assert_identical(ref, got)

        # The window-less scan really reaches the txs the windowed
        # path excludes — r9d is the dateless 500-row whose scan is
        # still the full walk (re-pointed from r1t, whose ±7d window
        # now hides far_month/short_date/no_date even without a
        # period; operator rule 2026-12-10).
        by_key = {r["row_key"]: r for r in got}
        r9d_uuids = {c["uuid"] for c in by_key["r9d"]["candidates"]}
        assert uid.add_core_prefix(match_fixture["txs"]["far_month"]) \
            in r9d_uuids
        assert uid.add_core_prefix(match_fixture["txs"]["short_date"]) \
            in r9d_uuids
        assert uid.add_core_prefix(match_fixture["txs"]["no_date"]) \
            in r9d_uuids
        # Dated row without a period: the row-date window governs —
        # r1t (2026-03-05) must NOT see the far txs.
        r1t_uuids = {c["uuid"] for c in by_key["r1t"]["candidates"]}
        assert uid.add_core_prefix(match_fixture["txs"]["far_month"]) \
            not in r1t_uuids
        assert uid.add_core_prefix(match_fixture["txs"]["short_date"]) \
            not in r1t_uuids
        assert uid.add_core_prefix(match_fixture["txs"]["no_date"]) \
            not in r1t_uuids

    def test_single_row_selection_identical(self, client, auth_headers,
                                            core, match_fixture):
        ref = _reference_candidates(core, match_fixture["artifact"])
        result = handle_match_candidates(
            MatchCandidatesRequest(
                artifact=uid.add_core_prefix(match_fixture["artifact"]),
                table_fp="a7k", row_key="r2m", limit=100),
            actor="test",
        )
        ref_row = next(r for r in ref if r["row_key"] == "r2m")
        assert len(result["rows"]) == 1
        got = result["rows"][0]
        assert got["row_key"] == "r2m"
        assert got["truncated"] == ref_row["truncated"]
        assert got["candidates"] == ref_row["candidates"]

    def test_min_score_drops_after_scan_identically(
            self, client, auth_headers, core, match_fixture):
        result = handle_match_candidates(
            MatchCandidatesRequest(
                artifact=uid.add_core_prefix(match_fixture["artifact"]),
                min_score=0.5, limit=100),
            actor="test",
        )
        for row in result["rows"]:
            assert all(c["score"] >= 0.5 for c in row["candidates"])


# ---------------------------------------------------------------------------
# Index contract: build shape, invalidation, TTL, concurrency
# ---------------------------------------------------------------------------

class TestIndexContract:
    def test_entry_shape_is_exactly_matcher_fields(self, client, auth_headers,
                                                   core, match_fixture):
        reset_month_index()
        index = get_month_index(core)
        entry = index.by_month["2026-03"][0]
        assert set(entry.keys()) == {
            "uuid", "amount", "transaction_date",
            "description", "account", "category",
        }
        # Amount-None txs are omitted at build (matcher skips them
        # unconditionally); everything else is present.
        all_uuids = {e["uuid"] for e in index.all_txs}
        assert match_fixture["txs"]["none_amount"] not in all_uuids
        assert match_fixture["txs"]["bad_amount"] in all_uuids

    def test_watermark_invalidation_rebuilds(self, client, auth_headers,
                                             core, match_fixture):
        reset_month_index()
        index1 = get_month_index(core)
        # New in-window tx (as the hourly billy-importer would land):
        # the write bumps the Core change_log watermark → next call
        # rebuilds and sees it. (Date moved to +5d from r1t's row date
        # — re-expectated 2026-12-10, the ±7d window must be able to
        # actually surface it.)
        new_uuid = _create_tx(core, {
            "amount": -500.0, "transaction_date": "2026-03-10",
            "description": "fresh import", "account": "N", "category": "C",
        }, n=200)
        index2 = get_month_index(core)
        assert index2 is not index1
        assert index2.watermark > index1.watermark
        assert new_uuid in {e["uuid"] for e in index2.all_txs}
        # The handler sees it on its next call too (fresh candidates).
        rows = _handler_rows(match_fixture["artifact"])
        r1 = next(r for r in rows if r["row_key"] == "r1t")
        assert uid.add_core_prefix(new_uuid) in \
            [c["uuid"] for c in r1["candidates"]]

    def test_ttl_expiry_rebuilds_without_watermark_move(
            self, client, auth_headers, core, match_fixture, monkeypatch):
        reset_month_index()
        index1 = get_month_index(core)
        # Age past the belt-and-braces ceiling with NO new writes:
        # the snapshot must still be replaced (identity change proves
        # the rebuild; content is equal by construction).
        monkeypatch.setattr(
            "api.matchers_tx_index.REBUILD_MAX_AGE", 0.0)
        index2 = get_month_index(core)
        assert index2 is not index1
        monkeypatch.undo()
        index3 = get_month_index(core)
        assert index3 is index2

    def test_concurrent_gets_share_one_build(self, client, auth_headers,
                                             core, match_fixture):
        """12 threads (prod's pool) racing a cold index: exactly one
        build, every caller gets the SAME snapshot, no exceptions."""
        reset_month_index()
        results = []
        errors = []
        barrier = threading.Barrier(12)

        def worker():
            try:
                barrier.wait()
                # No core passed: each thread opens its own connection,
                # like independent request threads would.
                with get_core() as thread_core:
                    results.append(get_month_index(thread_core))
            except Exception as exc:  # pragma: no cover - surfaced below
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(12)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        assert errors == []
        assert len(results) == 12
        first = results[0]
        assert all(r is first for r in results)
        # And the shared snapshot is the real fixture content.
        all_uuids = {e["uuid"] for e in first.all_txs}
        assert match_fixture["txs"]["tie_first_scanned"] in all_uuids

    def test_reset_drops_state(self, client, auth_headers, core,
                               match_fixture):
        index1 = get_month_index(core)
        reset_month_index()
        index2 = get_month_index(core)
        assert index2 is not index1

    def test_request_limit_still_validated(self, client, auth_headers):
        """The index changes nothing about request validation."""
        with pytest.raises(PydanticValidationError):
            MatchCandidatesRequest(
                artifact="core_x", limit=101)  # le=100


# ---------------------------------------------------------------------------
# Constants guard: the reference loop stays honest
# ---------------------------------------------------------------------------

def test_reconcile_constants_unchanged():
    """The differential's replication contract pins the deployed
    constants; if they move, the old-path reference must move too."""
    import api.handlers.reconcile as reconcile

    assert reconcile.AMOUNT_TOLERANCE == 0.011
    assert reconcile.LOW_CONFIDENCE_FLOOR == 0.3
    assert reconcile.MEANING_MATCH_FLOOR == 0.5
    assert reconcile.POSTING_LAG_DAYS == 3
    assert reconcile.DATE_WINDOW_DAYS == 7
    # Direction vocabulary (row extractor; tx direction = amount sign).
    assert reconcile.DIRECTION_DEBIT == "debit"
    assert reconcile.DIRECTION_CREDIT == "credit"
    assert reconcile._CANDIDATE_POOL_CAP == 50
    assert REBUILD_MAX_AGE == 1800.0
