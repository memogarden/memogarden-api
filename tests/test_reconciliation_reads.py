"""Tests for the operator console reconciliation reads.

- GET /api/v1/reconciliation        — statement artifacts + coverage
  (open-rows desc, then period desc; candidate/manual breakdown)
- GET /api/v1/reconciliation/<uuid> — one artifact's rows with links
  (tx description/date/match_method), explanation note text, and state.

Both are JWT-only console reads; every write in these tests rides the
/mg reconciliation verbs (reconcile / stmt.explain), the same path the
console actions take.
"""

import copy

from utils import uid

# ---------------------------------------------------------------------------
# Seeded shapes (same as test_reconcile.py / test_stmt_explain.py)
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


def _artifact_data(period="2026-11", label="UOB statement"):
    return {
        "content": f"statement for {period}",
        "doc_class": "statement",
        "classification": {"period": period, "institution": "UOB"},
        "label": label,
        "tables": [TABLE],
    }


def _two_row_artifact_data():
    # Deep-copy first: ROW/TABLE are module-level shapes shared by every
    # _artifact_data() call — mutating one in place would leak the second
    # row into every later artifact in the process (the
    # test_stmt_meaning.py rule).
    data = copy.deepcopy(_artifact_data())
    data["tables"][0]["rows"].append(dict(ROW, row_key="x9q", ord=1, amount=12.5, desc="bank fee"))
    return data


def _create_entity(core, entity_type, data):
    entity_uuid = core.entity.create(entity_type, data=data)
    core._conn.commit()
    return entity_uuid


def _reconcile(client, auth_headers, tx, artifact, row_key="m3p", match_method="manual"):
    return client.post(
        "/mg",
        json={
            "op": "reconcile",
            "tx": uid.add_core_prefix(tx),
            "artifact": uid.add_core_prefix(artifact),
            "table_fp": "a7k",
            "row_key": row_key,
            "match_method": match_method,
        },
        headers=auth_headers,
    )


def _explain(client, auth_headers, artifact, row_key="m3p", note="fee waived"):
    return client.post(
        "/mg",
        json={
            "op": "stmt.explain",
            "artifact": uid.add_core_prefix(artifact),
            "table_fp": "a7k",
            "row_key": row_key,
            "note": note,
        },
        headers=auth_headers,
    )


# ---------------------------------------------------------------------------
# GET /api/v1/reconciliation (list)
# ---------------------------------------------------------------------------


class TestReconciliationList:
    def test_lists_statement_artifacts_with_tables_only(self, client, auth_headers, core):
        stmt = _create_entity(core, "Artifact", _artifact_data())
        no_tables = _create_entity(
            core, "Artifact", {"doc_class": "statement", "label": "no rows extracted"}
        )
        not_statement = _create_entity(
            core, "Artifact", {"doc_class": "overview", "tables": [TABLE]}
        )

        response = client.get("/api/v1/reconciliation", headers=auth_headers)
        assert response.status_code == 200
        data = response.get_json()
        uuids = [s["uuid"] for s in data["statements"]]
        assert uid.add_core_prefix(stmt) in uuids
        assert uid.add_core_prefix(no_tables) not in uuids
        assert uid.add_core_prefix(not_statement) not in uuids
        assert data["total"] == 1

    def test_coverage_counts_and_match_method_breakdown(self, client, auth_headers, core):
        tx_c = _create_entity(
            core,
            "Transaction",
            {"amount": -500.0, "transaction_date": "2026-11-05", "description": "funds transfer"},
        )
        tx_m = _create_entity(
            core,
            "Transaction",
            {"amount": -12.5, "transaction_date": "2026-11-07", "description": "bank fee"},
        )
        artifact = _create_entity(core, "Artifact", _two_row_artifact_data())

        assert (
            _reconcile(
                client, auth_headers, tx_c, artifact, row_key="m3p", match_method="candidate"
            ).status_code
            == 200
        )
        assert (
            _reconcile(
                client, auth_headers, tx_m, artifact, row_key="x9q", match_method="manual"
            ).status_code
            == 200
        )

        response = client.get("/api/v1/reconciliation", headers=auth_headers)
        assert response.status_code == 200
        entry = next(
            s
            for s in response.get_json()["statements"]
            if s["uuid"] == uid.add_core_prefix(artifact)
        )
        assert entry["total_rows"] == 2
        assert entry["linked_rows"] == 2
        assert entry["explained_rows"] == 0
        assert entry["open_rows"] == 0
        assert entry["candidate_rows"] == 1
        assert entry["manual_rows"] == 1
        assert entry["institution"] == "UOB"
        assert entry["period"] == "2026-11"

    def test_explained_rows_counted_separately(self, client, auth_headers, core):
        artifact = _create_entity(core, "Artifact", _two_row_artifact_data())
        assert _explain(client, auth_headers, artifact, row_key="x9q").status_code == 200

        response = client.get("/api/v1/reconciliation", headers=auth_headers)
        entry = next(
            s
            for s in response.get_json()["statements"]
            if s["uuid"] == uid.add_core_prefix(artifact)
        )
        assert entry["linked_rows"] == 0
        assert entry["explained_rows"] == 1
        assert entry["open_rows"] == 1

    def test_sorted_open_desc_then_period_desc(self, client, auth_headers, core):
        complete_new = _create_entity(
            core, "Artifact", _artifact_data(period="2026-12", label="complete dec")
        )
        complete_old = _create_entity(
            core, "Artifact", _artifact_data(period="2026-10", label="complete oct")
        )
        _create_entity(core, "Artifact", _artifact_data(period="2026-11", label="open nov"))
        for art in (complete_new, complete_old):
            tx = _create_entity(
                core, "Transaction", {"amount": -500.0, "transaction_date": "2026-11-05"}
            )
            assert _reconcile(client, auth_headers, tx, art).status_code == 200

        response = client.get("/api/v1/reconciliation", headers=auth_headers)
        statements = response.get_json()["statements"]
        labels = [s["label"] for s in statements]
        # The open statement leads; the two complete ones follow newest
        # period first.
        assert labels == ["open nov", "complete dec", "complete oct"]

    def test_pagination(self, client, auth_headers, core):
        for n in range(3):
            _create_entity(core, "Artifact", _artifact_data(period=f"2026-0{n + 1}"))
        response = client.get("/api/v1/reconciliation?limit=2&offset=0", headers=auth_headers)
        data = response.get_json()
        assert data["total"] == 3
        assert len(data["statements"]) == 2
        response = client.get("/api/v1/reconciliation?limit=2&offset=2", headers=auth_headers)
        assert len(response.get_json()["statements"]) == 1

    def test_bad_limit_400(self, client, auth_headers, core):
        response = client.get("/api/v1/reconciliation?limit=abc", headers=auth_headers)
        assert response.status_code == 400

    def test_requires_jwt(self, client, auth_headers_apikey):
        response = client.get(
            "/api/v1/reconciliation",
            headers={"X-API-Key": auth_headers_apikey["X-API-Key"]},
        )
        assert response.status_code == 401


# ---------------------------------------------------------------------------
# GET /api/v1/reconciliation/<uuid> (detail)
# ---------------------------------------------------------------------------


class TestReconciliationDetail:
    def test_row_states_links_and_explanation(self, client, auth_headers, core):
        tx = _create_entity(
            core,
            "Transaction",
            {"amount": -500.0, "transaction_date": "2026-11-05", "description": "funds transfer"},
        )
        artifact = _create_entity(core, "Artifact", _two_row_artifact_data())
        assert (
            _reconcile(client, auth_headers, tx, artifact, match_method="candidate").status_code
            == 200
        )
        assert (
            _explain(
                client, auth_headers, artifact, row_key="x9q", note="bank fee waived"
            ).status_code
            == 200
        )

        response = client.get(
            f"/api/v1/reconciliation/{uid.add_core_prefix(artifact)}", headers=auth_headers
        )
        assert response.status_code == 200
        data = response.get_json()
        assert data["artifact"] == uid.add_core_prefix(artifact)
        assert data["period"] == "2026-11"
        assert data["institution"] == "UOB"

        rows = {r["row_key"]: r for r in data["rows"]}
        assert len(rows) == 2

        linked = rows["m3p"]
        assert linked["state"] == "linked"
        assert linked["explanation"] is None
        assert len(linked["links"]) == 1
        link = linked["links"][0]
        assert link["tx"] == uid.add_core_prefix(tx)
        assert link["description"] == "funds transfer"
        assert link["transaction_date"] == "2026-11-05"
        assert link["match_method"] == "candidate"

        explained = rows["x9q"]
        assert explained["state"] == "explained"
        assert explained["links"] == []
        assert explained["explanation"]["text"] == "bank fee waived"
        assert explained["explanation"]["note"].startswith("core_")

        assert data["counts"] == {"total": 2, "linked": 1, "explained": 1, "open": 0}

    def test_open_row_and_counts(self, client, auth_headers, core):
        artifact = _create_entity(core, "Artifact", _two_row_artifact_data())
        response = client.get(
            f"/api/v1/reconciliation/{uid.add_core_prefix(artifact)}", headers=auth_headers
        )
        data = response.get_json()
        assert all(r["state"] == "open" for r in data["rows"])
        assert data["counts"] == {"total": 2, "linked": 0, "explained": 0, "open": 2}
        row = data["rows"][0]
        assert row["date"] == "2026-11-03"
        assert row["amount"] == 500.0
        assert row["desc"] == "funds transfer"
        assert row["meaning"] is None

    def test_linked_row_with_explanation_reports_both(self, client, auth_headers, core):
        """A row can carry a link AND an explanation; linked wins the
        state, the explanation still rides along."""
        tx = _create_entity(
            core, "Transaction", {"amount": -500.0, "transaction_date": "2026-11-05"}
        )
        artifact = _create_entity(core, "Artifact", _artifact_data())
        assert _reconcile(client, auth_headers, tx, artifact).status_code == 200
        assert (
            _explain(client, auth_headers, artifact, note="rounding drift note").status_code == 200
        )

        response = client.get(
            f"/api/v1/reconciliation/{uid.add_core_prefix(artifact)}", headers=auth_headers
        )
        row = response.get_json()["rows"][0]
        assert row["state"] == "linked"
        assert len(row["links"]) == 1
        assert row["explanation"]["text"] == "rounding drift note"

    def test_scopes_other_artifacts_edges(self, client, auth_headers, core):
        """Edges pointing at OTHER artifacts never leak into this one."""
        art_a = _create_entity(core, "Artifact", _artifact_data())
        art_b = _create_entity(core, "Artifact", _artifact_data(label="other"))
        tx = _create_entity(
            core, "Transaction", {"amount": -500.0, "transaction_date": "2026-11-05"}
        )
        assert _reconcile(client, auth_headers, tx, art_a).status_code == 200

        response = client.get(
            f"/api/v1/reconciliation/{uid.add_core_prefix(art_b)}", headers=auth_headers
        )
        data = response.get_json()
        assert data["counts"]["linked"] == 0
        assert data["rows"][0]["links"] == []

    def test_missing_artifact_404(self, client, auth_headers, core):
        response = client.get(
            "/api/v1/reconciliation/" "core_00000000-0000-0000-0000-00000000aa06",
            headers=auth_headers,
        )
        assert response.status_code == 404

    def test_unextracted_artifact_400(self, client, auth_headers, core):
        artifact = _create_entity(core, "Artifact", {"name": "no tables"})
        response = client.get(
            f"/api/v1/reconciliation/{uid.add_core_prefix(artifact)}", headers=auth_headers
        )
        assert response.status_code == 400

    def test_requires_jwt(self, client, auth_headers_apikey, core):
        artifact = _create_entity(core, "Artifact", _artifact_data())
        response = client.get(
            f"/api/v1/reconciliation/{uid.add_core_prefix(artifact)}",
            headers={"X-API-Key": auth_headers_apikey["X-API-Key"]},
        )
        assert response.status_code == 401
