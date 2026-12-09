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
            # +1 month window edge (period 2026-11 → 2026-12 allowed).
            "next_month": {"amount": -500.0, "transaction_date": "2026-12-20",
                           "description": "funds transfer",
                           "account": "Personal",
                           "category": "Transfers"},
            # Outside the ±1 month window — excluded.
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
        assert len(result["rows"]) == 1

        row = result["rows"][0]
        assert row["row_key"] == "m3p"
        assert row["table_fp"] == "a7k"
        assert row["amount"] == 500.0
        assert row["direction"] == "debit"

        candidates = row["candidates"]
        got_uuids = {c["uuid"] for c in candidates}
        expected = {
            uid.add_core_prefix(uuids[name])
            for name in ("exact", "tolerance", "next_month", "day_exact")
        }
        assert got_uuids == expected

        # date_match desc first: the same-day candidate leads.
        assert candidates[0]["uuid"] == uid.add_core_prefix(uuids["day_exact"])
        assert candidates[0]["date_match"] is True
        assert candidates[0]["exact_date"] is True
        assert candidates[0]["score"] == 1.0
        for candidate in candidates[1:]:
            assert candidate["date_match"] is False
            assert candidate["exact_date"] is False
        assert all("score" in c and "transaction_date" in c
                   and "amount" in c and "description" in c
                   and "account" in c and "category" in c
                   for c in candidates)

        # Read-only: nothing was linked, and the linked map is present.
        assert result["linked"] == {}
        assert _reconciled_by_count() == 0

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
