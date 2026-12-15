"""Notification participation-surface verb tests (Slice A N2).

POST /api/v1/notifications + PATCH /api/v1/notifications/<uuid> +
POST /api/v1/notifications/<uuid>/retire — direct mints and content
updates on the derived profile (v2 natural key {origin, creator,
source_key}): lane binding, the synthesized-etag no-op rule, terminal
409s (withdrawn rows never resurrect), mirrored rows read-only, the
creator-scoped writer partition (Control owns trigger-minted rows), and
the retire verb's withdraw semantics under its own audit operation.
"""

import json

import pytest


def _mint_body(source_key="task-1:start", **extra):
    body = {
        "source_key": source_key,
        "title": "Task due: Water the garden",
        "text": "Water the garden — 09:00",
        "open_path": "/apps/tada/tasks/task-1",
    }
    body.update(extra)
    return body


def _mint(client, headers, body):
    return client.post("/api/v1/notifications", json=body, headers=headers)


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


def _deltas_for(plain_uuid):
    return [d for d in _facts("EntityDelta") if d["data"].get("entity_id") == plain_uuid]


def _agent_bound_headers(client, auth_headers, label="tool-agent"):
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
    return {"X-API-Key": raw, "Content-Type": "application/json"}, agent_id


def _enrolled_headers(client, auth_headers, app_name="tada"):
    from tests.test_enroll_app_local import _enroll_approve_claim

    claimed = _enroll_approve_claim(client, auth_headers, app_name, ["mg_api"])
    return {"X-API-Key": claimed["api_key"], "Content-Type": "application/json"}


@pytest.fixture(autouse=True)
def _isolated_rate_limiter():
    from api import enrollments as enrollments_service

    enrollments_service.reset_rate_limiter()
    yield
    enrollments_service.reset_rate_limiter()


@pytest.fixture
def derived_uuid(client, auth_headers):
    response = _mint(client, auth_headers, _mint_body(creator="testuser"))
    assert response.status_code == 201, response.get_json()
    return response.get_json()["uuid"].replace("core_", "", 1)


@pytest.fixture
def mirrored_uuid():
    from system.core import get_core

    with get_core() as core:
        plain = core.entity.create(
            "Notification",
            data={
                "origin": "mirrored",
                "device_id": "device-1",
                "package": "com.whatsapp",
                "notification_id": 42,
                "notification_tag": "",
                "title": "Message from K",
                "text": "ping",
                "status": "active",
            },
        )
    return plain


@pytest.fixture
def target_uuid():
    from system.core import get_core

    with get_core() as core:
        return core.entity.create(
            "Task",
            data={"source_id": "task-1", "title": "Water the garden"},
        )


# ============================================================================
# 1. Direct mint: create + natural-key idempotency
# ============================================================================


class TestNotificationCreate:
    def test_mint_stamps_derived_profile(self, client, auth_headers, target_uuid):
        response = _mint(
            client,
            auth_headers,
            _mint_body(target_uuid=f"core_{target_uuid}"),
        )
        assert response.status_code == 201, response.get_json()
        body = response.get_json()
        assert body["creator"] == "testuser"  # operator default = self
        assert body["status"] == "active"

        stored = _entities_of_type("Notification")[body["uuid"].replace("core_", "", 1)]
        data = stored["data"]
        # Natural key, all halves non-null (upsert contract).
        assert data["origin"] == "derived"
        assert data["creator"] == "testuser"
        assert data["source_key"] == "task-1:start"
        assert data["status"] == "active"
        assert data["content_state"] == "full"
        assert data["last_observation_kind"] == "mint"
        assert data["posted_at"]
        assert data["etag"]
        assert data["target_uuid"] == target_uuid
        assert data["open_path"] == "/apps/tada/tasks/task-1"

        # Creates carry no EntityDelta (provider_runtime precedent).
        assert _deltas_for(stored["uuid"]) == []
        actions = [a for a in _facts("Action") if a["data"]["operation"] == "create_notification"]
        assert len(actions) == 1
        assert actions[0]["data"]["actor_type"] == "operator"

    def test_converged_remint_noops(self, client, auth_headers):
        body = _mint_body()
        assert _mint(client, auth_headers, body).status_code == 201
        second = _mint(client, auth_headers, dict(body))
        assert second.status_code == 200
        assert second.get_json()["idempotent"] is True
        notifications = _entities_of_type("Notification")
        assert len(notifications) == 1
        plain = next(iter(notifications))
        assert _deltas_for(plain) == []
        actions = [a for a in _facts("Action") if a["data"]["operation"] == "create_notification"]
        assert len(actions) == 1

    def test_changed_remint_merges_with_delta(self, client, auth_headers):
        body = _mint_body()
        first = _mint(client, auth_headers, body)
        plain = first.get_json()["uuid"].replace("core_", "", 1)
        changed = _mint_body(text="Water the garden — moved to 10:00")
        second = _mint(client, auth_headers, changed)
        assert second.status_code == 200
        assert second.get_json()["idempotent"] is False

        deltas = _deltas_for(plain)
        assert len(deltas) == 1
        changed_ops = deltas[0]["data"]["ops"]["changed"]
        assert "text" in changed_ops
        assert "etag" in changed_ops
        assert "last_observed_at" in changed_ops
        # last_observation_kind was already "mint" from the create —
        # converged fields never enter the diff.
        stored = _entities_of_type("Notification")[plain]
        assert stored["data"]["last_observation_kind"] == "mint"
        assert deltas[0]["metadata"]["source"] == "notifications_api"

    def test_mint_onto_withdrawn_row_409(self, client, auth_headers, derived_uuid):
        assert (
            client.post(
                f"/api/v1/notifications/{derived_uuid}/withdraw",
                json={"reason": "resolved"},
                headers=auth_headers,
            ).status_code
            == 200
        )
        response = _mint(client, auth_headers, _mint_body())
        assert response.status_code == 409
        details = response.get_json()["error"]["details"]
        assert details["code"] == "already_withdrawn"

    def test_unknown_target_400(self, client, auth_headers):
        response = _mint(
            client,
            auth_headers,
            _mint_body(target_uuid="core_00000000-0000-0000-0000-000000000000"),
        )
        assert response.status_code == 400
        details = response.get_json()["error"]["details"]
        assert details["code"] == "unknown_target"

    def test_missing_title_400(self, client, auth_headers):
        response = _mint(client, auth_headers, {"source_key": "x:1"})
        assert response.status_code == 400


# ============================================================================
# 2. Lanes (memo §8)
# ============================================================================


class TestNotificationLanes:
    def test_unbound_api_key_403(self, client, auth_headers, auth_headers_apikey):
        response = _mint(client, auth_headers_apikey, _mint_body())
        assert response.status_code == 403
        details = response.get_json()["error"]["details"]
        assert details["code"] == "lane_unbound_key"

    def test_agent_bound_creator_is_label(self, client, auth_headers):
        headers, _ = _agent_bound_headers(client, auth_headers, label="artie")
        response = _mint(client, headers, _mint_body())
        assert response.status_code == 201
        assert response.get_json()["creator"] == "artie"

    def test_enrolled_creator_is_enrollment_name(self, client, auth_headers):
        headers = _enrolled_headers(client, auth_headers, app_name="tada")
        response = _mint(client, headers, _mint_body())
        assert response.status_code == 201
        assert response.get_json()["creator"] == "tada"

    def test_key_lane_cannot_choose_creator(self, client, auth_headers):
        headers, _ = _agent_bound_headers(client, auth_headers)
        response = _mint(client, headers, _mint_body(creator="someone-else"))
        assert response.status_code == 403
        details = response.get_json()["error"]["details"]
        assert details["code"] == "lane_creator_binding"

    def test_operator_explicit_creator(self, client, auth_headers):
        response = _mint(client, auth_headers, _mint_body(creator="control"))
        assert response.status_code == 201
        assert response.get_json()["creator"] == "control"

    def test_control_agent_binds_control_lane(self, client, auth_headers):
        headers, _ = _agent_bound_headers(client, auth_headers, label="control")
        response = _mint(client, headers, _mint_body(source_key="task-1:slot"))
        assert response.status_code == 201
        assert response.get_json()["creator"] == "control"


# ============================================================================
# 3. Update: creator-scoped upsert-merge
# ============================================================================


class TestNotificationUpdate:
    def test_update_merges_and_stamps(self, client, auth_headers, derived_uuid):
        response = client.patch(
            f"/api/v1/notifications/{derived_uuid}",
            json={"text": "moved — new rendering"},
            headers=auth_headers,
        )
        assert response.status_code == 200, response.get_json()
        stored = _entities_of_type("Notification")[derived_uuid]
        assert stored["data"]["text"] == "moved — new rendering"
        assert stored["data"]["last_observation_kind"] == "mint"
        deltas = _deltas_for(derived_uuid)
        assert len(deltas) == 1
        assert deltas[0]["metadata"]["lane"] == "operator"

    def test_explicit_null_clears(self, client, auth_headers, derived_uuid):
        ok = client.patch(
            f"/api/v1/notifications/{derived_uuid}",
            json={"open_path": None},
            headers=auth_headers,
        )
        assert ok.status_code == 200
        stored = _entities_of_type("Notification")[derived_uuid]
        assert stored["data"]["open_path"] is None

    def test_converged_update_noops_without_stamps(self, client, auth_headers, derived_uuid):
        first = client.patch(
            f"/api/v1/notifications/{derived_uuid}",
            json={"priority": "high"},
            headers=auth_headers,
        )
        assert first.status_code == 200
        stored_after_first = _entities_of_type("Notification")[derived_uuid]
        stamp_after_first = stored_after_first["data"]["last_observed_at"]
        second = client.patch(
            f"/api/v1/notifications/{derived_uuid}",
            json={"priority": "high"},
            headers=auth_headers,
        )
        assert second.status_code == 200
        assert second.get_json()["idempotent"] is True
        stored_after_second = _entities_of_type("Notification")[derived_uuid]
        assert stored_after_second["data"]["last_observed_at"] == stamp_after_first
        assert len(_deltas_for(derived_uuid)) == 1

    def test_other_creator_403(self, client, auth_headers, derived_uuid):
        headers, _ = _agent_bound_headers(client, auth_headers, label="intruder")
        response = client.patch(
            f"/api/v1/notifications/{derived_uuid}",
            json={"text": "hijacked"},
            headers=headers,
        )
        assert response.status_code == 403
        details = response.get_json()["error"]["details"]
        assert details["code"] == "writer_partition_creator"

    def test_control_row_updates_by_control_lane(self, client, auth_headers):
        mint = _mint(client, auth_headers, _mint_body(creator="control", source_key="t1|slot"))
        plain = mint.get_json()["uuid"].replace("core_", "", 1)
        headers, _ = _agent_bound_headers(client, auth_headers, label="control")
        response = client.patch(
            f"/api/v1/notifications/{plain}",
            json={"text": "re-rendered by control"},
            headers=headers,
        )
        assert response.status_code == 200, response.get_json()

    def test_control_row_refused_for_other_creator(self, client, auth_headers):
        mint = _mint(client, auth_headers, _mint_body(creator="control", source_key="t2|slot"))
        plain = mint.get_json()["uuid"].replace("core_", "", 1)
        headers, _ = _agent_bound_headers(client, auth_headers, label="intruder")
        response = client.patch(
            f"/api/v1/notifications/{plain}",
            json={"text": "hijack"},
            headers=headers,
        )
        assert response.status_code == 403

    def test_mirrored_row_read_only(self, client, auth_headers, mirrored_uuid):
        response = client.patch(
            f"/api/v1/notifications/{mirrored_uuid}",
            json={"text": "rewrite"},
            headers=auth_headers,
        )
        assert response.status_code == 409
        details = response.get_json()["error"]["details"]
        assert details["code"] == "mirrored_read_only"

    def test_withdrawn_row_409(self, client, auth_headers, derived_uuid):
        assert (
            client.post(
                f"/api/v1/notifications/{derived_uuid}/withdraw",
                json={"reason": "expired"},
                headers=auth_headers,
            ).status_code
            == 200
        )
        response = client.patch(
            f"/api/v1/notifications/{derived_uuid}",
            json={"text": "x"},
            headers=auth_headers,
        )
        assert response.status_code == 409
        details = response.get_json()["error"]["details"]
        assert details["code"] == "already_withdrawn"

    def test_unknown_uuid_404(self, client, auth_headers):
        response = client.patch(
            "/api/v1/notifications/00000000-0000-0000-0000-000000000000",
            json={"text": "x"},
            headers=auth_headers,
        )
        assert response.status_code == 404

    def test_non_notification_404_no_type_oracle(self, client, auth_headers, target_uuid):
        response = client.patch(
            f"/api/v1/notifications/{target_uuid}", json={"text": "x"}, headers=auth_headers
        )
        assert response.status_code == 404
        assert "Task" not in response.get_json()["error"]["message"]


# ============================================================================
# 4. Retire: the withdraw semantics under its own operation stamp
# ============================================================================


class TestNotificationRetire:
    def test_retire_stamps_terminal_state(self, client, auth_headers, derived_uuid):
        response = client.post(
            f"/api/v1/notifications/{derived_uuid}/retire",
            json={"reason": "superseded"},
            headers=auth_headers,
        )
        assert response.status_code == 200, response.get_json()
        body = response.get_json()
        assert body["status"] == "withdrawn"
        assert body["status_reason"] == "superseded"
        stored = _entities_of_type("Notification")[derived_uuid]
        assert stored["data"]["status"] == "withdrawn"

        deltas = _deltas_for(derived_uuid)
        assert len(deltas) == 1
        assert set(deltas[0]["data"]["ops"]["changed"]) == {
            "status",
            "status_reason",
            "withdrawn_at",
        }
        assert deltas[0]["metadata"]["source"] == "notifications_api"
        assert deltas[0]["metadata"]["lane"] == "operator"

        actions = [a for a in _facts("Action") if a["data"]["operation"] == "retire_notification"]
        assert len(actions) == 1

    def test_reretire_409(self, client, auth_headers, derived_uuid):
        assert (
            client.post(
                f"/api/v1/notifications/{derived_uuid}/retire",
                json={"reason": "resolved"},
                headers=auth_headers,
            ).status_code
            == 200
        )
        second = client.post(
            f"/api/v1/notifications/{derived_uuid}/retire",
            json={"reason": "expired"},
            headers=auth_headers,
        )
        assert second.status_code == 409
        details = second.get_json()["error"]["details"]
        assert details["code"] == "already_withdrawn"

    def test_withdraw_reason_superseded_accepted(self, client, auth_headers, derived_uuid):
        """The v2 vocabulary: superseded rides the landed withdraw verb
        too (Control's reschedule retraction)."""
        response = client.post(
            f"/api/v1/notifications/{derived_uuid}/withdraw",
            json={"reason": "superseded"},
            headers=auth_headers,
        )
        assert response.status_code == 200
        stored = _entities_of_type("Notification")[derived_uuid]
        assert stored["data"]["status_reason"] == "superseded"
        # Landed metadata byte-shape preserved on the withdraw path.
        assert _deltas_for(derived_uuid)[0]["metadata"] == {"source": "notifications_api"}

    def test_control_lane_can_retire_control_row(self, client, auth_headers):
        mint = _mint(client, auth_headers, _mint_body(creator="control", source_key="t3|slot"))
        plain = mint.get_json()["uuid"].replace("core_", "", 1)
        headers, _ = _agent_bound_headers(client, auth_headers, label="control")
        response = client.post(
            f"/api/v1/notifications/{plain}/retire",
            json={"reason": "superseded"},
            headers=headers,
        )
        assert response.status_code == 200
        deltas = _deltas_for(plain)
        assert deltas[0]["metadata"]["lane"] == "control"

    def test_unauthenticated_401(self, client, derived_uuid):
        response = client.post(
            f"/api/v1/notifications/{derived_uuid}/retire",
            json={"reason": "resolved"},
        )
        assert response.status_code == 401
