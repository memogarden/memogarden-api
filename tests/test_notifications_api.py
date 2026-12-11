"""Notification withdraw verb tests: authz, lifecycle stamps, delta stream.

POST /api/v1/notifications/<uuid>/withdraw — the attention object's
terminal state (schemas/types/entities/notification.schema.json,
operator ruling 2026-12-12): withdrawal stamps the three lifecycle
fields (status=withdrawn, status_reason, withdrawn_at) onto entity.data
and records an EntityDelta observation with that changed-set; it never
supersedes, never retires, never touches data.scopes.
"""

import json

import pytest


DEFAULT_NOTIFICATION_DATA = {
    "origin": "mirrored",
    "device_id": "device-1",
    "package": "com.whatsapp",
    "notification_id": 42,
    "notification_tag": None,
    "category": "msg",
    "priority": "high",
    "title": "Message from K",
    "text": "ping",
    "content_state": "full",
    "status": "active",
    "posted_at": "2026-12-11T09:00:00+00:00",
    "last_observed_at": "2026-12-11T09:00:00+00:00",
    "last_observation_kind": "live",
}


@pytest.fixture
def notification_uuid():
    from system.core import get_core

    with get_core() as core:
        plain = core.entity.create("Notification", data=dict(DEFAULT_NOTIFICATION_DATA))
    return plain


def _withdraw(client, headers, uuid, body=None):
    return client.post(
        f"/api/v1/notifications/{uuid}/withdraw",
        json={"reason": "resolved"} if body is None else body,
        headers=headers,
    )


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


def _agent_bound_headers(client, auth_headers):
    """Mint an Agent entity + an agent-bound API key via the real RFC-010
    endpoints; return headers authenticating as the agent."""
    agent_resp = client.post(
        "/agents",
        json={"label": "withdraw-agent"},
        headers=auth_headers,
    )
    assert agent_resp.status_code == 201, agent_resp.get_json()
    agent_id = agent_resp.get_json()["agent_id"]

    key_resp = client.post(
        "/api-keys/",
        json={"name": "agent-key", "agent_id": agent_id},
        headers=auth_headers,
    )
    assert key_resp.status_code == 201, key_resp.get_json()
    body = key_resp.get_json()
    raw = body.get("key") or body.get("raw_key") or body.get("api_key")
    assert raw, f"no raw key in creation response: {body}"
    return {"X-API-Key": raw, "Content-Type": "application/json"}, agent_id


class TestWithdraw:
    def test_withdraw_stamps_lifecycle_fields(self, client, auth_headers, notification_uuid):
        response = _withdraw(client, auth_headers, notification_uuid)
        assert response.status_code == 200, response.get_json()
        body = response.get_json()
        assert body["uuid"] == f"core_{notification_uuid}"
        assert body["status"] == "withdrawn"
        assert body["status_reason"] == "resolved"
        assert body["withdrawn_at"]

        # The entity carries exactly the lifecycle stamps; everything
        # else passes through untouched.
        stored = _entities_of_type("Notification")[notification_uuid]
        assert stored["data"]["status"] == "withdrawn"
        assert stored["data"]["status_reason"] == "resolved"
        assert stored["data"]["withdrawn_at"] == body["withdrawn_at"]
        assert stored["data"]["origin"] == "mirrored"
        assert stored["data"]["package"] == "com.whatsapp"
        assert stored["data"]["title"] == "Message from K"

    @pytest.mark.parametrize(
        "reason", ["dismissed", "app_cancelled", "resolved", "expired", "handled"]
    )
    def test_full_reason_vocabulary_accepted(self, client, auth_headers, reason):
        from system.core import get_core

        with get_core() as core:
            uuid_ = core.entity.create("Notification", data=dict(DEFAULT_NOTIFICATION_DATA))
        response = _withdraw(client, auth_headers, uuid_, {"reason": reason})
        assert response.status_code == 200, response.get_json()
        assert response.get_json()["status_reason"] == reason

    def test_missing_reason_400(self, client, auth_headers, notification_uuid):
        response = _withdraw(client, auth_headers, notification_uuid, {})
        assert response.status_code == 400
        assert response.get_json()["error"]["type"] == "ValidationError"
        # Nothing was written.
        stored = _entities_of_type("Notification")[notification_uuid]
        assert stored["data"]["status"] == "active"

    def test_invalid_reason_400(self, client, auth_headers, notification_uuid):
        response = _withdraw(client, auth_headers, notification_uuid, {"reason": "vibes"})
        assert response.status_code == 400
        assert response.get_json()["error"]["type"] == "ValidationError"
        stored = _entities_of_type("Notification")[notification_uuid]
        assert stored["data"]["status"] == "active"

    def test_unknown_uuid_404(self, client, auth_headers):
        response = _withdraw(client, auth_headers, "00000000-0000-0000-0000-000000000000")
        assert response.status_code == 404
        assert response.get_json()["error"]["type"] == "ResourceNotFound"

    def test_non_notification_entity_404(self, client, auth_headers):
        """A uuid that exists but is not a Notification 404s — and the
        error does not say what the entity IS (no per-type existence
        oracle)."""
        from system.core import get_core

        with get_core() as core:
            task_uuid = core.entity.create("Task", data={"description": "not a notification"})
        response = _withdraw(client, auth_headers, task_uuid)
        assert response.status_code == 404
        error = response.get_json()["error"]
        assert error["type"] == "ResourceNotFound"
        assert "Task" not in error["message"]

    def test_already_withdrawn_409(self, client, auth_headers, notification_uuid):
        assert _withdraw(client, auth_headers, notification_uuid).status_code == 200
        second = _withdraw(client, auth_headers, notification_uuid, {"reason": "expired"})
        assert second.status_code == 409
        error = second.get_json()["error"]
        assert error["type"] == "ConflictError"
        assert error["details"]["code"] == "already_withdrawn"

        # Terminal means terminal: the original stamps survive, and no
        # second withdrawal delta landed.
        stored = _entities_of_type("Notification")[notification_uuid]
        assert stored["data"]["status_reason"] == "resolved"
        deltas = [
            d for d in _facts("EntityDelta") if d["data"].get("entity_id") == notification_uuid
        ]
        assert len(deltas) == 1

    def test_prefixed_uuid_accepted(self, client, auth_headers, notification_uuid):
        response = _withdraw(client, auth_headers, f"core_{notification_uuid}")
        assert response.status_code == 200
        assert response.get_json()["uuid"] == f"core_{notification_uuid}"

    def test_legacy_row_without_status_withdraws(self, client, auth_headers):
        """Contract: absent status on legacy rows reads as active."""
        from system.core import get_core

        data = dict(DEFAULT_NOTIFICATION_DATA)
        del data["status"]
        with get_core() as core:
            uuid_ = core.entity.create("Notification", data=data)
        response = _withdraw(client, auth_headers, uuid_)
        assert response.status_code == 200, response.get_json()
        stored = _entities_of_type("Notification")[uuid_]
        assert stored["data"]["status"] == "withdrawn"

    def test_scopes_pass_through_untouched(self, client, auth_headers, notification_uuid):
        """The verb never touches data.scopes — scope edits are
        operator-gated elsewhere."""
        from system.core import get_core

        with get_core() as core:
            entity = core.entity.get_by_id(notification_uuid)
            core.entity.update_data(
                notification_uuid,
                {**entity["data"], "scopes": ["scope-household"]},
            )
            core._conn.commit()
        response = _withdraw(client, auth_headers, notification_uuid)
        assert response.status_code == 200
        stored = _entities_of_type("Notification")[notification_uuid]
        assert stored["data"]["scopes"] == ["scope-household"]
        assert stored["data"]["status"] == "withdrawn"


class TestWithdrawAuth:
    def test_unauthenticated_401(self, client, notification_uuid):
        response = client.post(
            f"/api/v1/notifications/{notification_uuid}/withdraw",
            json={"reason": "resolved"},
        )
        assert response.status_code == 401

    def test_unbound_api_key_403(
        self, client, auth_headers, auth_headers_apikey, notification_uuid
    ):
        response = _withdraw(client, auth_headers_apikey, notification_uuid)
        assert response.status_code == 403
        assert response.get_json()["error"]["type"] == "PermissionDenied"
        stored = _entities_of_type("Notification")[notification_uuid]
        assert stored["data"]["status"] == "active"
        assert _facts("EntityDelta") == []

    def test_agent_bound_key_can_withdraw(self, client, auth_headers, notification_uuid):
        agent_headers, agent_id = _agent_bound_headers(client, auth_headers)
        response = _withdraw(client, agent_headers, notification_uuid)
        assert response.status_code == 200, response.get_json()

        actions = [a for a in _facts("Action") if a["data"]["operation"] == "withdraw_notification"]
        assert len(actions) == 1
        assert actions[0]["data"]["actor"] == agent_id
        assert actions[0]["data"]["actor_type"] == "agent"


class TestWithdrawDelta:
    def test_entitydelta_records_lifecycle_changed_set(
        self, client, auth_headers, notification_uuid
    ):
        response = _withdraw(client, auth_headers, notification_uuid)
        assert response.status_code == 200, response.get_json()
        body = response.get_json()

        deltas = _facts("EntityDelta")
        assert len(deltas) == 1
        delta = deltas[0]["data"]
        assert delta["entity_uuid"] == f"core_{notification_uuid}"
        assert delta["entity_id"] == notification_uuid
        assert delta["entity_type"] == "Notification"
        assert delta["commit"]
        assert delta["parent"]

        changed = delta["ops"]["changed"]
        assert set(changed) == {"status", "status_reason", "withdrawn_at"}
        assert changed["status"] == {"from": "active", "to": "withdrawn"}
        assert changed["status_reason"] == {"from": None, "to": "resolved"}
        assert changed["withdrawn_at"]["to"] == body["withdrawn_at"]

    def test_withdrawal_writes_action_fact(self, client, auth_headers, notification_uuid):
        response = _withdraw(client, auth_headers, notification_uuid)
        assert response.status_code == 200
        actions = [a for a in _facts("Action") if a["data"]["operation"] == "withdraw_notification"]
        assert len(actions) == 1
        action = actions[0]["data"]
        assert action["actor"] == "testuser"
        assert action["actor_type"] == "operator"
        assert action["params"]["notification_uuid"] == (f"core_{notification_uuid}")
        assert action["params"]["reason"] == "resolved"
