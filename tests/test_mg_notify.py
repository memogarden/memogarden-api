"""/mg notify-family dispatch tests (v0.2 — the trigger action
grammar's execution surface).

notify.create / notify.update / notify.retire ride the /mg dispatcher
(dotted verb ops): the {ok, result} envelope wraps the shared
notify_ops bodies; creator lanes resolve identically (the control
lane's agent-bound key binds creator=control); the same terminal/etag
semantics apply on both surfaces.
"""

import json


def _mg(client, headers, payload):
    return client.post("/mg", json=payload, headers=headers)


def _entities_of_type(etype):
    from system.core import get_core

    with get_core() as core:
        rows = core._conn.execute("SELECT * FROM entity WHERE type = ?", (etype,)).fetchall()
    out = {}
    for row in rows:
        entity = dict(row)
        entity["data"] = json.loads(entity["data"]) if entity["data"] else {}
        out[entity["uuid"]] = entity
    return out


def _agent_bound_headers(client, auth_headers, label="control"):
    agent_resp = client.post("/agents", json={"label": label}, headers=auth_headers)
    assert agent_resp.status_code == 201, agent_resp.get_json()
    agent_id = agent_resp.get_json()["agent_id"]
    key_resp = client.post(
        "/api-keys/",
        json={"name": f"{label}-key", "agent_id": agent_id},
        headers=auth_headers,
    )
    assert key_resp.status_code == 201, key_resp.get_json()
    body = key_resp.get_json()
    raw = body.get("key") or body.get("raw_key") or body.get("api_key")
    return {"X-API-Key": raw, "Content-Type": "application/json"}


def _facts(fact_type):
    from system.soil import get_soil

    with get_soil() as soil:
        rows = (
            soil._get_connection()
            .execute("SELECT * FROM item WHERE _type = ?", (fact_type,))
            .fetchall()
        )
    out = []
    for row in rows:
        item = dict(row)
        item["data"] = json.loads(item["data"]) if item["data"] else {}
        item["metadata"] = json.loads(item["metadata"]) if item.get("metadata") else {}
        out.append(item)
    return out


class TestMgNotifyCreate:
    def test_create_via_mg_envelope(self, client, auth_headers):
        """The verb rides the {ok, result} envelope; the creator binds
        from the lane (control agent → reserved principal)."""
        headers = _agent_bound_headers(client, auth_headers)
        response = _mg(
            client,
            headers,
            {
                "op": "notify.create",
                "source_key": "task-1:start|2026-12-20T09:00:00Z",
                "title": "tada — Water the garden",
                "text": "slot-keyed mint through /mg",
            },
        )
        assert response.status_code == 200, response.get_json()
        body = response.get_json()
        assert body["ok"] is True
        result = body["result"]
        assert result["creator"] == "control"
        assert result["created"] is True

        plain = result["uuid"].replace("core_", "", 1)
        stored = _entities_of_type("Notification")[plain]
        assert stored["data"]["origin"] == "derived"
        assert stored["data"]["creator"] == "control"
        assert stored["data"]["status"] == "active"

    def test_operator_lane_creator_binding(self, client, auth_headers):
        """JWT on /mg: explicit creator honored, absent → the operator
        principal — identical lane semantics to the REST surface."""
        response = _mg(
            client,
            auth_headers,
            {"op": "notify.create", "source_key": "op:1", "title": "operator mint"},
        )
        assert response.status_code == 200
        assert response.get_json()["result"]["creator"] == "testuser"

    def test_registry_admits_the_verb_for_actions(self, client, auth_headers):
        """The action grammar's registry check must admit notify.* —
        the /mg verb registry is the unknown_verb oracle."""
        from api.semantic import MG_VERB_REGISTRY
        from api.trigger_syntax import EXECUTABLE_VERBS

        assert EXECUTABLE_VERBS <= MG_VERB_REGISTRY

    def test_unknown_op_still_400(self, client, auth_headers):
        response = _mg(client, auth_headers, {"op": "notify.frobnicate"})
        assert response.status_code == 400


class TestMgNotifyRetire:
    def test_retire_via_mg(self, client, auth_headers):
        headers = _agent_bound_headers(client, auth_headers)
        mint = _mg(
            client,
            headers,
            {"op": "notify.create", "source_key": "r:1", "title": "to retire"},
        )
        uuid = mint.get_json()["result"]["uuid"]
        response = _mg(
            client, headers, {"op": "notify.retire", "target": uuid, "reason": "superseded"}
        )
        assert response.status_code == 200, response.get_json()
        result = response.get_json()["result"]
        assert result["status"] == "withdrawn"
        assert result["status_reason"] == "superseded"

        plain = uuid.replace("core_", "", 1)
        stored = _entities_of_type("Notification")[plain]
        assert stored["data"]["status"] == "withdrawn"

        deltas = [d for d in _facts("EntityDelta") if d["data"].get("entity_id") == plain]
        assert len(deltas) == 1
        assert deltas[0]["metadata"]["source"] == "notifications_api"
        assert deltas[0]["metadata"]["lane"] == "control"

        actions = [a for a in _facts("Action") if a["data"]["operation"] == "retire_notification"]
        assert len(actions) == 1

    def test_reretire_conflict_surfaces_through_mg(self, client, auth_headers):
        headers = _agent_bound_headers(client, auth_headers)
        mint = _mg(client, headers, {"op": "notify.create", "source_key": "r:2", "title": "x"})
        uuid = mint.get_json()["result"]["uuid"]
        first = _mg(client, headers, {"op": "notify.retire", "target": uuid, "reason": "resolved"})
        assert first.status_code == 200
        second = _mg(client, headers, {"op": "notify.retire", "target": uuid, "reason": "expired"})
        # The /mg dispatcher surfaces the LockConflictError in its
        # envelope error (non-200) — Control converges on the error TYPE.
        assert second.status_code != 200
        error = second.get_json()["error"]
        assert error["type"] == "LockConflictError"
        assert error["details"]["code"] == "already_withdrawn"


class TestMgNotifyUpdate:
    def test_update_via_mg(self, client, auth_headers):
        headers = _agent_bound_headers(client, auth_headers)
        mint = _mg(client, headers, {"op": "notify.create", "source_key": "u:1", "title": "before"})
        uuid = mint.get_json()["result"]["uuid"]
        response = _mg(
            client,
            headers,
            {"op": "notify.update", "target": uuid, "title": "after", "priority": "high"},
        )
        assert response.status_code == 200, response.get_json()
        plain = uuid.replace("core_", "", 1)
        stored = _entities_of_type("Notification")[plain]
        assert stored["data"]["title"] == "after"
        assert stored["data"]["priority"] == "high"

    def test_converged_update_idempotent_via_mg(self, client, auth_headers):
        headers = _agent_bound_headers(client, auth_headers)
        mint = _mg(client, headers, {"op": "notify.create", "source_key": "u:2", "title": "same"})
        uuid = mint.get_json()["result"]["uuid"]
        first = _mg(client, headers, {"op": "notify.update", "target": uuid, "priority": "low"})
        assert first.status_code == 200
        second = _mg(client, headers, {"op": "notify.update", "target": uuid, "priority": "low"})
        assert second.status_code == 200
        assert second.get_json()["result"]["idempotent"] is True
