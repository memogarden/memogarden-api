"""/mg query — fact data-field filters (#111).

Fact-side mirror of test_mg_query_entity_filters.py: both the top-level
`type` and the documented {"_type": T} filter resolve as the item._type
filter (#111 — filters._type previously fell through to data-field
equality on fact `data`, which carries no _type, and matched nothing);
every other filter key is a data-field equality match; all filters are
WHERE-level, so filtering happens BEFORE pagination. Also documents the
scope-frame read-visibility split of issue #111 Finding B (behavior of
record — agent-bound keys see frame-filtered facts, sovereign JWTs see
all; no visibility semantics asserted beyond RFC-011 as shipped).
"""

import pytest


def _mg(client, auth_headers, body):
    response = client.post("/mg", json=body, headers=auth_headers)
    return response


def _add(client, auth_headers, ftype, data):
    response = _mg(
        client,
        auth_headers,
        {"op": "add", "type": ftype, "data": data},
    )
    assert response.status_code == 200, response.get_json()
    return response.get_json()["result"]


def _query(client, auth_headers, **params):
    response = _mg(client, auth_headers, {"op": "query", "target_type": "fact", **params})
    assert response.status_code == 200, response.get_json()
    return response.get_json()["result"]


class TestFactTypeFilter:
    def test_type_filters_by_fact_type(self, client, auth_headers):
        _add(client, auth_headers, "Note", {"description": "one"})
        _add(client, auth_headers, "Message", {"content": "hi"})
        _add(client, auth_headers, "Note", {"description": "two"})

        result = _query(client, auth_headers, type="Note")
        assert result["total"] == 2
        assert all(r["type"] == "Note" for r in result["results"])

    def test_filters_type_resolves_as_type_filter(self, client, auth_headers):
        """#111: {"filters": {"_type": T}} must resolve as the type filter,
        identically to the top-level `type` shape.

        The Note carries a literal data."_type" — under the old fallthrough
        it was exactly what the data-field equality branch matched."""
        note = _add(client, auth_headers, "Note", {"_type": "SystemEvent"})
        _add(client, auth_headers, "SystemEvent", {"description": "emitted"})

        result = _query(client, auth_headers, filters={"_type": "SystemEvent"})
        assert result["total"] == 1
        assert result["results"][0]["type"] == "SystemEvent"
        assert result["results"][0]["uuid"] != note["uuid"]

    def test_type_and_filters_type_agree(self, client, auth_headers):
        _add(client, auth_headers, "Note", {"description": "one"})
        result = _query(
            client, auth_headers, type="Note", filters={"_type": "Note"}
        )
        assert result["total"] == 1

    def test_conflicting_type_filters_rejected(self, client, auth_headers):
        """Parity with the entity branch: disagreeing type/filters._type -> 400."""
        _add(client, auth_headers, "Note", {"description": "one"})
        response = _mg(
            client,
            auth_headers,
            {
                "op": "query",
                "target_type": "fact",
                "type": "Note",
                "filters": {"_type": "Message"},
            },
        )
        assert response.status_code == 400


class TestFactDataFieldFilters:
    def test_equality_filters_on_data(self, client, auth_headers):
        """Data-field equality keeps working alongside the resolved type
        filter (RFC-010: plain and dotted data fields, `metadata.` prefix
        unchanged — see test_semantic_api's metadata-filter tests)."""
        _add(client, auth_headers, "Message", {"sender": "core_a", "sender_type": "agent"})
        _add(client, auth_headers, "Message", {"sender": "core_b", "sender_type": "agent"})
        _add(client, auth_headers, "Message", {"sender": "core_a", "sender_type": "operator"})

        result = _query(
            client, auth_headers,
            type="Message",
            filters={"sender": "core_a", "sender_type": "agent"},
        )
        assert result["total"] == 1
        assert result["results"][0]["data"]["sender"] == "core_a"

    def test_nested_dotted_path(self, client, auth_headers):
        _add(client, auth_headers, "Event", {"params": {"resource": "inbox"}})
        _add(client, auth_headers, "Event", {"params": {"resource": "calendar"}})

        result = _query(
            client, auth_headers,
            filters={"_type": "Event", "params.resource": "calendar"},
        )
        assert result["total"] == 1
        assert result["results"][0]["data"]["params"]["resource"] == "calendar"

    def test_filter_before_pagination(self, client, auth_headers):
        """6 Notes and 2 Messages; a filters._type query with count=3 must
        return only the filtered page — WHERE-level, not page-then-filter."""
        for i in range(6):
            _add(client, auth_headers, "Note", {"description": f"note {i}"})
        for i in range(2):
            _add(client, auth_headers, "Message", {"content": f"msg {i}"})

        result = _query(
            client, auth_headers,
            filters={"_type": "Message"},
            count=3,
        )
        assert result["total"] == 2
        assert result["count"] == 2
        assert all(r["type"] == "Message" for r in result["results"])


class TestFactScopeFrameVisibility:
    """#111 Finding B, behavior of record: fact query visibility is scope-
    frame gated (RFC-011 §4.9, SG-10/SG-11). An agent-bound key outside
    the frame does not see the scoped fact; a sovereign JWT sees all —
    the exact split the on_event evaluator-lane design must resolve
    deliberately. Sibling coverage:
    test_rfc011_api.TestEnforcement.test_scoped_item_hidden_from_outside_principal
    (agent-bound exclusion; inside-frame visibility; unscoped global).
    No visibility semantics are changed or asserted beyond RFC-011."""

    @pytest.fixture
    def enforcement(self, monkeypatch):
        monkeypatch.setenv("MEMOGARDEN_SCOPE_ENFORCEMENT", "1")

    @pytest.fixture
    def scope_uuid(self, client, auth_headers):
        response = client.post(
            "/mg",
            json={"op": "create", "type": "Scope", "data": {"label": "FactFilterFrame"}},
            headers=auth_headers,
        )
        assert response.status_code == 200
        return response.get_json()["result"]["uuid"]

    @pytest.fixture
    def agent_key(self, client, auth_headers):
        agent_response = client.post(
            "/agents", json={"label": "fact-filter-agent"}, headers=auth_headers
        )
        assert agent_response.status_code == 201
        agent_id = agent_response.get_json()["agent_id"]

        key_response = client.post(
            "/api-keys/",
            json={"name": "fact-filter-key", "agent_id": agent_id},
            headers=auth_headers,
        )
        key = key_response.get_json()
        return {"X-API-Key": key["key"], "Content-Type": "application/json"}

    def test_agent_bound_key_frame_filtered_sovereign_sees_all(
        self, client, auth_headers, agent_key, scope_uuid, enforcement
    ):
        assert client.post(
            "/mg", json={"op": "enter", "scope": scope_uuid}, headers=auth_headers
        ).status_code == 200
        add = _add(client, auth_headers, "Note", {"description": "scoped secret"})
        # Operator leaves the frame: the sovereign assertion below shows
        # visibility does not depend on being inside it (SG-11).
        assert client.post(
            "/mg", json={"op": "leave", "scope": scope_uuid}, headers=auth_headers
        ).status_code == 200

        # Sovereign JWT: sees the scoped fact regardless of frame.
        sovereign = _query(client, auth_headers, filters={"_type": "Note"})
        assert any(r["uuid"] == add["uuid"] for r in sovereign["results"])

        # Agent-bound key outside the frame: the same query excludes it.
        agent_query = client.post(
            "/mg",
            json={"op": "query", "target_type": "fact", "filters": {"_type": "Note"}},
            headers=agent_key,
        )
        assert agent_query.status_code == 200, agent_query.get_json()
        agent_result = agent_query.get_json()["result"]
        assert all(r["uuid"] != add["uuid"] for r in agent_result["results"])
