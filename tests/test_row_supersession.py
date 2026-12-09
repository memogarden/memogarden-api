"""Tests for row-level supersession (`superseded_by`) across the
reconciliation surface.

The 29-Jul card-migration manifest's rows are superseded by their 12-Aug
twins via a soil relation kind `superseded_by` whose SOURCE is a stmt_row
pointer (the SUPERSEDED row — the first registry kind with a stmt_row
source; both endpoints are content addresses, not entities) and whose
TARGET is the SUPERSEDING row's stmt_row pointer (operator ruling
2026-12-09). Both artifacts stay LIVE — supersession is at ROW level,
and the feature is live the moment such relations exist: an absent kind
means every read behaves exactly as before.

Covered here:
- stmt.completeness: `rows_superseded` count, per-row `superseded` /
  `superseded_by` flags, supersession precedence (a superseded row is
  NEITHER open NOR linked NOR explained), complete = every row linked
  or explained or superseded
- match.candidates: superseded rows excluded from `rows` with the
  `rows_superseded_skipped` count, `supersession` matcher descriptor
- GET /api/v1/reconciliation[/<uuid>]: superseded state per row,
  open-count exclusion, `superseded_rows` coverage
- no-relations parity: without superseded_by relations the payloads
  keep the old shape (byte-identical old behavior)

The seeded artifact mirrors tests/test_reconcile.py: one extracted
table (table_fp 'a7k') holding rows 'm3p' / 'x9q'.
"""

import copy

from system.soil import SystemRelation, current_day, generate_soil_uuid, get_soil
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


def _artifact_data(label="29-Jul manifest"):
    return {
        "content": "statement of account",
        "doc_class": "statement",
        "classification": {"period": "2026-11", "institution": "UOB"},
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


def _row_addr(artifact_plain, table_fp="a7k", row_key="m3p"):
    return f"stmt_row:{artifact_plain}#^{table_fp}:{row_key}"


def _supersede(source_artifact, source_row, target_artifact, target_row,
               table_fp="a7k", reason="card migration"):
    """Write one superseded_by edge: source = the SUPERSEDED row (stmt_row
    pointer), target = the SUPERSEDING row — the same shape the parallel
    maintenance run writes for the 29-Jul → 12-Aug card migration."""
    with get_soil() as soil:
        soil.create_relation(SystemRelation(
            uuid=generate_soil_uuid(),
            kind="superseded_by",
            source=_row_addr(source_artifact, table_fp, source_row),
            source_type="stmt_row",
            target=_row_addr(target_artifact, table_fp, target_row),
            target_type="stmt_row",
            created_at=current_day(),
            metadata={"reason": reason, "at": "2026-08-12"},
        ))


def _completeness(client, auth_headers, artifact):
    response = client.post(
        "/mg",
        json={"op": "stmt.completeness", "artifact": uid.add_core_prefix(artifact)},
        headers=auth_headers,
    )
    assert response.status_code == 200
    return response.get_json()["result"]


def _match_candidates(client, auth_headers, artifact, **overrides):
    payload = {"op": "match.candidates", "artifact": uid.add_core_prefix(artifact)}
    payload.update(overrides)
    response = client.post("/mg", json=payload, headers=auth_headers)
    assert response.status_code == 200
    return response.get_json()["result"]


# ---------------------------------------------------------------------------
# stmt.completeness — superseded counting
# ---------------------------------------------------------------------------


class TestCompletenessSuperseded:
    """completeness: supersession is its own row state — neither open
    nor linked nor explained; complete = linked OR explained OR
    superseded."""

    def test_superseded_row_counts_and_flags(self, client, auth_headers, core):
        artifact = _create_entity(core, "Artifact", _artifact_data())
        twin = _create_entity(core, "Artifact", _artifact_data(label="12-Aug manifest"))
        _supersede(artifact, "m3p", twin, "m3p")

        comp = _completeness(client, auth_headers, artifact)
        assert comp["total_rows"] == 1
        assert comp["rows_superseded"] == 1
        assert comp["linked_rows"] == 0
        assert comp["rows_explained"] == 0
        assert comp["unlinked_rows"] == 0
        assert comp["complete"] is True
        row = comp["rows"][0]
        assert row["superseded"] is True
        assert row["superseded_by"] == _row_addr(twin, "a7k", "m3p")
        assert row["links"] == []
        assert row["explained"] is False

    def test_superseded_beats_links_and_explained(self, client, auth_headers, core):
        """A superseded row counts ONLY as superseded — stale
        reconciled_by/explained_by edges from the dead manifest row
        still show in its row entry but never in the counts."""
        tx = _create_entity(
            core, "Transaction", {"amount": -500.0, "transaction_date": "2026-11-05"}
        )
        artifact = _create_entity(core, "Artifact", _artifact_data())
        twin = _create_entity(core, "Artifact", _artifact_data(label="12-Aug manifest"))
        reconcile = client.post(
            "/mg",
            json={
                "op": "reconcile",
                "tx": uid.add_core_prefix(tx),
                "artifact": uid.add_core_prefix(artifact),
                "table_fp": "a7k",
                "row_key": "m3p",
            },
            headers=auth_headers,
        )
        assert reconcile.status_code == 200
        assert (
            client.post(
                "/mg",
                json={
                    "op": "stmt.explain",
                    "artifact": uid.add_core_prefix(artifact),
                    "table_fp": "a7k",
                    "row_key": "m3p",
                    "note": "stale note from the old manifest",
                },
                headers=auth_headers,
            ).status_code
            == 200
        )
        _supersede(artifact, "m3p", twin, "m3p")

        comp = _completeness(client, auth_headers, artifact)
        assert comp["rows_superseded"] == 1
        assert comp["linked_rows"] == 0
        assert comp["rows_explained"] == 0
        assert comp["unlinked_rows"] == 0
        assert comp["complete"] is True
        row = comp["rows"][0]
        assert row["superseded"] is True
        # Existing fields unchanged: the stale edges still ride along.
        assert len(row["links"]) == 1
        assert row["explained"] is True

    def test_superseded_row_does_not_complete_open_rows(self, client, auth_headers, core):
        """Superseded + open mix: unlinked_rows counts only the neither
        rows; the statement is NOT complete while an open row remains."""
        artifact = _create_entity(core, "Artifact", _two_row_artifact_data())
        twin = _create_entity(core, "Artifact", _artifact_data(label="12-Aug manifest"))
        _supersede(artifact, "m3p", twin, "m3p")

        comp = _completeness(client, auth_headers, artifact)
        assert comp["total_rows"] == 2
        assert comp["rows_superseded"] == 1
        assert comp["unlinked_rows"] == 1
        assert comp["complete"] is False
        rows = {r["row_key"]: r for r in comp["rows"]}
        assert rows["m3p"]["superseded"] is True
        assert "superseded" not in rows["x9q"]

    def test_no_relations_old_shape(self, client, auth_headers, core):
        """Without superseded_by relations the payload is the old shape:
        rows_superseded is 0 and no row carries supersession keys."""
        artifact = _create_entity(core, "Artifact", _artifact_data())

        comp = _completeness(client, auth_headers, artifact)
        assert comp["rows_superseded"] == 0
        assert comp["unlinked_rows"] == 1
        assert comp["complete"] is False
        row = comp["rows"][0]
        assert "superseded" not in row
        assert "superseded_by" not in row


# ---------------------------------------------------------------------------
# match.candidates — superseded rows contribute nothing
# ---------------------------------------------------------------------------


class TestMatchCandidatesSuperseded:
    """match.candidates: superseded rows are excluded from `rows` (their
    authoritative twins are matched in the superseding artifact)."""

    def test_superseded_row_excluded_with_skip_count(self, client, auth_headers, core):
        artifact = _create_entity(core, "Artifact", _two_row_artifact_data())
        twin = _create_entity(core, "Artifact", _artifact_data(label="12-Aug manifest"))
        _supersede(artifact, "m3p", twin, "m3p")

        result = _match_candidates(client, auth_headers, artifact)
        assert [r["row_key"] for r in result["rows"]] == ["x9q"]
        assert result["rows_superseded_skipped"] == 1
        assert result["matcher"]["supersession"] == "row-level"

    def test_all_rows_superseded_empty_rows(self, client, auth_headers, core):
        artifact = _create_entity(core, "Artifact", _two_row_artifact_data())
        twin = _create_entity(core, "Artifact", _artifact_data(label="12-Aug manifest"))
        _supersede(artifact, "m3p", twin, "m3p")
        _supersede(artifact, "x9q", twin, "x9q")

        result = _match_candidates(client, auth_headers, artifact)
        assert result["rows"] == []
        assert result["rows_superseded_skipped"] == 2

    def test_row_filter_on_superseded_row_responds_empty(self, client, auth_headers, core):
        """An explicitly selected superseded row answers 200 with no
        rows (it contributes nothing) — not a 404; the row exists."""
        artifact = _create_entity(core, "Artifact", _artifact_data())
        twin = _create_entity(core, "Artifact", _artifact_data(label="12-Aug manifest"))
        _supersede(artifact, "m3p", twin, "m3p")

        result = _match_candidates(
            client, auth_headers, artifact, table_fp="a7k", row_key="m3p"
        )
        assert result["rows"] == []
        assert result["rows_superseded_skipped"] == 1

    def test_no_relations_rows_and_skip_zero(self, client, auth_headers, core):
        """Without superseded_by relations every row is proposed and the
        skip count is 0 (old behavior; the descriptor gains its key)."""
        artifact = _create_entity(core, "Artifact", _two_row_artifact_data())

        result = _match_candidates(client, auth_headers, artifact)
        assert [r["row_key"] for r in result["rows"]] == ["m3p", "x9q"]
        assert result["rows_superseded_skipped"] == 0

    def test_supersession_scopes_to_sourcing_artifact(self, client, auth_headers, core):
        """Edges SOURCED by artifact A's rows never touch artifact B."""
        art_a = _create_entity(core, "Artifact", _artifact_data())
        art_b = _create_entity(core, "Artifact", _artifact_data(label="other"))
        twin = _create_entity(core, "Artifact", _artifact_data(label="12-Aug manifest"))
        _supersede(art_a, "m3p", twin, "m3p")

        result_b = _match_candidates(client, auth_headers, art_b)
        assert [r["row_key"] for r in result_b["rows"]] == ["m3p"]
        assert result_b["rows_superseded_skipped"] == 0


# ---------------------------------------------------------------------------
# GET /api/v1/reconciliation/<uuid> — superseded detail state
# ---------------------------------------------------------------------------


class TestReconciliationDetailSuperseded:
    def test_superseded_row_state_and_fields(self, client, auth_headers, core):
        artifact = _create_entity(core, "Artifact", _two_row_artifact_data())
        twin = _create_entity(core, "Artifact", _artifact_data(label="12-Aug manifest"))
        _supersede(artifact, "m3p", twin, "m3p")

        response = client.get(
            f"/api/v1/reconciliation/{uid.add_core_prefix(artifact)}", headers=auth_headers
        )
        assert response.status_code == 200
        data = response.get_json()
        rows = {r["row_key"]: r for r in data["rows"]}
        assert rows["m3p"]["state"] == "superseded"
        assert rows["m3p"]["superseded"] is True
        assert rows["m3p"]["superseded_by"] == _row_addr(twin, "a7k", "m3p")
        # The open row keeps its old shape; counts.open excludes the
        # superseded row (counts shape unchanged).
        assert rows["x9q"]["state"] == "open"
        assert "superseded" not in rows["x9q"]
        assert data["counts"] == {"total": 2, "linked": 0, "explained": 0, "open": 1}

    def test_superseded_wins_over_linked(self, client, auth_headers, core):
        tx = _create_entity(
            core, "Transaction", {"amount": -500.0, "transaction_date": "2026-11-05"}
        )
        artifact = _create_entity(core, "Artifact", _artifact_data())
        twin = _create_entity(core, "Artifact", _artifact_data(label="12-Aug manifest"))
        assert (
            client.post(
                "/mg",
                json={
                    "op": "reconcile",
                    "tx": uid.add_core_prefix(tx),
                    "artifact": uid.add_core_prefix(artifact),
                    "table_fp": "a7k",
                    "row_key": "m3p",
                },
                headers=auth_headers,
            ).status_code
            == 200
        )
        _supersede(artifact, "m3p", twin, "m3p")

        response = client.get(
            f"/api/v1/reconciliation/{uid.add_core_prefix(artifact)}", headers=auth_headers
        )
        data = response.get_json()
        row = data["rows"][0]
        assert row["state"] == "superseded"
        assert row["superseded"] is True
        # The stale link still rides along (existing field unchanged)…
        assert len(row["links"]) == 1
        # …but the row is out of the work queue.
        assert data["counts"] == {"total": 1, "linked": 0, "explained": 0, "open": 0}

    def test_no_relations_old_shape(self, client, auth_headers, core):
        artifact = _create_entity(core, "Artifact", _two_row_artifact_data())
        response = client.get(
            f"/api/v1/reconciliation/{uid.add_core_prefix(artifact)}", headers=auth_headers
        )
        data = response.get_json()
        assert data["counts"] == {"total": 2, "linked": 0, "explained": 0, "open": 2}
        for row in data["rows"]:
            assert row["state"] == "open"
            assert "superseded" not in row
            assert "superseded_by" not in row

    def test_supersession_scopes_to_sourcing_artifact(self, client, auth_headers, core):
        art_a = _create_entity(core, "Artifact", _artifact_data())
        art_b = _create_entity(core, "Artifact", _artifact_data(label="other"))
        twin = _create_entity(core, "Artifact", _artifact_data(label="12-Aug manifest"))
        _supersede(art_a, "m3p", twin, "m3p")

        response = client.get(
            f"/api/v1/reconciliation/{uid.add_core_prefix(art_b)}", headers=auth_headers
        )
        data = response.get_json()
        assert data["counts"]["open"] == 1
        assert data["rows"][0]["state"] == "open"
        assert "superseded" not in data["rows"][0]


# ---------------------------------------------------------------------------
# GET /api/v1/reconciliation — superseded coverage in the list
# ---------------------------------------------------------------------------


class TestReconciliationListSuperseded:
    def test_superseded_rows_counted_open_excluded(self, client, auth_headers, core):
        artifact = _create_entity(core, "Artifact", _two_row_artifact_data())
        twin = _create_entity(core, "Artifact", _artifact_data(label="12-Aug manifest"))
        _supersede(artifact, "m3p", twin, "m3p")

        response = client.get("/api/v1/reconciliation", headers=auth_headers)
        entry = next(
            s
            for s in response.get_json()["statements"]
            if s["uuid"] == uid.add_core_prefix(artifact)
        )
        assert entry["total_rows"] == 2
        assert entry["superseded_rows"] == 1
        assert entry["open_rows"] == 1
        assert entry["linked_rows"] == 0
        assert entry["explained_rows"] == 0

    def test_fully_superseded_leaves_work_queue(self, client, auth_headers, core):
        """A fully superseded artifact has open_rows 0 — it sorts with
        the complete statements, not the work queue."""
        superseded_art = _create_entity(core, "Artifact", _artifact_data())
        open_art = _create_entity(core, "Artifact", _artifact_data(label="open one"))
        twin = _create_entity(core, "Artifact", _artifact_data(label="12-Aug manifest"))
        _supersede(superseded_art, "m3p", twin, "m3p")

        response = client.get("/api/v1/reconciliation", headers=auth_headers)
        statements = response.get_json()["statements"]
        assert statements[0]["label"] == "open one"
        entry = next(s for s in statements if s["label"] == "29-Jul manifest")
        assert entry["superseded_rows"] == 1
        assert entry["open_rows"] == 0

    def test_superseded_beats_stale_links_in_coverage(self, client, auth_headers, core):
        """A superseded row with a stale reconciled_by edge counts only
        as superseded — the candidate/manual breakdown stays empty."""
        tx = _create_entity(
            core, "Transaction", {"amount": -500.0, "transaction_date": "2026-11-05"}
        )
        artifact = _create_entity(core, "Artifact", _artifact_data())
        twin = _create_entity(core, "Artifact", _artifact_data(label="12-Aug manifest"))
        assert (
            client.post(
                "/mg",
                json={
                    "op": "reconcile",
                    "tx": uid.add_core_prefix(tx),
                    "artifact": uid.add_core_prefix(artifact),
                    "table_fp": "a7k",
                    "row_key": "m3p",
                },
                headers=auth_headers,
            ).status_code
            == 200
        )
        _supersede(artifact, "m3p", twin, "m3p")

        response = client.get("/api/v1/reconciliation", headers=auth_headers)
        entry = next(
            s
            for s in response.get_json()["statements"]
            if s["uuid"] == uid.add_core_prefix(artifact)
        )
        assert entry["superseded_rows"] == 1
        assert entry["linked_rows"] == 0
        assert entry["candidate_rows"] == 0
        assert entry["manual_rows"] == 0
        assert entry["open_rows"] == 0

    def test_no_relations_superseded_zero(self, client, auth_headers, core):
        artifact = _create_entity(core, "Artifact", _two_row_artifact_data())
        response = client.get("/api/v1/reconciliation", headers=auth_headers)
        entry = next(
            s
            for s in response.get_json()["statements"]
            if s["uuid"] == uid.add_core_prefix(artifact)
        )
        assert entry["superseded_rows"] == 0
        assert entry["open_rows"] == 2
