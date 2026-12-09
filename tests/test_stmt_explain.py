"""Tests for the stmt.explain / stmt.unexplain verbs — row explanations.

stmt.explain mints a core Note entity and links it to one extracted
statement row with an `explained_by` system relation (source = Note
uuid, target = the same stmt_row pointer grammar reconcile uses);
idempotent per row — re-explaining updates the existing Note's text
instead of minting a second pair. stmt.unexplain removes the edge but
KEEPS the Note (delta-tracked history); idempotent when already absent.

Explanation is a kind of link, not reconciliation (operator ruling
2026-12-09): completeness treats explained rows as covered, never as
reconciled links.

The seeded artifact mirrors tests/test_reconcile.py: one extracted
table (table_fp 'a7k') holding one row (row_key 'm3p').
"""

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

NOTE_TEXT = "Bank fee — waived after call; no transaction will exist."


def _artifact_data(scopes=None):
    data = {
        "content": CONTENT,
        "doc_class": "statement",
        "classification": {"period": "2026-11"},
        "tables": [TABLE],
    }
    if scopes is not None:
        data["scopes"] = scopes
    return data


def _create_entity(core, entity_type, data):
    """Create an entity through the Core API and commit (the test core
    fixture shares the flask app's connection-per-call database)."""
    entity_uuid = core.entity.create(entity_type, data=data)
    core._conn.commit()
    return entity_uuid


def _explain_payload(artifact_uuid, **overrides):
    payload = {
        "op": "stmt.explain",
        "artifact": uid.add_core_prefix(artifact_uuid),
        "table_fp": "a7k",
        "row_key": "m3p",
        "note": NOTE_TEXT,
    }
    payload.update(overrides)
    return payload


def _unexplain_payload(artifact_uuid, **overrides):
    payload = {
        "op": "stmt.unexplain",
        "artifact": uid.add_core_prefix(artifact_uuid),
        "table_fp": "a7k",
        "row_key": "m3p",
    }
    payload.update(overrides)
    return payload


def _explained_by_edges(artifact_plain):
    """All explained_by edges whose target points into the artifact."""
    with _get_soil() as soil:
        rows = (
            soil._get_connection()
            .execute(
                "SELECT uuid, source, target FROM system_relation "
                "WHERE kind = 'explained_by' AND target LIKE ?",
                (f"stmt_row:{artifact_plain}#%",),
            )
            .fetchall()
        )
        return [dict(r) for r in rows]


def _note_count():
    with _get_soil() as soil:
        row = (
            soil._get_connection()
            .execute(
                "SELECT COUNT(*) AS n FROM system_relation " "WHERE kind = 'explained_by'",
            )
            .fetchone()
        )
    return row["n"]


def _get_soil():
    from system.soil import get_soil

    return get_soil()


def _note_by_uuid(core, note_plain):
    return core.entity.get_by_id(note_plain)


# ---------------------------------------------------------------------------
# stmt.explain
# ---------------------------------------------------------------------------


class TestStmtExplainVerb:
    """stmt.explain — mint Note + explained_by edge for one row."""

    def test_explain_mints_note_and_relation(self, client, auth_headers, core):
        scopes = ["00000000-0000-0000-0000-00000000sc01"]
        artifact = _create_entity(core, "Artifact", _artifact_data(scopes))

        response = client.post("/mg", json=_explain_payload(artifact), headers=auth_headers)
        assert response.status_code == 200
        data = response.get_json()
        assert data["ok"] is True

        result = data["result"]
        assert result["created"] is True
        assert result["relation"].startswith("soil_")
        assert result["note"].startswith("core_")
        assert result["source_type"] == "entity"
        assert result["target_type"] == "stmt_row"
        # The target is the exact statement-row pointer (plain artifact).
        assert result["target"] == f"stmt_row:{artifact}#^a7k:m3p"

        # The Note entity exists with the note text + the artifact's
        # scopes (entity convention: scopes live in data).
        note = _note_by_uuid(core, uid.strip_prefix(result["note"]))
        assert note["type"] == "Note"
        assert note["data"]["text"] == NOTE_TEXT
        assert note["data"]["scopes"] == scopes

        # The edge: source = the Note (plain), target = the row pointer.
        edges = _explained_by_edges(artifact)
        assert len(edges) == 1
        assert edges[0]["source"] == uid.strip_prefix(result["note"])
        assert edges[0]["target"] == f"stmt_row:{artifact}#^a7k:m3p"

    def test_explain_is_idempotent_updates_text(self, client, auth_headers, core):
        artifact = _create_entity(core, "Artifact", _artifact_data())

        first = client.post("/mg", json=_explain_payload(artifact), headers=auth_headers)
        assert first.status_code == 200
        first_result = first.get_json()["result"]
        assert first_result["created"] is True

        second = client.post(
            "/mg",
            json=_explain_payload(artifact, note="Updated explanation."),
            headers=auth_headers,
        )
        assert second.status_code == 200
        second_result = second.get_json()["result"]
        assert second_result["created"] is False
        assert second_result["relation"] == first_result["relation"]
        assert second_result["note"] == first_result["note"]

        # Exactly one edge and one note despite the two explain calls,
        # and the note text is the LATEST one.
        assert _note_count() == 1
        edges = _explained_by_edges(artifact)
        assert len(edges) == 1
        note = _note_by_uuid(core, edges[0]["source"])
        assert note["data"]["text"] == "Updated explanation."

    def test_explain_artifact_scopes_default_empty(self, client, auth_headers, core):
        """An artifact without data.scopes yields a note with no scopes
        key content (empty list) — never a crash."""
        artifact = _create_entity(core, "Artifact", _artifact_data())
        response = client.post("/mg", json=_explain_payload(artifact), headers=auth_headers)
        assert response.status_code == 200
        note_ref = response.get_json()["result"]["note"]
        note = _note_by_uuid(core, uid.strip_prefix(note_ref))
        assert note["data"]["scopes"] == []

    def test_explain_does_not_reconcile(self, client, auth_headers, core):
        """An explained row is NOT a reconciled row: no reconciled_by
        edge exists, and completeness reports the row unlinked but
        covered."""
        artifact = _create_entity(core, "Artifact", _artifact_data())
        response = client.post("/mg", json=_explain_payload(artifact), headers=auth_headers)
        assert response.status_code == 200

        with _get_soil() as soil:
            row = (
                soil._get_connection()
                .execute(
                    "SELECT COUNT(*) AS n FROM system_relation " "WHERE kind = 'reconciled_by'",
                )
                .fetchone()
            )
        assert row["n"] == 0

        completeness = client.post(
            "/mg",
            json={"op": "stmt.completeness", "artifact": uid.add_core_prefix(artifact)},
            headers=auth_headers,
        )
        comp = completeness.get_json()["result"]
        assert comp["linked_rows"] == 0
        assert comp["rows_explained"] == 1
        assert comp["unlinked_rows"] == 0
        assert comp["complete"] is True
        assert comp["rows"][0]["explained"] is True
        assert comp["rows"][0]["links"] == []

    def test_explain_missing_artifact_404(self, client, auth_headers, core):
        response = client.post(
            "/mg",
            json=_explain_payload("00000000-0000-0000-0000-00000000aa04"),
            headers=auth_headers,
        )
        assert response.status_code == 404

    def test_explain_unextracted_artifact_400(self, client, auth_headers, core):
        artifact = _create_entity(core, "Artifact", {"name": "no tables"})
        response = client.post("/mg", json=_explain_payload(artifact), headers=auth_headers)
        assert response.status_code == 400

    def test_explain_wrong_table_fp_404(self, client, auth_headers, core):
        artifact = _create_entity(core, "Artifact", _artifact_data())
        response = client.post(
            "/mg", json=_explain_payload(artifact, table_fp="zzz"), headers=auth_headers
        )
        assert response.status_code == 404

    def test_explain_wrong_row_key_404(self, client, auth_headers, core):
        artifact = _create_entity(core, "Artifact", _artifact_data())
        response = client.post(
            "/mg", json=_explain_payload(artifact, row_key="zzz"), headers=auth_headers
        )
        assert response.status_code == 404

    def test_explain_empty_note_400(self, client, auth_headers, core):
        artifact = _create_entity(core, "Artifact", _artifact_data())
        response = client.post(
            "/mg", json=_explain_payload(artifact, note=""), headers=auth_headers
        )
        assert response.status_code == 400

    def test_explain_missing_note_400(self, client, auth_headers, core):
        artifact = _create_entity(core, "Artifact", _artifact_data())
        payload = _explain_payload(artifact)
        del payload["note"]
        response = client.post("/mg", json=payload, headers=auth_headers)
        assert response.status_code == 400

    def test_explain_malformed_table_fp_400(self, client, auth_headers, core):
        artifact = _create_entity(core, "Artifact", _artifact_data())
        # '^' is the fragment salt marker — never part of a table_fp.
        response = client.post(
            "/mg", json=_explain_payload(artifact, table_fp="^a7"), headers=auth_headers
        )
        assert response.status_code == 400
        response = client.post(
            "/mg", json=_explain_payload(artifact, table_fp="a7k9"), headers=auth_headers
        )
        assert response.status_code == 400


# ---------------------------------------------------------------------------
# stmt.unexplain
# ---------------------------------------------------------------------------


class TestStmtUnexplainVerb:
    """stmt.unexplain — remove the explained_by edge, keep the Note."""

    def test_unexplain_deletes_edge_keeps_note(self, client, auth_headers, core):
        artifact = _create_entity(core, "Artifact", _artifact_data())
        first = client.post("/mg", json=_explain_payload(artifact), headers=auth_headers)
        assert first.status_code == 200
        note_ref = first.get_json()["result"]["note"]

        response = client.post("/mg", json=_unexplain_payload(artifact), headers=auth_headers)
        assert response.status_code == 200
        result = response.get_json()["result"]
        assert result["deleted"] is True
        assert result["relation"] == first.get_json()["result"]["relation"]
        assert result["target"] == f"stmt_row:{artifact}#^a7k:m3p"

        # Edge gone, Note entity kept (delta-tracked history).
        assert _explained_by_edges(artifact) == []
        assert _note_count() == 0
        note = _note_by_uuid(core, uid.strip_prefix(note_ref))
        assert note["type"] == "Note"
        assert note["data"]["text"] == NOTE_TEXT

        # Completeness falls back to open after the delete.
        completeness = client.post(
            "/mg",
            json={"op": "stmt.completeness", "artifact": uid.add_core_prefix(artifact)},
            headers=auth_headers,
        )
        comp = completeness.get_json()["result"]
        assert comp["complete"] is False
        assert comp["rows_explained"] == 0
        assert comp["unlinked_rows"] == 1

    def test_unexplain_absent_edge_ok(self, client, auth_headers, core):
        """Idempotent-absent-ok: no edge → 200 with deleted: False (not
        a 404 like unreconcile)."""
        artifact = _create_entity(core, "Artifact", _artifact_data())
        response = client.post("/mg", json=_unexplain_payload(artifact), headers=auth_headers)
        assert response.status_code == 200
        result = response.get_json()["result"]
        assert result["deleted"] is False
        assert result["relation"] is None

    def test_unexplain_missing_artifact_404(self, client, auth_headers, core):
        response = client.post(
            "/mg",
            json=_unexplain_payload("00000000-0000-0000-0000-00000000aa05"),
            headers=auth_headers,
        )
        assert response.status_code == 404

    def test_unexplain_unextracted_artifact_400(self, client, auth_headers, core):
        artifact = _create_entity(core, "Artifact", {"name": "no tables"})
        response = client.post("/mg", json=_unexplain_payload(artifact), headers=auth_headers)
        assert response.status_code == 400


# ---------------------------------------------------------------------------
# stmt.completeness — explained counting
# ---------------------------------------------------------------------------


class TestCompletenessCountsExplained:
    """completeness: rows_explained alongside linked_rows; complete =
    every row linked OR explained."""

    def _completeness(self, client, auth_headers, artifact):
        response = client.post(
            "/mg",
            json={"op": "stmt.completeness", "artifact": uid.add_core_prefix(artifact)},
            headers=auth_headers,
        )
        assert response.status_code == 200
        return response.get_json()["result"]

    def test_explained_row_completes_statement(self, client, auth_headers, core):
        artifact = _create_entity(core, "Artifact", _artifact_data())

        comp = self._completeness(client, auth_headers, artifact)
        assert comp["total_rows"] == 1
        assert comp["linked_rows"] == 0
        assert comp["rows_explained"] == 0
        assert comp["unlinked_rows"] == 1
        assert comp["complete"] is False

        explain = client.post("/mg", json=_explain_payload(artifact), headers=auth_headers)
        assert explain.status_code == 200

        comp = self._completeness(client, auth_headers, artifact)
        assert comp["rows_explained"] == 1
        assert comp["unlinked_rows"] == 0
        assert comp["complete"] is True

    def test_linked_row_not_counted_explained(self, client, auth_headers, core):
        """A reconciled row contributes to linked_rows only."""
        tx = _create_entity(
            core, "Transaction", {"amount": -500.0, "transaction_date": "2026-11-05"}
        )
        artifact = _create_entity(core, "Artifact", _artifact_data())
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

        comp = self._completeness(client, auth_headers, artifact)
        assert comp["linked_rows"] == 1
        assert comp["rows_explained"] == 0
        assert comp["complete"] is True
        assert comp["rows"][0]["explained"] is False

    def test_mixed_rows_open_counts_remainder(self, client, auth_headers, core):
        """linked + explained + open rows: unlinked_rows counts only the
        rows that are neither."""
        artifact_data = _artifact_data()
        second_row = dict(ROW, row_key="x9q", ord=1, amount=12.5)
        artifact_data["tables"][0]["rows"].append(second_row)
        artifact = _create_entity(core, "Artifact", artifact_data)
        artifact_ref = uid.add_core_prefix(artifact)

        tx = _create_entity(
            core, "Transaction", {"amount": -500.0, "transaction_date": "2026-11-05"}
        )
        reconcile = client.post(
            "/mg",
            json={
                "op": "reconcile",
                "tx": uid.add_core_prefix(tx),
                "artifact": artifact_ref,
                "table_fp": "a7k",
                "row_key": "m3p",
            },
            headers=auth_headers,
        )
        assert reconcile.status_code == 200
        explain = client.post(
            "/mg",
            json={
                "op": "stmt.explain",
                "artifact": artifact_ref,
                "table_fp": "a7k",
                "row_key": "x9q",
                "note": "fee",
            },
            headers=auth_headers,
        )
        assert explain.status_code == 200

        comp = self._completeness(client, auth_headers, artifact)
        assert comp["total_rows"] == 2
        assert comp["linked_rows"] == 1
        assert comp["rows_explained"] == 1
        assert comp["unlinked_rows"] == 0
        assert comp["complete"] is True
