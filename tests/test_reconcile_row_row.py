"""Tests for row↔row reconciled_by edges (operator ruling 2026-12-11).

Transfer rails have no Transaction entities — a statement row
reconciles to its COUNTERPART row (the sibling account statement's
extracted row). The edge is the same `reconciled_by` kind with a
stmt_row SOURCE (source_type 'stmt_row') and a stmt_row target, one
edge per direction per pair (each direction its own idempotent
(source, kind, target) triple).

Covers:
- reconcile round-trip: create, idempotent re-run, unreconcile
- loud failures: malformed grammar, missing/non-Artifact/unextracted
  source manifest, missing source table/row, self-link, missing target
- stmt.completeness verbatim pass-through (both directions)
- console detail enrichment (row sources excluded from entity
  resolution, rendered via the shortRowRef() mirror)
- tx-path regression (entity source unchanged)
"""

import copy
import json
from contextlib import contextmanager

from api.artifact_spans import content_version_of
from system.soil import get_soil
from utils import uid

# ---------------------------------------------------------------------------
# Seeded shapes — two sibling statements, one row each (the transfer
# pair: same amount, opposite sides of the rail).
# ---------------------------------------------------------------------------

ROW_A = {
    "row_key": "m3p",
    "ord": 0,
    "date": "2026-11-03",
    "desc": "funds transfer to savings",
    "amount": 500.0,
    "direction": "debit",
    "currency": "SGD",
}

TABLE_A = {
    "table_fp": "a7k",
    "ord": 0,
    "page": 1,
    "rows": [ROW_A],
}

ROW_B = {
    "row_key": "q8x",
    "ord": 0,
    "date": "2026-11-03",
    "desc": "funds transfer from current",
    "amount": 500.0,
    "direction": "credit",
    "currency": "SGD",
}

TABLE_B = {
    "table_fp": "b2n",
    "ord": 0,
    "page": 1,
    "rows": [ROW_B],
}

CONTENT_A = "statement of account for November 2026 (current account)"
CONTENT_B = "statement of account for November 2026 (savings account)"


def _artifact_data_a():
    return {
        "content": CONTENT_A,
        "doc_class": "statement",
        "classification": {"period": "2026-11", "institution": "UOB"},
        "label": "current account",
        "tables": [copy.deepcopy(TABLE_A)],
    }


def _artifact_data_b():
    return {
        "content": CONTENT_B,
        "doc_class": "statement",
        "classification": {"period": "2026-11", "institution": "UOB"},
        "label": "savings account",
        "tables": [copy.deepcopy(TABLE_B)],
    }


def _create_entity(core, entity_type, data):
    """Create an entity through the Core API and commit (the test core
    fixture shares the flask app's connection-per-call database)."""
    entity_uuid = core.entity.create(entity_type, data=data)
    core._conn.commit()
    return entity_uuid


def _source_addr(artifact_a):
    """The source row's stmt_row address (artifact A, table a7k, m3p)."""
    return f"stmt_row:{artifact_a}#^a7k:m3p"


def _target_addr(artifact_b):
    """The target row's stmt_row address (artifact B, table b2n, q8x)."""
    return f"stmt_row:{artifact_b}#^b2n:q8x"


def _row_row_payload(source_addr, artifact_b, **overrides):
    payload = {
        "op": "reconcile",
        "tx": source_addr,
        "artifact": uid.add_core_prefix(artifact_b),
        "table_fp": "b2n",
        "row_key": "q8x",
    }
    payload.update(overrides)
    return payload


def _unreconcile_row_row_payload(source_addr, artifact_b):
    return {
        "op": "unreconcile",
        "tx": source_addr,
        "artifact": uid.add_core_prefix(artifact_b),
        "table_fp": "b2n",
        "row_key": "q8x",
    }


def _reconciled_by_edges(source_ref=None):
    with get_soil() as soil:
        sql = ("SELECT source, source_type, target, target_type, metadata "
               "FROM system_relation WHERE kind = 'reconciled_by'")
        params = []
        if source_ref is not None:
            sql += " AND source = ?"
            params.append(source_ref)
        rows = soil._get_connection().execute(sql, params).fetchall()
    return [
        {
            "source": r["source"],
            "source_type": r["source_type"],
            "target": r["target"],
            "target_type": r["target_type"],
            "metadata": (
                json.loads(r["metadata"])
                if isinstance(r["metadata"], str) and r["metadata"]
                else (r["metadata"] or {})
            ),
        }
        for r in rows
    ]


# ---------------------------------------------------------------------------
# reconcile — row↔row round-trip
# ---------------------------------------------------------------------------


class TestReconcileRowRowRoundTrip:
    """reconcile — link one statement row to its COUNTERPART row."""

    def test_reconcile_row_to_row_creates_edge(self, client, auth_headers,
                                               core):
        artifact_a = _create_entity(core, "Artifact", _artifact_data_a())
        artifact_b = _create_entity(core, "Artifact", _artifact_data_b())
        source = _source_addr(artifact_a)

        response = client.post(
            "/mg",
            json=_row_row_payload(source, artifact_b, note="same rail"),
            headers=auth_headers)
        assert response.status_code == 200
        data = response.get_json()
        assert data["ok"] is True

        result = data["result"]
        assert result["created"] is True
        assert result["relation"].startswith("soil_")
        # Both endpoints are statement-row pointers; the source rides
        # verbatim (no core_ prefix on a content address).
        assert result["source"] == source
        assert result["source_type"] == "stmt_row"
        assert result["target"] == _target_addr(artifact_b)
        assert result["target_type"] == "stmt_row"
        # Version pins mirror the metadata: source side in
        # content_version/artifact_version, target side in the
        # counterpart_ keys; there is no tx on a rail — tx_version None.
        assert result["content_version"] == content_version_of(CONTENT_A)
        assert result["artifact_version"] == 1
        assert result["counterpart_content_version"] == \
            content_version_of(CONTENT_B)
        assert result["counterpart_artifact_version"] == 1
        assert result["tx_version"] is None
        assert result["match_method"] == "manual"

        # The stored edge carries the full metadata contract.
        edges = _reconciled_by_edges(source)
        assert len(edges) == 1
        edge = edges[0]
        assert edge["source_type"] == "stmt_row"
        assert edge["target"] == _target_addr(artifact_b)
        assert edge["target_type"] == "stmt_row"
        assert edge["metadata"]["content_version"] == \
            content_version_of(CONTENT_A)
        assert edge["metadata"]["artifact_version"] == 1
        assert edge["metadata"]["counterpart_content_version"] == \
            content_version_of(CONTENT_B)
        assert edge["metadata"]["counterpart_artifact_version"] == 1
        assert edge["metadata"]["match_method"] == "manual"
        assert edge["metadata"]["note"] == "same rail"
        assert isinstance(edge["metadata"]["actor"], str)
        assert edge["metadata"]["actor"]

    def test_reconcile_row_to_row_is_idempotent(self, client, auth_headers,
                                                core):
        artifact_a = _create_entity(core, "Artifact", _artifact_data_a())
        artifact_b = _create_entity(core, "Artifact", _artifact_data_b())
        source = _source_addr(artifact_a)
        payload = _row_row_payload(source, artifact_b)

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
        assert len(_reconciled_by_edges(source)) == 1

    def test_bidirectional_pair_is_one_edge_per_direction(
            self, client, auth_headers, core):
        """Edges ride BIDIRECTIONALLY (operator ruling 2026-12-11): the
        reverse direction is its own reconcile call and its own
        idempotent (source, kind, target) triple."""
        artifact_a = _create_entity(core, "Artifact", _artifact_data_a())
        artifact_b = _create_entity(core, "Artifact", _artifact_data_b())

        ab = client.post(
            "/mg",
            json=_row_row_payload(_source_addr(artifact_a), artifact_b),
            headers=auth_headers)
        ba = client.post(
            "/mg",
            json=_row_row_payload(_target_addr(artifact_b), artifact_a,
                                  table_fp="a7k", row_key="m3p"),
            headers=auth_headers)
        assert ab.status_code == 200 and ba.status_code == 200
        ab_result = ab.get_json()["result"]
        ba_result = ba.get_json()["result"]
        assert ab_result["relation"] != ba_result["relation"]
        assert ab_result["source"] == _source_addr(artifact_a)
        assert ba_result["source"] == _target_addr(artifact_b)

        # Re-running each direction changes nothing: one edge per
        # direction per pair.
        client.post("/mg",
                    json=_row_row_payload(_source_addr(artifact_a),
                                          artifact_b), headers=auth_headers)
        client.post("/mg",
                    json=_row_row_payload(_target_addr(artifact_b),
                                          artifact_a, table_fp="a7k",
                                          row_key="m3p"),
                    headers=auth_headers)
        assert len(_reconciled_by_edges()) == 2

    def test_unreconcile_row_source_deletes_edge(self, client, auth_headers,
                                                 core):
        artifact_a = _create_entity(core, "Artifact", _artifact_data_a())
        artifact_b = _create_entity(core, "Artifact", _artifact_data_b())
        source = _source_addr(artifact_a)

        created = client.post("/mg", json=_row_row_payload(source, artifact_b),
                              headers=auth_headers)
        assert created.status_code == 200
        relation = created.get_json()["result"]["relation"]

        # The row address rides verbatim — no strip_prefix, no core_
        # prefix mangling.
        response = client.post(
            "/mg",
            json=_unreconcile_row_row_payload(source, artifact_b),
            headers=auth_headers)
        assert response.status_code == 200
        result = response.get_json()["result"]
        assert result["deleted"] is True
        assert result["relation"] == relation

        assert _reconciled_by_edges(source) == []

        # Completeness falls back to open after the delete.
        completeness = client.post(
            "/mg",
            json={"op": "stmt.completeness",
                  "artifact": uid.add_core_prefix(artifact_b)},
            headers=auth_headers)
        comp = completeness.get_json()["result"]
        assert comp["complete"] is False
        assert comp["unlinked_rows"] == 1

    def test_unreconcile_row_source_missing_edge_404(self, client,
                                                     auth_headers, core):
        artifact_a = _create_entity(core, "Artifact", _artifact_data_a())
        artifact_b = _create_entity(core, "Artifact", _artifact_data_b())
        response = client.post(
            "/mg",
            json=_unreconcile_row_row_payload(_source_addr(artifact_a),
                                              artifact_b),
            headers=auth_headers)
        assert response.status_code == 404


# ---------------------------------------------------------------------------
# reconcile — row↔row loud failures
# ---------------------------------------------------------------------------


class TestReconcileRowRowLoudFailures:
    """A row↔row reconcile against a dangling or malformed reference
    must fail loudly — same failure shapes as the tx path's target
    side, plus the grammar and self-link guards."""

    def _seed_pair(self, core):
        artifact_a = _create_entity(core, "Artifact", _artifact_data_a())
        artifact_b = _create_entity(core, "Artifact", _artifact_data_b())
        return artifact_a, artifact_b

    def test_malformed_grammar_400(self, client, auth_headers, core):
        artifact_a, artifact_b = self._seed_pair(core)
        bad_sources = [
            # Not a uuid at all.
            "stmt_row:not-a-uuid#^a7k:m3p",
            # Prefixed uuid inside the address — the grammar demands the
            # PLAIN 36-char form (a prefixed one is 5 chars too long).
            f"stmt_row:core_{artifact_a}#^a7k:m3p",
            # Missing the '#^' fragment marker.
            f"stmt_row:{artifact_a}a7k:m3p",
            # Missing the '^' row salt.
            f"stmt_row:{artifact_a}#a7k:m3p",
            # Missing the row_key.
            f"stmt_row:{artifact_a}#^a7k",
            # Extra segment — row_key cannot contain ':'.
            f"stmt_row:{artifact_a}#^a7k:m3p:extra",
        ]
        for source in bad_sources:
            response = client.post(
                "/mg",
                json=_row_row_payload(source, artifact_b),
                headers=auth_headers)
            assert response.status_code == 400, source
        assert _reconciled_by_edges() == []

    def test_missing_source_artifact_404(self, client, auth_headers, core):
        _, artifact_b = self._seed_pair(core)
        source = "stmt_row:00000000-0000-0000-0000-00000000aa01#^a7k:m3p"
        response = client.post(
            "/mg", json=_row_row_payload(source, artifact_b),
            headers=auth_headers)
        assert response.status_code == 404

    def test_source_not_an_artifact_404(self, client, auth_headers, core):
        _, artifact_b = self._seed_pair(core)
        not_an_artifact = _create_entity(core, "Transaction",
                                         {"amount": -500.0})
        source = f"stmt_row:{not_an_artifact}#^a7k:m3p"
        response = client.post(
            "/mg", json=_row_row_payload(source, artifact_b),
            headers=auth_headers)
        assert response.status_code == 404
        body = response.get_json()
        assert "is not an Artifact" in body["error"]["message"]

    def test_source_unextracted_artifact_400(self, client, auth_headers,
                                             core):
        _, artifact_b = self._seed_pair(core)
        unextracted = _create_entity(core, "Artifact", {"name": "no tables"})
        source = f"stmt_row:{unextracted}#^a7k:m3p"
        response = client.post(
            "/mg", json=_row_row_payload(source, artifact_b),
            headers=auth_headers)
        assert response.status_code == 400
        body = response.get_json()
        assert "no extracted tables" in body["error"]["message"]

    def test_source_missing_table_fp_404(self, client, auth_headers, core):
        artifact_a, artifact_b = self._seed_pair(core)
        source = f"stmt_row:{artifact_a}#^zzz:m3p"
        response = client.post(
            "/mg", json=_row_row_payload(source, artifact_b),
            headers=auth_headers)
        assert response.status_code == 404
        body = response.get_json()
        assert "stmt_row not found" in body["error"]["message"]

    def test_source_missing_row_key_404(self, client, auth_headers, core):
        artifact_a, artifact_b = self._seed_pair(core)
        source = f"stmt_row:{artifact_a}#^a7k:zzz"
        response = client.post(
            "/mg", json=_row_row_payload(source, artifact_b),
            headers=auth_headers)
        assert response.status_code == 404

    def test_target_missing_row_404(self, client, auth_headers, core):
        """The target side keeps its loud failures in the row↔row
        branch too (same session, same failure shapes)."""
        artifact_a, artifact_b = self._seed_pair(core)
        response = client.post(
            "/mg",
            json=_row_row_payload(_source_addr(artifact_a), artifact_b,
                                  row_key="zzz"),
            headers=auth_headers)
        assert response.status_code == 404

    def test_target_artifact_missing_404(self, client, auth_headers, core):
        artifact_a, _ = self._seed_pair(core)
        response = client.post(
            "/mg",
            json=_row_row_payload(
                _source_addr(artifact_a),
                "00000000-0000-0000-0000-00000000aa02"),
            headers=auth_headers)
        assert response.status_code == 404

    def test_self_link_400(self, client, auth_headers, core):
        """A row cannot reconcile to itself — the source address equal
        to the target address is a loud 400."""
        artifact_a, artifact_b = self._seed_pair(core)
        response = client.post(
            "/mg",
            json=_row_row_payload(_target_addr(artifact_b), artifact_b),
            headers=auth_headers)
        assert response.status_code == 400
        assert _reconciled_by_edges() == []


# ---------------------------------------------------------------------------
# stmt.completeness — verbatim pass-through, both directions
# ---------------------------------------------------------------------------


class TestStmtCompletenessRowRow:
    """stmt.completeness passes stmt_row link sources through verbatim
    (no core_ prefix — content addresses, not entities); with the
    bidirectional pair in place both statements read complete."""

    def test_completeness_passes_row_sources_verbatim_both_directions(
            self, client, auth_headers, core):
        artifact_a = _create_entity(core, "Artifact", _artifact_data_a())
        artifact_b = _create_entity(core, "Artifact", _artifact_data_b())

        assert client.post(
            "/mg",
            json=_row_row_payload(_source_addr(artifact_a), artifact_b),
            headers=auth_headers).status_code == 200
        assert client.post(
            "/mg",
            json=_row_row_payload(_target_addr(artifact_b), artifact_a,
                                  table_fp="a7k", row_key="m3p"),
            headers=auth_headers).status_code == 200

        # Target statement (B): the link list names the SOURCE row's
        # address verbatim.
        comp_b = client.post(
            "/mg",
            json={"op": "stmt.completeness",
                  "artifact": uid.add_core_prefix(artifact_b)},
            headers=auth_headers).get_json()["result"]
        assert comp_b["linked_rows"] == 1
        assert comp_b["complete"] is True
        row_b = comp_b["rows"][0]
        assert row_b["links"] == [_source_addr(artifact_a)]
        assert not any(link.startswith("core_")
                       for link in row_b["links"])

        # Source statement (A): the reverse edge's target address,
        # equally verbatim.
        comp_a = client.post(
            "/mg",
            json={"op": "stmt.completeness",
                  "artifact": uid.add_core_prefix(artifact_a)},
            headers=auth_headers).get_json()["result"]
        assert comp_a["linked_rows"] == 1
        assert comp_a["complete"] is True
        row_a = comp_a["rows"][0]
        assert row_a["links"] == [_target_addr(artifact_b)]
        assert not any(link.startswith("core_")
                       for link in row_a["links"])


# ---------------------------------------------------------------------------
# Console detail — row↔row enrichment (GET /api/v1/reconciliation/<uuid>)
# ---------------------------------------------------------------------------


class TestConsoleDetailRowRow:
    """The console detail endpoint renders row↔row links without
    touching the entity-resolution set: the address is a content
    address, not an entity."""

    def _seed_bidirectional(self, core, client, auth_headers, note=None):
        artifact_a = _create_entity(core, "Artifact", _artifact_data_a())
        artifact_b = _create_entity(core, "Artifact", _artifact_data_b())
        payload = _row_row_payload(_source_addr(artifact_a), artifact_b,
                                   match_method="candidate")
        if note is not None:
            payload["note"] = note
        assert client.post("/mg", json=payload,
                           headers=auth_headers).status_code == 200
        assert client.post(
            "/mg",
            json=_row_row_payload(_target_addr(artifact_b), artifact_a,
                                  table_fp="a7k", row_key="m3p",
                                  match_method="candidate"),
            headers=auth_headers).status_code == 200
        return artifact_a, artifact_b

    def test_detail_enriches_row_row_link(self, client, auth_headers, core):
        artifact_a, artifact_b = self._seed_bidirectional(
            core, client, auth_headers, note="same rail transfer")

        response = client.get(
            f"/api/v1/reconciliation/{uid.add_core_prefix(artifact_b)}",
            headers=auth_headers)
        assert response.status_code == 200
        data = response.get_json()

        row = next(r for r in data["rows"] if r["row_key"] == "q8x")
        assert row["state"] == "linked"
        assert len(row["links"]) == 1
        link = row["links"][0]
        source = _source_addr(artifact_a)
        # The address rides verbatim in BOTH tx and counterpart_row —
        # an entity-path leak would have wrapped it with the core_
        # prefix, so the verbatim form also proves the address never
        # entered the entity-resolution set.
        assert link["tx"] == source
        assert link["counterpart_row"] == source
        # shortRowRef() mirror: '^<table_fp>:<row_key> · …<uuid tail>'.
        assert link["description"] == \
            f"↔ statement row a7k:m3p · …{artifact_a[-6:]}"
        assert link["transaction_date"] is None
        assert link["match_method"] == "candidate"
        assert link["note"] == "same rail transfer"

        assert data["counts"]["linked"] == 1

    def test_detail_excludes_row_addresses_from_entity_resolution(
            self, client, auth_headers, core, monkeypatch):
        """Param-level proof: the batch entity-resolution IN-query sees
        only real entity uuids — never a stmt_row address. Artifact B
        carries TWO links: a tx link (entity source, keeps the query
        alive) and the counterpart-row link on q8x."""
        import api.v1.reconciliation as recon_mod

        artifact_a = _create_entity(core, "Artifact", _artifact_data_a())
        data_b = _artifact_data_b()
        # A second row on B, linked to a real Transaction so the batch
        # entity query actually runs.
        data_b["tables"][0]["rows"].append(dict(ROW_B, row_key="f4z",
                                                ord=1, amount=12.5,
                                                desc="bank fee"))
        artifact_b = _create_entity(core, "Artifact", data_b)
        tx = _create_entity(core, "Transaction", {
            "amount": -12.5,
            "transaction_date": "2026-11-07",
            "description": "bank fee",
        })
        assert client.post(
            "/mg",
            json={"op": "reconcile", "tx": uid.add_core_prefix(tx),
                  "artifact": uid.add_core_prefix(artifact_b),
                  "table_fp": "b2n", "row_key": "f4z"},
            headers=auth_headers).status_code == 200
        assert client.post(
            "/mg",
            json=_row_row_payload(_source_addr(artifact_a), artifact_b),
            headers=auth_headers).status_code == 200

        captured: list[tuple[str, tuple]] = []

        class _SpyConn:
            """Proxy recording every query the module runs."""

            def __init__(self, conn):
                self._conn = conn

            def execute(self, sql, params=()):
                captured.append((sql, tuple(params)))
                return self._conn.execute(sql, params)

        real_core_conn = recon_mod._core_conn

        @contextmanager
        def spying_conn():
            with real_core_conn() as conn:
                yield _SpyConn(conn)

        monkeypatch.setattr(recon_mod, "_core_conn", spying_conn)

        response = client.get(
            f"/api/v1/reconciliation/{uid.add_core_prefix(artifact_b)}",
            headers=auth_headers)
        assert response.status_code == 200

        in_queries = [(sql, params) for sql, params in captured
                      if "FROM entity WHERE uuid IN" in sql]
        assert len(in_queries) == 1
        _, params = in_queries[0]
        # The tx uuid resolves; neither row address ever enters the set.
        assert tx in params
        assert _source_addr(artifact_a) not in params
        assert _target_addr(artifact_b) not in params

        # And the rendered link is the enriched row↔row shape, not a
        # resolved-entity miss.
        link = next(r for r in response.get_json()["rows"]
                    if r["row_key"] == "q8x")["links"][0]
        assert link["description"].startswith("↔ statement row ")


# ---------------------------------------------------------------------------
# Tx-path regression
# ---------------------------------------------------------------------------


class TestTxPathRegression:
    """The original entity-source path is unchanged by the row↔row
    dispatch: a tx uuid still reconciles/unreconciles exactly as
    before."""

    def test_entity_source_path_unchanged(self, client, auth_headers, core):
        tx = _create_entity(core, "Transaction", {
            "amount": -500.0,
            "transaction_date": "2026-11-05",
            "description": "funds transfer",
        })
        artifact_b = _create_entity(core, "Artifact", _artifact_data_b())

        response = client.post(
            "/mg",
            json={
                "op": "reconcile",
                "tx": uid.add_core_prefix(tx),
                "artifact": uid.add_core_prefix(artifact_b),
                "table_fp": "b2n",
                "row_key": "q8x",
            },
            headers=auth_headers)
        assert response.status_code == 200
        result = response.get_json()["result"]
        assert result["created"] is True
        assert result["source"] == uid.add_core_prefix(tx)
        assert result["source_type"] == "entity"
        assert result["target"] == _target_addr(artifact_b)
        assert result["target_type"] == "stmt_row"
        assert result["tx_version"] == 1
        assert result["content_version"] == content_version_of(CONTENT_B)

        # Unreconcile via the tx uuid still deletes the edge.
        response = client.post(
            "/mg",
            json={
                "op": "unreconcile",
                "tx": uid.add_core_prefix(tx),
                "artifact": uid.add_core_prefix(artifact_b),
                "table_fp": "b2n",
                "row_key": "q8x",
            },
            headers=auth_headers)
        assert response.status_code == 200
        assert response.get_json()["result"]["deleted"] is True
        # The edge stored the PLAIN tx uuid as its source.
        assert _reconciled_by_edges(tx) == []
