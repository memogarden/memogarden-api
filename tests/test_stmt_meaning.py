"""Tests for the stmt.meaning verb — agent-curated row meanings.

stmt.meaning writes or clears the `meaning` field on one extracted
statement row inside an artifact's `data.tables[]` (everything else in
the data blob is preserved; the write bumps the artifact version as one
edit). match.candidates ranks with the field — the end-to-end test here
covers the op → matcher handoff.

The seeded artifact mirrors tests/test_reconcile.py: one extracted
table (table_fp 'a7k') holding one row (row_key 'm3p').
"""

from api.artifact_spans import content_version_of
from utils import uid

# ---------------------------------------------------------------------------
# Seeded shapes (same as test_reconcile.py)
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

MEANING = "Car loan payment"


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


def _meaning_payload(artifact_uuid, **overrides):
    payload = {
        "op": "stmt.meaning",
        "artifact": uid.add_core_prefix(artifact_uuid),
        "table_fp": "a7k",
        "row_key": "m3p",
        "meaning": MEANING,
    }
    payload.update(overrides)
    return payload


def _stored_rows(core, artifact_uuid):
    """The rows of the artifact's first extracted table, as stored."""
    artifact = core.entity.get_by_id(artifact_uuid)
    assert artifact["type"] == "Artifact"
    return (artifact["data"]["tables"][0]["rows"])


def _post_meaning(client, auth_headers, payload):
    return client.post("/mg", json=payload, headers=auth_headers)


# ---------------------------------------------------------------------------
# stmt.meaning
# ---------------------------------------------------------------------------


class TestStmtMeaningVerb:
    """stmt.meaning — set or clear one row's curated meaning."""

    def test_set_meaning_happy_path(self, client, auth_headers, core):
        artifact = _create_entity(core, "Artifact", _artifact_data())

        response = _post_meaning(
            client, auth_headers, _meaning_payload(artifact))
        assert response.status_code == 200
        data = response.get_json()
        assert data["ok"] is True

        result = data["result"]
        assert result["artifact"] == uid.add_core_prefix(artifact)
        assert result["table_fp"] == "a7k"
        assert result["row_key"] == "m3p"
        assert result["meaning"] == MEANING
        # The content is untouched — its version echoes the stored blob.
        assert result["content_version"] == content_version_of(CONTENT)
        # One meaning write = one version bump on the artifact.
        assert result["artifact_version"] == 2

        # The stored row now carries the meaning; everything else is
        # preserved untouched.
        rows = _stored_rows(core, artifact)
        assert len(rows) == 1
        stored = rows[0]
        assert stored["meaning"] == MEANING
        assert stored["row_key"] == "m3p"
        assert stored["desc"] == "funds transfer"
        assert stored["amount"] == 500.0
        assert stored["direction"] == "debit"
        assert stored["currency"] == "SGD"
        assert stored["raw_cells"] == ROW["raw_cells"]

    def test_set_meaning_strips_surrounding_whitespace(
            self, client, auth_headers, core):
        artifact = _create_entity(core, "Artifact", _artifact_data())

        response = _post_meaning(
            client, auth_headers,
            _meaning_payload(artifact, meaning=f"  {MEANING}  "))
        assert response.status_code == 200
        assert response.get_json()["result"]["meaning"] == MEANING
        assert _stored_rows(core, artifact)[0]["meaning"] == MEANING

    def test_clear_meaning_via_null_removes_field(
            self, client, auth_headers, core):
        artifact = _create_entity(core, "Artifact", _artifact_data())

        set_response = _post_meaning(
            client, auth_headers, _meaning_payload(artifact))
        assert set_response.status_code == 200

        clear_response = _post_meaning(
            client, auth_headers, _meaning_payload(artifact, meaning=None))
        assert clear_response.status_code == 200
        result = clear_response.get_json()["result"]
        assert result["meaning"] is None
        assert result["artifact_version"] == 3

        # Absent, not None-valued: the field is popped from the row.
        stored = _stored_rows(core, artifact)[0]
        assert "meaning" not in stored

    def test_clear_when_never_set_is_a_noop(self, client, auth_headers, core):
        """Clearing an uninterpreted row succeeds and leaves the row
        without the field."""
        artifact = _create_entity(core, "Artifact", _artifact_data())

        response = _post_meaning(
            client, auth_headers, _meaning_payload(artifact, meaning=None))
        assert response.status_code == 200
        assert response.get_json()["result"]["meaning"] is None
        assert "meaning" not in _stored_rows(core, artifact)[0]

    def test_whitespace_only_meaning_clears(self, client, auth_headers, core):
        """An empty (or whitespace-only) string clears, per the op
        contract — it must not store blank noise as a meaning."""
        artifact = _create_entity(core, "Artifact", _artifact_data())

        response = _post_meaning(
            client, auth_headers, _meaning_payload(artifact, meaning="   "))
        assert response.status_code == 200
        assert response.get_json()["result"]["meaning"] is None
        assert "meaning" not in _stored_rows(core, artifact)[0]

    def test_missing_artifact_404(self, client, auth_headers, core):
        response = _post_meaning(
            client, auth_headers,
            _meaning_payload("00000000-0000-0000-0000-00000000aa04"))
        assert response.status_code == 404

    def test_non_artifact_404(self, client, auth_headers, core):
        not_an_artifact = _create_entity(
            core, "Transaction", {"amount": -500.0})
        response = _post_meaning(
            client, auth_headers, _meaning_payload(not_an_artifact))
        assert response.status_code == 404

    def test_unextracted_artifact_400(self, client, auth_headers, core):
        artifact = _create_entity(core, "Artifact", {"name": "no tables"})
        response = _post_meaning(
            client, auth_headers, _meaning_payload(artifact))
        assert response.status_code == 400

    def test_wrong_table_fp_404(self, client, auth_headers, core):
        artifact = _create_entity(core, "Artifact", _artifact_data())
        response = _post_meaning(
            client, auth_headers, _meaning_payload(artifact, table_fp="zzz"))
        assert response.status_code == 404

    def test_wrong_row_key_404(self, client, auth_headers, core):
        artifact = _create_entity(core, "Artifact", _artifact_data())
        response = _post_meaning(
            client, auth_headers, _meaning_payload(artifact, row_key="zzz"))
        assert response.status_code == 404

    def test_malformed_table_fp_400(self, client, auth_headers, core):
        """'^' is the fragment salt marker — never part of a table_fp;
        neither is a 4-char key."""
        artifact = _create_entity(core, "Artifact", _artifact_data())
        for bad in ("^a7", "a7k9"):
            response = _post_meaning(
                client, auth_headers,
                _meaning_payload(artifact, table_fp=bad))
            assert response.status_code == 400

    def test_set_then_match_candidates_sees_meaning(
            self, client, auth_headers, core):
        """End-to-end: stmt.meaning writes the field, match.candidates
        echoes it and ranks with it (zero raw-desc overlap row)."""
        car_loan = _create_entity(core, "Transaction", {
            "amount": -500.0,
            "transaction_date": "2026-11-03",
            "description": MEANING,
        })
        artifact = _create_entity(core, "Artifact", _artifact_data())

        set_response = _post_meaning(
            client, auth_headers, _meaning_payload(artifact))
        assert set_response.status_code == 200

        match = client.post(
            "/mg",
            json={"op": "match.candidates",
                  "artifact": uid.add_core_prefix(artifact)},
            headers=auth_headers)
        assert match.status_code == 200
        result = match.get_json()["result"]

        assert result["rows"][0]["meaning"] == MEANING
        candidates = result["rows"][0]["candidates"]
        assert len(candidates) == 1
        candidate = candidates[0]
        assert candidate["uuid"] == uid.add_core_prefix(car_loan)
        assert candidate["score"] == 1.0
        assert candidate["meaning_match"] is True
        assert candidate["low_confidence"] is False
