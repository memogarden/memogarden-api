"""Trigger verb family tests (Slice A N2 — unified notification layer).

POST /api/v1/triggers + PATCH /api/v1/triggers/<uuid> +
POST /api/v1/triggers/<uuid>/cancel — the participation surface (memo
§8): creator-binding lanes, fail-closed syntax validation (reserved
vocabulary refused with distinct codes), natural-key idempotency
(converged re-creates no-op silently), the writer partition (creators
own intent; the control lane owns evaluation state), terminal-state
409s, and provider_runtime-shaped deltas with lane-stamped metadata.
"""

import json

import pytest


def _condition(kind="target_field", field="start_at", **extra):
    if kind == "absolute":
        at_time = {"kind": "absolute", "at": "2026-12-20T09:00:00Z"}
    elif kind == "recurrence_slot":
        at_time = {
            "kind": "recurrence_slot",
            "anchor_field": "start_at",
            "rrule_ref": "recurrence_of",
        }
    else:
        at_time = {"kind": "target_field", "field": field}
    cond = {"kind": "at_time", "at_time": at_time}
    cond.update(extra)
    return cond


def _action(title="Task due: {target.title}", verb="notify.create", args_extra=None, **extra):
    args = {"title": title}
    if args_extra:
        args.update(args_extra)
    action = {"verb": verb, "args": args}
    action.update(extra)
    return action


def _trigger_body(source_key="task-1:start", target=None, **extra):
    body = {
        "source_key": source_key,
        "condition": _condition(),
        "action": _action(),
    }
    if target is not None:
        body["target_uuid"] = target
    body.update(extra)
    return body


def _create_trigger(client, headers, body):
    return client.post("/api/v1/triggers", json=body, headers=headers)


@pytest.fixture
def target_uuid():
    from system.core import get_core

    with get_core() as core:
        plain = core.entity.create(
            "Task",
            data={
                "source_id": "task-1",
                "title": "Water the garden",
                "status": "confirmed",
                "start_at": "2026-12-20T09:00:00Z",
                "notify": True,
            },
        )
    return plain


@pytest.fixture
def recurrence_target_uuid():
    """A template task carrying recurrence_of → a live Recurrence."""
    from system.core import get_core

    with get_core() as core:
        rec = core.entity.create(
            "Recurrence",
            data={
                "source_id": "series-1",
                "title": "Water the garden (series)",
                "rrule": "FREQ=DAILY",
                "start_at": "2026-12-20T09:00:00Z",
            },
        )
        task = core.entity.create(
            "Task",
            data={
                "source_id": "series-task-1",
                "title": "Water the garden",
                "status": "confirmed",
                "start_at": "2026-12-20T09:00:00Z",
                "notify": True,
                "recurrence_of": rec,
            },
        )
    return task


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
    """Mint an Agent entity + an agent-bound API key (RFC-010)."""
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


def _control_headers(client, auth_headers):
    """An Agent labeled 'control' — the reserved evaluation principal."""
    return _agent_bound_headers(client, auth_headers, label="control")


def _enrolled_headers(client, auth_headers, app_name="tada"):
    """A real client_app enrollment: creator binds to the enrollment
    name (data.app_id on the minted Agent)."""
    from tests.test_enroll_app_local import _enroll_approve_claim

    claimed = _enroll_approve_claim(client, auth_headers, app_name, ["mg_api"])
    return {"X-API-Key": claimed["api_key"], "Content-Type": "application/json"}


@pytest.fixture(autouse=True)
def _isolated_rate_limiter():
    """The enrollment intake limiter is module-level state — clear it
    around every test (test_drain.py's recipe)."""
    from api import enrollments as enrollments_service

    enrollments_service.reset_rate_limiter()
    yield
    enrollments_service.reset_rate_limiter()


# ============================================================================
# 1. Create: natural-key upsert + idempotency
# ============================================================================


class TestTriggerCreate:
    def test_create_mints_armed_trigger(self, client, auth_headers, target_uuid):
        response = _create_trigger(
            client, auth_headers, _trigger_body(target=f"core_{target_uuid}")
        )
        assert response.status_code == 201, response.get_json()
        body = response.get_json()
        assert body["creator"] == "testuser"
        assert body["source_key"] == "task-1:start"
        assert body["status"] == "armed"
        assert body["created"] is True

        stored = _entities_of_type("Trigger")[body["uuid"].replace("core_", "", 1)]
        data = stored["data"]
        assert data["creator"] == "testuser"
        assert data["source_key"] == "task-1:start"
        assert data["target_uuid"] == target_uuid
        assert data["status"] == "armed"
        assert data["status_reason"] is None
        assert data["condition"]["kind"] == "at_time"
        assert data["action"]["verb"] == "notify.create"
        assert data["action"]["args"]["title"] == "Task due: {target.title}"
        assert data["mode"] == "once"

        # Creates carry no EntityDelta (provider_runtime precedent).
        assert _deltas_for(stored["uuid"]) == []
        # But the audit Action fact lands.
        actions = [a for a in _facts("Action") if a["data"]["operation"] == "create_trigger"]
        assert len(actions) == 1
        assert actions[0]["data"]["actor"] == "testuser"
        assert actions[0]["data"]["actor_type"] == "operator"

    def test_converged_recreate_noops_silently(self, client, auth_headers, target_uuid):
        body = _trigger_body(target=f"core_{target_uuid}")
        first = _create_trigger(client, auth_headers, body)
        assert first.status_code == 201
        second = _create_trigger(client, auth_headers, dict(body))
        assert second.status_code == 200, second.get_json()
        assert second.get_json()["idempotent"] is True

        triggers = _entities_of_type("Trigger")
        assert len(triggers) == 1
        assert _deltas_for(next(iter(triggers))) == []
        actions = [a for a in _facts("Action") if a["data"]["operation"] == "create_trigger"]
        assert len(actions) == 1  # no second audit fact

    def test_converged_recreate_on_fired_row_noops(self, client, auth_headers, target_uuid):
        """A re-sync must never re-fire a fired one-shot: converged
        duplicates no-op whatever the row's status."""
        from system.core import get_core

        body = _trigger_body(target=f"core_{target_uuid}")
        first = _create_trigger(client, auth_headers, body)
        plain = first.get_json()["uuid"].replace("core_", "", 1)
        with get_core() as core:
            entity = core.entity.get_by_id(plain)
            core.entity.update_data(plain, {**entity["data"], "status": "fired"})
            core._conn.commit()
        second = _create_trigger(client, auth_headers, dict(body))
        assert second.status_code == 200
        assert second.get_json()["idempotent"] is True
        stored = _entities_of_type("Trigger")[plain]
        assert stored["data"]["status"] == "fired"  # untouched

    def test_changed_payload_merges_and_rearms(self, client, auth_headers, target_uuid):
        body = _trigger_body(target=f"core_{target_uuid}")
        first = _create_trigger(client, auth_headers, body)
        plain = first.get_json()["uuid"].replace("core_", "", 1)

        from system.core import get_core

        with get_core() as core:
            entity = core.entity.get_by_id(plain)
            core.entity.update_data(plain, {**entity["data"], "status": "fired"})
            core._conn.commit()

        changed = _trigger_body(
            target=f"core_{target_uuid}",
            condition=_condition(kind="absolute"),
        )
        second = _create_trigger(client, auth_headers, changed)
        assert second.status_code == 200, second.get_json()
        assert second.get_json()["idempotent"] is False
        stored = _entities_of_type("Trigger")[plain]
        # Merged + re-armed (fresh evaluation).
        assert stored["data"]["condition"]["at_time"]["kind"] == "absolute"
        assert stored["data"]["status"] == "armed"
        assert stored["data"]["status_reason"] is None

        deltas = _deltas_for(plain)
        assert len(deltas) == 1
        changed_ops = deltas[0]["data"]["ops"]["changed"]
        assert changed_ops["condition"]["to"]["at_time"]["kind"] == "absolute"
        assert changed_ops["status"] == {"from": "fired", "to": "armed"}
        assert deltas[0]["metadata"]["source"] == "notifications_api"
        assert deltas[0]["metadata"]["lane"] == "operator"


# ============================================================================
# 2. Syntax validation: fail-closed, distinct reserved codes
# ============================================================================


class TestTriggerSyntax:
    def test_unknown_condition_kind_400(self, client, auth_headers, target_uuid):
        body = _trigger_body(
            target=f"core_{target_uuid}",
            condition={"kind": "on_tick", "every": "5m"},
        )
        response = _create_trigger(client, auth_headers, body)
        assert response.status_code == 400
        details = response.get_json()["error"]["details"]
        assert details["code"] == "unknown_condition_kind"

    def test_on_fact_shape_valid_then_reserved(self, client, auth_headers, target_uuid):
        """v0.2: on_fact is shape-VALIDATED first (a well-formed pin is
        refused with reserved_on_fact, not a shape error); a malformed
        shape gets the shape refusal."""
        well_formed = _trigger_body(
            target=f"core_{target_uuid}",
            source_key="watch:note",
            condition={
                "kind": "on_fact",
                "event": "superseded",
                "id": "soil_11111111-1111-1111-1111-111111111111",
            },
            action=_action(title="A watched note died"),
        )
        response = _create_trigger(client, auth_headers, well_formed)
        assert response.status_code == 400
        details = response.get_json()["error"]["details"]
        assert details["code"] == "reserved_on_fact"

        malformed = _trigger_body(
            target=f"core_{target_uuid}",
            source_key="watch:note-bad",
            condition={"kind": "on_fact"},  # no event, no selectors
            action=_action(title="x"),
        )
        response = _create_trigger(client, auth_headers, malformed)
        assert response.status_code == 400
        details = response.get_json()["error"]["details"]
        assert details["code"] == "invalid_event_condition"

    def test_on_entity_reserved_400(self, client, auth_headers, target_uuid):
        body = _trigger_body(
            target=f"core_{target_uuid}",
            source_key="watch:entity",
            condition={
                "kind": "on_entity",
                "event": "modified",
                "type": "Task",
                "match": {"status": "confirmed"},
            },
            action=_action(title="A task changed"),
        )
        response = _create_trigger(client, auth_headers, body)
        assert response.status_code == 400
        details = response.get_json()["error"]["details"]
        assert details["code"] == "reserved_on_entity"

    def test_on_entity_bad_event_400(self, client, auth_headers, target_uuid):
        body = _trigger_body(
            target=f"core_{target_uuid}",
            source_key="watch:entity-bad",
            condition={"kind": "on_entity", "event": "exploded"},
            action=_action(title="x"),
        )
        response = _create_trigger(client, auth_headers, body)
        assert response.status_code == 400
        details = response.get_json()["error"]["details"]
        assert details["code"] == "invalid_event_condition"

    def test_on_relation_reserved_400(self, client, auth_headers, target_uuid):
        body = _trigger_body(
            target=f"core_{target_uuid}",
            source_key="watch:relation",
            condition={
                "kind": "on_relation",
                "event": "created",
                "relation_type": "originated_from",
                "subject": {"type": "Transaction"},
            },
            action=_action(title="A relation appeared"),
        )
        response = _create_trigger(client, auth_headers, body)
        assert response.status_code == 400
        details = response.get_json()["error"]["details"]
        assert details["code"] == "reserved_on_relation"

    def test_on_relation_requires_constraint(self, client, auth_headers, target_uuid):
        body = _trigger_body(
            target=f"core_{target_uuid}",
            source_key="watch:relation-bad",
            condition={"kind": "on_relation", "event": "created"},
            action=_action(title="x"),
        )
        response = _create_trigger(client, auth_headers, body)
        assert response.status_code == 400
        details = response.get_json()["error"]["details"]
        assert details["code"] == "invalid_event_condition"

    def test_digest_on_miss_reserved_400(self, client, auth_headers, target_uuid):
        body = _trigger_body(target=f"core_{target_uuid}", condition=_condition(on_miss="digest"))
        response = _create_trigger(client, auth_headers, body)
        assert response.status_code == 400
        details = response.get_json()["error"]["details"]
        assert details["code"] == "reserved_on_miss"

    def test_catch_up_on_miss_accepted(self, client, auth_headers, target_uuid):
        body = _trigger_body(target=f"core_{target_uuid}", condition=_condition(on_miss="catch_up"))
        assert _create_trigger(client, auth_headers, body).status_code == 201

    def test_unknown_verb_400(self, client, auth_headers, target_uuid):
        """v0.2: unknown dotted verb → unknown_verb (checked against the
        /mg verb registry)."""
        body = _trigger_body(
            target=f"core_{target_uuid}",
            action=_action(verb="horoscope.draw"),
        )
        response = _create_trigger(client, auth_headers, body)
        assert response.status_code == 400
        details = response.get_json()["error"]["details"]
        assert details["code"] == "unknown_verb"

    def test_known_but_not_allowlisted_verb_400(self, client, auth_headers, target_uuid):
        """v0.2: a verb the /mg registry KNOWS but that isn't on the v1
        execution allowlist → verb_not_executable."""
        body = _trigger_body(
            target=f"core_{target_uuid}",
            action={"verb": "edit", "args": {"set": {"title": "x"}}},
        )
        response = _create_trigger(client, auth_headers, body)
        assert response.status_code == 400
        details = response.get_json()["error"]["details"]
        assert details["code"] == "verb_not_executable"

    def test_v01_kind_shape_retired_400(self, client, auth_headers, target_uuid):
        """The v0.1 kind shape is RETIRED: no verb → unknown_verb; a
        verb + junk extra field → unknown_action_field."""
        body = _trigger_body(
            target=f"core_{target_uuid}",
            action={"kind": "notify", "title": "old shape"},
        )
        response = _create_trigger(client, auth_headers, body)
        assert response.status_code == 400
        details = response.get_json()["error"]["details"]
        assert details["code"] == "unknown_verb"

        junk = _trigger_body(
            target=f"core_{target_uuid}",
            action={"verb": "notify.create", "args": {"title": "x"}, "kind": "notify"},
        )
        response = _create_trigger(client, auth_headers, junk)
        assert response.status_code == 400
        details = response.get_json()["error"]["details"]
        assert details["code"] == "unknown_action_field"

    def test_args_missing_title_400(self, client, auth_headers, target_uuid):
        body = _trigger_body(
            target=f"core_{target_uuid}",
            action={"verb": "notify.create", "args": {"body": "no title"}},
        )
        assert _create_trigger(client, auth_headers, body).status_code == 400

    def test_args_target_override_accepted(self, client, auth_headers, target_uuid):
        """v0.2: args.target_uuid override names the effective referent
        (existence-checked like the trigger's own target)."""
        body = _trigger_body(
            target=f"core_{target_uuid}",
            action=_action(args_extra={"target_uuid": f"core_{target_uuid}"}),
        )
        assert _create_trigger(client, auth_headers, body).status_code == 201

    def test_args_target_override_unknown_400(self, client, auth_headers, target_uuid):
        body = _trigger_body(
            target=f"core_{target_uuid}",
            action=_action(args_extra={"target_uuid": "core_00000000-0000-0000-0000-000000000000"}),
        )
        response = _create_trigger(client, auth_headers, body)
        assert response.status_code == 400
        details = response.get_json()["error"]["details"]
        assert details["code"] == "unknown_target"

    def test_mode_default_and_enum(self, client, auth_headers, target_uuid):
        """v0.2: mode defaults to once; every accepted; junk refused."""
        default_body = _trigger_body(target=f"core_{target_uuid}", source_key="m1:start")
        response = _create_trigger(client, auth_headers, default_body)
        assert response.status_code == 201
        plain = response.get_json()["uuid"].replace("core_", "", 1)
        assert _entities_of_type("Trigger")[plain]["data"]["mode"] == "once"

        every_body = _trigger_body(
            target=f"core_{target_uuid}", source_key="m2:start", mode="every"
        )
        response = _create_trigger(client, auth_headers, every_body)
        assert response.status_code == 201
        plain = response.get_json()["uuid"].replace("core_", "", 1)
        assert _entities_of_type("Trigger")[plain]["data"]["mode"] == "every"

        junk = _trigger_body(target=f"core_{target_uuid}", source_key="m3:start", mode="sometimes")
        assert _create_trigger(client, auth_headers, junk).status_code == 400

    def test_naive_absolute_datetime_400(self, client, auth_headers, target_uuid):
        body = _trigger_body(
            target=f"core_{target_uuid}",
            condition=_condition(kind="absolute"),
        )
        body["condition"]["at_time"]["at"] = "2026-12-20T09:00:00"
        response = _create_trigger(client, auth_headers, body)
        assert response.status_code == 400

    def test_unknown_substitution_slot_400(self, client, auth_headers, target_uuid):
        body = _trigger_body(
            target=f"core_{target_uuid}",
            action=_action(title="Hey {user.name}"),
        )
        response = _create_trigger(client, auth_headers, body)
        assert response.status_code == 400

    def test_bad_field_name_charset_400(self, client, auth_headers, target_uuid):
        body = _trigger_body(
            target=f"core_{target_uuid}",
            condition=_condition(field="start at!"),
        )
        response = _create_trigger(client, auth_headers, body)
        assert response.status_code == 400

    def test_target_field_requires_target(self, client, auth_headers):
        body = _trigger_body(condition=_condition(kind="target_field"))
        response = _create_trigger(client, auth_headers, body)
        assert response.status_code == 400
        details = response.get_json()["error"]["details"]
        assert details["code"] == "target_required"

    def test_unknown_target_400(self, client, auth_headers):
        body = _trigger_body(target="core_00000000-0000-0000-0000-000000000000")
        response = _create_trigger(client, auth_headers, body)
        assert response.status_code == 400
        details = response.get_json()["error"]["details"]
        assert details["code"] == "unknown_target"

    def test_recurrence_rule_must_resolve(self, client, auth_headers, recurrence_target_uuid):
        body = _trigger_body(
            source_key="series-1:slot",
            target=f"core_{recurrence_target_uuid}",
            condition=_condition(kind="recurrence_slot"),
        )
        assert _create_trigger(client, auth_headers, body).status_code == 201

    def test_recurrence_rule_unresolvable_400(self, client, auth_headers, target_uuid):
        body = _trigger_body(
            target=f"core_{target_uuid}",
            condition=_condition(kind="recurrence_slot"),
        )
        response = _create_trigger(client, auth_headers, body)
        assert response.status_code == 400
        details = response.get_json()["error"]["details"]
        assert details["code"] == "rrule_unresolvable"

    def test_recurrence_target_is_its_own_rule(self, client, auth_headers):
        """Slice B survey gap: a Recurrence-typed target IS the series
        rule (the Recurrence schema: "a rule + anchor" — tada series
        templates are the first conformers). The rrule_ref indirection
        is meaningless there: no resolution is demanded, the anchor
        check still applies, and slots derive from the target's own
        rrule (the control evaluator mirrors this)."""
        from system.core import get_core

        with get_core() as core:
            rec = core.entity.create(
                "Recurrence",
                data={
                    "source_id": "series-self",
                    "title": "Water the garden (series)",
                    "rrule": "FREQ=DAILY",
                    "start_at": "2026-12-20T09:00:00Z",
                },
            )
        body = _trigger_body(
            source_key="series-self:slot",
            target=f"core_{rec}",
            condition=_condition(kind="recurrence_slot"),
        )
        response = _create_trigger(client, auth_headers, body)
        assert response.status_code == 201, response.get_json()

    def test_recurrence_target_bad_anchor_still_400(self, client, auth_headers):
        """The Recurrence-target exemption covers ONLY the rule
        indirection — a malformed anchor datetime is still refused."""
        from system.core import get_core

        with get_core() as core:
            rec = core.entity.create(
                "Recurrence",
                data={
                    "source_id": "series-bad-anchor",
                    "title": "Broken anchor",
                    "rrule": "FREQ=DAILY",
                    "start_at": "not-a-datetime",
                },
            )
        body = _trigger_body(
            source_key="series-bad:slot",
            target=f"core_{rec}",
            condition=_condition(kind="recurrence_slot"),
        )
        response = _create_trigger(client, auth_headers, body)
        assert response.status_code == 400

    def test_absolute_without_target_legal(self, client, auth_headers):
        body = _trigger_body(
            source_key="pack:at",
            condition=_condition(kind="absolute"),
            action=_action(title="Pack for the trip"),
        )
        response = _create_trigger(client, auth_headers, body)
        assert response.status_code == 201, response.get_json()
        body_uuid = response.get_json()["uuid"].replace("core_", "", 1)
        assert _entities_of_type("Trigger")[body_uuid]["data"]["target_uuid"] is None


# ============================================================================
# 3. Creator-binding lanes (memo §8)
# ============================================================================


class TestTriggerLanes:
    def test_unbound_api_key_403(self, client, auth_headers, auth_headers_apikey, target_uuid):
        response = _create_trigger(
            client, auth_headers_apikey, _trigger_body(target=f"core_{target_uuid}")
        )
        assert response.status_code == 403
        details = response.get_json()["error"]["details"]
        assert details["code"] == "lane_unbound_key"

    def test_agent_bound_key_creator_is_label(self, client, auth_headers, target_uuid):
        headers, _ = _agent_bound_headers(client, auth_headers, label="trembla")
        response = _create_trigger(client, headers, _trigger_body(target=f"core_{target_uuid}"))
        assert response.status_code == 201, response.get_json()
        assert response.get_json()["creator"] == "trembla"

    def test_enrolled_key_creator_is_enrollment_name(self, client, auth_headers, target_uuid):
        headers = _enrolled_headers(client, auth_headers, app_name="tada")
        response = _create_trigger(client, headers, _trigger_body(target=f"core_{target_uuid}"))
        assert response.status_code == 201, response.get_json()
        assert response.get_json()["creator"] == "tada"

    def test_key_lane_cannot_choose_creator(self, client, auth_headers, target_uuid):
        headers, _ = _agent_bound_headers(client, auth_headers)
        body = _trigger_body(target=f"core_{target_uuid}", creator="someone-else")
        response = _create_trigger(client, headers, body)
        assert response.status_code == 403
        details = response.get_json()["error"]["details"]
        assert details["code"] == "lane_creator_binding"

    def test_operator_explicit_creator(self, client, auth_headers, target_uuid):
        body = _trigger_body(target=f"core_{target_uuid}", creator="billy")
        response = _create_trigger(client, auth_headers, body)
        assert response.status_code == 201
        assert response.get_json()["creator"] == "billy"

    def test_control_agent_binds_control_lane(self, client, auth_headers, target_uuid):
        headers, _ = _control_headers(client, auth_headers)
        response = _create_trigger(client, headers, _trigger_body(target=f"core_{target_uuid}"))
        assert response.status_code == 201
        assert response.get_json()["creator"] == "control"

    def test_session_lane_binds_referer_slug(self, flask_app, auth_headers):
        """Unit-level binding (the HTTP cookie lane is drain-session
        territory): the creator is the /apps/<slug>/ Referer slug; a
        missing Referer fails closed; a cross-host Referer fails."""
        from flask import g

        from api.notification_lanes import resolve_creator
        from system.exceptions import PermissionDenied

        class _FakeCore:  # resolve_creator needs no reads on this path
            _conn = None

        flask_app.config["PLATFORM_SURFACE"] = True
        host = "127.0.0.1"
        with flask_app.test_request_context(
            "/api/v1/triggers",
            method="POST",
            headers={"Referer": f"https://{host}/apps/tada/tasks"},
            base_url=f"https://{host}",
        ):
            g.auth_method = "web_session"
            g.username = "testuser"
            creator, lane, source = resolve_creator(_FakeCore(), None)
        assert creator == "tada"
        assert lane == "session"
        assert source == "notifications_api"

        with flask_app.test_request_context(
            "/api/v1/triggers", method="POST", base_url=f"https://{host}"
        ):
            g.auth_method = "web_session"
            with pytest.raises(PermissionDenied) as excinfo:
                resolve_creator(_FakeCore(), None)
        assert excinfo.value.details["code"] == "lane_session_origin_binding"

        with flask_app.test_request_context(
            "/api/v1/triggers",
            method="POST",
            headers={"Referer": f"https://{host}/apps/tada/tasks"},
            base_url=f"https://{host}",
        ):
            g.auth_method = "web_session"
            g.username = "testuser"
            with pytest.raises(PermissionDenied) as excinfo:
                resolve_creator(_FakeCore(), "billy")
        assert excinfo.value.details["code"] == "lane_creator_binding"


# ============================================================================
# 4. Update: upsert-merge + writer partition
# ============================================================================


class TestTriggerUpdate:
    def _armed_trigger(self, client, auth_headers, target_uuid, source_key="task-1:start"):
        response = _create_trigger(
            client,
            auth_headers,
            _trigger_body(source_key=source_key, target=f"core_{target_uuid}"),
        )
        assert response.status_code == 201, response.get_json()
        return response.get_json()["uuid"].replace("core_", "", 1)

    def test_intent_merge_and_delta(self, client, auth_headers, target_uuid):
        plain = self._armed_trigger(client, auth_headers, target_uuid)
        response = client.patch(
            f"/api/v1/triggers/{plain}",
            json={"action": _action(title="Renamed: {target.title}")},
            headers=auth_headers,
        )
        assert response.status_code == 200, response.get_json()
        stored = _entities_of_type("Trigger")[plain]
        assert stored["data"]["action"]["args"]["title"] == "Renamed: {target.title}"
        assert stored["data"]["condition"]["kind"] == "at_time"  # survived
        deltas = _deltas_for(plain)
        assert len(deltas) == 1
        assert set(deltas[0]["data"]["ops"]["changed"]) == {"action", "etag"}

    def test_explicit_null_clears_refs(self, client, auth_headers, target_uuid):
        plain = self._armed_trigger(client, auth_headers, target_uuid)
        ok = client.patch(
            f"/api/v1/triggers/{plain}",
            json={"refs": {"tada": "local-1"}},
            headers=auth_headers,
        )
        assert ok.status_code == 200
        cleared = client.patch(
            f"/api/v1/triggers/{plain}",
            json={"refs": None},
            headers=auth_headers,
        )
        assert cleared.status_code == 200, cleared.get_json()
        stored = _entities_of_type("Trigger")[plain]
        assert stored["data"]["refs"] is None

    def test_condition_null_refused(self, client, auth_headers, target_uuid):
        plain = self._armed_trigger(client, auth_headers, target_uuid)
        response = client.patch(
            f"/api/v1/triggers/{plain}",
            json={"condition": None},
            headers=auth_headers,
        )
        assert response.status_code == 400
        details = response.get_json()["error"]["details"]
        assert details["code"] == "null_not_permitted"

    def test_converged_update_idempotent(self, client, auth_headers, target_uuid):
        plain = self._armed_trigger(client, auth_headers, target_uuid)
        first = client.patch(
            f"/api/v1/triggers/{plain}",
            json={"refs": {"tada": "local-1"}},
            headers=auth_headers,
        )
        assert first.status_code == 200
        second = client.patch(
            f"/api/v1/triggers/{plain}",
            json={"refs": {"tada": "local-1"}},
            headers=auth_headers,
        )
        assert second.status_code == 200
        assert second.get_json()["idempotent"] is True
        assert len(_deltas_for(plain)) == 1

    def test_other_creator_403(self, client, auth_headers, target_uuid):
        plain = self._armed_trigger(client, auth_headers, target_uuid)
        headers, _ = _agent_bound_headers(client, auth_headers, label="intruder")
        response = client.patch(
            f"/api/v1/triggers/{plain}",
            json={"action": _action(title="hijacked")},
            headers=headers,
        )
        assert response.status_code == 403
        details = response.get_json()["error"]["details"]
        assert details["code"] == "writer_partition_creator"

    def test_cancelled_is_terminal_for_update(self, client, auth_headers, target_uuid):
        plain = self._armed_trigger(client, auth_headers, target_uuid)
        assert (
            client.post(
                f"/api/v1/triggers/{plain}/cancel", json={}, headers=auth_headers
            ).status_code
            == 200
        )
        response = client.patch(
            f"/api/v1/triggers/{plain}",
            json={"action": _action(title="after cancel")},
            headers=auth_headers,
        )
        assert response.status_code == 409
        details = response.get_json()["error"]["details"]
        assert details["code"] == "already_cancelled"

    def test_creator_lane_cannot_write_evaluation(self, client, auth_headers, target_uuid):
        """A non-operator CREATOR lane is partition-bound: intent only.
        (The operator lane is sovereign — SG-11 — and may stamp
        evaluation fields; pinned by the operator-stamp test below.)"""
        headers, _ = _agent_bound_headers(client, auth_headers, label="tada-app")
        create = _create_trigger(client, headers, _trigger_body(target=f"core_{target_uuid}"))
        assert create.status_code == 201
        plain = create.get_json()["uuid"].replace("core_", "", 1)
        response = client.patch(
            f"/api/v1/triggers/{plain}",
            json={"status": "fired"},
            headers=headers,
        )
        assert response.status_code == 403
        details = response.get_json()["error"]["details"]
        assert details["code"] == "writer_partition_evaluation"

    def test_operator_lane_sovereign_over_evaluation(self, client, auth_headers, target_uuid):
        """Decision-of-record (provisional 2026-12-15): the operator
        lane is exempt from the writer partition (SG-11 sovereignty —
        the drain precedent: operator sessions bypass capability gates).
        The partition binds creators and the control lane."""
        plain = self._armed_trigger(client, auth_headers, target_uuid)
        response = client.patch(
            f"/api/v1/triggers/{plain}",
            json={"status": "fired"},
            headers=auth_headers,
        )
        assert response.status_code == 200, response.get_json()
        assert _entities_of_type("Trigger")[plain]["data"]["status"] == "fired"

    def test_control_lane_stamps_evaluation(self, client, auth_headers, target_uuid):
        plain = self._armed_trigger(client, auth_headers, target_uuid)
        headers, _ = _control_headers(client, auth_headers)
        response = client.patch(
            f"/api/v1/triggers/{plain}",
            json={"status": "fired"},
            headers=headers,
        )
        assert response.status_code == 200, response.get_json()
        assert response.get_json()["status"] == "fired"
        stored = _entities_of_type("Trigger")[plain]
        assert stored["data"]["status"] == "fired"
        deltas = _deltas_for(plain)
        assert len(deltas) == 1
        assert deltas[0]["metadata"]["source"] == "memogarden-control"
        assert deltas[0]["metadata"]["lane"] == "control"

        # Idempotent re-stamp: converged, no second delta.
        again = client.patch(f"/api/v1/triggers/{plain}", json={"status": "fired"}, headers=headers)
        assert again.status_code == 200
        assert again.get_json()["idempotent"] is True
        assert len(_deltas_for(plain)) == 1

    def test_control_auto_cancel_carries_resolved(self, client, auth_headers, target_uuid):
        plain = self._armed_trigger(client, auth_headers, target_uuid)
        headers, _ = _control_headers(client, auth_headers)
        response = client.patch(
            f"/api/v1/triggers/{plain}",
            json={"status": "cancelled", "status_reason": "resolved"},
            headers=headers,
        )
        assert response.status_code == 200
        stored = _entities_of_type("Trigger")[plain]
        assert stored["data"]["status"] == "cancelled"
        assert stored["data"]["status_reason"] == "resolved"

    def test_mixed_body_400(self, client, auth_headers, target_uuid):
        plain = self._armed_trigger(client, auth_headers, target_uuid)
        response = client.patch(
            f"/api/v1/triggers/{plain}",
            json={"status": "fired", "action": _action(title="x")},
            headers=auth_headers,
        )
        assert response.status_code == 400
        details = response.get_json()["error"]["details"]
        assert details["code"] == "writer_partition_mixed"

    def test_empty_body_400(self, client, auth_headers, target_uuid):
        plain = self._armed_trigger(client, auth_headers, target_uuid)
        response = client.patch(f"/api/v1/triggers/{plain}", json={}, headers=auth_headers)
        assert response.status_code == 400
        details = response.get_json()["error"]["details"]
        assert details["code"] == "empty_update"

    def test_unknown_uuid_404(self, client, auth_headers):
        response = client.patch(
            "/api/v1/triggers/00000000-0000-0000-0000-000000000000",
            json={"refs": {}},
            headers=auth_headers,
        )
        assert response.status_code == 404

    def test_non_trigger_entity_404(self, client, auth_headers, target_uuid):
        response = client.patch(
            f"/api/v1/triggers/{target_uuid}", json={"refs": {}}, headers=auth_headers
        )
        assert response.status_code == 404
        assert "Task" not in response.get_json()["error"]["message"]


# ============================================================================
# 5. Cancel: the creator's terminal status write
# ============================================================================


class TestTriggerCancel:
    def test_cancel_stamps_app_cancelled(self, client, auth_headers, target_uuid):
        response = _create_trigger(
            client, auth_headers, _trigger_body(target=f"core_{target_uuid}")
        )
        plain = response.get_json()["uuid"].replace("core_", "", 1)
        cancel = client.post(f"/api/v1/triggers/{plain}/cancel", json={}, headers=auth_headers)
        assert cancel.status_code == 200, cancel.get_json()
        assert cancel.get_json()["status_reason"] == "app_cancelled"
        stored = _entities_of_type("Trigger")[plain]
        assert stored["data"]["status"] == "cancelled"
        assert stored["data"]["status_reason"] == "app_cancelled"

        deltas = _deltas_for(plain)
        assert len(deltas) == 1
        assert deltas[0]["data"]["ops"]["changed"]["status"] == {
            "from": "armed",
            "to": "cancelled",
        }

    def test_recancel_409(self, client, auth_headers, target_uuid):
        response = _create_trigger(
            client, auth_headers, _trigger_body(target=f"core_{target_uuid}")
        )
        plain = response.get_json()["uuid"].replace("core_", "", 1)
        assert (
            client.post(
                f"/api/v1/triggers/{plain}/cancel", json={}, headers=auth_headers
            ).status_code
            == 200
        )
        second = client.post(f"/api/v1/triggers/{plain}/cancel", json={}, headers=auth_headers)
        assert second.status_code == 409
        details = second.get_json()["error"]["details"]
        assert details["code"] == "already_cancelled"

    def test_other_creator_cannot_cancel(self, client, auth_headers, target_uuid):
        response = _create_trigger(
            client, auth_headers, _trigger_body(target=f"core_{target_uuid}")
        )
        plain = response.get_json()["uuid"].replace("core_", "", 1)
        headers, _ = _agent_bound_headers(client, auth_headers, label="intruder")
        cancel = client.post(f"/api/v1/triggers/{plain}/cancel", json={}, headers=headers)
        assert cancel.status_code == 403
        details = cancel.get_json()["error"]["details"]
        assert details["code"] == "writer_partition_creator"

    def test_control_lane_cannot_use_cancel_verb(self, client, auth_headers, target_uuid):
        response = _create_trigger(
            client, auth_headers, _trigger_body(target=f"core_{target_uuid}")
        )
        plain = response.get_json()["uuid"].replace("core_", "", 1)
        headers, _ = _control_headers(client, auth_headers)
        cancel = client.post(f"/api/v1/triggers/{plain}/cancel", json={}, headers=headers)
        assert cancel.status_code == 403
        details = cancel.get_json()["error"]["details"]
        assert details["code"] == "writer_partition_cancel"
