"""Drain protocol endpoint tests (client-platform spec §7.3, phase 3).

Covers POST /mg/drain: batch report semantics (mapped/duplicate/
deferred/rejected), idempotent replay keyed on internal uuids, relation
remap + deferral, drain-owned namespace protections, capability-gate +
agent-binding auth, and malformed-batch 400s. The enrollment arc reuses
test_enroll_app_local.py's recipe (intake → approve → claim).
"""

import json

import pytest

from tests.test_enroll_app_local import (
    _app_conn,
    _enroll_approve_claim,
)

APP = "drainapp"


@pytest.fixture(autouse=True)
def _isolated_rate_limiter():
    """Same per-test reset as test_enroll_app_local.py — the intake
    limiter is module-level state keyed by the test client's constant
    source IP, and this file enrolls many apps."""
    from api import enrollments as enrollments_service

    enrollments_service.reset_rate_limiter()
    yield
    enrollments_service.reset_rate_limiter()


def _batch(records, batch_id="batch-1", app_id=APP, device="test-device"):
    return {
        "app_id": app_id,
        "device_label": device,
        "batch_id": batch_id,
        "records": records,
    }


def _create(internal_uuid, payload=None, **extra):
    rec = {
        "internal_uuid": internal_uuid,
        "type": "Transaction",
        "op": "create",
        "payload": payload
        if payload is not None
        else {"label": f"rec-{internal_uuid}"},
    }
    rec.update(extra)
    return rec


def _amend(internal_uuid, payload, rtype="Transaction"):
    return {
        "internal_uuid": internal_uuid,
        "type": rtype,
        "op": "amend",
        "payload": payload,
    }


def _drain(client, key, body):
    return client.post("/mg/drain", json=body, headers={"X-API-Key": key})


def _status_map(response):
    body = response.get_json()
    return {r["internal_uuid"]: r for r in body["results"]}


def _entity_by_ref(app_id, internal_uuid):
    conn = _app_conn()
    try:
        return conn.execute(
            "SELECT * FROM entity WHERE json_extract(data, ?) = ? "
            "AND superseded_by IS NULL",
            (f'$.refs."{app_id}"', internal_uuid),
        ).fetchone()
    finally:
        conn.close()


def _ref_count(app_id, internal_uuid):
    conn = _app_conn()
    try:
        return conn.execute(
            "SELECT COUNT(*) FROM entity WHERE json_extract(data, ?) = ?",
            (f'$.refs."{app_id}"', internal_uuid),
        ).fetchone()[0]
    finally:
        conn.close()


@pytest.fixture
def app_key(client, auth_headers):
    """An enrolled client_app key carrying all three capabilities."""
    claimed = _enroll_approve_claim(
        client, auth_headers, APP, ["mg_api", "sse", "app_drain"]
    )
    return claimed["api_key"]


@pytest.fixture
def platform_key(client, auth_headers):
    """Enrollment rides the legacy lane (the platform surface reserves
    /api unserved — phase-2 twin posture); the claimed key is
    surface-agnostic, so the platform surface exercises it directly.
    NOTE: must not coexist with a PLATFORM_SURFACE=True fixture flip on
    the shared flask_app — the flip happens in-test, after enrollment."""
    claimed = _enroll_approve_claim(
        client, auth_headers, APP, ["mg_api", "sse", "app_drain"]
    )
    return claimed["api_key"]


# ============================================================================
# 1. Batch report semantics
# ============================================================================


class TestDrainBatch:
    def test_create_maps_and_mints(self, client, app_key):
        response = _drain(client, app_key, _batch([_create("u-1")]))
        assert response.status_code == 200
        body = response.get_json()
        assert body["batch_id"] == "batch-1"
        result = body["results"][0]
        assert result["internal_uuid"] == "u-1"
        assert result["status"] == "mapped"
        assert result["global_uuid"].startswith("core_")

        row = _entity_by_ref(APP, "u-1")
        assert row is not None
        data = json.loads(row["data"])
        assert data["refs"][APP] == "u-1"
        assert data["label"] == "rec-u-1"
        assert data["drain"]["device"] == "test-device"

    def test_results_in_request_order(self, client, app_key):
        records = [_create(f"u-{i}") for i in range(5)]
        body = _drain(client, app_key, _batch(records)).get_json()
        assert [r["internal_uuid"] for r in body["results"]] == [
            f"u-{i}" for i in range(5)
        ]

    def test_empty_batch_is_noop(self, client, app_key):
        response = _drain(client, app_key, _batch([]))
        assert response.status_code == 200
        assert response.get_json()["results"] == []

    def test_batch_id_echoed(self, client, app_key):
        body = _drain(client, app_key, _batch([], batch_id="xyz")).get_json()
        assert body["batch_id"] == "xyz"

    def test_mixed_batch_reports_each_independently(self, client, app_key):
        records = [
            _create("u-ok"),
            _create("u-bad", payload={"label": "x", "drain": {"sneaky": 1}}),
            _create("u-also-ok"),
        ]
        statuses = _status_map(_drain(client, app_key, _batch(records)))
        assert statuses["u-ok"]["status"] == "mapped"
        assert statuses["u-bad"]["status"] == "rejected"
        assert statuses["u-also-ok"]["status"] == "mapped"


# ============================================================================
# 2. Idempotent replay
# ============================================================================


class TestDrainReplay:
    def test_same_batch_replay_is_all_duplicate(self, client, app_key):
        records = [_create("u-1"), _create("u-2")]
        first = _status_map(_drain(client, app_key, _batch(records)))
        replay = _status_map(_drain(client, app_key, _batch(records)))
        for internal in ("u-1", "u-2"):
            assert replay[internal]["status"] == "duplicate"
            assert (
                replay[internal]["global_uuid"]
                == first[internal]["global_uuid"]
            )
        assert _ref_count(APP, "u-1") == 1

    def test_new_batch_same_internal_uuids_is_duplicate(self, client, app_key):
        _drain(client, app_key, _batch([_create("u-1")], batch_id="b1"))
        replay = _status_map(
            _drain(client, app_key, _batch([_create("u-1")], batch_id="b2"))
        )
        assert replay["u-1"]["status"] == "duplicate"

    def test_in_batch_duplicate_internal_uuid(self, client, app_key):
        records = [_create("u-1"), _create("u-1")]
        results = _drain(client, app_key, _batch(records)).get_json()["results"]
        assert len(results) == 2
        assert results[0]["status"] == "mapped"
        assert results[1]["status"] == "duplicate"
        assert results[1]["global_uuid"] == results[0]["global_uuid"]
        assert _ref_count(APP, "u-1") == 1

    def test_amend_replay_keeps_mapping(self, client, app_key):
        _drain(
            client,
            app_key,
            _batch([_create("u-1", payload={"label": "v1"})]),
        )
        result = _drain(
            client, app_key, _batch([_amend("u-1", {"label": "v2"})])
        ).get_json()["results"][0]
        assert result["status"] == "mapped"
        assert json.loads(_entity_by_ref(APP, "u-1")["data"])["label"] == "v2"


# ============================================================================
# 3. Amend semantics
# ============================================================================


class TestDrainAmend:
    def test_amend_merges_and_preserves(self, client, app_key):
        _drain(
            client,
            app_key,
            _batch(
                [
                    _create(
                        "u-1",
                        payload={
                            "label": "v1",
                            "amount": 10,
                            "refs": {"legacy": "L-9"},
                        },
                    )
                ]
            ),
        )
        result = _drain(
            client, app_key, _batch([_amend("u-1", {"label": "v2"})])
        ).get_json()["results"][0]
        assert result["status"] == "mapped"
        data = json.loads(_entity_by_ref(APP, "u-1")["data"])
        # payload keys win, absent keys survive
        assert data["label"] == "v2"
        assert data["amount"] == 10
        # drain-owned namespaces survive
        assert data["refs"][APP] == "u-1"
        assert data["refs"]["legacy"] == "L-9"
        assert data["drain"]["device"] == "test-device"

    def test_amend_preserves_created_relations(self, client, app_key):
        _drain(
            client,
            app_key,
            _batch(
                [
                    _create("u-target"),
                    _create(
                        "u-1",
                        payload={
                            "label": "v1",
                            "relations": [
                                {
                                    "relation_type": "explains",
                                    "target": "u-target",
                                }
                            ],
                        },
                    ),
                ]
            ),
        )
        _drain(client, app_key, _batch([_amend("u-1", {"label": "v2"})]))
        data = json.loads(_entity_by_ref(APP, "u-1")["data"])
        # the amend payload omits relations — the created ones survive
        assert data["relations"][0]["target"].startswith("core_")

    def test_amend_before_create_rejected(self, client, app_key):
        result = _drain(
            client, app_key, _batch([_amend("u-ghost", {"label": "x"})])
        ).get_json()["results"][0]
        assert result["status"] == "rejected"
        assert "unknown internal uuid" in result["reason"]
        assert _entity_by_ref(APP, "u-ghost") is None

    def test_amend_type_mismatch_rejected(self, client, app_key):
        _drain(client, app_key, _batch([_create("u-1")]))
        result = _drain(
            client,
            app_key,
            _batch([_amend("u-1", {"title": "x"}, rtype="Task")]),
        ).get_json()["results"][0]
        assert result["status"] == "rejected"
        assert "type mismatch" in result["reason"]


# ============================================================================
# 4. Relation remap + deferral
# ============================================================================


class TestDrainRelations:
    def test_in_batch_dependency_order_resolves(self, client, app_key):
        records = [
            _create("u-target"),
            _create(
                "u-dep",
                payload={
                    "label": "dep",
                    "relations": [
                        {"relation_type": "explains", "target": "u-target"}
                    ],
                },
            ),
        ]
        statuses = _status_map(_drain(client, app_key, _batch(records)))
        assert statuses["u-dep"]["status"] == "mapped"
        target_global = statuses["u-target"]["global_uuid"]
        data = json.loads(_entity_by_ref(APP, "u-dep")["data"])
        assert data["relations"][0]["target"] == target_global

    def test_missing_target_defers_and_not_applied(self, client, app_key):
        statuses = _status_map(
            _drain(
                client,
                app_key,
                _batch(
                    [
                        _create(
                            "u-dep",
                            payload={
                                "label": "dep",
                                "relations": [
                                    {
                                        "relation_type": "explains",
                                        "target": "u-missing",
                                    }
                                ],
                            },
                        )
                    ]
                ),
            )
        )
        assert statuses["u-dep"]["status"] == "deferred"
        assert "not yet drained" in statuses["u-dep"]["reason"]
        assert _entity_by_ref(APP, "u-dep") is None

    def test_wrong_order_defers_then_retry_resolves(self, client, app_key):
        records = [
            _create(
                "u-dep",
                payload={
                    "label": "dep",
                    "relations": [
                        {"relation_type": "explains", "target": "u-target"}
                    ],
                },
            ),
            _create("u-target"),
        ]
        statuses = _status_map(_drain(client, app_key, _batch(records)))
        assert statuses["u-dep"]["status"] == "deferred"
        assert statuses["u-target"]["status"] == "mapped"

        retry = _status_map(
            _drain(
                client,
                app_key,
                _batch([records[0]], batch_id="retry"),
            )
        )
        assert retry["u-dep"]["status"] == "mapped"
        assert (
            retry["u-dep"]["global_uuid"]
            != statuses["u-target"]["global_uuid"]
        )

    def test_cross_batch_target_resolves(self, client, app_key):
        first = _status_map(
            _drain(
                client,
                app_key,
                _batch([_create("u-target")], batch_id="b1"),
            )
        )
        second = _status_map(
            _drain(
                client,
                app_key,
                _batch(
                    [
                        _create(
                            "u-dep",
                            payload={
                                "relations": [
                                    {
                                        "relation_type": "explains",
                                        "target": "u-target",
                                    }
                                ],
                            },
                        )
                    ],
                    batch_id="b2",
                ),
            )
        )
        assert second["u-dep"]["status"] == "mapped"
        data = json.loads(_entity_by_ref(APP, "u-dep")["data"])
        assert data["relations"][0]["target"] == first["u-target"]["global_uuid"]

    def test_global_target_passthrough_and_unknown(self, client, app_key):
        existing = _status_map(
            _drain(
                client,
                app_key,
                _batch([_create("u-target")], batch_id="b1"),
            )
        )["u-target"]["global_uuid"]

        records = [
            _create(
                "u-ok",
                payload={
                    "relations": [
                        {"relation_type": "explains", "target": existing}
                    ]
                },
            ),
            _create(
                "u-bad",
                payload={
                    "relations": [
                        {
                            "relation_type": "explains",
                            "target": "core_00000000-0000-4000-8000-000000000000",
                        }
                    ]
                },
            ),
        ]
        statuses = _status_map(_drain(client, app_key, _batch(records)))
        assert statuses["u-ok"]["status"] == "mapped"
        data = json.loads(_entity_by_ref(APP, "u-ok")["data"])
        assert data["relations"][0]["target"] == existing
        assert statuses["u-bad"]["status"] == "rejected"
        assert "unknown global" in statuses["u-bad"]["reason"]

    def test_deferred_record_mints_nothing_across_retries(
        self, client, app_key
    ):
        deferred_record = _create(
            "u-dep",
            payload={
                "label": "dep",
                "relations": [
                    {"relation_type": "explains", "target": "u-missing"}
                ],
            },
        )
        first = _status_map(
            _drain(client, app_key, _batch([deferred_record]), )
        )
        assert first["u-dep"]["status"] == "deferred"
        retry = _status_map(
            _drain(client, app_key, _batch([deferred_record], batch_id="b2"))
        )
        assert retry["u-dep"]["status"] == "deferred"
        # still nothing minted across retries
        assert _entity_by_ref(APP, "u-dep") is None


# ============================================================================
# 5. Per-record validation
# ============================================================================


class TestDrainValidation:
    @pytest.mark.parametrize(
        "rec,fragment",
        [
            ({"type": "Transaction", "op": "create", "payload": {}},
             "internal_uuid"),
            ({"internal_uuid": "u-1", "type": "Horoscope", "op": "create",
              "payload": {}}, "non-drainable"),
            ({"internal_uuid": "u-1", "type": "Scope", "op": "create",
              "payload": {}}, "non-drainable"),
            ({"internal_uuid": "u-1", "type": "Transaction", "op": "delete",
              "payload": {}}, "op must be"),
            ({"internal_uuid": "u-1", "type": "Transaction", "op": "create",
              "payload": "not-a-dict"}, "payload must be an object"),
            ({"internal_uuid": "u-1", "type": "Transaction", "op": "create",
              "payload": {"drain": {}}}, "drain-owned"),
            ({"internal_uuid": "u-1", "type": "Transaction", "op": "create",
              "payload": {"refs": {APP: "sneaky"}}}, "drain-owned"),
            ({"internal_uuid": "u-1", "type": "Transaction", "op": "create",
              "payload": {"refs": "flat"}}, "refs must be an object"),
            ({"internal_uuid": "u-1", "type": "Transaction", "op": "create",
              "payload": {}, "client_created_at": 17}, "client_created_at"),
            ({"internal_uuid": "u-1", "type": "Transaction", "op": "create",
              "payload": {"relations": [{"target": ""}]}}, "relations"),
            ({"internal_uuid": "u-1", "type": "Transaction", "op": "create",
              "payload": {"relations": "flat"}}, "relations"),
        ],
    )
    def test_rejected_records(self, client, app_key, rec, fragment):
        response = _drain(client, app_key, _batch([rec]))
        assert response.status_code == 200
        result = response.get_json()["results"][0]
        assert result["status"] == "rejected", result
        assert fragment in result["reason"]

    def test_scope_never_drains(self, client, app_key):
        response = _drain(
            client,
            app_key,
            _batch(
                [
                    {
                        "internal_uuid": "s-1",
                        "type": "Scope",
                        "op": "create",
                        "payload": {"label": "sneaky-scope"},
                    }
                ]
            ),
        )
        result = response.get_json()["results"][0]
        assert result["status"] == "rejected"
        conn = _app_conn()
        try:
            count = conn.execute(
                "SELECT COUNT(*) FROM entity WHERE type = 'Scope'"
            ).fetchone()[0]
        finally:
            conn.close()
        assert count == 0


# ============================================================================
# 6. Malformed requests (400)
# ============================================================================


class TestDrainMalformed:
    def test_unknown_top_level_field_400(self, client, app_key):
        response = _drain(client, app_key, {**_batch([]), "extra": 1})
        assert response.status_code == 400

    def test_missing_app_id_400(self, client, app_key):
        body = _batch([])
        del body["app_id"]
        assert _drain(client, app_key, body).status_code == 400

    def test_missing_batch_id_400(self, client, app_key):
        body = _batch([])
        del body["batch_id"]
        assert _drain(client, app_key, body).status_code == 400

    def test_bad_app_id_charset_400(self, client, app_key):
        assert (
            _drain(client, app_key, _batch([], app_id="DrainApp")).status_code
            == 400
        )

    def test_batch_too_large_400(self, client, app_key):
        from api.handlers.drain import MAX_DRAIN_BATCH_RECORDS

        records = [
            _create(f"u-{i}") for i in range(MAX_DRAIN_BATCH_RECORDS + 1)
        ]
        response = _drain(client, app_key, _batch(records))
        assert response.status_code == 400
        assert (
            "batch too large" in response.get_json()["error"]["message"]
        )

    def test_non_dict_record_400(self, client, app_key):
        """A non-object record breaks the wire shape (list of objects),
        so it 400s at validation rather than reporting per-record —
        per-record rejected statuses cover semantic/field problems."""
        response = _drain(client, app_key, _batch(["just-a-string"]))
        assert response.status_code == 400


# ============================================================================
# 7. Auth: capability gate + agent binding
# ============================================================================


class TestDrainAuth:
    def test_app_id_mismatch_403(self, client, app_key):
        response = _drain(client, app_key, _batch([], app_id="otherapp"))
        assert response.status_code == 403
        error = response.get_json()["error"]
        assert error["details"]["code"] == "drain_app_mismatch"

    def test_jwt_session_cannot_drain(self, flask_app, auth_headers):
        """JWT/cookie sessions skip the capability gate (operator
        sovereignty) — the handler must reject them: drain is
        app-key-only."""
        flask_app.config["PLATFORM_SURFACE"] = True
        pc = flask_app.test_client()
        response = pc.post("/mg/drain", json=_batch([]), headers=auth_headers)
        assert response.status_code == 403
        error = response.get_json()["error"]
        assert error["details"]["code"] == "drain_app_key_only"

    def test_key_without_app_drain_403(self, client, auth_headers):
        claimed = _enroll_approve_claim(
            client, auth_headers, "nodrain-app", ["mg_api"]
        )
        response = _drain(
            client, claimed["api_key"], _batch([], app_id="nodrain-app")
        )
        assert response.status_code == 403
        assert (
            response.get_json()["error"]["details"]["code"]
            == "capability_denied"
        )

    def test_app_drain_only_key_still_403_on_mg(self, client, auth_headers):
        """The phase-2 fail-closed guarantee survives the phase-3 mapping:
        app_drain must NOT reach the /mg verb dispatcher."""
        claimed = _enroll_approve_claim(
            client, auth_headers, "drainonly-app", ["app_drain"]
        )
        response = client.post(
            "/mg",
            json={"op": "query"},
            headers={"X-API-Key": claimed["api_key"]},
        )
        assert response.status_code == 403

    def test_unbound_key_cannot_drain(self, flask_app, auth_headers_apikey):
        """An unrestricted api key has no agent binding — drain identity
        rides the bound client-app Agent, so the unbound lane is
        rejected even though the capability gate skips it."""
        flask_app.config["PLATFORM_SURFACE"] = True
        pc = flask_app.test_client()
        response = pc.post(
            "/mg/drain", json=_batch([]), headers=auth_headers_apikey
        )
        assert response.status_code == 403
        assert (
            response.get_json()["error"]["details"]["code"]
            == "drain_unbound_key"
        )


# ============================================================================
# 8. Surface parity (platform + legacy)
# ============================================================================


class TestDrainSurfaces:
    def test_platform_surface_end_to_end(
        self, flask_app, client, auth_headers
    ):
        """Enroll on the legacy lane first (shared app), THEN flip the
        platform surface and exercise /mg/drain through it — the
        reserved-path router passes /mg, the Host allowlist gates the
        rest."""
        claimed = _enroll_approve_claim(
            client, auth_headers, APP, ["mg_api", "sse", "app_drain"]
        )
        flask_app.config["PLATFORM_SURFACE"] = True
        pc = flask_app.test_client()
        response = pc.post(
            "/mg/drain",
            json=_batch([_create("u-p1")]),
            headers={
                "X-API-Key": claimed["api_key"],
                "Host": "localhost:7400",
            },
        )
        assert response.status_code == 200
        assert response.get_json()["results"][0]["status"] == "mapped"

        # The platform guard still rejects unreserved top-level paths —
        # the surface flip is real, not a no-op.
        assert (
            pc.get("/api/v1/enrollments", headers={
                "Host": "localhost:7400"}).status_code == 404
        )

    def test_legacy_surface_also_serves(self, client, app_key):
        """Additive on both surfaces — the key is the discriminator, not
        the port (legacy byte-compat concerns existing endpoints;
        /mg/drain is new on both)."""
        response = _drain(client, app_key, _batch([_create("u-l1")]))
        assert response.status_code == 200
        assert response.get_json()["results"][0]["status"] == "mapped"
