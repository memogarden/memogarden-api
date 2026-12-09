"""Remote push providers (provider_push lane): registration, event push,
scope policy, run bookkeeping, capability gating.

A push provider (transport='push') has no server-side code — its events
arrive over HTTP at POST /providers/{name}/push and flow through the same
runtime pipeline as a local provider's sync yields (SG-7 scope_policy,
provider_runs bookkeeping, per-key triggered_by tagging). The endpoint is
synchronous: the response carries the final run state.
"""

import json

import pytest

from system.soil import get_soil
from utils.scope import resolve_scope_ref


def _register_push_provider(client, auth_headers, name="mg-android",
                            capabilities=(), scope_policy=None):
    payload = {
        "name": name,
        "transport": "push",
        "description": "test push provider",
    }
    if capabilities:
        payload["capabilities"] = list(capabilities)
    response = client.post("/api/v1/providers", json=payload,
                           headers=auth_headers)
    assert response.status_code == 201, response.get_json()
    if scope_policy is not None:
        put = client.put(f"/api/v1/providers/{name}/scope-policy",
                         json=scope_policy, headers=auth_headers)
        assert put.status_code == 200, put.get_json()
    return response.get_json()


def _register_local_provider(client, auth_headers, tmp_path, name="localprov"):
    """Minimal importable local provider (same pattern as test_providers)."""
    module_dir = tmp_path / "mods"
    module_dir.mkdir(exist_ok=True)
    module_file = module_dir / f"{name}_mod.py"
    module_file.write_text(
        "class Prov:\n"
        "    def sync(self, since=None):\n"
        "        return iter(())\n"
    )
    import sys
    sys.path.insert(0, str(module_dir))
    try:
        response = client.post("/api/v1/providers", json={
            "name": name,
            "module": f"{name}_mod",
            "class": "Prov",
        }, headers=auth_headers)
        assert response.status_code == 201, response.get_json()
    finally:
        sys.path.remove(str(module_dir))
    return response.get_json()


def _push(client, headers, name, events, **body_extra):
    body = {"events": events, **body_extra}
    return client.post(f"/api/v1/providers/{name}/push", json=body,
                       headers=headers)


def _event(type_="Message", data=None, metadata=None):
    return {
        "type": type_,
        "data": data if data is not None else {"text": "hello"},
        "metadata": metadata or {},
    }


@pytest.fixture()
def builtin_scopes(client):
    """Provision the RFC-011 builtin scopes (triage, personal).

    Production seeds them at app boot (initialize_database); tests skip
    that path, and the scope policy resolver needs the rows to exist —
    an unknown ref logs a warning and leaves the item unscoped.
    """
    from system.core import ensure_builtin_scopes

    ensure_builtin_scopes()


def _run_row(client, headers, run_id):
    response = client.get(f"/api/v1/runs/{run_id}", headers=headers)
    assert response.status_code == 200, response.get_json()
    return response.get_json()


def _triage_uuid():
    from system.core import get_core

    with get_core() as core:
        return resolve_scope_ref(core._conn, "triage")


class TestRegistration:
    def test_register_push_provider(self, client, auth_headers):
        manifest = _register_push_provider(client, auth_headers)
        assert manifest["transport"] == "push"
        assert manifest["module"] == ""
        assert manifest["class"] == ""
        assert manifest["capabilities"] == []

    def test_register_push_provider_with_entity_capability(
        self, client, auth_headers
    ):
        manifest = _register_push_provider(
            client, auth_headers, capabilities=["upsert_entities"]
        )
        assert manifest["capabilities"] == ["upsert_entities"]

    def test_register_push_provider_rejects_module(self, client, auth_headers):
        response = client.post("/api/v1/providers", json={
            "name": "badpush", "transport": "push",
            "module": "some_mod", "class": "Prov",
        }, headers=auth_headers)
        assert response.status_code == 400

    def test_register_push_provider_rejects_unknown_capability(
        self, client, auth_headers
    ):
        response = client.post("/api/v1/providers", json={
            "name": "badcap", "transport": "push",
            "capabilities": ["sync"],
        }, headers=auth_headers)
        assert response.status_code == 400

    def test_register_local_provider_still_requires_module(
        self, client, auth_headers
    ):
        response = client.post("/api/v1/providers", json={
            "name": "moduleless",
        }, headers=auth_headers)
        assert response.status_code == 400

    def test_run_endpoints_reject_push_provider(self, client, auth_headers):
        _register_push_provider(client, auth_headers)
        response = client.post("/api/v1/providers/mg-android/run",
                               headers=auth_headers)
        assert response.status_code == 400
        assert response.get_json()["error"]["details"]["transport"] == "push"

    def test_heartbeat_skips_push_providers(self, client, auth_headers):
        _register_push_provider(client, auth_headers, name="heartbeat-skip")
        response = client.post("/api/v1/providers/run", headers=auth_headers)
        assert response.status_code == 202
        triggered = response.get_json()["triggered"]
        assert all(item["name"] != "heartbeat-skip" for item in triggered)

    def test_heartbeat_skips_push_provider_accounts(self, client, auth_headers):
        """An account bound to a push provider must neither run server-side
        nor poison the heartbeat (the scheduler filters by transport)."""
        _register_push_provider(client, auth_headers, name="acct-push")
        bind = client.post("/api/v1/providers/acct-push/accounts",
                           json={"platform": "phone",
                                 "subject": "operator-phone"},
                           headers=auth_headers)
        assert bind.status_code == 201, bind.get_json()
        account_id = bind.get_json()["id"]

        response = client.post("/api/v1/providers/run", headers=auth_headers)
        assert response.status_code == 202
        triggered = response.get_json()["triggered"]
        assert all(item.get("name") != "acct-push" for item in triggered)

        # the per-account run endpoint refuses too (start_run guard)
        run = client.post(
            f"/api/v1/providers/acct-push/accounts/{account_id}/run",
            headers=auth_headers,
        )
        assert run.status_code == 400


class TestPushFacts:
    def test_push_facts_jwt(self, client, auth_headers):
        _register_push_provider(client, auth_headers)
        response = _push(client, auth_headers, "mg-android", [
            _event(data={"text": "bank alert"}),
            _event(data={"text": "second"}),
        ])
        assert response.status_code == 200, response.get_json()
        body = response.get_json()
        assert body["status"] == "success"
        assert body["detail"]["facts_inserted"] == 2
        assert len(body["facts"]) == 2
        assert all(entry["uuid"].startswith("soil_") for entry in body["facts"])

        run = _run_row(client, auth_headers, body["run_id"])
        assert run["status"] == "success"
        assert run["triggered_by"] == "external-app"

    def test_push_facts_api_key_tags_key_name(self, client, auth_headers,
                                              auth_headers_apikey):
        _register_push_provider(client, auth_headers)
        response = _push(client, auth_headers_apikey, "mg-android",
                         [_event()])
        assert response.status_code == 200
        run = _run_row(client, auth_headers, response.get_json()["run_id"])
        assert run["triggered_by_key"] == "test-key"

    def test_push_default_policy_stamps_triage(self, client, auth_headers,
                                               builtin_scopes):
        # No scope policy set → the ratified fail-closed default (triage).
        _register_push_provider(client, auth_headers)
        response = _push(client, auth_headers, "mg-android", [_event()])
        fact_uuid = response.get_json()["facts"][0]["uuid"]
        with get_soil() as soil:
            row = soil._get_connection().execute(
                "SELECT metadata FROM item WHERE uuid = ?", (fact_uuid,)
            ).fetchone()
        metadata = json.loads(row["metadata"])
        assert metadata["scopes"] == [_triage_uuid()]

    def test_push_policy_rule_routes_by_metadata(self, client, auth_headers,
                                                 builtin_scopes):
        _register_push_provider(client, auth_headers, scope_policy={
            "rules": [{"match": {"lane": "bank"}, "scope": "personal"}],
            "default": None,
        })
        response = _push(client, auth_headers, "mg-android", [
            _event(metadata={"lane": "bank"}),
            _event(metadata={"lane": "misc"}),
        ])
        uuids = [entry["uuid"] for entry in response.get_json()["facts"]]
        with get_soil() as soil:
            rows = soil._get_connection().execute(
                "SELECT uuid, metadata FROM item WHERE uuid IN (?, ?)",
                tuple(uuids),
            ).fetchall()
        by_uuid = {row["uuid"]: json.loads(row["metadata"]) for row in rows}
        from system.core import get_core

        with get_core() as core:
            personal = resolve_scope_ref(core._conn, "personal")
        bank_meta = by_uuid[uuids[0]]
        misc_meta = by_uuid[uuids[1]]
        assert bank_meta["scopes"] == [personal]
        assert "scopes" not in misc_meta  # default null = explicitly unscoped

    def test_push_provider_set_scopes_win(self, client, auth_headers):
        # SG-7: an explicit metadata.scopes (including []) beats the policy.
        _register_push_provider(client, auth_headers)
        response = _push(client, auth_headers, "mg-android", [
            _event(metadata={"scopes": []}),
        ])
        fact_uuid = response.get_json()["facts"][0]["uuid"]
        with get_soil() as soil:
            row = soil._get_connection().execute(
                "SELECT metadata FROM item WHERE uuid = ?", (fact_uuid,)
            ).fetchone()
        assert json.loads(row["metadata"])["scopes"] == []

    def test_push_unknown_provider_404(self, client, auth_headers):
        response = _push(client, auth_headers, "ghost", [_event()])
        assert response.status_code == 404

    def test_push_not_a_push_provider(self, client, auth_headers, tmp_path):
        _register_local_provider(client, auth_headers, tmp_path)
        response = _push(client, auth_headers, "localprov", [_event()])
        assert response.status_code == 400

    def test_push_unknown_account_404(self, client, auth_headers):
        _register_push_provider(client, auth_headers)
        response = _push(client, auth_headers, "mg-android", [_event()],
                         account_id="ghost-account")
        assert response.status_code == 404


class TestPushValidation:
    def test_empty_events_rejected(self, client, auth_headers):
        _register_push_provider(client, auth_headers)
        response = _push(client, auth_headers, "mg-android", [])
        assert response.status_code == 400

    def test_malformed_event_rejected_before_claim(self, client, auth_headers):
        """A bad event must 400 with ZERO writes: no run row, no facts."""
        _register_push_provider(client, auth_headers)
        good = _event(data={"text": "should not persist"})
        response = _push(client, auth_headers, "mg-android",
                         [good, {"data": {"text": "no type"}}])
        assert response.status_code == 400

        runs = client.get("/api/v1/providers/mg-android/runs",
                          headers=auth_headers).get_json()
        assert runs["count"] == 0
        with get_soil() as soil:
            count = soil._get_connection().execute(
                "SELECT COUNT(*) FROM item"
            ).fetchone()[0]
        assert count == 0

    def test_event_cap_rejected(self, client, auth_headers):
        from api.provider_runtime import _PUSH_EVENT_CAP

        _register_push_provider(client, auth_headers)
        response = _push(client, auth_headers, "mg-android",
                         [_event() for _ in range(_PUSH_EVENT_CAP + 1)])
        assert response.status_code == 400
        runs = client.get("/api/v1/providers/mg-android/runs",
                          headers=auth_headers).get_json()
        assert runs["count"] == 0

    def test_unknown_op_rejected(self, client, auth_headers):
        _register_push_provider(client, auth_headers)
        response = _push(client, auth_headers, "mg-android",
                         [{"op": "explode", "type": "X", "key": {}}])
        assert response.status_code == 400


class TestPushEntities:
    def test_entity_upsert_requires_declared_capability(
        self, client, auth_headers
    ):
        _register_push_provider(client, auth_headers)  # no capabilities
        response = _push(client, auth_headers, "mg-android", [
            {"op": "upsert_entity", "type": "App",
             "key": {"package": "com.example"},
             "data": {"package": "com.example", "label": "Example"}},
        ])
        assert response.status_code == 400
        # the run failed and recorded the contract violation
        runs = client.get("/api/v1/providers/mg-android/runs",
                          headers=auth_headers).get_json()
        assert runs["count"] == 1
        assert runs["runs"][0]["status"] == "failed"

    def test_entity_upsert_with_declared_capability(
        self, client, auth_headers
    ):
        _register_push_provider(client, auth_headers,
                                capabilities=["upsert_entities"])
        response = _push(client, auth_headers, "mg-android", [
            {"op": "upsert_entity", "type": "App",
             "key": {"package": "com.example"},
             "data": {"package": "com.example", "label": "Example"}},
        ])
        assert response.status_code == 200, response.get_json()
        detail = response.get_json()["detail"]
        assert detail["entities_created"] == 1


class TestPushIdempotency:
    def test_event_uuid_redelivery_deduped(self, client, auth_headers):
        """An Event with a stable data.event_uuid redelivers as a no-op."""
        _register_push_provider(client, auth_headers)
        event = {
            "type": "Event",
            "data": {"event_uuid": "evt-1", "kind": "notification"},
            "metadata": {},
        }
        first = _push(client, auth_headers, "mg-android", [event])
        assert first.status_code == 200
        assert first.get_json()["detail"]["facts_inserted"] == 1

        second = _push(client, auth_headers, "mg-android", [event])
        assert second.status_code == 200
        detail = second.get_json()["detail"]
        assert detail["facts_inserted"] == 0
        assert detail["events_deduped"] == 1


class TestPushContainment:
    def test_parent_uuid_scope_inheritance_and_relation(
        self, client, auth_headers
    ):
        _register_push_provider(client, auth_headers)
        parent = _push(client, auth_headers, "mg-android", [
            _event(metadata={"scopes": ["core_fake_parent_scope"]}),
        ])
        parent_uuid = parent.get_json()["facts"][0]["uuid"]

        file_event = {
            "type": "File",
            "data": {"filename": "a.pdf", "sha256": "f" * 64,
                     "content_path": "ff/" + "f" * 62 + ".pdf"},
            "metadata": {"parent_uuid": parent_uuid},
        }
        response = _push(client, auth_headers, "mg-android", [file_event])
        assert response.status_code == 200, response.get_json()
        detail = response.get_json()["detail"]
        assert detail["relations_created"] == 1
        file_uuid = response.get_json()["facts"][0]["uuid"]

        with get_soil() as soil:
            conn = soil._get_connection()
            fact_meta = json.loads(conn.execute(
                "SELECT metadata FROM item WHERE uuid = ?", (file_uuid,)
            ).fetchone()["metadata"])
            relation = conn.execute(
                "SELECT kind, source, target FROM system_relation "
                "WHERE source = ? AND kind = 'contained_by'",
                (file_uuid,),
            ).fetchone()
        # scope inheritance from the parent's decided labels
        assert fact_meta["scopes"] == ["core_fake_parent_scope"]
        assert relation["target"] == parent_uuid


class TestCapabilityGating:
    def _mint_restricted(self, client, auth_headers, capabilities):
        response = client.post("/api-keys/", json={
            "name": "phone-lane", "capabilities": capabilities,
        }, headers=auth_headers)
        assert response.status_code == 201, response.get_json()
        return {"X-API-Key": response.get_json()["key"],
                "Content-Type": "application/json"}

    def test_provider_push_key_can_push_but_not_read(
        self, client, auth_headers
    ):
        _register_push_provider(client, auth_headers)
        key = self._mint_restricted(client, auth_headers, ["provider_push"])
        response = _push(client, key, "mg-android", [_event()])
        assert response.status_code == 200
        read = client.get("/api/v1/providers", headers=key)
        assert read.status_code == 403
        assert read.get_json()["error"]["details"]["code"] == "capability_denied"

    def test_run_only_key_cannot_push(self, client, auth_headers):
        _register_push_provider(client, auth_headers)
        key = self._mint_restricted(client, auth_headers, ["provider_run"])
        response = _push(client, key, "mg-android", [_event()])
        assert response.status_code == 403

    def test_unrestricted_key_can_push(self, client, auth_headers,
                                       auth_headers_apikey):
        _register_push_provider(client, auth_headers)
        response = _push(client, auth_headers_apikey, "mg-android",
                         [_event()])
        assert response.status_code == 200

    def test_unauthenticated_push_rejected(self, client, auth_headers):
        _register_push_provider(client, auth_headers)
        response = _push(client, {"Content-Type": "application/json"},
                         "mg-android", [_event()])
        assert response.status_code == 401
