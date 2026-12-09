"""Tests for the reconciliation bundle verbs.

Covers the statement-row ↔ transaction link operations:
- reconcile: link one extracted statement row to a Transaction
  (idempotent on the (tx, row) pair)
- unreconcile: remove the link
- match.candidates: read-only candidate proposal per row
- stmt.completeness: row-centric linked/unlinked rollup

The artifact is seeded docling-free: a minimal `data` blob with one
extracted table (table_fp 'a7k') holding one row (row_key 'm3p').
"""

import copy

import pytest

from api.artifact_spans import content_version_of
from system.soil import get_soil
from utils import uid

# ---------------------------------------------------------------------------
# Seeded shapes
# ---------------------------------------------------------------------------

ROW = {
    "row_key": "m3p",
    "ord": 0,
    "date": "2026-11-03",
    "desc": "funds transfer",
    "amount": 500.0,
    "direction": "debit",
    "balance": None,
    "currency": "SGD",
    "raw_cells": ["03 Nov", "funds transfer", "500.00", "", "1,000.00"],
}

TABLE = {
    "table_fp": "a7k",
    "ord": 0,
    "page": 1,
    "rows": [ROW],
}

CONTENT = "statement of account for November 2026"


def _artifact_data():
    return {
        "content": CONTENT,
        "doc_class": "statement",
        "classification": {"period": "2026-11"},
        "tables": [TABLE],
    }


def _create_entity(core, entity_type, data):
    """Create an entity through the Core API and commit (the test core
    fixture shares the flask app's connection-per-call database)."""
    entity_uuid = core.entity.create(entity_type, data=data)
    core._conn.commit()
    return entity_uuid


def _create_transaction(core, data):
    return _create_entity(core, "Transaction", data)


def _reconcile_payload(tx_uuid, artifact_uuid, **overrides):
    payload = {
        "op": "reconcile",
        "tx": uid.add_core_prefix(tx_uuid),
        "artifact": uid.add_core_prefix(artifact_uuid),
        "table_fp": "a7k",
        "row_key": "m3p",
    }
    payload.update(overrides)
    return payload


def _reconciled_by_count(tx_plain=None):
    with get_soil() as soil:
        sql = "SELECT COUNT(*) AS n FROM system_relation WHERE kind = 'reconciled_by'"
        params = []
        if tx_plain is not None:
            sql += " AND source = ?"
            params.append(tx_plain)
        row = soil._get_connection().execute(sql, params).fetchone()
        return row["n"]


# ---------------------------------------------------------------------------
# reconcile
# ---------------------------------------------------------------------------


class TestReconcileVerb:
    """reconcile — link one statement row to a Transaction."""

    def test_reconcile_happy_path(self, client, auth_headers, core):
        tx = _create_transaction(core, {
            "amount": -500.0,
            "transaction_date": "2026-11-05",
            "description": "funds transfer",
            "account": "Personal",
            "category": "Transfers",
        })
        artifact = _create_entity(core, "Artifact", _artifact_data())

        response = client.post(
            "/mg", json=_reconcile_payload(tx, artifact), headers=auth_headers)
        assert response.status_code == 200
        data = response.get_json()
        assert data["ok"] is True

        result = data["result"]
        assert result["created"] is True
        assert result["relation"].startswith("soil_")
        # The target is the exact statement-row pointer (plain artifact uuid).
        assert result["target"] == f"stmt_row:{artifact}#^a7k:m3p"
        assert result["target_type"] == "stmt_row"
        assert result["source"] == uid.add_core_prefix(tx)
        assert result["source_type"] == "entity"
        assert result["content_version"] == content_version_of(CONTENT)
        assert result["tx_version"] == 1
        assert result["artifact_version"] == 1
        assert result["match_method"] == "manual"

    def test_reconcile_is_idempotent(self, client, auth_headers, core):
        tx = _create_transaction(core, {"amount": -500.0,
                                        "transaction_date": "2026-11-05"})
        artifact = _create_entity(core, "Artifact", _artifact_data())
        payload = _reconcile_payload(tx, artifact)

        first = client.post("/mg", json=payload, headers=auth_headers)
        assert first.status_code == 200
        first_result = first.get_json()["result"]
        assert first_result["created"] is True

        second = client.post("/mg", json=payload, headers=auth_headers)
        assert second.status_code == 200
        second_result = second.get_json()["result"]
        assert second_result["created"] is False
        assert second_result["relation"] == first_result["relation"]

        # Exactly one edge despite the two reconcile calls.
        assert _reconciled_by_count(tx) == 1

    def test_reconcile_accepts_candidate_match_method(self, client, auth_headers, core):
        tx = _create_transaction(core, {"amount": -500.0,
                                        "transaction_date": "2026-11-05"})
        artifact = _create_entity(core, "Artifact", _artifact_data())

        response = client.post(
            "/mg",
            json=_reconcile_payload(tx, artifact, match_method="candidate",
                                    note="picked from match.candidates"),
            headers=auth_headers)
        assert response.status_code == 200
        result = response.get_json()["result"]
        assert result["created"] is True
        assert result["match_method"] == "candidate"

    def test_reconcile_missing_tx_404(self, client, auth_headers, core):
        artifact = _create_entity(core, "Artifact", _artifact_data())
        response = client.post(
            "/mg",
            json=_reconcile_payload(
                "00000000-0000-0000-0000-00000000aa01", artifact),
            headers=auth_headers)
        assert response.status_code == 404

    def test_reconcile_non_transaction_404(self, client, auth_headers, core):
        not_a_tx = _create_entity(core, "Artifact", {"name": "not a tx"})
        artifact = _create_entity(core, "Artifact", _artifact_data())
        response = client.post(
            "/mg", json=_reconcile_payload(not_a_tx, artifact),
            headers=auth_headers)
        assert response.status_code == 404

    def test_reconcile_missing_artifact_404(self, client, auth_headers, core):
        tx = _create_transaction(core, {"amount": -500.0,
                                        "transaction_date": "2026-11-05"})
        response = client.post(
            "/mg",
            json=_reconcile_payload(
                tx, "00000000-0000-0000-0000-00000000aa02"),
            headers=auth_headers)
        assert response.status_code == 404

    def test_reconcile_unextracted_artifact_400(self, client, auth_headers, core):
        tx = _create_transaction(core, {"amount": -500.0,
                                        "transaction_date": "2026-11-05"})
        artifact = _create_entity(core, "Artifact", {"name": "no tables"})
        response = client.post(
            "/mg", json=_reconcile_payload(tx, artifact), headers=auth_headers)
        assert response.status_code == 400

    def test_reconcile_wrong_table_fp_404(self, client, auth_headers, core):
        tx = _create_transaction(core, {"amount": -500.0,
                                        "transaction_date": "2026-11-05"})
        artifact = _create_entity(core, "Artifact", _artifact_data())
        response = client.post(
            "/mg", json=_reconcile_payload(tx, artifact, table_fp="zzz"),
            headers=auth_headers)
        assert response.status_code == 404

    def test_reconcile_wrong_row_key_404(self, client, auth_headers, core):
        tx = _create_transaction(core, {"amount": -500.0,
                                        "transaction_date": "2026-11-05"})
        artifact = _create_entity(core, "Artifact", _artifact_data())
        response = client.post(
            "/mg", json=_reconcile_payload(tx, artifact, row_key="zzz"),
            headers=auth_headers)
        assert response.status_code == 404

    def test_reconcile_malformed_table_fp_400(self, client, auth_headers, core):
        tx = _create_transaction(core, {"amount": -500.0,
                                        "transaction_date": "2026-11-05"})
        artifact = _create_entity(core, "Artifact", _artifact_data())
        # '^' is the fragment salt marker — never part of a table_fp.
        response = client.post(
            "/mg", json=_reconcile_payload(tx, artifact, table_fp="^a7"),
            headers=auth_headers)
        assert response.status_code == 400
        response = client.post(
            "/mg", json=_reconcile_payload(tx, artifact, table_fp="a7k9"),
            headers=auth_headers)
        assert response.status_code == 400


# ---------------------------------------------------------------------------
# unreconcile
# ---------------------------------------------------------------------------


class TestUnreconcileVerb:
    """unreconcile — remove the reconciled_by edge."""

    def test_unreconcile_deletes_edge(self, client, auth_headers, core):
        tx = _create_transaction(core, {"amount": -500.0,
                                        "transaction_date": "2026-11-05"})
        artifact = _create_entity(core, "Artifact", _artifact_data())

        first = client.post("/mg", json=_reconcile_payload(tx, artifact),
                            headers=auth_headers)
        assert first.status_code == 200

        response = client.post(
            "/mg",
            json={
                "op": "unreconcile",
                "tx": uid.add_core_prefix(tx),
                "artifact": uid.add_core_prefix(artifact),
                "table_fp": "a7k",
                "row_key": "m3p",
            },
            headers=auth_headers)
        assert response.status_code == 200
        data = response.get_json()
        assert data["ok"] is True
        result = data["result"]
        assert result["deleted"] is True
        assert result["relation"] == first.get_json()["result"]["relation"]

        # Completeness falls back to unlinked after the delete.
        completeness = client.post(
            "/mg",
            json={"op": "stmt.completeness",
                  "artifact": uid.add_core_prefix(artifact)},
            headers=auth_headers)
        assert completeness.status_code == 200
        comp = completeness.get_json()["result"]
        assert comp["complete"] is False
        assert comp["linked_rows"] == 0
        assert comp["unlinked_rows"] == 1

        assert _reconciled_by_count(tx) == 0

    def test_unreconcile_missing_edge_404(self, client, auth_headers, core):
        tx = _create_transaction(core, {"amount": -500.0,
                                        "transaction_date": "2026-11-05"})
        artifact = _create_entity(core, "Artifact", _artifact_data())
        response = client.post(
            "/mg",
            json={
                "op": "unreconcile",
                "tx": uid.add_core_prefix(tx),
                "artifact": uid.add_core_prefix(artifact),
                "table_fp": "a7k",
                "row_key": "m3p",
            },
            headers=auth_headers)
        assert response.status_code == 404


# ---------------------------------------------------------------------------
# match.candidates
# ---------------------------------------------------------------------------


class TestMatchCandidatesVerb:
    """match.candidates — read-only proposal of transaction candidates."""

    def _seed_transactions(self, core):
        uuids = {}
        specs = {
            # Exact magnitude, right month, description matches — but the
            # day (05) differs from the row's day (03).
            "exact": {"amount": -500.0, "transaction_date": "2026-11-05",
                      "description": "funds transfer", "account": "Personal",
                      "category": "Transfers"},
            # 0.01 off — inside the ±0.011 magnitude tolerance.
            "tolerance": {"amount": -499.99,
                          "transaction_date": "2026-11-07",
                          "description": "funds transfer",
                          "account": "Personal",
                          "category": "Transfers"},
            # Wrong magnitude — excluded.
            "wrong_amount": {"amount": -600.0,
                             "transaction_date": "2026-11-08",
                             "description": "funds transfer",
                             "account": "Personal",
                             "category": "Transfers"},
            # In the period ±1 month window but +47d from the row date —
            # excluded by the ±7d hard window (was a candidate under the
            # old period-only rule; re-expectated 2026-12-10).
            "next_month": {"amount": -500.0, "transaction_date": "2026-12-20",
                           "description": "funds transfer",
                           "account": "Personal",
                           "category": "Transfers"},
            # Outside the ±7d window AND the ±1 month window — excluded.
            "far_month": {"amount": -500.0, "transaction_date": "2026-05-01",
                          "description": "funds transfer",
                          "account": "Personal",
                          "category": "Transfers"},
            # Same day as the row — sorts first on date_match.
            "day_exact": {"amount": -500.0, "transaction_date": "2026-11-03",
                          "description": "funds transfer",
                          "account": "Personal",
                          "category": "Transfers"},
            # Amount+date match but disjoint description — excluded by
            # the desc-overlap floor.
            "desc_mismatch": {"amount": -500.0,
                              "transaction_date": "2026-11-03",
                              "description": "grocery shopping",
                              "account": "Personal",
                              "category": "Food"},
        }
        for name, spec in specs.items():
            uuids[name] = _create_transaction(core, spec)
        return uuids

    def test_candidates_propose_without_linking(self, client, auth_headers, core):
        uuids = self._seed_transactions(core)
        artifact = _create_entity(core, "Artifact", _artifact_data())

        response = client.post(
            "/mg",
            json={"op": "match.candidates",
                  "artifact": uid.add_core_prefix(artifact)},
            headers=auth_headers)
        assert response.status_code == 200
        data = response.get_json()
        assert data["ok"] is True
        result = data["result"]

        assert result["artifact"] == uid.add_core_prefix(artifact)
        assert result["period"] == "2026-11"
        assert result["matcher"] == {
            "desc": "rank-only",
            "meaning": "rank-boost",
            "posting_lag": "3d",
            "date_window": "row±7d (dateless: period±1mo)",
            "direction": "enforced",
            "supersession": "row-level",
            "hard_filters": ["date_window", "amount", "direction"],
        }
        assert len(result["rows"]) == 1

        row = result["rows"][0]
        assert row["row_key"] == "m3p"
        assert row["table_fp"] == "a7k"
        assert row["meaning"] is None
        assert row["amount"] == 500.0
        assert row["direction"] == "debit"
        assert row["truncated"] is False

        candidates = row["candidates"]
        got_uuids = {c["uuid"] for c in candidates}
        # Hard filters exclude wrong_amount (amount), far_month (far
        # outside every window) and next_month (+47d — inside the old
        # period window, outside the ±7d row-date window). Descriptions
        # RANK, they never gate — the zero-overlap desc_mismatch tx is
        # a low-confidence candidate instead of an exclusion.
        expected = {
            uid.add_core_prefix(uuids[name])
            for name in ("exact", "tolerance", "day_exact", "desc_mismatch")
        }
        assert got_uuids == expected
        assert uid.add_core_prefix(uuids["next_month"]) not in got_uuids

        # Sort: low_confidence asc, date_match desc, exact_date desc,
        # near_date desc, score desc, transaction_date asc — the
        # same-day full-overlap candidate leads, then the ±3d posting
        # lag one, then the unflagged 4–7d band, the zero-overlap one
        # trails.
        assert [c["uuid"] for c in candidates] == [
            uid.add_core_prefix(uuids[name])
            for name in ("day_exact", "exact", "tolerance", "desc_mismatch")
        ]
        assert candidates[0]["date_match"] is True
        assert candidates[0]["exact_date"] is True
        assert candidates[0]["score"] == 1.0
        assert candidates[0]["low_confidence"] is False
        # +2d: inside the posting-lag band.
        assert candidates[1]["date_match"] is False
        assert candidates[1]["exact_date"] is False
        assert candidates[1]["near_date"] is True
        assert candidates[1]["low_confidence"] is False
        # +4d: inside the ±7d hard window, no special flag.
        assert candidates[2]["date_match"] is False
        assert candidates[2]["exact_date"] is False
        assert candidates[2]["near_date"] is False
        assert candidates[2]["low_confidence"] is False
        assert candidates[3]["score"] == 0.0
        assert candidates[3]["low_confidence"] is True
        assert candidates[3]["date_match"] is True
        assert candidates[3]["exact_date"] is True
        assert all("score" in c and "transaction_date" in c
                   and "amount" in c and "description" in c
                   and "account" in c and "category" in c
                   and "low_confidence" in c and "meaning_match" in c
                   for c in candidates)

        # Read-only: nothing was linked, and the linked map is present.
        assert result["linked"] == {}
        assert _reconciled_by_count() == 0

    def test_candidates_zero_overlap_included_low_confidence(
            self, client, auth_headers, core):
        """Ruled behavior: an exact-amount, in-period candidate with
        ZERO description overlap is proposed as low confidence —
        descriptions shape reconciliation, they never block it."""
        zero = _create_transaction(core, {
            "amount": -500.0,
            "transaction_date": "2026-11-03",
            "description": "grocery shopping",
        })
        artifact = _create_entity(core, "Artifact", _artifact_data())

        response = client.post(
            "/mg",
            json={"op": "match.candidates",
                  "artifact": uid.add_core_prefix(artifact)},
            headers=auth_headers)
        assert response.status_code == 200
        candidates = response.get_json()["result"]["rows"][0]["candidates"]

        assert len(candidates) == 1
        candidate = candidates[0]
        assert candidate["uuid"] == uid.add_core_prefix(zero)
        assert candidate["score"] == 0.0
        assert candidate["low_confidence"] is True
        assert candidate["date_match"] is True
        assert candidate["exact_date"] is True

    def test_candidates_overlap_ranks_above_zero_overlap(
            self, client, auth_headers, core):
        """A merchant-name overlap candidate (low_confidence False)
        ranks above the zero-overlap one (low_confidence True)."""
        merchant = _create_transaction(core, {
            "amount": -500.0,
            "transaction_date": "2026-11-03",
            "description": "funds transfer out",
        })
        zero = _create_transaction(core, {
            "amount": -500.0,
            "transaction_date": "2026-11-03",
            "description": "grocery shopping",
        })
        artifact = _create_entity(core, "Artifact", _artifact_data())

        response = client.post(
            "/mg",
            json={"op": "match.candidates",
                  "artifact": uid.add_core_prefix(artifact)},
            headers=auth_headers)
        assert response.status_code == 200
        candidates = response.get_json()["result"]["rows"][0]["candidates"]

        assert [c["uuid"] for c in candidates] == [
            uid.add_core_prefix(merchant),
            uid.add_core_prefix(zero),
        ]
        assert candidates[0]["low_confidence"] is False
        # row {funds, transfer} vs tx {funds, transfer, out} → 2/3.
        assert candidates[0]["score"] == pytest.approx(2 / 3)
        assert candidates[1]["low_confidence"] is True
        assert candidates[1]["score"] == 0.0

    def test_candidates_empty_description_low_confidence(
            self, client, auth_headers, core):
        """An empty tx description scores 0.0 — the candidate is still
        proposed, flagged low confidence."""
        empty_desc = _create_transaction(core, {
            "amount": -500.0,
            "transaction_date": "2026-11-03",
            "description": "",
        })
        artifact = _create_entity(core, "Artifact", _artifact_data())

        response = client.post(
            "/mg",
            json={"op": "match.candidates",
                  "artifact": uid.add_core_prefix(artifact)},
            headers=auth_headers)
        assert response.status_code == 200
        candidates = response.get_json()["result"]["rows"][0]["candidates"]

        assert len(candidates) == 1
        assert candidates[0]["uuid"] == uid.add_core_prefix(empty_desc)
        assert candidates[0]["score"] == 0.0
        assert candidates[0]["low_confidence"] is True

    def test_candidates_min_score_excludes_zero_overlap(
            self, client, auth_headers, core):
        """min_score tightens the FINAL candidate list by score without
        affecting what was scanned."""
        matched = _create_transaction(core, {
            "amount": -500.0,
            "transaction_date": "2026-11-03",
            "description": "funds transfer",
        })
        zero = _create_transaction(core, {
            "amount": -500.0,
            "transaction_date": "2026-11-03",
            "description": "grocery shopping",
        })
        artifact = _create_entity(core, "Artifact", _artifact_data())

        response = client.post(
            "/mg",
            json={"op": "match.candidates",
                  "artifact": uid.add_core_prefix(artifact),
                  "min_score": 0.3},
            headers=auth_headers)
        assert response.status_code == 200
        candidates = response.get_json()["result"]["rows"][0]["candidates"]

        assert [c["uuid"] for c in candidates] \
            == [uid.add_core_prefix(matched)]
        assert uid.add_core_prefix(zero) not in {
            c["uuid"] for c in candidates}

    def test_candidates_pool_truncated_at_cap(self, client, auth_headers,
                                              core):
        """A row pool beyond the 50-candidate flood cap keeps the best
        50 by the sort order and reports truncated: true on the row.

        Re-expectated for the ±7d row-date window (2026-12-10): the 52
        flood txs must all sit INSIDE the row's ±7d range now (the old
        fixture spread them across two months, which the hard window no
        longer reaches), so they repeat the 9 distinct in-window dates.
        """
        def _date_for(index):
            # 52 txs cycling 9 distinct in-window dates: the ±7d range
            # of row 2026-11-03 is 2026-10-27..2026-11-10.
            return f"2026-11-{1 + (index % 9):02d}"

        for index in range(52):
            _create_transaction(core, {
                "amount": -500.0,
                "transaction_date": _date_for(index),
                "description": "funds transfer",
            })
        exact = _create_transaction(core, {  # the one exact-date tx
            "amount": -500.0,
            "transaction_date": "2026-11-03",
            "description": "funds transfer",
        })
        artifact = _create_entity(core, "Artifact", _artifact_data())

        response = client.post(
            "/mg",
            json={"op": "match.candidates",
                  "artifact": uid.add_core_prefix(artifact),
                  "limit": 50},
            headers=auth_headers)
        assert response.status_code == 200
        row = response.get_json()["result"]["rows"][0]

        assert row["truncated"] is True
        candidates = row["candidates"]
        assert len(candidates) == 50

        # The exact-date candidate leads the kept slice...
        assert candidates[0]["uuid"] == uid.add_core_prefix(exact)
        assert candidates[0]["date_match"] is True
        assert candidates[0]["exact_date"] is True
        # ...every kept candidate sits inside the ±7d window (the
        # flood rows only ever repeat in-window dates), and the cap
        # dropped the sort-worst 2 of the 53-tx pool.
        kept_dates = [c["transaction_date"] for c in candidates[1:]]
        assert all("2026-10-27" <= d <= "2026-11-10" for d in kept_dates)
        assert all(d <= "2026-11-10" for d in kept_dates)
        assert len({c["uuid"] for c in candidates}) == 50

    def test_candidates_linked_map_reflects_edges(self, client, auth_headers, core):
        uuids = self._seed_transactions(core)
        artifact = _create_entity(core, "Artifact", _artifact_data())

        reconcile = client.post(
            "/mg",
            json=_reconcile_payload(uuids["exact"], artifact,
                                    match_method="candidate"),
            headers=auth_headers)
        assert reconcile.status_code == 200
        target = reconcile.get_json()["result"]["target"]

        response = client.post(
            "/mg",
            json={"op": "match.candidates",
                  "artifact": uid.add_core_prefix(artifact)},
            headers=auth_headers)
        assert response.status_code == 200
        result = response.get_json()["result"]
        assert result["linked"] == {"m3p": [target]}

    def test_candidates_row_filter(self, client, auth_headers, core):
        self._seed_transactions(core)
        artifact = _create_entity(core, "Artifact", _artifact_data())

        response = client.post(
            "/mg",
            json={"op": "match.candidates",
                  "artifact": uid.add_core_prefix(artifact),
                  "table_fp": "a7k", "row_key": "m3p"},
            headers=auth_headers)
        assert response.status_code == 200
        result = response.get_json()["result"]
        assert len(result["rows"]) == 1
        assert result["rows"][0]["row_key"] == "m3p"

    def test_candidates_unknown_row_404(self, client, auth_headers, core):
        artifact = _create_entity(core, "Artifact", _artifact_data())
        response = client.post(
            "/mg",
            json={"op": "match.candidates",
                  "artifact": uid.add_core_prefix(artifact),
                  "row_key": "zzz"},
            headers=auth_headers)
        assert response.status_code == 404

    def test_candidates_unextracted_artifact_400(self, client, auth_headers, core):
        artifact = _create_entity(core, "Artifact", {"name": "no tables"})
        response = client.post(
            "/mg",
            json={"op": "match.candidates",
                  "artifact": uid.add_core_prefix(artifact)},
            headers=auth_headers)
        assert response.status_code == 400


# ---------------------------------------------------------------------------
# match.candidates — meaning boost (matcher v2)
# ---------------------------------------------------------------------------


class TestMatchCandidatesMeaningBoost:
    """Matcher v2: a curated row meaning ranks alongside the raw desc.

    The seeded row's statement desc ('funds transfer') has zero overlap
    with a car-loan tx description — only the row's curated meaning
    ('Car loan payment') can connect them.
    """

    def _artifact_data_with_meaning(self):
        # Deep-copy first: ROW/TABLE are module-level shapes shared by
        # every test here — mutating one in place would leak `meaning`
        # into every later _artifact_data() in the process.
        data = copy.deepcopy(_artifact_data())
        data["tables"][0]["rows"][0]["meaning"] = "Car loan payment"
        return data

    def test_meaning_boosts_zero_desc_overlap(self, client, auth_headers, core):
        """Zero raw-desc overlap, identical meaning/desc → the meaning
        score IS the score: high, meaning_match, not low confidence."""
        car_loan = _create_transaction(core, {
            "amount": -500.0,
            "transaction_date": "2026-11-03",
            "description": "Car loan payment",
        })
        artifact = _create_entity(core, "Artifact",
                                  self._artifact_data_with_meaning())

        response = client.post(
            "/mg",
            json={"op": "match.candidates",
                  "artifact": uid.add_core_prefix(artifact)},
            headers=auth_headers)
        assert response.status_code == 200
        result = response.get_json()["result"]

        # The row echoes its curated meaning.
        assert result["rows"][0]["meaning"] == "Car loan payment"

        candidates = result["rows"][0]["candidates"]
        assert len(candidates) == 1
        candidate = candidates[0]
        assert candidate["uuid"] == uid.add_core_prefix(car_loan)
        # desc overlap is 0.0 ('funds transfer' vs 'Car loan payment');
        # meaning Jaccard (identical token sets) is 1.0 and drives it.
        assert candidate["score"] == 1.0
        assert candidate["meaning_match"] is True
        assert candidate["low_confidence"] is False

    def test_row_without_meaning_keeps_desc_only(
            self, client, auth_headers, core):
        """No meaning on the row → desc-only scoring (unchanged v1
        behavior); meaning_match stays False even when the tx desc is
        what a meaning WOULD have matched."""
        car_loan = _create_transaction(core, {
            "amount": -500.0,
            "transaction_date": "2026-11-03",
            "description": "Car loan payment",
        })
        artifact = _create_entity(core, "Artifact", _artifact_data())

        response = client.post(
            "/mg",
            json={"op": "match.candidates",
                  "artifact": uid.add_core_prefix(artifact)},
            headers=auth_headers)
        assert response.status_code == 200
        result = response.get_json()["result"]

        assert result["rows"][0]["meaning"] is None
        candidates = result["rows"][0]["candidates"]
        assert len(candidates) == 1
        candidate = candidates[0]
        assert candidate["uuid"] == uid.add_core_prefix(car_loan)
        assert candidate["score"] == 0.0
        assert candidate["meaning_match"] is False
        assert candidate["low_confidence"] is True

    def test_max_of_desc_and_meaning_wins(self, client, auth_headers, core):
        """Both signals are computed per candidate; the better one is
        the score, and meaning_match reports which drove it."""
        meaning_drove = _create_transaction(core, {
            "amount": -500.0,
            "transaction_date": "2026-11-03",
            "description": "funds transfer car loan payment",
        })
        desc_drove = _create_transaction(core, {
            "amount": -500.0,
            "transaction_date": "2026-11-04",
            "description": "funds transfer",
        })
        artifact = _create_entity(core, "Artifact",
                                  self._artifact_data_with_meaning())

        response = client.post(
            "/mg",
            json={"op": "match.candidates",
                  "artifact": uid.add_core_prefix(artifact)},
            headers=auth_headers)
        assert response.status_code == 200
        candidates = response.get_json()["result"]["rows"][0]["candidates"]
        by_uuid = {c["uuid"]: c for c in candidates}

        # desc 2/5 = 0.4 vs meaning 3/5 = 0.6 → meaning wins.
        m = by_uuid[uid.add_core_prefix(meaning_drove)]
        assert m["score"] == pytest.approx(0.6)
        assert m["meaning_match"] is True
        assert m["low_confidence"] is False

        # desc 1.0 vs meaning 0.0 → desc wins, meaning claims nothing.
        d = by_uuid[uid.add_core_prefix(desc_drove)]
        assert d["score"] == 1.0
        assert d["meaning_match"] is False
        assert d["low_confidence"] is False

    def test_low_confidence_off_final_score(self, client, auth_headers, core):
        """low_confidence keys off the FINAL (max) score: a meaning
        score of exactly 0.5 clears the 0.3 floor even with zero desc
        overlap; a below-floor meaning score stays low confidence."""
        half = _create_transaction(core, {
            "amount": -500.0,
            "transaction_date": "2026-11-03",
            "description": "loan payment services",
        })
        zero = _create_transaction(core, {
            "amount": -500.0,
            "transaction_date": "2026-11-05",
            "description": "grocery shopping",
        })
        artifact = _create_entity(core, "Artifact",
                                  self._artifact_data_with_meaning())

        response = client.post(
            "/mg",
            json={"op": "match.candidates",
                  "artifact": uid.add_core_prefix(artifact)},
            headers=auth_headers)
        assert response.status_code == 200
        candidates = response.get_json()["result"]["rows"][0]["candidates"]
        by_uuid = {c["uuid"]: c for c in candidates}

        # meaning {car,loan,payment} ∩ {loan,payment,services} = 2/4 = 0.5.
        h = by_uuid[uid.add_core_prefix(half)]
        assert h["score"] == pytest.approx(0.5)
        assert h["meaning_match"] is True
        assert h["low_confidence"] is False

        # Both signals 0.0 → final score 0.0 → low confidence.
        z = by_uuid[uid.add_core_prefix(zero)]
        assert z["score"] == 0.0
        assert z["meaning_match"] is False
        assert z["low_confidence"] is True


# ---------------------------------------------------------------------------
# match.candidates — ±3-day posting lag (near_date)
# ---------------------------------------------------------------------------


class TestMatchCandidatesPostingLag:
    """Posting-lag signal (operator ruling 2026-12-09: "some
    transactions take up to 3 days to post"): a NON-exact candidate
    whose full date sits within ±3 days of the row's date is
    near_date — it ranks between exact-date and far candidates."""

    def _run(self, client, auth_headers, artifact):
        response = client.post(
            "/mg",
            json={"op": "match.candidates",
                  "artifact": uid.add_core_prefix(artifact)},
            headers=auth_headers)
        assert response.status_code == 200
        return response.get_json()["result"]

    def test_near_date_boundaries(self, client, auth_headers, core):
        """0d is exact (near_date stays False), 1-3d lag is near_date,
        4d+ is not — in both lag directions."""
        exact = _create_transaction(core, {  # 0d: exact_date wins
            "amount": -500.0, "transaction_date": "2026-11-03",
            "description": "funds transfer"})
        plus1 = _create_transaction(core, {  # +1d
            "amount": -500.0, "transaction_date": "2026-11-04",
            "description": "funds transfer"})
        plus3 = _create_transaction(core, {  # +3d: boundary, still near
            "amount": -500.0, "transaction_date": "2026-11-06",
            "description": "funds transfer"})
        plus4 = _create_transaction(core, {  # +4d: outside the window
            "amount": -500.0, "transaction_date": "2026-11-07",
            "description": "funds transfer"})
        minus3 = _create_transaction(core, {  # -3d: other direction
            "amount": -500.0, "transaction_date": "2026-10-31",
            "description": "funds transfer"})
        artifact = _create_entity(core, "Artifact", _artifact_data())

        result = self._run(client, auth_headers, artifact)
        by_uuid = {c["uuid"]: c
                   for c in result["rows"][0]["candidates"]}

        e = by_uuid[uid.add_core_prefix(exact)]
        assert e["exact_date"] is True
        assert e["near_date"] is False

        for tx in (plus1, plus3, minus3):
            c = by_uuid[uid.add_core_prefix(tx)]
            assert c["exact_date"] is False
            assert c["near_date"] is True

        far = by_uuid[uid.add_core_prefix(plus4)]
        assert far["exact_date"] is False
        assert far["near_date"] is False

    def test_near_date_sorts_between_exact_and_far(
            self, client, auth_headers, core):
        """Sort order: exact_date desc, then near_date desc — a
        near-date candidate ranks above a far one even when the far one
        carries the EARLIER transaction_date (near_date is a real key,
        not the transaction_date tiebreak)."""
        exact = _create_transaction(core, {
            "amount": -500.0, "transaction_date": "2026-11-03",
            "description": "funds transfer"})
        near = _create_transaction(core, {
            "amount": -500.0, "transaction_date": "2026-11-05",
            "description": "funds transfer"})
        # 5 days BEFORE the row date: far — and under the old key its
        # earlier date string would have sorted it above `near`.
        far = _create_transaction(core, {
            "amount": -500.0, "transaction_date": "2026-10-29",
            "description": "funds transfer"})
        artifact = _create_entity(core, "Artifact", _artifact_data())

        result = self._run(client, auth_headers, artifact)
        candidates = result["rows"][0]["candidates"]

        assert [c["uuid"] for c in candidates] == [
            uid.add_core_prefix(exact),
            uid.add_core_prefix(near),
            uid.add_core_prefix(far),
        ]
        assert [c["near_date"] for c in candidates] == [False, True, False]

    def test_matcher_descriptor_reports_posting_lag(
            self, client, auth_headers, core):
        """The matcher descriptor names the posting-lag mode."""
        artifact = _create_entity(core, "Artifact", _artifact_data())

        result = self._run(client, auth_headers, artifact)

        assert result["matcher"]["posting_lag"] == "3d"

    def test_near_date_false_on_missing_or_unparseable_dates(
            self, client, auth_headers, core):
        """Missing or unparseable dates on either side are never near.
        The artifact carries no period, so the hard date filter is
        skipped and dateless/unparseable txs survive as candidates."""
        no_date = _create_transaction(core, {
            "amount": -500.0, "transaction_date": None,
            "description": "funds transfer"})
        bad_tx_date = _create_transaction(core, {
            "amount": -500.0, "transaction_date": "2026-13-45",
            "description": "funds transfer"})
        parseable = _create_transaction(core, {
            "amount": -500.0, "transaction_date": "2026-11-05",
            "description": "funds transfer"})

        # Deep-copy: TABLE/ROW are module-level shapes shared by every
        # test here — in-place mutation would leak across tests.
        data = copy.deepcopy(_artifact_data())
        data["classification"]["period"] = None
        rows = data["tables"][0]["rows"]
        rows[0]["row_key"] = "nodate"
        rows[0]["date"] = None
        bad_row = copy.deepcopy(rows[0])
        bad_row["row_key"] = "baddate"
        bad_row["date"] = "2026/11/03"  # unparseable, len >= 10
        rows.append(bad_row)
        artifact = _create_entity(core, "Artifact", data)

        result = self._run(client, auth_headers, artifact)
        candidates_by_row = {r["row_key"]: r["candidates"]
                             for r in result["rows"]}

        for row_key in ("nodate", "baddate"):
            candidates = candidates_by_row[row_key]
            assert len(candidates) == 3
            by_uuid = {c["uuid"]: c for c in candidates}
            for tx in (no_date, bad_tx_date, parseable):
                c = by_uuid[uid.add_core_prefix(tx)]
                assert c["exact_date"] is False
                assert c["near_date"] is False, (row_key, tx)


# ---------------------------------------------------------------------------
# match.candidates — ±7-day hard date window (operator rule 2026-12-10)
# ---------------------------------------------------------------------------


class TestMatchCandidatesDateWindow:
    """Hard ±7d row-date window (operator rule 2026-12-10: "rows and
    their transactions should not be more than a week apart"): a dated
    row's candidates must sit within 7 days of the row date — the old
    period ± 1 month hard filter applies only to rows WITHOUT a usable
    date (e.g. Cashline blanks)."""

    def _run(self, client, auth_headers, artifact):
        response = client.post(
            "/mg",
            json={"op": "match.candidates",
                  "artifact": uid.add_core_prefix(artifact)},
            headers=auth_headers)
        assert response.status_code == 200
        return response.get_json()["result"]

    def test_seven_day_boundary_both_directions(self, client, auth_headers,
                                                core):
        """7d is the last day in (plain candidate, no flag), 8d is out —
        in both lag directions, even though the ±8d dates sit inside the
        period ± 1 month window (proves the DATE window gates, not the
        period)."""
        plus7 = _create_transaction(core, {
            "amount": -500.0, "transaction_date": "2026-11-10",
            "description": "funds transfer"})
        plus8 = _create_transaction(core, {
            "amount": -500.0, "transaction_date": "2026-11-11",
            "description": "funds transfer"})
        minus7 = _create_transaction(core, {
            "amount": -500.0, "transaction_date": "2026-10-27",
            "description": "funds transfer"})
        minus8 = _create_transaction(core, {
            "amount": -500.0, "transaction_date": "2026-10-26",
            "description": "funds transfer"})
        artifact = _create_entity(core, "Artifact", _artifact_data())

        result = self._run(client, auth_headers, artifact)
        by_uuid = {c["uuid"]: c for c in result["rows"][0]["candidates"]}

        for tx in (plus7, minus7):
            c = by_uuid[uid.add_core_prefix(tx)]
            assert c["exact_date"] is False
            assert c["near_date"] is False  # 4–7d band: no special flag
        for tx in (plus8, minus8):
            assert uid.add_core_prefix(tx) not in by_uuid

    def test_cross_month_seven_days_via_adjacent_buckets(self, client,
                                                         auth_headers,
                                                         core):
        """A ±7d range crossing a month boundary: row Jan-29 sees tx
        Feb-02 (+4d, served from the adjacent-month bucket) and Jan-22
        (−7d), but not Feb-06 (+8d)."""
        feb2 = _create_transaction(core, {
            "amount": -500.0, "transaction_date": "2026-02-02",
            "description": "funds transfer"})
        feb6 = _create_transaction(core, {
            "amount": -500.0, "transaction_date": "2026-02-06",
            "description": "funds transfer"})
        jan22 = _create_transaction(core, {
            "amount": -500.0, "transaction_date": "2026-01-22",
            "description": "funds transfer"})
        data = copy.deepcopy(_artifact_data())
        data["classification"]["period"] = "2026-01"
        row = data["tables"][0]["rows"][0]
        row["date"] = "2026-01-29"
        artifact = _create_entity(core, "Artifact", data)

        result = self._run(client, auth_headers, artifact)
        by_uuid = {c["uuid"]: c for c in result["rows"][0]["candidates"]}

        assert uid.add_core_prefix(feb2) in by_uuid
        assert uid.add_core_prefix(jan22) in by_uuid
        assert uid.add_core_prefix(feb6) not in by_uuid

    def test_dateless_row_still_uses_period_window(self, client,
                                                   auth_headers, core):
        """No row date → the period ± 1 month hard filter applies: a
        +47d next-month tx is a candidate (it would fail any ±7d
        check), a far-month tx is not."""
        next_month = _create_transaction(core, {
            "amount": -500.0, "transaction_date": "2026-12-20",
            "description": "funds transfer"})
        far_month = _create_transaction(core, {
            "amount": -500.0, "transaction_date": "2026-05-01",
            "description": "funds transfer"})
        data = copy.deepcopy(_artifact_data())
        data["tables"][0]["rows"][0]["date"] = None
        artifact = _create_entity(core, "Artifact", data)

        result = self._run(client, auth_headers, artifact)
        by_uuid = {c["uuid"]: c for c in result["rows"][0]["candidates"]}

        assert uid.add_core_prefix(next_month) in by_uuid
        assert uid.add_core_prefix(far_month) not in by_uuid
        # Dateless rows never carry date flags.
        candidate = by_uuid[uid.add_core_prefix(next_month)]
        assert candidate["exact_date"] is False
        assert candidate["near_date"] is False

    def test_unparseable_row_date_falls_back_to_period_window(
            self, client, auth_headers, core):
        """A row date present but unparseable ('2026/11/03') is NOT a
        dated row — the period ± 1 month window governs, like the
        dateless case."""
        next_month = _create_transaction(core, {
            "amount": -500.0, "transaction_date": "2026-12-20",
            "description": "funds transfer"})
        data = copy.deepcopy(_artifact_data())
        data["tables"][0]["rows"][0]["date"] = "2026/11/03"
        artifact = _create_entity(core, "Artifact", data)

        result = self._run(client, auth_headers, artifact)
        by_uuid = {c["uuid"]: c for c in result["rows"][0]["candidates"]}
        assert uid.add_core_prefix(next_month) in by_uuid

    def test_dated_row_without_period_uses_row_window(self, client,
                                                      auth_headers, core):
        """THE garbage fix: with no artifact period the old matcher
        offered EVERY same-amount tx in the corpus; a dated row now
        filters by its own ±7d window regardless of the missing
        period."""
        near = _create_transaction(core, {
            "amount": -500.0, "transaction_date": "2026-04-15",
            "description": "funds transfer"})
        june = _create_transaction(core, {
            "amount": -500.0, "transaction_date": "2026-06-01",
            "description": "funds transfer"})
        data = copy.deepcopy(_artifact_data())
        data["classification"]["period"] = None
        row = data["tables"][0]["rows"][0]
        row["date"] = "2026-04-10"
        artifact = _create_entity(core, "Artifact", data)

        result = self._run(client, auth_headers, artifact)
        by_uuid = {c["uuid"]: c for c in result["rows"][0]["candidates"]}

        assert uid.add_core_prefix(near) in by_uuid
        assert uid.add_core_prefix(june) not in by_uuid


# ---------------------------------------------------------------------------
# match.candidates — direction hard filter (operator rule 2026-12-10)
# ---------------------------------------------------------------------------


class TestMatchCandidatesDirection:
    """Direction hard filter (operator rule 2026-12-10: "debit should
    match debit and credit should match credit"): a `debit` row is a
    spend and only matches txs with amount < 0; a `credit` row is
    income/a credit and only matches amount > 0; a row whose direction
    is missing or unknown is unconstrained. The tx direction IS the
    amount SIGN (Billy: expenses NEGATIVE, income/credits POSITIVE).
    """

    def _run(self, client, auth_headers, artifact):
        response = client.post(
            "/mg",
            json={"op": "match.candidates",
                  "artifact": uid.add_core_prefix(artifact)},
            headers=auth_headers)
        assert response.status_code == 200
        return response.get_json()["result"]

    @staticmethod
    def _row(row_key, amount, direction, desc="lazada marketplace"):
        row = {
            "row_key": row_key,
            "ord": 0,
            "date": "2026-11-03",
            "desc": desc,
            "amount": amount,
            "currency": "SGD",
        }
        if direction is not None:
            row["direction"] = direction
        return row

    def _artifact(self, core, rows, period="2026-11"):
        return _create_entity(core, "Artifact", {
            "content": "statement of account for November 2026",
            "doc_class": "statement",
            "classification": {"period": period},
            "tables": [{"table_fp": "a7k", "ord": 0, "page": 1,
                        "rows": rows}],
        })

    def test_debit_row_rejects_income_tx(self, client, auth_headers, core):
        """A debit (spend) row must not match a POSITIVE tx, even with
        the same magnitude, date and description — direction violates
        are the night-run bug class."""
        expense = _create_transaction(core, {
            "amount": -500.0, "transaction_date": "2026-11-03",
            "description": "lazada marketplace"})
        income = _create_transaction(core, {
            "amount": 500.0, "transaction_date": "2026-11-03",
            "description": "lazada marketplace"})
        artifact = self._artifact(core, [self._row("m3p", 500.0, "debit")])

        result = self._run(client, auth_headers, artifact)
        got = {c["uuid"] for c in result["rows"][0]["candidates"]}
        assert uid.add_core_prefix(expense) in got
        assert uid.add_core_prefix(income) not in got

    def test_credit_row_rejects_expense_tx(self, client, auth_headers, core):
        """A credit (income) row must not match a NEGATIVE tx."""
        income = _create_transaction(core, {
            "amount": 500.0, "transaction_date": "2026-11-03",
            "description": "salary credit"})
        expense = _create_transaction(core, {
            "amount": -500.0, "transaction_date": "2026-11-03",
            "description": "salary credit"})
        artifact = self._artifact(
            core, [self._row("c1d", 500.0, "credit", desc="salary credit")])

        result = self._run(client, auth_headers, artifact)
        got = {c["uuid"] for c in result["rows"][0]["candidates"]}
        assert uid.add_core_prefix(income) in got
        assert uid.add_core_prefix(expense) not in got

    def test_direction_less_row_passes_both(self, client, auth_headers,
                                            core):
        """A row without a direction is unconstrained: same-magnitude
        txs of both signs stay candidates."""
        expense = _create_transaction(core, {
            "amount": -500.0, "transaction_date": "2026-11-03",
            "description": "unlabelled line"})
        income = _create_transaction(core, {
            "amount": 500.0, "transaction_date": "2026-11-03",
            "description": "unlabelled line"})
        artifact = self._artifact(
            core, [self._row("n1x", 500.0, None, desc="unlabelled line")])

        result = self._run(client, auth_headers, artifact)
        got = {c["uuid"] for c in result["rows"][0]["candidates"]}
        assert got == {uid.add_core_prefix(expense),
                       uid.add_core_prefix(income)}

    def test_unknown_direction_value_passes_both(self, client,
                                                 auth_headers, core):
        """A direction outside the extractor's two-value vocabulary
        ('debit'/'credit') is treated like a missing one: unconstrained
        (a future vocabulary extension must not silently empty pools)."""
        expense = _create_transaction(core, {
            "amount": -500.0, "transaction_date": "2026-11-03",
            "description": "odd line"})
        income = _create_transaction(core, {
            "amount": 500.0, "transaction_date": "2026-11-03",
            "description": "odd line"})
        artifact = self._artifact(
            core, [self._row("u1y", 500.0, "reversal", desc="odd line")])

        result = self._run(client, auth_headers, artifact)
        got = {c["uuid"] for c in result["rows"][0]["candidates"]}
        assert got == {uid.add_core_prefix(expense),
                       uid.add_core_prefix(income)}

    def test_zero_amount_tx_matches_neither_direction(
            self, client, auth_headers, core):
        """A 0.00 tx is neither negative nor positive: directional rows
        can never take it (the direction rule reads the SIGN)."""
        _create_transaction(core, {
            "amount": 0.0, "transaction_date": "2026-11-03",
            "description": "lazada marketplace"})
        artifact = self._artifact(core, [self._row("m3p", 0.0, "debit")])
        result = self._run(client, auth_headers, artifact)
        assert result["rows"][0]["candidates"] == []

        artifact_credit = self._artifact(
            core, [self._row("c1d", 0.0, "credit")])
        result = self._run(client, auth_headers, artifact_credit)
        assert result["rows"][0]["candidates"] == []

    def test_lazada_income_reward_regression(self, client, auth_headers,
                                             core):
        """The live corpus shape that motivated the rule (night-run
        review): a UOB-CC DEBIT Lazada purchase row must not match a
        same-amount Billy INCOME reward entry — that direction
        violation left 2 links unreconciled. The row keeps matching its
        own negative expense tx."""
        # Billy tx direction = the amount SIGN: +6.00 is the income/
        # reward entry, -6.00 is the purchase expense.
        reward = _create_transaction(core, {
            "amount": 6.00, "transaction_date": "2026-11-03",
            "description": "lazada marketplace"})
        purchase = _create_transaction(core, {
            "amount": -6.00, "transaction_date": "2026-11-03",
            "description": "lazada marketplace"})
        artifact = self._artifact(
            core, [self._row("z9q", 6.00, "debit",
                             desc="LAZADA FRAMEWORK PTE LTD")])

        result = self._run(client, auth_headers, artifact)
        row = result["rows"][0]
        assert row["direction"] == "debit"
        got = {c["uuid"] for c in row["candidates"]}
        assert uid.add_core_prefix(reward) not in got
        assert uid.add_core_prefix(purchase) in got


# ---------------------------------------------------------------------------
# stmt.completeness
# ---------------------------------------------------------------------------


class TestStmtCompletenessVerb:
    """stmt.completeness — row-centric link rollup."""

    def test_completeness_unlinked_then_linked(self, client, auth_headers, core):
        tx = _create_transaction(core, {"amount": -500.0,
                                        "transaction_date": "2026-11-05"})
        artifact = _create_entity(core, "Artifact", _artifact_data())

        # Before any link: 1 row, unlinked, incomplete.
        response = client.post(
            "/mg",
            json={"op": "stmt.completeness",
                  "artifact": uid.add_core_prefix(artifact)},
            headers=auth_headers)
        assert response.status_code == 200
        data = response.get_json()
        assert data["ok"] is True
        comp = data["result"]
        assert comp["artifact"] == uid.add_core_prefix(artifact)
        assert comp["period"] == "2026-11"
        assert comp["total_rows"] == 1
        assert comp["linked_rows"] == 0
        assert comp["unlinked_rows"] == 1
        assert comp["complete"] is False
        assert comp["rows"][0]["row_key"] == "m3p"
        assert comp["rows"][0]["links"] == []

        # Reconcile → complete.
        reconcile = client.post("/mg", json=_reconcile_payload(tx, artifact),
                                headers=auth_headers)
        assert reconcile.status_code == 200

        response = client.post(
            "/mg",
            json={"op": "stmt.completeness",
                  "artifact": uid.add_core_prefix(artifact)},
            headers=auth_headers)
        comp = response.get_json()["result"]
        assert comp["linked_rows"] == 1
        assert comp["unlinked_rows"] == 0
        assert comp["complete"] is True
        assert comp["rows"][0]["links"] == [uid.add_core_prefix(tx)]

    def test_completeness_missing_artifact_404(self, client, auth_headers, core):
        response = client.post(
            "/mg",
            json={"op": "stmt.completeness",
                  "artifact": "core_00000000-0000-0000-0000-00000000aa03"},
            headers=auth_headers)
        assert response.status_code == 404

    def test_completeness_unextracted_artifact_400(self, client, auth_headers, core):
        artifact = _create_entity(core, "Artifact", {"name": "no tables"})
        response = client.post(
            "/mg",
            json={"op": "stmt.completeness",
                  "artifact": uid.add_core_prefix(artifact)},
            headers=auth_headers)
        assert response.status_code == 400
