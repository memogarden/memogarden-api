"""Drain protocol endpoint tests (client-platform spec §7.3, phase 3).

Covers POST /mg/drain: batch report semantics (mapped/duplicate/
deferred/rejected), idempotent replay keyed on internal uuids, relation
remap + deferral, drain-owned namespace protections, capability-gate +
agent-binding auth, and malformed-batch 400s. The enrollment arc reuses
test_enroll_app_local.py's recipe (intake → approve → claim).

Slice 5.1b fact lane (ruling R1 + design decisions 1-10): Event/Note
records drain into Soil — mint via the importer persistence path,
own-lane replay via metadata.refs.<app_id> (find_fact_by_ref), and
cross-lane ADOPT of importer-lane facts via find_fact_by_source
(data.source_id / metadata.task_source_id + metadata.day), with
fact-relation deferral mirroring the entity lane and an additive via
field on fact results.

tada#7 (notes-carrier contract §4-§5): fact relation ops — relation
entries gain an optional target_type (entity-typed entries store the W1
item→entity grammar), note edits supersede via payload.supersedes (P5
adopt bypass), and type=Relation records retarget one edge with
existence-based idempotency. api#119 adds the Relation ``remove`` op:
a closed 3-field payload deletes the (relation_type, source,
from_target) edge — mapped when present-and-deleted, duplicate with no
write when already gone, rejected on an unresolvable from_target.
"""

import json

import pytest

from api.config import APISettings, settings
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

    def test_drain_writes_no_action_audit_facts(self, client, app_key):
        """The drain lane never rides the /mg audit wrapper (read-audit
        policy consistency): attribution rides the drained records'
        provenance blocks and the hash chain, so a mapped batch — like
        platform drain pulls generally — leaves the Action/ActionResult
        trail untouched."""
        from system.soil import get_soil

        with get_soil() as soil:
            before = len([i for i in soil.list_items()
                          if i._type in ("Action", "ActionResult")])

        response = _drain(client, app_key, _batch([_create("u-quiet")]))
        assert response.status_code == 200
        assert _status_map(response)["u-quiet"]["status"] == "mapped"

        with get_soil() as soil:
            after = len([i for i in soil.list_items()
                         if i._type in ("Action", "ActionResult")])
        assert after == before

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

    def test_amend_before_create_deferred(self, client, app_key):
        """tada#10: an amend addressing a never-drained create — the
        composer's done-inside-the-unflushed-window shape, the false
        "amend-before-create cannot happen in a correct SDK stream"
        assumption — DEFERS instead of terminal-rejecting. The #35
        ledger heals it when the create lands (heal path pinned in
        TestDrainOwnTargetDefer) and converts past the threshold when
        it never does. A deferred record mints nothing."""
        result = _drain(
            client, app_key, _batch([_amend("u-ghost", {"label": "x"})])
        ).get_json()["results"][0]
        assert result["status"] == "deferred"
        assert result["reason"] == (
            "relation target not yet drained: u-ghost"
        )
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


class TestDrainRelationRetiredTargets:
    """The 2026-12-24 drain-loop incident: a follow-on create drafted
    off an item retired before the child's create drained — the
    live-only ref lookup missed forever, so the record re-flushed as
    deferred every tick and never reached the dead-letter chip. The
    entity lane resolves retired targets through a superseded-row
    fallback (the fact lane's terminal-vs-deferred posture)."""

    def test_retired_target_resolves_via_superseded_row(
        self, client, app_key
    ):
        """Pin 1 (the regression): a ``follows_from`` into a superseded
        entity (refs stamp intact) maps, and the stored relation points
        at the retired row's prefixed uuid."""
        parent = _status_map(
            _drain(client, app_key, _batch([_create("u-parent", type="Task")]))
        )
        assert parent["u-parent"]["status"] == "mapped"
        parent_global = parent["u-parent"]["global_uuid"]
        retired = _drain(
            client, app_key, _batch([_retire("u-parent", rtype="Task")])
        )
        assert retired.get_json()["results"][0]["status"] == "mapped"
        assert _entity_row(parent_global)["superseded_by"] is not None

        child = _status_map(
            _drain(
                client,
                app_key,
                _batch(
                    [
                        _create(
                            "u-child",
                            payload={
                                "label": "follow-on",
                                "relations": [
                                    {
                                        "relation_type": "follows_from",
                                        "target": "u-parent",
                                    }
                                ],
                            },
                        )
                    ],
                    batch_id="b2",
                ),
            )
        )
        assert child["u-child"]["status"] == "mapped"
        data = json.loads(_entity_by_ref(APP, "u-child")["data"])
        assert data["relations"][0]["target"] == parent_global

    def test_live_row_wins_over_superseded_twin(
        self, client, app_key, auth_headers
    ):
        """Pin 2: a live row and its retired twin share one ref — the
        live lookup resolves first and wins outright, no ambiguity error
        (a live row always beats its own superseded twin)."""
        superseded = _seed_entity(
            client, auth_headers, "Task", "native-twin-a",
            **{"refs": {APP: "u-shared"}},
        )
        first = _drain(
            client, app_key, _batch([_retire("u-shared", rtype="Task")])
        )
        assert first.get_json()["results"][0]["status"] == "mapped"
        live = _seed_entity(
            client, auth_headers, "Task", "native-twin-b",
            **{"refs": {APP: "u-shared"}},
        )

        statuses = _status_map(
            _drain(
                client,
                app_key,
                _batch(
                    [
                        _create(
                            "u-child",
                            payload={
                                "relations": [
                                    {
                                        "relation_type": "follows_from",
                                        "target": "u-shared",
                                    }
                                ],
                            },
                        )
                    ],
                    batch_id="b2",
                ),
            )
        )
        assert statuses["u-child"]["status"] == "mapped"
        data = json.loads(_entity_by_ref(APP, "u-child")["data"])
        assert data["relations"][0]["target"] == live
        assert data["relations"][0]["target"] != superseded

    def test_ambiguous_superseded_rows_reject(
        self, client, app_key, auth_headers
    ):
        """Pin 3: two retired twins on one ref, nothing live — the
        fallback's ambiguity contract fires as a terminal rejected
        (dead-letter grammar), never a speculative mint and never a
        forever-defer."""
        for native in ("native-amb-a", "native-amb-b"):
            _seed_entity(
                client, auth_headers, "Task", native,
                **{"refs": {APP: "u-ambiguous"}},
            )
            retired = _drain(
                client,
                app_key,
                _batch([_retire("u-ambiguous", rtype="Task")]),
            )
            assert retired.get_json()["results"][0]["status"] == "mapped"

        statuses = _status_map(
            _drain(
                client,
                app_key,
                _batch(
                    [
                        _create(
                            "u-child",
                            payload={
                                "relations": [
                                    {
                                        "relation_type": "follows_from",
                                        "target": "u-ambiguous",
                                    }
                                ],
                            },
                        )
                    ],
                    batch_id="b2",
                ),
            )
        )
        assert statuses["u-child"]["status"] == "rejected"
        assert "ambiguous relation target" in statuses["u-child"]["reason"]
        # a rejected applies nothing
        assert _entity_by_ref(APP, "u-child") is None

    def test_unknown_target_still_defers(self, client, app_key):
        """Pin 4: a target with neither a live nor a superseded row
        keeps the deferral contract — an offline create ordering ahead
        of its target defers, then resolves once the target drains."""
        statuses = _status_map(
            _drain(
                client,
                app_key,
                _batch(
                    [
                        _create(
                            "u-child",
                            payload={
                                "label": "ahead-of-target",
                                "relations": [
                                    {
                                        "relation_type": "follows_from",
                                        "target": "u-never",
                                    }
                                ],
                            },
                        )
                    ]
                ),
            )
        )
        assert statuses["u-child"]["status"] == "deferred"
        assert "not yet drained" in statuses["u-child"]["reason"]
        assert _entity_by_ref(APP, "u-child") is None

        _drain(
            client,
            app_key,
            _batch([_create("u-never")], batch_id="b2"),
        )
        retry = _status_map(
            _drain(
                client,
                app_key,
                _batch(
                    [
                        _create(
                            "u-child",
                            payload={
                                "label": "ahead-of-target",
                                "relations": [
                                    {
                                        "relation_type": "follows_from",
                                        "target": "u-never",
                                    }
                                ],
                            },
                        )
                    ],
                    batch_id="b3",
                ),
            )
        )
        assert retry["u-child"]["status"] == "mapped"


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
        # the surface flip is real, not a no-op. (K2, 2026-12-15: the
        # enrollments family is now a SERVED subset on the platform
        # surface — auth-gated 401, not the router 404 — so the guard's
        # fail-closed proof moved to a still-blocked family.)
        assert (
            pc.get("/api/v1/transactions", headers={
                "Host": "localhost:7400"}).status_code == 404
        )
        assert (
            pc.get("/api/v1/enrollments", headers={
                "Host": "localhost:7400"}).status_code == 401
        )

    def test_legacy_surface_also_serves(self, client, app_key):
        """Additive on both surfaces — the key is the discriminator, not
        the port (legacy byte-compat concerns existing endpoints;
        /mg/drain is new on both)."""
        response = _drain(client, app_key, _batch([_create("u-l1")]))
        assert response.status_code == 200
        assert response.get_json()["results"][0]["status"] == "mapped"


# ============================================================================
# 9. Fact lane (slice 5.1b, ruling R1 + design decisions 1-10)
# ============================================================================

_NOW = "2026-12-14T12:00:00+00:00"
_DAY = "2026-12-13"


def _soil():
    """The flask_app fixture's soil database (conftest routes Soil.__init__
    to the test file; resolved at call time like _app_conn)."""
    from system.soil import get_soil

    return get_soil()


def _soil_count(_type):
    with _soil() as soil:
        return soil.count_items(_type)


def _soil_fact(uuid):
    with _soil() as soil:
        return soil.get_fact(uuid)


def _soil_relation(kind, source, target):
    with _soil() as soil:
        return soil._get_connection().execute(
            "SELECT * FROM system_relation WHERE kind = ? "
            "AND source = ? AND target = ?",
            (kind, source, target),
        ).fetchone()


def _seed_importer_fact(_type, data, metadata):
    """Pre-seed an importer-lane fact shaped exactly like
    providers/tada-importer translate.py (the adopt target)."""
    from system.soil import Fact, generate_soil_uuid

    with _soil() as soil:
        fact = Fact(
            uuid=generate_soil_uuid(),
            _type=_type,
            realized_at=_NOW,
            canonical_at=_NOW,
            data=data,
            metadata={"source": APP, **metadata},
            integrity_hash=None,
            fidelity="full",
        )
        return soil.create_fact(fact)


def _importer_event_payload(source_id, day=_DAY, canonical_at=_NOW, **meta_extra):
    """Payload shaped exactly like translate.py's Event yield (the
    feeder's wire shape, design decision 12)."""
    metadata = {
        "source": APP,
        "day": day,
        "status": "completed",
        "resolved_at": canonical_at,
    }
    metadata.update(meta_extra)
    payload = {
        "data": {"source_id": source_id, "title": "Task", "kind": "task"},
        "metadata": metadata,
    }
    if canonical_at is not None:
        payload["canonical_at"] = canonical_at
    return payload


def _fact(internal_uuid, rtype, payload, **extra):
    rec = {
        "internal_uuid": internal_uuid,
        "type": rtype,
        "op": "create",
        "payload": payload,
    }
    rec.update(extra)
    return rec


def _event(internal_uuid, source_id, **kwargs):
    return _fact(internal_uuid, "Event", _importer_event_payload(source_id, **kwargs))


@pytest.fixture
def triage_scope(client, auth_headers):
    """The Triage scope entity (same recipe as
    test_provider_attachments.triage_scoped) — the importer lane's
    fail-closed policy default the fact lane must mirror."""
    response = client.post(
        "/mg",
        json={"op": "create", "type": "Scope", "data": {"label": "Triage / Untrusted"}},
        headers=auth_headers,
    )
    assert response.status_code == 200
    # fact metadata stores bare uuids; the /mg entity uuid carries core_
    return response.get_json()["result"]["uuid"].split("core_", 1)[-1]


class TestDrainFactsMint:
    def test_event_mints_mapped_with_metadata_refs_and_drain(
        self, client, app_key, triage_scope
    ):
        result = _drain(
            client, app_key, _batch([_event("ev-1::2026-12-13", "ev-1")])
        ).get_json()["results"][0]
        assert result["status"] == "mapped"
        assert result["global_uuid"].startswith("soil_")
        assert result["via"] == "mint"

        fact = _soil_fact(result["global_uuid"])
        assert fact is not None
        assert fact._type == "Event"
        # idempotency key + provenance ride METADATA (ruling R1)
        assert fact.metadata["refs"][APP] == "ev-1::2026-12-13"
        assert fact.metadata["drain"]["device"] == "test-device"
        # payload.data untouched — no refs/drain in data
        assert fact.data == {
            "source_id": "ev-1",
            "title": "Task",
            "kind": "task",
        }
        # canonical_at preserved from the payload
        assert fact.canonical_at == _NOW
        # scope-consistency invariant (design decision 9): the importer
        # lane's fail-closed triage stamp
        assert fact.metadata["scopes"] == [triage_scope]

    def test_canonical_at_absent_defaults_to_realized_at(
        self, client, app_key, triage_scope
    ):
        result = _drain(
            client,
            app_key,
            _batch([_event("ev-2", "ev-2", canonical_at=None)]),
        ).get_json()["results"][0]
        assert result["status"] == "mapped"
        fact = _soil_fact(result["global_uuid"])
        assert fact.canonical_at == fact.realized_at

    def test_batch_replay_is_duplicate_with_same_uuid(
        self, client, app_key, triage_scope
    ):
        records = [_event("ev-1", "ev-1"), _event("ev-2", "ev-2")]
        first = _status_map(_drain(client, app_key, _batch(records)))
        replay = _status_map(
            _drain(client, app_key, _batch(records, batch_id="b2"))
        )
        for internal in ("ev-1", "ev-2"):
            assert replay[internal]["status"] == "duplicate"
            assert replay[internal]["via"] == "ref"
            assert (
                replay[internal]["global_uuid"]
                == first[internal]["global_uuid"]
            )
        assert _soil_count("Event") == 2

    def test_in_batch_duplicate_internal_uuid(self, client, app_key, triage_scope):
        records = [_event("ev-1", "ev-1"), _event("ev-1", "ev-1")]
        results = _drain(client, app_key, _batch(records)).get_json()["results"]
        assert results[0]["status"] == "mapped"
        assert results[1]["status"] == "duplicate"
        assert results[1]["via"] == "ref"
        assert results[1]["global_uuid"] == results[0]["global_uuid"]
        assert _soil_count("Event") == 1

    def test_mixed_batch_results_in_request_order(
        self, client, app_key, triage_scope
    ):
        records = [
            _create("u-1"),
            _event("ev-1", "ev-1"),
            _create("u-2"),
            _event("ev-2", "ev-2"),
        ]
        body = _drain(client, app_key, _batch(records)).get_json()
        assert [r["internal_uuid"] for r in body["results"]] == [
            "u-1",
            "ev-1",
            "u-2",
            "ev-2",
        ]
        assert body["results"][0]["global_uuid"].startswith("core_")
        assert body["results"][1]["global_uuid"].startswith("soil_")
        assert body["results"][2]["global_uuid"].startswith("core_")
        assert body["results"][3]["global_uuid"].startswith("soil_")
        # entity results stay byte-identical: no via field (additive on
        # the fact lane only, design decision 6)
        assert "via" not in body["results"][0]

    def test_explicit_payload_scopes_win_over_triage(
        self, client, app_key, triage_scope
    ):
        """SG-7 provider-wins: explicit payload scopes pass through
        untouched (including a deliberate empty list), mirroring
        _apply_scope_policy's provider-labeled short-circuit."""
        payload = _importer_event_payload("ev-9")
        payload["metadata"]["scopes"] = []
        result = _drain(
            client, app_key, _batch([_fact("ev-9", "Event", payload)])
        ).get_json()["results"][0]
        assert result["status"] == "mapped"
        assert _soil_fact(result["global_uuid"]).metadata["scopes"] == []


class TestDrainFactsAdopt:
    def test_cross_lane_adopt_of_importer_event(self, client, app_key):
        """The double-mint hazard from ruling R1: the importer already
        drained the entry — draining the same (source_id, day) adopts the
        existing fact instead of minting."""
        seeded = _seed_importer_fact(
            "Event",
            {"source_id": "X", "title": "Task", "kind": "task"},
            {"day": _DAY, "status": "completed", "resolved_at": _NOW},
        )
        result = _drain(
            client,
            app_key,
            _batch([_event("X::2026-12-13", "X")]),  # importer-shaped payload
        ).get_json()["results"][0]
        assert result["status"] == "duplicate"
        assert result["via"] == "adopt"
        assert result["global_uuid"] == seeded
        assert _soil_count("Event") == 1  # no new row

    def test_adopt_is_replay_stable_across_batches(self, client, app_key):
        """An adopted fact carries no metadata.refs — replay resolves
        through the adopt lookup again, still idempotent."""
        seeded = _seed_importer_fact(
            "Event",
            {"source_id": "X", "title": "Task", "kind": "task"},
            {"day": _DAY, "status": "completed", "resolved_at": _NOW},
        )
        for batch_id in ("b1", "b2"):
            result = _drain(
                client,
                app_key,
                _batch([_event("X::2026-12-13", "X")], batch_id=batch_id),
            ).get_json()["results"][0]
            assert result["status"] == "duplicate"
            assert result["global_uuid"] == seeded
        assert _soil_count("Event") == 1

    def test_adopt_with_day_picks_the_right_recurring_event(
        self, client, app_key
    ):
        _seed_importer_fact(
            "Event",
            {"source_id": "rec", "title": "T", "kind": "task"},
            {"day": _DAY, "status": "completed", "resolved_at": _NOW},
        )
        seeded_2 = _seed_importer_fact(
            "Event",
            {"source_id": "rec", "title": "T", "kind": "task"},
            {"day": "2026-12-14", "status": "completed", "resolved_at": _NOW},
        )
        result = _drain(
            client,
            app_key,
            _batch([_event("rec::2026-12-14", "rec", day="2026-12-14")]),
        ).get_json()["results"][0]
        assert result["status"] == "duplicate"
        assert result["via"] == "adopt"
        assert result["global_uuid"] == seeded_2
        assert _soil_count("Event") == 2

    def test_adopt_without_day_on_recurring_is_rejected_never_minted(
        self, client, app_key
    ):
        """Design decision 5: ambiguous adopt key → rejected, NEVER a
        mint-on-ambiguity."""
        for day in (_DAY, "2026-12-14"):
            _seed_importer_fact(
                "Event",
                {"source_id": "rec", "title": "T", "kind": "task"},
                {"day": day, "status": "completed", "resolved_at": _NOW},
            )
        result = _drain(
            client,
            app_key,
            _batch([_event("rec::?", "rec", day=None)]),
        ).get_json()["results"][0]
        assert result["status"] == "rejected"
        assert "ambiguous" in result["reason"]
        assert _soil_count("Event") == 2  # nothing minted

    def test_note_adopt_via_task_source_id_and_day(self, client, app_key):
        seeded = _seed_importer_fact(
            "Note",
            {"description": "note body"},
            {"day": _DAY, "task_source_id": "X"},
        )
        payload = {
            "data": {"description": "note body"},
            "metadata": {"source": APP, "day": _DAY, "task_source_id": "X"},
            "canonical_at": _NOW,
        }
        result = _drain(
            client, app_key, _batch([_fact("X::2026-12-13::note", "Note", payload)])
        ).get_json()["results"][0]
        assert result["status"] == "duplicate"
        assert result["via"] == "adopt"
        assert result["global_uuid"] == seeded
        assert _soil_count("Note") == 1


class TestDrainFactRelations:
    def test_note_contained_by_in_batch_event(self, client, app_key, triage_scope):
        """Event ordered before its Note in the SAME batch (the feeder's
        topological order): both map, relation row carries soil uuids."""
        note_payload = {
            "data": {"description": "note body"},
            "metadata": {
                "source": APP,
                "day": _DAY,
                "task_source_id": "X",
            },
            "canonical_at": _NOW,
            "relations": [
                {"relation_type": "contained_by", "target": "X::2026-12-13"}
            ],
        }
        records = [
            _event("X::2026-12-13", "X"),
            _fact("X::2026-12-13::note", "Note", note_payload),
        ]
        results = _drain(client, app_key, _batch(records)).get_json()["results"]
        assert [r["status"] for r in results] == ["mapped", "mapped"]
        event_uuid = results[0]["global_uuid"]
        note_uuid = results[1]["global_uuid"]
        row = _soil_relation("contained_by", note_uuid, event_uuid)
        assert row is not None
        assert row["source_type"] == "item"
        assert row["target_type"] == "item"
        # days-since-epoch created_at (importer runtime construction)
        assert isinstance(row["created_at"], int)

    def test_wrong_order_still_resolves_via_persisted_ref(
        self, client, app_key, triage_scope
    ):
        """A Note in batch 1 whose Event lands in batch 2 defers, then
        the retry resolves (spec §7.3 deferral, mirrored verbatim)."""
        note_payload = {
            "data": {"description": "n"},
            "metadata": {"source": APP, "day": _DAY, "task_source_id": "X"},
            "relations": [
                {"relation_type": "contained_by", "target": "X::2026-12-13"}
            ],
        }
        first = _drain(
            client, app_key, _batch([_fact("X-note", "Note", note_payload)])
        ).get_json()["results"][0]
        assert first["status"] == "deferred"
        assert "not yet drained" in first["reason"]
        assert _soil_count("Note") == 0  # deferred = not applied

        _drain(client, app_key, _batch([_event("X::2026-12-13", "X")], batch_id="b2"))
        retry = _drain(
            client,
            app_key,
            _batch([_fact("X-note", "Note", note_payload)], batch_id="b3"),
        ).get_json()["results"][0]
        assert retry["status"] == "mapped"

    def test_note_relation_to_importer_event_adopted_as_target(
        self, client, app_key
    ):
        """Same-batch Event was an ADOPT (importer-lane fact) — the
        in-batch overlay records adopted uuids too, so the Note's
        relation resolves to the adopted Event."""
        seeded = _seed_importer_fact(
            "Event",
            {"source_id": "X", "title": "Task", "kind": "task"},
            {"day": _DAY, "status": "completed", "resolved_at": _NOW},
        )
        note_payload = {
            "data": {"description": "n"},
            "metadata": {"source": APP, "day": _DAY, "task_source_id": "X"},
            "relations": [
                {"relation_type": "contained_by", "target": "X::2026-12-13"}
            ],
        }
        records = [
            _event("X::2026-12-13", "X"),
            _fact("X-note", "Note", note_payload),
        ]
        results = _drain(client, app_key, _batch(records)).get_json()["results"]
        assert [r["status"] for r in results] == ["duplicate", "mapped"]
        assert results[0]["global_uuid"] == seeded
        assert _soil_relation("contained_by", results[1]["global_uuid"], seeded)

    def test_note_relation_to_importer_event_without_its_record(
        self, client, app_key
    ):
        """The Event isn't in the batch at all — the target's own adopt
        lookup (type-agnostic find_fact_by_source) resolves it."""
        seeded = _seed_importer_fact(
            "Event",
            {"source_id": "X", "title": "Task", "kind": "task"},
            {"day": _DAY, "status": "completed", "resolved_at": _NOW},
        )
        note_payload = {
            "data": {"description": "n"},
            "metadata": {"source": APP, "day": _DAY, "task_source_id": "X"},
            "relations": [{"relation_type": "contained_by", "target": "X"}],
        }
        result = _drain(
            client, app_key, _batch([_fact("X-note", "Note", note_payload)])
        ).get_json()["results"][0]
        assert result["status"] == "mapped"
        assert _soil_relation("contained_by", result["global_uuid"], seeded)

    def test_global_soil_target_passthrough_and_unknown(
        self, client, app_key, triage_scope
    ):
        event_result = _drain(
            client, app_key, _batch([_event("X::2026-12-13", "X")])
        ).get_json()["results"][0]
        note_payload = {
            "data": {"description": "n"},
            "metadata": {"source": APP, "day": _DAY, "task_source_id": "X"},
            "relations": [
                {"relation_type": "contained_by", "target": event_result["global_uuid"]},
                {"relation_type": "contained_by", "target": "soil_00000000-0000-4000-8000-000000000000"},
            ],
        }
        result = _drain(
            client, app_key, _batch([_fact("X-note", "Note", note_payload)])
        ).get_json()["results"][0]
        assert result["status"] == "rejected"
        assert "unknown global" in result["reason"]
        assert _soil_count("Note") == 0

    def test_core_prefixed_target_rejected(self, client, app_key):
        """Facts reference facts (soil_-prefixed remap values, decision
        12) — a core_-prefixed target has no legitimate producer and is
        rejected outright instead of deferring forever."""
        note_payload = {
            "data": {"description": "n"},
            "metadata": {"source": APP, "day": _DAY, "task_source_id": "X"},
            "relations": [
                {
                    "relation_type": "contained_by",
                    "target": "core_00000000-0000-4000-8000-000000000000",
                }
            ],
        }
        result = _drain(
            client, app_key, _batch([_fact("X-note", "Note", note_payload)])
        ).get_json()["results"][0]
        assert result["status"] == "rejected"
        assert "core entities" in result["reason"]
        assert _soil_count("Note") == 0

    def test_deferred_note_mints_nothing_across_retries(
        self, client, app_key
    ):
        note_payload = {
            "data": {"description": "n"},
            "metadata": {"source": APP, "day": _DAY, "task_source_id": "X"},
            "relations": [
                {"relation_type": "contained_by", "target": "u-never"}
            ],
        }
        for batch_id in ("b1", "b2"):
            result = _drain(
                client,
                app_key,
                _batch([_fact("X-note", "Note", note_payload)], batch_id=batch_id),
            ).get_json()["results"][0]
            assert result["status"] == "deferred"
        assert _soil_count("Note") == 0


# ============================================================================
# 9b. Fact relation ops (tada#7, contract §4-§5): entity-typed relation
#     targets (the W1 item→entity grammar), supersedes-based note edits
#     (P5 adopt bypass), and Relation retarget records.
# ============================================================================


def _note_payload(
    description, task_source_id="X", day=_DAY, relations=None, **meta_extra
):
    """The live-note wire shape (contract §4a): data.description only;
    client-owned metadata passes through untouched (note_version
    included)."""
    metadata = {"source": APP, "day": day, "task_source_id": task_source_id}
    metadata.update(meta_extra)
    payload = {
        "data": {"description": description},
        "metadata": metadata,
    }
    if relations is not None:
        payload["relations"] = relations
    return payload


def _retarget(internal_uuid, source, from_target, to_target):
    """The Relation retarget wire shape (contract §4c)."""
    return {
        "internal_uuid": internal_uuid,
        "type": "Relation",
        "op": "retarget",
        "payload": {
            "relation_type": "contained_by",
            "source": source,
            "from_target": from_target,
            "to_target": to_target,
        },
    }


def _remove(internal_uuid, source, from_target):
    """The Relation remove wire shape (api#119): the CLOSED 3-field
    payload — no to_target (a remove has no destination edge)."""
    return {
        "internal_uuid": internal_uuid,
        "type": "Relation",
        "op": "remove",
        "payload": {
            "relation_type": "contained_by",
            "source": source,
            "from_target": from_target,
        },
    }


def _sysrel_change_rows():
    """The system_relation rows of the soil change_log in seq order —
    the retarget leaves exactly one delete + one insert row."""
    with _soil() as soil:
        rows = soil._get_connection().execute(
            "SELECT uuid, kind FROM change_log "
            "WHERE tbl = 'system_relation' ORDER BY seq"
        ).fetchall()
    return [(row["uuid"], row["kind"]) for row in rows]


class TestDrainFactEntityRelations:
    def test_entity_parented_note_mints_w1_grammar(
        self, client, app_key, auth_headers
    ):
        """Contract §4a/§3-P3 (live phase): an entity-typed contained_by
        stores the W1 grammar — source soil_<fact>, source_type 'item',
        PLAIN entity target — and the /mg fact read echoes the edge with
        a core_-prefixed target."""
        created = _status_map(
            _drain(client, app_key, _batch([_create("task-live", type="Task")]))
        )
        assert created["task-live"]["status"] == "mapped"
        task_global = created["task-live"]["global_uuid"]
        task_plain = task_global.split("core_", 1)[-1]

        payload = _note_payload(
            "live note",
            relations=[
                {
                    "relation_type": "contained_by",
                    "target": "task-live",
                    "target_type": "entity",
                }
            ],
        )
        result = _drain(
            client, app_key, _batch([_fact("task-live::note", "Note", payload)])
        ).get_json()["results"][0]
        assert result["status"] == "mapped"
        note_global = result["global_uuid"]

        row = _soil_relation("contained_by", note_global, task_plain)
        assert row is not None
        assert row["source_type"] == "item"
        assert row["target_type"] == "entity"
        assert row["target"] == task_plain  # plain — no core_ prefix

        response = client.post(
            "/mg",
            json={"op": "query", "target_type": "fact", "type": "Note"},
            headers=auth_headers,
        )
        assert response.status_code == 200
        notes = response.get_json()["result"]["results"]
        assert len(notes) == 1
        assert notes[0]["relations"] == [
            {"relation_type": "contained_by", "target": task_global}
        ]

    def test_mixed_entries_item_core_target_still_rejects(
        self, client, app_key
    ):
        """A core_ target is legal ONLY on an entity-typed entry: the
        item-typed entry beside it still rejects the whole record (the
        fact resolver's byte-identical guard, per-entry dispatch)."""
        created = _status_map(
            _drain(client, app_key, _batch([_create("task-mix", type="Task")]))
        )
        assert created["task-mix"]["status"] == "mapped"

        payload = _note_payload(
            "mixed",
            relations=[
                {
                    "relation_type": "contained_by",
                    "target": "task-mix",
                    "target_type": "entity",
                },
                {
                    "relation_type": "contained_by",
                    "target": "core_00000000-0000-4000-8000-000000000000",
                },
            ],
        )
        result = _drain(
            client, app_key, _batch([_fact("mix-note", "Note", payload)])
        ).get_json()["results"][0]
        assert result["status"] == "rejected"
        assert "core entities" in result["reason"]
        assert _soil_count("Note") == 0


class TestDrainFactSupersedes:
    """tada#7 §4b/§5: note edits = supersede + mint. The versioned
    internal uuid is the idempotency key (P1); chain semantics ride
    supersedes; metadata.note_version is client-owned pass-through."""

    def test_edit_supersedes_old_and_mints_new(self, client, app_key):
        first = _status_map(
            _drain(
                client, app_key, _batch([_fact("u1::note", "Note", _note_payload("v1"))])
            )
        )
        assert first["u1::note"]["status"] == "mapped"
        v1_global = first["u1::note"]["global_uuid"]

        payload = _note_payload("v2", note_version=2)
        payload["supersedes"] = "u1::note"
        second = _drain(
            client,
            app_key,
            _batch([_fact("u1::note::v2", "Note", payload)], batch_id="b2"),
        ).get_json()["results"][0]
        # mapped via mint — NOT duplicate via=adopt: P5 bypasses the
        # snapshot lookup even though task_source_id matches v1's own
        # metadata (the false-adopt that would drop the newer text).
        assert second["status"] == "mapped"
        assert second["via"] == "mint"

        v1 = _soil_fact(v1_global)
        assert v1.superseded_by == second["global_uuid"]
        # no supersedes relation row (the W1 stmt-explain idiom)
        with _soil() as soil:
            rel_count = soil._get_connection().execute(
                "SELECT COUNT(*) FROM system_relation"
            ).fetchone()[0]
        assert rel_count == 0

    def test_superseded_old_head_rejected(self, client, app_key):
        """A new version may only fork from the live head (amend_fact's
        strict guard): an edit naming an already-superseded old head is
        a rejected, not a silent retarget."""
        _status_map(
            _drain(
                client, app_key, _batch([_fact("u2::note", "Note", _note_payload("v1"))])
            )
        )
        payload2 = _note_payload("v2")
        payload2["supersedes"] = "u2::note"
        second = _status_map(
            _drain(
                client,
                app_key,
                _batch([_fact("u2::note::v2", "Note", payload2)], batch_id="b2"),
            )
        )
        assert second["u2::note::v2"]["status"] == "mapped"

        payload3 = _note_payload("v3-off-stale-head")
        payload3["supersedes"] = "u2::note"
        third = _drain(
            client,
            app_key,
            _batch([_fact("u2::note::v3", "Note", payload3)], batch_id="b3"),
        ).get_json()["results"][0]
        assert third["status"] == "rejected"
        assert "superseded note is not the live head" in third["reason"]
        assert _soil_count("Note") == 2

    def test_unmapped_internal_supersedes_defers(self, client, app_key):
        first = _status_map(
            _drain(
                client, app_key, _batch([_fact("u3::note", "Note", _note_payload("v1"))])
            )
        )
        v1_global = first["u3::note"]["global_uuid"]
        payload = _note_payload("v2")
        payload["supersedes"] = "u-ghost::note"
        result = _drain(
            client,
            app_key,
            _batch([_fact("u3::note::v2", "Note", payload)], batch_id="b2"),
        ).get_json()["results"][0]
        assert result["status"] == "deferred"
        assert "not yet drained" in result["reason"]
        # deferred = nothing applied; the old head stays live
        assert _soil_count("Note") == 1
        assert _soil_fact(v1_global).superseded_by is None

    def test_unknown_soil_global_supersedes_rejected(self, client, app_key):
        payload = _note_payload("v2")
        payload["supersedes"] = "soil_00000000-0000-4000-8000-000000000000"
        result = _drain(
            client,
            app_key,
            _batch([_fact("u4::note::v2", "Note", payload)]),
        ).get_json()["results"][0]
        assert result["status"] == "rejected"
        assert "unknown global" in result["reason"]
        assert _soil_count("Note") == 0

    def test_supersedes_cross_type_rejected(self, client, app_key):
        """A version forks from its own kind only: a resolved supersedes
        ref that is an Event (not a Note) is a rejected, nothing is
        minted, and the Event is left untouched."""
        event = _drain(
            client, app_key, _batch([_event("u5::2026-12-29", "u5")])
        ).get_json()["results"][0]
        assert event["status"] == "mapped"
        payload = _note_payload("v2")
        payload["supersedes"] = event["global_uuid"]
        result = _drain(
            client,
            app_key,
            _batch([_fact("u5::note::v2", "Note", payload)]),
        ).get_json()["results"][0]
        assert result["status"] == "rejected"
        assert "must reference a Note" in result["reason"]
        assert _soil_count("Note") == 0
        with _soil() as soil:
            assert soil.get_fact(event["global_uuid"]).superseded_by is None

    def test_entity_parented_note_bypasses_snapshot_adopt(
        self, client, app_key
    ):
        """P5: an entity-parented note with the same task_source_id
        MINTS, while the legacy snapshot note (no relations) still
        adopts the import-era fact. Order matters: the adopt runs
        FIRST — a minted live note sharing the snapshot key would make
        the adopt lookup ambiguous."""
        seeded = _seed_importer_fact(
            "Note",
            {"description": "done snapshot"},
            {"day": _DAY, "task_source_id": "X"},
        )
        created = _status_map(
            _drain(client, app_key, _batch([_create("task-adopt", type="Task")]))
        )
        assert created["task-adopt"]["status"] == "mapped"

        records = [
            _fact(
                "X::2026-12-13::note",
                "Note",
                _note_payload("done snapshot"),
            ),
            _fact(
                "task-adopt::note",
                "Note",
                _note_payload(
                    "live note",
                    relations=[
                        {
                            "relation_type": "contained_by",
                            "target": "task-adopt",
                            "target_type": "entity",
                        }
                    ],
                ),
            ),
        ]
        results = _status_map(_drain(client, app_key, _batch(records)))
        assert results["X::2026-12-13::note"]["status"] == "duplicate"
        assert results["X::2026-12-13::note"]["via"] == "adopt"
        assert results["X::2026-12-13::note"]["global_uuid"] == seeded
        assert results["task-adopt::note"]["status"] == "mapped"
        assert results["task-adopt::note"]["via"] == "mint"
        assert _soil_count("Note") == 2


class TestDrainRelationRetarget:
    """tada#7 §4c/§5 + P6: Relation records move one edge in one soil
    txn — raw-SQL delete (the unexplain precedent), idempotent
    create_relation insert, EXISTENCE-based idempotency."""

    def _seed_live_note(self, client, app_key, task_internal):
        """A drained Task + an entity-parented note on it (the live
        phase). Returns (task_global, note_global, old_edge_row)."""
        created = _status_map(
            _drain(
                client, app_key, _batch([_create(task_internal, type="Task")])
            )
        )
        assert created[task_internal]["status"] == "mapped"
        task_global = created[task_internal]["global_uuid"]
        payload = _note_payload(
            "live note",
            relations=[
                {
                    "relation_type": "contained_by",
                    "target": task_internal,
                    "target_type": "entity",
                }
            ],
        )
        note = _drain(
            client,
            app_key,
            _batch(
                [_fact(f"{task_internal}::note", "Note", payload)],
                batch_id="b2",
            ),
        ).get_json()["results"][0]
        assert note["status"] == "mapped"
        note_global = note["global_uuid"]
        old_edge = _soil_relation(
            "contained_by", note_global, task_global.split("core_", 1)[-1]
        )
        assert old_edge is not None
        return task_global, note_global, old_edge

    def test_retarget_moves_edge_to_event_fact(self, client, app_key):
        """The done conversion's middle leg: the note's parenting edge
        moves off the Task entity onto the Event FACT (item→item) in
        one soil txn; change_log gains exactly the delete + insert
        rows (sysrel_change_delete / sysrel_change_insert)."""
        task_global, note_global, old_edge = self._seed_live_note(
            client, app_key, "task-rt"
        )
        task_plain = task_global.split("core_", 1)[-1]

        records = [
            _event("X::2026-12-13", "X"),
            _retarget(
                "task-rt::2026-12-13::note::retarget",
                source="task-rt::note",
                from_target="task-rt",
                to_target="X::2026-12-13",
            ),
        ]
        results = _status_map(
            _drain(client, app_key, _batch(records, batch_id="b3"))
        )
        assert results["X::2026-12-13"]["status"] == "mapped"
        event_global = results["X::2026-12-13"]["global_uuid"]
        retarget = results["task-rt::2026-12-13::note::retarget"]
        assert retarget["status"] == "mapped"
        assert retarget["global_uuid"] == note_global

        # old edge gone; the new edge is the done-phase item→item grammar
        assert _soil_relation("contained_by", note_global, task_plain) is None
        new_edge = _soil_relation("contained_by", note_global, event_global)
        assert new_edge is not None
        assert new_edge["target_type"] == "item"

        assert _sysrel_change_rows() == [
            (old_edge["uuid"], "insert"),
            (old_edge["uuid"], "delete"),
            (new_edge["uuid"], "insert"),
        ]

    def test_retarget_replay_is_duplicate_without_writes(
        self, client, app_key
    ):
        task_global, note_global, _old_edge = self._seed_live_note(
            client, app_key, "task-rp"
        )
        records = [
            _event("X::2026-12-13", "X"),
            _retarget(
                "task-rp::2026-12-13::note::retarget",
                source="task-rp::note",
                from_target="task-rp",
                to_target="X::2026-12-13",
            ),
        ]
        first = _status_map(
            _drain(client, app_key, _batch(records, batch_id="b3"))
        )
        assert first["task-rp::2026-12-13::note::retarget"]["status"] == "mapped"
        after_first = _sysrel_change_rows()

        replay = _status_map(
            _drain(client, app_key, _batch(records, batch_id="b4"))
        )
        retarget = replay["task-rp::2026-12-13::note::retarget"]
        assert retarget["status"] == "duplicate"
        assert retarget["global_uuid"] == note_global
        # existence-based idempotency (P6): not a single new change_log row
        assert _sysrel_change_rows() == after_first

    def test_retarget_unresolved_source_defers(self, client, app_key):
        _drain(client, app_key, _batch([_event("X::2026-12-13", "X")]))
        result = _drain(
            client,
            app_key,
            _batch(
                [
                    _retarget(
                        "rt-def",
                        source="u-ghost-note",
                        from_target="u-ghost-task",
                        to_target="X::2026-12-13",
                    )
                ],
                batch_id="b2",
            ),
        ).get_json()["results"][0]
        assert result["status"] == "deferred"
        assert "not yet drained" in result["reason"]
        # deferred = no partial application: no edge rows touched
        assert _sysrel_change_rows() == []

    def test_retarget_unknown_from_target_rejected(self, client, app_key):
        """P6/§5: an unresolvable from_target is terminal rejected — the
        note cannot have been parented to a target that never drained,
        and a defer here would retry forever."""
        _drain(client, app_key, _batch([_event("X::2026-12-13", "X")]))
        note = _status_map(
            _drain(
                client,
                app_key,
                _batch([_fact("u5::note", "Note", _note_payload("n"))], batch_id="b2"),
            )
        )
        assert note["u5::note"]["status"] == "mapped"
        result = _drain(
            client,
            app_key,
            _batch(
                [
                    _retarget(
                        "rt-rej",
                        source="u5::note",
                        from_target="core_00000000-0000-4000-8000-000000000000",
                        to_target="X::2026-12-13",
                    )
                ],
                batch_id="b3",
            ),
        ).get_json()["results"][0]
        assert result["status"] == "rejected"
        assert "unknown global" in result["reason"]
        assert _sysrel_change_rows() == []

    def test_conversion_wire_order_event_retarget_retire(
        self, client, app_key
    ):
        """Contract §7: the done conversion drains as [Event, retarget,
        retire] in ONE batch — facts-first processing lands the note on
        the Event FACT (item→item) before the Task retires."""
        task_global, note_global, _old_edge = self._seed_live_note(
            client, app_key, "task-conv"
        )
        task_plain = task_global.split("core_", 1)[-1]

        records = [
            _event("Y::2026-12-13", "Y"),
            _retarget(
                "task-conv::2026-12-13::note::retarget",
                source="task-conv::note",
                from_target="task-conv",
                to_target="Y::2026-12-13",
            ),
            _retire("task-conv", rtype="Task"),
        ]
        body = _drain(
            client, app_key, _batch(records, batch_id="b3")
        ).get_json()
        assert [r["status"] for r in body["results"]] == [
            "mapped",
            "mapped",
            "mapped",
        ]
        event_global = body["results"][0]["global_uuid"]

        new_edge = _soil_relation("contained_by", note_global, event_global)
        assert new_edge is not None
        assert new_edge["target_type"] == "item"
        assert _soil_relation("contained_by", note_global, task_plain) is None
        assert _entity_row(task_global)["superseded_by"] is not None


class TestDrainRelationTargetType:
    @pytest.mark.parametrize("bad", ["core", "", 17])
    def test_invalid_target_type_rejected(self, client, app_key, bad):
        payload = _note_payload(
            "n",
            relations=[
                {
                    "relation_type": "contained_by",
                    "target": "X::2026-12-13",
                    "target_type": bad,
                }
            ],
        )
        result = _drain(
            client, app_key, _batch([_fact(f"tt-{bad}", "Note", payload)])
        ).get_json()["results"][0]
        assert result["status"] == "rejected", result
        assert "target_type" in result["reason"]
        assert _soil_count("Note") == 0

    def test_explicit_item_target_type_is_byte_identical(
        self, client, app_key
    ):
        """target_type: "item" spelled explicitly must drain exactly like
        the absent default — same verdict shape, same stored row the
        pre-change lane wrote."""
        records = [
            _event("X::2026-12-13", "X"),
            _fact(
                "X::2026-12-13::note",
                "Note",
                _note_payload(
                    "n",
                    relations=[
                        {
                            "relation_type": "contained_by",
                            "target": "X::2026-12-13",
                            "target_type": "item",
                        }
                    ],
                ),
            ),
        ]
        results = _drain(client, app_key, _batch(records)).get_json()["results"]
        assert [r["status"] for r in results] == ["mapped", "mapped"]
        assert results[1]["via"] == "mint"
        row = _soil_relation(
            "contained_by", results[1]["global_uuid"], results[0]["global_uuid"]
        )
        assert row is not None
        assert row["source_type"] == "item"
        assert row["target_type"] == "item"
        assert isinstance(row["created_at"], int)

    def test_relation_record_op_create_rejected(self, client, app_key):
        """Relation records support exactly one op: a create smuggled
        onto the type is a loud per-record rejected."""
        rec = {
            "internal_uuid": "rt-op",
            "type": "Relation",
            "op": "create",
            "payload": {
                "relation_type": "contained_by",
                "source": "s",
                "from_target": "f",
                "to_target": "t",
            },
        }
        result = _drain(client, app_key, _batch([rec])).get_json()["results"][0]
        assert result["status"] == "rejected"
        assert "op" in result["reason"] and "retarget" in result["reason"]


class TestDrainRelationRemove:
    """api#119: Relation op ``remove`` deletes the (relation_type,
    source, from_target) edge outright — closed 3-field payload (no
    to_target), retarget's resolution order (source via the fact
    resolver: defer/reject per the ledger; from_target via the entity
    resolver: REJECTED when unresolvable), probe-then-delete raw SQL,
    EXISTENCE-based idempotency (replay = duplicate, no write), verdict
    vocabulary mapped/duplicate/deferred/rejected, global_uuid = source
    on every settled verdict."""

    def _seed_live_note(self, client, app_key, task_internal):
        """A drained Task + an entity-parented note on it (the live
        phase). Returns (task_global, note_global, old_edge_row)."""
        created = _status_map(
            _drain(
                client, app_key, _batch([_create(task_internal, type="Task")])
            )
        )
        assert created[task_internal]["status"] == "mapped"
        task_global = created[task_internal]["global_uuid"]
        payload = _note_payload(
            "live note",
            relations=[
                {
                    "relation_type": "contained_by",
                    "target": task_internal,
                    "target_type": "entity",
                }
            ],
        )
        note = _drain(
            client,
            app_key,
            _batch(
                [_fact(f"{task_internal}::note", "Note", payload)],
                batch_id="b2",
            ),
        ).get_json()["results"][0]
        assert note["status"] == "mapped"
        note_global = note["global_uuid"]
        old_edge = _soil_relation(
            "contained_by", note_global, task_global.split("core_", 1)[-1]
        )
        assert old_edge is not None
        return task_global, note_global, old_edge

    # ------------------------------------------------------------------
    # T1. Grammar: op remove's closed 3-field payload.
    # ------------------------------------------------------------------

    def test_remove_with_to_target_rejected(self, client, app_key):
        """CLOSED 3-field set: carrying to_target is an unknown-field
        reject (a remove has no destination edge)."""
        rec = _remove("rm-extra", "s", "f")
        rec["payload"]["to_target"] = "X::2026-12-13"
        result = _drain(
            client, app_key, _batch([rec])
        ).get_json()["results"][0]
        assert result["status"] == "rejected"
        assert "unknown payload field(s): to_target" in result["reason"]
        assert (
            "allowed: from_target, relation_type, source" in result["reason"]
        )

    @pytest.mark.parametrize(
        "field", ["relation_type", "source", "from_target"]
    )
    def test_remove_missing_field_rejected(self, client, app_key, field):
        rec = _remove(f"rm-miss-{field}", "s", "f")
        del rec["payload"][field]
        result = _drain(
            client, app_key, _batch([rec])
        ).get_json()["results"][0]
        assert result["status"] == "rejected"
        assert f"payload.{field} must be a non-empty string" in result["reason"]

    def test_remove_non_string_and_empty_fields_rejected(
        self, client, app_key
    ):
        for field in ("relation_type", "source", "from_target"):
            for bad in (17, "", None):
                rec = _remove(f"rm-bad-{field}", "s", "f")
                rec["payload"][field] = bad
                result = _drain(
                    client, app_key, _batch([rec])
                ).get_json()["results"][0]
                assert result["status"] == "rejected", (field, bad)
                assert (
                    f"payload.{field} must be a non-empty string"
                    in result["reason"]
                )

    def test_unknown_op_rejected_names_both_ops(self, client, app_key):
        """The op gate is closed to exactly {retarget, remove}; the
        reworded error names both."""
        rec = _remove("rm-op", "s", "f")
        rec["op"] = "move"
        result = _drain(
            client, app_key, _batch([rec])
        ).get_json()["results"][0]
        assert result["status"] == "rejected"
        assert "'remove'" in result["reason"]
        assert "'retarget'" in result["reason"]
        assert "'move'" in result["reason"]

    def test_retarget_payload_still_closed_four_fields(
        self, client, app_key
    ):
        """op retarget is unchanged: its closed 4-field set still demands
        to_target (a retarget without it is a loud reject)."""
        rec = _retarget("rt-miss", "s", "f", "t")
        del rec["payload"]["to_target"]
        result = _drain(
            client, app_key, _batch([rec])
        ).get_json()["results"][0]
        assert result["status"] == "rejected"
        assert "payload.to_target must be a non-empty string" in result["reason"]

    # ------------------------------------------------------------------
    # T2-T4. Verdicts: mapped / duplicate-no-write / rejected.
    # ------------------------------------------------------------------

    def test_remove_deletes_present_edge_mapped(self, client, app_key):
        """Edge PRESENT → DELETE → mapped, global_uuid = source; the
        change_log gains exactly the seed insert + one delete row (the
        relation lane is delta-silent otherwise — no insert replaces the
        edge)."""
        task_global, note_global, old_edge = self._seed_live_note(
            client, app_key, "task-rm"
        )
        task_plain = task_global.split("core_", 1)[-1]
        results = _status_map(
            _drain(
                client,
                app_key,
                _batch(
                    [
                        _remove(
                            "task-rm::note::remove",
                            source="task-rm::note",
                            from_target="task-rm",
                        )
                    ],
                    batch_id="b3",
                ),
            )
        )
        remove = results["task-rm::note::remove"]
        assert remove["status"] == "mapped"
        assert remove["global_uuid"] == note_global

        # the from-edge is gone and nothing replaced it
        assert _soil_relation("contained_by", note_global, task_plain) is None
        assert _sysrel_change_rows() == [
            (old_edge["uuid"], "insert"),
            (old_edge["uuid"], "delete"),
        ]

    def test_remove_absent_edge_is_duplicate_no_write(self, client, app_key):
        """Edge ABSENT → duplicate, NO write of any kind (api#118's true
        no-op spirit: no delta, no hash churn), still global_uuid =
        source."""
        _drain(client, app_key, _batch([_create("task-rm3", type="Task")]))
        note = _drain(
            client,
            app_key,
            _batch(
                [
                    _fact(
                        "task-rm3::note",
                        "Note",
                        _note_payload("plain note"),
                    )
                ],
                batch_id="b2",
            ),
        ).get_json()["results"][0]
        assert note["status"] == "mapped"
        note_global = note["global_uuid"]
        result = _drain(
            client,
            app_key,
            _batch(
                [
                    _remove(
                        "rm-absent",
                        source="task-rm3::note",
                        from_target="task-rm3",
                    )
                ],
                batch_id="b3",
            ),
        ).get_json()["results"][0]
        assert result["status"] == "duplicate"
        assert result["global_uuid"] == note_global
        # no write of any kind: the change_log is untouched
        assert _sysrel_change_rows() == []

    def test_remove_unknown_from_target_rejected(self, client, app_key):
        """Verbatim retarget strictness: an unresolvable from_target is
        terminal rejected — the edge cannot have existed against a
        never-drained target, a defer would retry forever, and a silent
        mapped would hide client bugs."""
        _drain(
            client,
            app_key,
            _batch([_fact("u5rm::note", "Note", _note_payload("n"))]),
        )
        result = _drain(
            client,
            app_key,
            _batch(
                [
                    _remove(
                        "rm-rej",
                        source="u5rm::note",
                        from_target="core_00000000-0000-4000-8000-000000000000",
                    )
                ],
                batch_id="b2",
            ),
        ).get_json()["results"][0]
        assert result["status"] == "rejected"
        assert "unknown global" in result["reason"]
        assert _sysrel_change_rows() == []

    # ------------------------------------------------------------------
    # T5-T7. Defer, replay idempotency, coexistence.
    # ------------------------------------------------------------------

    def test_remove_unresolved_source_defers(self, client, app_key):
        """Unresolvable source rides the fact resolver's ledger machinery
        unchanged: deferred (tada#10 defer composition), no partial
        application."""
        result = _drain(
            client,
            app_key,
            _batch(
                [
                    _remove(
                        "rm-def",
                        source="u-ghost-note",
                        from_target="u-ghost-task",
                    )
                ],
                batch_id="b2",
            ),
        ).get_json()["results"][0]
        assert result["status"] == "deferred"
        assert "not yet drained" in result["reason"]
        # deferred = no partial application: no edge rows touched
        assert _sysrel_change_rows() == []

    def test_remove_replay_is_duplicate_without_writes(
        self, client, app_key
    ):
        """Replay of an already-applied remove = duplicate + no write:
        existence-based idempotency, the retarget P6 pattern."""
        _task_global, note_global, _old_edge = self._seed_live_note(
            client, app_key, "task-rp2"
        )
        records = [
            _remove(
                "task-rp2::note::remove",
                source="task-rp2::note",
                from_target="task-rp2",
            )
        ]
        first = _status_map(
            _drain(client, app_key, _batch(records, batch_id="b3"))
        )
        assert first["task-rp2::note::remove"]["status"] == "mapped"
        after_first = _sysrel_change_rows()

        replay = _status_map(
            _drain(client, app_key, _batch(records, batch_id="b4"))
        )
        remove = replay["task-rp2::note::remove"]
        assert remove["status"] == "duplicate"
        assert remove["global_uuid"] == note_global
        # existence-based idempotency (P6): not a single new change_log row
        assert _sysrel_change_rows() == after_first

    def test_retarget_and_remove_same_edge_order_deterministic(
        self, client, app_key
    ):
        """T7: a retarget and a remove for the SAME edge in one batch
        process in request order (the fact pass is wire-ordered), so the
        verdicts are pinned per ordering and both orders converge on the
        same stored state — the note→Event edge:
        [remove, retarget]: remove deletes the live edge (mapped); the
        retarget's from-delete hits zero rows and its absent to-edge
        probe inserts → mapped.
        [retarget, remove]: retarget moves the edge (mapped); the remove
        probes the already-moved-from edge → absent → duplicate, no
        write."""
        # Order A: [event, remove, retarget]
        task_global, note_global, old_edge = self._seed_live_note(
            client, app_key, "task-co"
        )
        task_plain = task_global.split("core_", 1)[-1]
        results = _status_map(
            _drain(
                client,
                app_key,
                _batch(
                    [
                        _event("X::2026-12-13", "X"),
                        _remove(
                            "task-co::remove",
                            source="task-co::note",
                            from_target="task-co",
                        ),
                        _retarget(
                            "task-co::retarget",
                            source="task-co::note",
                            from_target="task-co",
                            to_target="X::2026-12-13",
                        ),
                    ],
                    batch_id="b3",
                ),
            )
        )
        event_global = results["X::2026-12-13"]["global_uuid"]
        assert results["task-co::remove"]["status"] == "mapped"
        assert results["task-co::remove"]["global_uuid"] == note_global
        assert results["task-co::retarget"]["status"] == "mapped"
        assert results["task-co::retarget"]["global_uuid"] == note_global
        assert _soil_relation("contained_by", note_global, task_plain) is None
        edge_a = _soil_relation("contained_by", note_global, event_global)
        assert edge_a is not None
        assert edge_a["target_type"] == "item"
        change_a = _sysrel_change_rows()
        # remove logged the seed delete; the retarget only the insert
        # (its from-delete hit zero rows — zero-rowcount deletes never
        # reach the change_log, the retarget-replay precedent)
        assert change_a == [
            (old_edge["uuid"], "insert"),
            (old_edge["uuid"], "delete"),
            (edge_a["uuid"], "insert"),
        ]

        # Order B: fresh seed, [event, retarget, remove]
        task_global_b, note_global_b, old_edge_b = self._seed_live_note(
            client, app_key, "task-cob"
        )
        task_plain_b = task_global_b.split("core_", 1)[-1]
        results_b = _status_map(
            _drain(
                client,
                app_key,
                _batch(
                    [
                        _event("Y::2026-12-13", "Y"),
                        _retarget(
                            "task-cob::retarget",
                            source="task-cob::note",
                            from_target="task-cob",
                            to_target="Y::2026-12-13",
                        ),
                        _remove(
                            "task-cob::remove",
                            source="task-cob::note",
                            from_target="task-cob",
                        ),
                    ],
                    batch_id="b4",
                ),
            )
        )
        event_global_b = results_b["Y::2026-12-13"]["global_uuid"]
        assert results_b["task-cob::retarget"]["status"] == "mapped"
        assert results_b["task-cob::remove"]["status"] == "duplicate"
        assert results_b["task-cob::remove"]["global_uuid"] == note_global_b
        assert (
            _soil_relation("contained_by", note_global_b, task_plain_b) is None
        )
        edge_b = _soil_relation("contained_by", note_global_b, event_global_b)
        assert edge_b is not None
        assert edge_b["target_type"] == "item"
        # the remove wrote nothing: exactly the retarget's delete + insert
        assert _sysrel_change_rows() == change_a + [
            (old_edge_b["uuid"], "insert"),
            (old_edge_b["uuid"], "delete"),
            (edge_b["uuid"], "insert"),
        ]


class TestDrainFactValidation:
    def test_amend_rejected_facts_are_immutable(self, client, app_key, triage_scope):
        _drain(client, app_key, _batch([_event("ev-1", "ev-1")]))
        result = _drain(
            client,
            app_key,
            _batch(
                [
                    _fact(
                        "ev-1",
                        "Event",
                        _importer_event_payload("ev-1"),
                        op="amend",
                    )
                ],
                batch_id="b2",
            ),
        ).get_json()["results"][0]
        assert result["status"] == "rejected"
        assert "facts are immutable" in result["reason"]
        assert _soil_count("Event") == 1

    def test_unsupported_fact_type_rejected(self, client, app_key):
        """A baseline FACT type that is not drainable (Message) routes to
        the entity lane's type rejection — per-record, never a 400."""
        result = _drain(
            client,
            app_key,
            _batch(
                [
                    _fact(
                        "m-1",
                        "Message",
                        {"data": {"body": "hi"}},
                    )
                ]
            ),
        ).get_json()["results"][0]
        assert result["status"] == "rejected"
        assert "non-drainable" in result["reason"]
        assert _soil_count("Message") == 0

    def test_metadata_collision_guards(self, client, app_key):
        base = _importer_event_payload("ev-x")
        cases = [
            # drain-owned provenance namespace
            _fact("ev-x", "Event", {**base, "metadata": {**base["metadata"], "drain": {}}}),
            # drain-owned mapping key
            _fact(
                "ev-x",
                "Event",
                {
                    **base,
                    "metadata": {
                        **base["metadata"],
                        "refs": {APP: "sneaky"},
                    },
                },
            ),
            # refs non-object
            _fact(
                "ev-x",
                "Event",
                {**base, "metadata": {**base["metadata"], "refs": "flat"}},
            ),
        ]
        results = _drain(client, app_key, _batch(cases)).get_json()["results"]
        for r in results:
            assert r["status"] == "rejected", r
            assert "drain-owned" in r["reason"] or "must be an object" in r["reason"]
        assert _soil_count("Event") == 0

    def test_metadata_source_mismatch_rejected(self, client, app_key):
        """metadata.source, when present, MUST equal app_id — a foreign
        source would mint a fact the adopt lookup could never re-find."""
        payload = _importer_event_payload("ev-x")
        payload["metadata"]["source"] = "otherapp"
        result = _drain(
            client, app_key, _batch([_fact("ev-x", "Event", payload)])
        ).get_json()["results"][0]
        assert result["status"] == "rejected"
        assert "source" in result["reason"]

    def test_unknown_payload_field_rejected(self, client, app_key):
        """The fact payload is a closed shape (decision 2): an unknown
        key would be silently dropped by the mint — rejected instead."""
        payload = _importer_event_payload("ev-x")
        payload["bogus"] = 1
        result = _drain(
            client, app_key, _batch([_fact("ev-x", "Event", payload)])
        ).get_json()["results"][0]
        assert result["status"] == "rejected"
        assert "unknown payload field" in result["reason"]

    @pytest.mark.parametrize(
        "rec,fragment",
        [
            # payload.data required (dict)
            (
                _fact("ev-x", "Event", {"metadata": {"source": APP}}),
                "payload.data must be an object",
            ),
            (
                _fact("ev-x", "Event", {"data": "flat"}),
                "payload.data must be an object",
            ),
            # metadata non-object
            (
                _fact("ev-x", "Event", {"data": {}, "metadata": "flat"}),
                "payload.metadata must be an object",
            ),
            # canonical_at non-string
            (
                _fact("ev-x", "Event", {"data": {}, "canonical_at": 17}),
                "canonical_at must be an ISO-8601 string",
            ),
            # relations entry shape (same validation as entities)
            (
                _fact("ev-x", "Event", {"data": {}, "relations": [{"target": ""}]}),
                "relations",
            ),
            (
                _fact("ev-x", "Event", {"data": {}, "relations": "flat"}),
                "relations",
            ),
            # client timestamps
            (
                _fact("ev-x", "Event", {"data": {}}, client_created_at=17),
                "client_created_at",
            ),
        ],
    )
    def test_rejected_fact_records(self, client, app_key, rec, fragment):
        response = _drain(client, app_key, _batch([rec]))
        assert response.status_code == 200
        result = response.get_json()["results"][0]
        assert result["status"] == "rejected", result
        assert fragment in result["reason"]
        assert _soil_count("Event") == 0


# ============================================================================
# 8. Retire effect (the 2026-12-17 lane-completion slice): op="retire"
#    resolves like an amend (refs → global uuid → native-uid adopt) and
#    applies handle_forget's exact mechanics — a bare Tombstone +
#    core.entity.supersede. Task grammar: ends by CONVERSION.
# ============================================================================


def _retire(internal_uuid, rtype="Transaction"):
    return {
        "internal_uuid": internal_uuid,
        "type": rtype,
        "op": "retire",
        "payload": {},
    }


def _entity_row(global_uuid):
    """The raw entity row (supersession columns included), uuid-prefixed
    or plain."""
    plain = global_uuid.split("core_", 1)[-1]
    conn = _app_conn()
    try:
        row = conn.execute(
            "SELECT * FROM entity WHERE uuid = ?", (plain,)
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def _seed_entity(client, auth_headers, rtype, source_id, source=APP, **extra):
    """Pre-seed an importer-era entity exactly like the provider runtime
    stores a tada-importer upsert: metadata merged FLAT into data, so
    data carries source_id + source = app_id and NO data.refs.<app_id>.
    Returns the core_-prefixed global uuid."""
    data = {
        "source_id": source_id,
        "source": source,
        "title": f"importer-era {rtype.lower()}",
    }
    data.update(extra)
    created = client.post(
        "/mg",
        json={"op": "create", "type": rtype, "data": data},
        headers=auth_headers,
    )
    assert created.status_code == 200
    return created.get_json()["result"]["uuid"]


def _live_source_id_count(source_id):
    conn = _app_conn()
    try:
        return conn.execute(
            "SELECT COUNT(*) FROM entity WHERE "
            "json_extract(data, '$.source_id') = ? "
            "AND superseded_by IS NULL",
            (source_id,),
        ).fetchone()[0]
    finally:
        conn.close()


def _tombstone_count():
    conn = _app_conn()
    try:
        return conn.execute(
            "SELECT COUNT(*) FROM entity WHERE type = 'Tombstone'"
        ).fetchone()[0]
    finally:
        conn.close()


class TestDrainRetire:
    def test_retire_by_refs_supersedes_and_tombstones(self, client, app_key):
        """The lane-completion contract: a drained Task, retired by its
        drained refs identity — mapped, the row superseded (Task ends by
        CONVERSION), and handle_forget's exact writes: exactly one bare
        Tombstone whose uuid the row's superseded_by carries."""
        created = _drain(
            client, app_key, _batch([_create("task-1", type="Task")])
        )
        assert created.get_json()["results"][0]["status"] == "mapped"
        global_uuid = created.get_json()["results"][0]["global_uuid"]

        response = _drain(
            client, app_key, _batch([_retire("task-1", rtype="Task")])
        )
        assert response.status_code == 200
        result = response.get_json()["results"][0]
        assert result["status"] == "mapped"
        assert result["global_uuid"] == global_uuid

        row = _entity_row(global_uuid)
        assert row["superseded_by"] is not None  # CONVERSION, not a status
        assert _tombstone_count() == 1
        tombstone = _entity_row(row["superseded_by"])
        assert tombstone is not None
        assert tombstone["type"] == "Tombstone"
        # the forget mechanics are bare: no data on the tombstone
        assert json.loads(tombstone["data"] or "{}") == {}
        # superseded rows drop from live queries (the resurrection fix)
        assert _live_source_id_count("task-1") == 0

    def test_retire_by_global_uuid(self, client, app_key, auth_headers):
        """An importer-era entity addressed by its core_-prefixed global
        uuid (the C2 contract) retires directly — existence-checked,
        type-checked, NO refs write (a global uuid is not an app-local
        idempotency key)."""
        global_uuid = _seed_entity(client, auth_headers, "Task", "native-g")
        response = _drain(
            client,
            app_key,
            _batch([_retire(global_uuid, rtype="Task")]),
        )
        result = response.get_json()["results"][0]
        assert result["status"] == "mapped"
        assert result["global_uuid"] == global_uuid
        row = _entity_row(global_uuid)
        assert row["superseded_by"] is not None
        assert _tombstone_count() == 1
        # the mapping namespace is untouched
        assert "refs" not in json.loads(row["data"] or "{}")

    def test_retire_by_global_uuid_idempotent_replay(self, client, app_key, auth_headers):
        """Replaying the same global-uuid retire: the direct address
        resolves the (now superseded) row — no-op duplicate, no second
        tombstone."""
        global_uuid = _seed_entity(client, auth_headers, "Task", "native-g2")
        for expected in ("mapped", "duplicate"):
            response = _drain(
                client,
                app_key,
                _batch([_retire(global_uuid, rtype="Task")]),
            )
            result = response.get_json()["results"][0]
            assert result["status"] == expected
            assert result["global_uuid"] == global_uuid
        assert _tombstone_count() == 1

    def test_retire_by_native_uid_adopts_importer_entity(self, client, app_key, auth_headers):
        """A retire keyed on the bare native uid (no data.refs.tada —
        the importer never wrote one) adopts the importer-era entity via
        the (data.source, data.source_id) natural key and supersedes IT —
        the same resolution ladder an amend uses."""
        native = "native-retire-1"
        global_uuid = _seed_entity(client, auth_headers, "Task", native)
        response = _drain(
            client, app_key, _batch([_retire(native, rtype="Task")])
        )
        result = response.get_json()["results"][0]
        assert result["status"] == "mapped"
        assert result["global_uuid"] == global_uuid  # adopted, not re-minted
        assert _entity_row(global_uuid)["superseded_by"] is not None

    def test_retire_replay_after_supersession_is_duplicate(self, client, app_key):
        """The idempotency replay for the refs-addressed retire: the first
        application superseded the row, so the LIVE lookups (find_by_ref,
        adopt) miss by construction — the replay resolves through the
        superseded-aware lookup and reports no-op success."""
        created = _drain(
            client, app_key, _batch([_create("task-replay", type="Task")])
        )
        global_uuid = created.get_json()["results"][0]["global_uuid"]
        for expected in ("mapped", "duplicate", "duplicate"):
            response = _drain(
                client, app_key, _batch([_retire("task-replay", rtype="Task")])
            )
            result = response.get_json()["results"][0]
            assert result["status"] == expected, result
            assert result["global_uuid"] == global_uuid
        assert _tombstone_count() == 1

    def test_retire_replay_native_uid_importer_row(self, client, app_key, auth_headers):
        """Same replay discipline for the adopt-addressed shape: an
        importer-era row retired by native uid replays as duplicate via
        the superseded-aware native-uid lookup."""
        native = "native-retire-replay"
        global_uuid = _seed_entity(client, auth_headers, "Task", native)
        for expected in ("mapped", "duplicate"):
            response = _drain(
                client, app_key, _batch([_retire(native, rtype="Task")])
            )
            result = response.get_json()["results"][0]
            assert result["status"] == expected
            assert result["global_uuid"] == global_uuid
        assert _tombstone_count() == 1

    def test_retire_unknown_internal_uuid_deferred(self, client, app_key):
        """tada#10: a retire for a completely-unmapped internal uuid —
        the composer-window done, the conversion half-applier — defers
        into the #35 ledger instead of terminal-rejecting (the heal path
        is pinned in TestDrainOwnTargetDefer below). Nothing minted,
        nothing superseded by a deferred record."""
        response = _drain(
            client, app_key, _batch([_retire("never-drained", rtype="Task")])
        )
        result = response.get_json()["results"][0]
        assert result["status"] == "deferred"
        assert result["reason"] == (
            "relation target not yet drained: never-drained"
        )
        assert _entity_by_ref(APP, "never-drained") is None

    def test_retire_unknown_global_uuid_deferred(self, client, app_key):
        """tada#10, the global-uuid address form: a retire naming a
        core_ uuid no entity holds defers with the same reason shape —
        the address itself rides the ledger's target recovery. It can
        never self-heal (Core mints global uuids; no later record mints
        at a client-named one), so the threshold conversion is the
        terminal backstop — but the verdict family is the uniform
        own-target miss."""
        response = _drain(
            client,
            app_key,
            _batch(
                [_retire("core_00000000-0000-4000-8000-000000000000", rtype="Task")]
            ),
        )
        result = response.get_json()["results"][0]
        assert result["status"] == "deferred"
        assert result["reason"] == (
            "relation target not yet drained: "
            "core_00000000-0000-4000-8000-000000000000"
        )

    def test_retire_with_nonempty_payload_rejected(self, client, app_key):
        """A retire carries no data — a non-empty payload is a caller
        bug (a done/cancel trying to smuggle an amend), loud, never
        silently dropped."""
        rec = _retire("task-x", rtype="Task")
        rec["payload"] = {"status": "confirmed"}
        response = _drain(client, app_key, _batch([rec]))
        result = response.get_json()["results"][0]
        assert result["status"] == "rejected"
        assert "retire payload must be empty" in result["reason"]

    def test_retire_type_mismatch_rejected(self, client, app_key):
        """Protective reject, mirroring the amend: a record retires as
        the type its target was minted as."""
        created = _drain(
            client, app_key, _batch([_create("txn-1", type="Transaction")])
        )
        global_uuid = created.get_json()["results"][0]["global_uuid"]
        response = _drain(
            client, app_key, _batch([_retire("txn-1", rtype="Task")])
        )
        result = response.get_json()["results"][0]
        assert result["status"] == "rejected"
        assert "type mismatch" in result["reason"]
        assert _entity_row(global_uuid)["superseded_by"] is None

    def test_retire_non_drainable_type_rejected(self, client, app_key):
        """The type whitelist gates before any op logic — Scope (and
        Agent/Operator, absent from BASELINE entirely) are unreachable,
        which is what makes forget's identity/scope-governance guards
        unreachable here."""
        response = _drain(
            client, app_key, _batch([_retire("scope-x", rtype="Scope")])
        )
        result = response.get_json()["results"][0]
        assert result["status"] == "rejected"
        assert "unknown or non-drainable type" in result["reason"]

    def test_retire_scoped_entity_denied_without_frame(
        self, client, app_key, auth_headers
    ):
        """The RFC-011 §4.9(2) write gate, mirrored from forget: with
        enforcement on, an app-key caller is unframed — a scoped entity
        is not theirs to retire. Per-record rejected (drain's contract),
        the entity untouched."""
        global_uuid = _seed_entity(
            client, auth_headers, "Task", "scoped-1", scopes=["scope-label-1"]
        )
        response = _drain(
            client, app_key, _batch([_retire("scoped-1", rtype="Task")])
        )
        result = response.get_json()["results"][0]
        assert result["status"] == "rejected"
        assert "scope you are not inside" in result["reason"]
        assert _entity_row(global_uuid)["superseded_by"] is None
        assert _tombstone_count() == 0

    def test_retire_and_fact_pair_in_one_batch(self, client, app_key):
        """The done wire shape in one batch: the retire (entity lane) and
        the Event/Note fact pair (soil lane), retire record FIRST — wire
        order is irrelevant because the lanes run facts-first (the
        schemas' conversion ordering contract), and neither record
        references the other across lanes (fact relations reference soil
        facts only)."""
        created = _drain(
            client, app_key, _batch([_create("task-pair", type="Task")])
        )
        global_uuid = created.get_json()["results"][0]["global_uuid"]
        pair = [
            _event("ev-1", "task-pair"),
            {
                "internal_uuid": "ev-1::note",
                "type": "Note",
                "op": "create",
                "payload": {
                    "data": {"description": "why"},
                    "metadata": {"source": APP, "day": "2026-12-17"},
                    "relations": [
                        {"relation_type": "contained_by", "target": "ev-1"}
                    ],
                },
            },
        ]
        response = _drain(
            client,
            app_key,
            _batch([_retire("task-pair", rtype="Task"), *pair]),
        )
        results = {r["internal_uuid"]: r for r in response.get_json()["results"]}
        assert results["task-pair"]["status"] == "mapped"
        assert results["task-pair"]["global_uuid"] == global_uuid
        assert results["ev-1"]["status"] == "mapped"
        assert results["ev-1::note"]["status"] == "mapped"
        assert _entity_row(global_uuid)["superseded_by"] is not None
        assert _soil_count("Event") == 1
        assert _soil_count("Note") == 1


# ============================================================================
# 10. Facts-first lane order (the schemas' conversion ordering contract —
#     task.yaml/event.yaml: "the Event fact is yielded BEFORE the retire;
#     a crash between them converges on replay ... a retired Task with no
#     Event record is the unrecoverable direction and must never occur").
#     Wire order in the batch is irrelevant; handle_drain processes the
#     fact lane first, always.
# ============================================================================


class TestDrainFactsFirstLaneOrder:
    def test_fact_lane_runs_before_entity_lane(
        self, client, app_key, triage_scope, monkeypatch
    ):
        """Deterministic order proof: a done-conversion batch laid out in
        tada's wire order [retire(Task), Event, Note] must have BOTH fact
        records processed before the retire record — spied on the two
        lane entry points (_process_fact_record = the fact lane's
        processor, _validate_record = the entity lane's first per-record
        call). Pins the schema contract against a regression back to
        entity-first processing."""
        from api.handlers import drain

        created = _drain(
            client, app_key, _batch([_create("task-ff-order", type="Task")])
        )
        assert created.get_json()["results"][0]["status"] == "mapped"

        calls: list[str] = []
        real_fact = drain._process_fact_record
        real_entity = drain._validate_record

        def spy_fact(soil, core_conn, app_id, rec, *args, **kwargs):
            calls.append("fact:" + str(rec.get("internal_uuid")))
            return real_fact(soil, core_conn, app_id, rec, *args, **kwargs)

        def spy_entity(rec, app_id, *args, **kwargs):
            calls.append("entity:" + str(rec.get("internal_uuid")))
            return real_entity(rec, app_id, *args, **kwargs)

        monkeypatch.setattr(drain, "_process_fact_record", spy_fact)
        monkeypatch.setattr(drain, "_validate_record", spy_entity)

        response = _drain(
            client,
            app_key,
            _batch(
                [
                    _retire("task-ff-order", rtype="Task"),
                    _event("ev-ff", "task-ff-order"),
                    _fact(
                        "note-ff",
                        "Note",
                        {
                            "data": {"description": "why"},
                            "metadata": {"source": APP, "day": _DAY},
                            "relations": [
                                {
                                    "relation_type": "contained_by",
                                    "target": "ev-ff",
                                }
                            ],
                        },
                    ),
                ]
            ),
        )
        results = {r["internal_uuid"]: r for r in response.get_json()["results"]}
        assert results["task-ff-order"]["status"] == "mapped"
        assert results["ev-ff"]["status"] == "mapped"
        assert results["note-ff"]["status"] == "mapped"
        # THE contract: facts processed before the entity record,
        # regardless of the [retire, Event, Note] wire order.
        assert calls == ["fact:ev-ff", "fact:note-ff", "entity:task-ff-order"]

    def test_done_batch_end_state_and_replay(self, client, app_key, triage_scope):
        """End-state integration: the done wire shape [retire(Task),
        Event, Note] drains to the schema's settled state — Task
        superseded (CONVERSION), Event + Note facts minted with the
        Note's contained_by relation — and replaying the whole batch is
        idempotent: the retire resolves superseded-aware (duplicate, no
        second tombstone), the facts replay via their metadata.refs
        mapping (duplicate, no re-mint)."""
        created = _drain(
            client, app_key, _batch([_create("task-ff-done", type="Task")])
        )
        global_uuid = created.get_json()["results"][0]["global_uuid"]

        batch = _batch(
            [
                _retire("task-ff-done", rtype="Task"),
                _event("ev-ff-done", "task-ff-done"),
                _fact(
                    "note-ff-done",
                    "Note",
                    {
                        "data": {"description": "why"},
                        "metadata": {"source": APP, "day": _DAY},
                        "relations": [
                            {
                                "relation_type": "contained_by",
                                "target": "ev-ff-done",
                            }
                        ],
                    },
                ),
            ]
        )
        first = _drain(client, app_key, batch)
        results = {r["internal_uuid"]: r for r in first.get_json()["results"]}
        assert results["task-ff-done"]["status"] == "mapped"
        assert results["task-ff-done"]["global_uuid"] == global_uuid
        assert results["ev-ff-done"]["status"] == "mapped"
        assert results["note-ff-done"]["status"] == "mapped"

        row = _entity_row(global_uuid)
        assert row["superseded_by"] is not None  # CONVERSION, not a status
        assert _tombstone_count() == 1
        event_uuid = results["ev-ff-done"]["global_uuid"]
        note_uuid = results["note-ff-done"]["global_uuid"]
        assert event_uuid.startswith("soil_")
        assert note_uuid.startswith("soil_")
        assert _soil_fact(event_uuid) is not None
        assert _soil_fact(note_uuid) is not None
        assert _soil_relation("contained_by", note_uuid, event_uuid) is not None

        # Full-batch replay: idempotent all the way down.
        replay = _drain(client, app_key, batch)
        reruns = {r["internal_uuid"]: r for r in replay.get_json()["results"]}
        assert reruns["task-ff-done"]["status"] == "duplicate"
        assert reruns["task-ff-done"]["global_uuid"] == global_uuid
        assert reruns["ev-ff-done"]["status"] == "duplicate"
        assert reruns["ev-ff-done"]["global_uuid"] == event_uuid
        assert reruns["note-ff-done"]["status"] == "duplicate"
        assert reruns["note-ff-done"]["global_uuid"] == note_uuid
        assert _tombstone_count() == 1  # no second tombstone
        assert _soil_count("Event") == 1  # no re-mint
        assert _soil_count("Note") == 1


# ============================================================================
# 9. Create-side native-uid adoption (the duplicate-twins defect, the
#    repair log's finding 1): a create whose native uid an importer-era
#    entity already holds ADOPTS it instead of minting a twin.
# ============================================================================


class TestDrainCreateAdopt:
    def test_create_native_uid_adopts_importer_entity(self, client, app_key, auth_headers):
        """The laundry-detergent defect, pinned: re-creating a record
        whose native uid an importer-era entity holds adopts the twin —
        duplicate via="adopt" carrying the adopted global, the create's
        full-mirror payload set-merged (the client's view wins), the
        refs backfill stamped, and NO second live entity minted."""
        native = "adopt-create-1"
        seeded_uuid = _seed_entity(client, auth_headers, "Task", native)
        response = _drain(
            client,
            app_key,
            _batch(
                [
                    _create(
                        native,
                        payload={"source_id": native, "title": "re-created"},
                        type="Task",
                    )
                ]
            ),
        )
        result = response.get_json()["results"][0]
        assert result["status"] == "duplicate"
        assert result["via"] == "adopt"
        assert result["global_uuid"] == seeded_uuid
        row = _entity_row(seeded_uuid)
        data = json.loads(row["data"])
        # the client's full mirror won the merge...
        assert data["title"] == "re-created"
        # ...importer keys survived...
        assert data["source_id"] == native
        assert data["source"] == APP
        # ...the backfill started the mapping...
        assert data["refs"] == {APP: native}
        # ...and there is exactly ONE live entity for the uid (no twin).
        assert _live_source_id_count(native) == 1

    def test_create_adopt_replay_resolves_via_refs(self, client, app_key, auth_headers):
        """After the adopt stamped data.refs.<app_id>, the next create
        replay resolves through find_by_ref — plain duplicate, no via."""
        native = "adopt-create-2"
        seeded_uuid = _seed_entity(client, auth_headers, "Task", native)
        body = _batch(
            [
                _create(
                    native,
                    payload={"source_id": native, "title": "re-created"},
                    type="Task",
                )
            ]
        )
        first = _drain(client, app_key, body).get_json()["results"][0]
        assert first["status"] == "duplicate"
        assert first["via"] == "adopt"
        second = _drain(client, app_key, body).get_json()["results"][0]
        assert second["status"] == "duplicate"
        assert "via" not in second  # the refs-replay path, not an adopt
        assert second["global_uuid"] == seeded_uuid

    def test_create_adopt_ambiguous_native_uid_rejected(self, client, app_key, auth_headers):
        """Never-mint-on-ambiguity: two live entities sharing the native
        uid is a contract violation — the create is rejected, and no
        third twin is minted."""
        _seed_entity(client, auth_headers, "Task", "dup-create", title="first")
        _seed_entity(client, auth_headers, "Task", "dup-create", title="second")
        response = _drain(
            client,
            app_key,
            _batch(
                [
                    _create(
                        "dup-create",
                        payload={"source_id": "dup-create", "title": "third"},
                        type="Task",
                    )
                ]
            ),
        )
        result = response.get_json()["results"][0]
        assert result["status"] == "rejected"
        assert "ambiguous" in result["reason"]
        assert _live_source_id_count("dup-create") == 2

    def test_create_type_filtered_no_cross_type_adopt(self, client, app_key, auth_headers):
        """The adopt lookup is type-filtered: a Task-native-uid create
        typed as Recurrence finds nothing (they are different entities)
        and mints fresh."""
        native = "typed-native"
        _seed_entity(client, auth_headers, "Task", native)
        response = _drain(
            client,
            app_key,
            _batch(
                [
                    _create(
                        native,
                        payload={"source_id": native, "rrule": "FREQ=DAILY"},
                        type="Recurrence",
                    )
                ]
            ),
        )
        result = response.get_json()["results"][0]
        assert result["status"] == "mapped"  # minted, not adopted
        assert _live_source_id_count(native) == 2  # the Task AND the Recurrence


# ============================================================================
# Defer accounting (memogarden#35): a record whose relation target NEVER
# drains (orphaned draft / deleted parent / picker misfire) used to defer
# forever — client-journal `sent`, re-flushing every tick, invisible (the
# deferred lane has no chip; "0 pending" lies). The ledger counts
# consecutive flushes of the same record (app_id + internal_uuid +
# payload hash) and converts past the threshold to a terminal `rejected`,
# which rides the client's existing dead-letter chip + auto-discard
# machinery with zero client deploy.
# ============================================================================


@pytest.fixture(autouse=True)
def _isolated_defer_ledger():
    """Fresh ledger per test — in-memory process-global state must
    never leak across tests (order-independence pin). Clearing around
    EVERY test in this file is harmless for the pre-accounting pins and
    keeps the accounting pins below hermetic."""
    from api.handlers import drain as drain_module

    drain_module._defer_ledger.clear()
    yield
    drain_module._defer_ledger.clear()


def _defer_entry_count(drain_module, internal_uuid):
    """Sum of ledger counts under one internal_uuid (any payload hash)."""
    return sum(
        entry["count"]
        for (app_id, uuid, _hash), entry in drain_module._defer_ledger.items()
        if uuid == internal_uuid
    )


class TestDrainDeferAccounting:
    def _deferred_create(self, internal_uuid="u-dep", target="u-missing"):
        return _create(
            internal_uuid,
            payload={
                "label": "dep",
                "relations": [
                    {"relation_type": "explains", "target": target}
                ],
            },
        )

    def _flush(self, client, app_key, records, batch_id):
        return _status_map(
            _drain(client, app_key, _batch(records, batch_id=batch_id))
        )

    def test_defers_below_default_threshold_rejects_at_it(
        self, client, app_key
    ):
        """Flushes 1..9 of the same record (same identity, same payload)
        defer; the 10th flush — the DEFAULT threshold — flips to the
        terminal rejected with the exact new reason string. The entry is
        deleted on the reject: the next flush counts from scratch
        (defers again) rather than re-rejecting immediately."""
        from api.handlers import drain as drain_module

        rec = self._deferred_create()
        for i in range(1, 10):
            statuses = self._flush(client, app_key, [rec], f"b{i}")
            assert statuses["u-dep"]["status"] == "deferred"
        statuses = self._flush(client, app_key, [rec], "b10")
        assert statuses["u-dep"]["status"] == "rejected"
        assert statuses["u-dep"]["reason"] == (
            "relation target never drained after repeated flushes: "
            "u-missing"
        )
        # terminal = ledger entry gone; a subsequent flush restarts at 1
        assert drain_module._defer_ledger == {}
        assert self._flush(client, app_key, [rec], "b11")[
            "u-dep"
        ]["status"] == "deferred"

    def test_mapped_verdict_clears_ledger(self, client, app_key):
        """A success (mapped) on any flush clears the ledger — a later
        defer for the same record starts from 1 again, not from the
        previous count."""
        from api.handlers import drain as drain_module

        rec = self._deferred_create(target="u-target")
        statuses = self._flush(client, app_key, [rec], "b1")
        assert statuses["u-dep"]["status"] == "deferred"
        assert _defer_entry_count(drain_module, "u-dep") == 1

        # the target drains; the SAME record (same payload) now maps and
        # its ledger entry is cleared
        mapped = self._flush(
            client, app_key, [_create("u-target", type="Task")], "b2"
        )
        assert mapped["u-target"]["status"] == "mapped"
        statuses = self._flush(client, app_key, [rec], "b3")
        assert statuses["u-dep"]["status"] == "mapped"
        assert drain_module._defer_ledger == {}

    def test_payload_change_resets_count(self, client, app_key, monkeypatch):
        """A payload change between flushes (same internal_uuid — the
        folded-edit shape: a pending create absorbing an amend changes
        its relations) starts a FRESH count instead of false-rejecting:
        with threshold 2 the first flush of each distinct payload defers
        and only a REPEAT of the same payload rejects."""
        rec_v1 = self._deferred_create()  # label "dep"
        rec_v2 = self._deferred_create()
        rec_v2["payload"]["label"] = "dep-edited"

        monkeypatch.setattr(settings, "drain_defer_reject_threshold", 2)
        statuses = self._flush(client, app_key, [rec_v1], "b1")
        assert statuses["u-dep"]["status"] == "deferred"
        # different payload, same identity: count resets — must NOT
        # reject on what would have been count 2 under identity-only
        # keying
        statuses = self._flush(client, app_key, [rec_v2], "b2")
        assert statuses["u-dep"]["status"] == "deferred"
        # the second flush of the SAME payload hits the threshold
        statuses = self._flush(client, app_key, [rec_v2], "b3")
        assert statuses["u-dep"]["status"] == "rejected"
        assert statuses["u-dep"]["reason"] == (
            "relation target never drained after repeated flushes: "
            "u-missing"
        )

    def test_different_records_never_cross_count(
        self, client, app_key, monkeypatch
    ):
        """Distinct internal uuids defer independently: with threshold
        2, two different records each defer their first flush and only
        the second flush OF THE SAME record rejects."""
        rec_a = self._deferred_create(internal_uuid="u-dep-a")
        rec_b = self._deferred_create(internal_uuid="u-dep-b")

        monkeypatch.setattr(settings, "drain_defer_reject_threshold", 2)
        statuses = self._flush(client, app_key, [rec_a], "b1")
        assert statuses["u-dep-a"]["status"] == "deferred"
        # rec_b's FIRST flush must not inherit rec_a's count
        statuses = self._flush(client, app_key, [rec_b], "b2")
        assert statuses["u-dep-b"]["status"] == "deferred"
        # each record rejects on its own second flush
        statuses = self._flush(client, app_key, [rec_a], "b3")
        assert statuses["u-dep-a"]["status"] == "rejected"
        statuses = self._flush(client, app_key, [rec_b], "b4")
        assert statuses["u-dep-b"]["status"] == "rejected"

    def test_fact_lane_participates_in_same_accounting(
        self, client, app_key, triage_scope, monkeypatch
    ):
        """The fact lane's clean-miss defer rides the same ledger: a
        Note targeting a never-drained Event rejects on the
        threshold-th flush of the same record."""
        note_payload = {
            "data": {"description": "n"},
            "metadata": {"source": APP, "day": _DAY, "task_source_id": "Y"},
            "relations": [
                {"relation_type": "contained_by", "target": "Y::2026-12-13"}
            ],
        }
        rec = _fact("Y-note", "Note", note_payload)
        monkeypatch.setattr(settings, "drain_defer_reject_threshold", 2)
        statuses = self._flush(client, app_key, [rec], "b1")
        assert statuses["Y-note"]["status"] == "deferred"
        statuses = self._flush(client, app_key, [rec], "b2")
        assert statuses["Y-note"]["status"] == "rejected"
        assert statuses["Y-note"]["reason"] == (
            "relation target never drained after repeated flushes: "
            "Y::2026-12-13"
        )

    def test_threshold_env_overridable(self, monkeypatch, tmp_path):
        """The threshold follows the settings pattern's env-override
        idiom (env wins over TOML; invalid values fail fast at settings
        load)."""
        missing = tmp_path / "missing.toml"
        config = tmp_path / "config.toml"
        config.write_text("[api]\ndrain_defer_reject_threshold = 4\n")

        monkeypatch.delenv(
            "MEMOGARDEN_DRAIN_DEFER_REJECT_THRESHOLD", raising=False
        )
        # TOML value when the env var is absent
        s = APISettings(config_path=config, verb="run")
        assert s.drain_defer_reject_threshold == 4
        s = APISettings(config_path=missing, verb="run")
        assert s.drain_defer_reject_threshold == 10

        # env wins over TOML
        monkeypatch.setenv("MEMOGARDEN_DRAIN_DEFER_REJECT_THRESHOLD", "3")
        s = APISettings(config_path=config, verb="run")
        assert s.drain_defer_reject_threshold == 3

        # garbage and out-of-range values fail fast at load
        monkeypatch.setenv("MEMOGARDEN_DRAIN_DEFER_REJECT_THRESHOLD", "bogus")
        with pytest.raises(ValueError, match="drain_defer_reject_threshold"):
            APISettings(config_path=missing, verb="run")
        monkeypatch.setenv("MEMOGARDEN_DRAIN_DEFER_REJECT_THRESHOLD", "0")
        with pytest.raises(ValueError, match="drain_defer_reject_threshold"):
            APISettings(config_path=missing, verb="run")

    def test_live_end_to_end_pin_small_threshold(
        self, client, app_key, monkeypatch
    ):
        """The live incident's shape at a small threshold: the same
        record re-flushed past the threshold exits as rejected — and
        the rejected verdict is the client dead-letter family's trigger
        (the reason deliberately carries none of its match needles:
        unknown internal/global uuid, ambiguous), so the chip shows the
        generic copy with zero client deploy."""
        from api.handlers import drain as drain_module

        monkeypatch.setattr(settings, "drain_defer_reject_threshold", 2)
        rec = self._deferred_create()
        assert self._flush(client, app_key, [rec], "b1")[
            "u-dep"
        ]["status"] == "deferred"
        statuses = self._flush(client, app_key, [rec], "b2")
        assert statuses["u-dep"]["status"] == "rejected"
        reason = statuses["u-dep"]["reason"]
        for needle in (
            "unknown internal uuid",
            "unknown global uuid",
            "unknown global relation target",
            "ambiguous",
        ):
            assert needle not in reason
        # nothing minted across the whole arc — defer/reject applies
        # nothing (same posture as the plain deferred lane)
        assert _entity_by_ref(APP, "u-dep") is None



# ============================================================================
# Own-target defer (tada#10): an amend/retire whose OWN target is
# completely unmapped — the composer's done-inside-the-unflushed-window
# shape: the done emits [pair, retire] while the create is still sitting
# unflushed, so the retire drains BEFORE its own create and the old
# terminal reject left the conversion half-applied (completed Event, task
# stuck live, re-done throwing effect_already_settled). The miss now
# defers into the #35 ledger (heals when the create lands; terminal
# reject past the threshold when it never does), while an address HELD by
# an entity the record cannot touch (exists-but-foreign: wrong type,
# another app's source, a superseded row) keeps the terminal reject.
# ============================================================================


class TestDrainOwnTargetDefer:
    def _flush(self, client, app_key, records, batch_id):
        return _status_map(
            _drain(client, app_key, _batch(records, batch_id=batch_id))
        )

    def test_unmapped_retire_heals_when_create_drains(
        self, client, app_key
    ):
        """The tada#10 heal path, end to end: batch1 retires a
        never-drained uid → deferred (not a dead letter); batch2 drains
        the create for the SAME internal uuid → the mapping mints;
        batch3 re-flushes the SAME retire record → it resolves through
        the refs stamp and supersedes the entity. No terminal reject
        anywhere, and the heal clears the ledger."""
        from api.handlers import drain as drain_module

        b1 = self._flush(
            client, app_key, [_retire("u-late", rtype="Task")], "b1"
        )
        assert b1["u-late"]["status"] == "deferred"
        assert b1["u-late"]["reason"] == (
            "relation target not yet drained: u-late"
        )

        b2 = self._flush(
            client, app_key, [_create("u-late", type="Task")], "b2"
        )
        assert b2["u-late"]["status"] == "mapped"
        global_uuid = b2["u-late"]["global_uuid"]

        b3 = self._flush(
            client, app_key, [_retire("u-late", rtype="Task")], "b3"
        )
        assert b3["u-late"]["status"] == "mapped"
        assert b3["u-late"]["global_uuid"] == global_uuid
        assert _entity_row(global_uuid)["superseded_by"] is not None

        # the heal resolved the record: the ledger entry is gone, so no
        # threshold conversion is pending behind the mapped verdict
        assert drain_module._defer_ledger == {}

    def test_unmapped_retire_converts_past_threshold(
        self, client, app_key, monkeypatch
    ):
        """The ledger's terminal conversion covers the new own-target
        defer: the same unmapped retire re-flushed past the threshold
        (controlled like the #35 tests) exits as the terminal rejected
        with the exact converted reason — the dead-letter chip's
        trigger — and nothing was ever minted."""
        monkeypatch.setattr(settings, "drain_defer_reject_threshold", 2)
        rec = _retire("u-ghost", rtype="Task")
        assert self._flush(client, app_key, [rec], "b1")[
            "u-ghost"
        ]["status"] == "deferred"
        statuses = self._flush(client, app_key, [rec], "b2")
        assert statuses["u-ghost"]["status"] == "rejected"
        assert statuses["u-ghost"]["reason"] == (
            "relation target never drained after repeated flushes: "
            "u-ghost"
        )
        assert _entity_by_ref(APP, "u-ghost") is None

    def test_unmapped_amend_converts_past_threshold(
        self, client, app_key, monkeypatch
    ):
        """Same terminal conversion for the amend form of the
        own-target miss (the amend's payload is what keys the ledger,
        so a folded payload change resets the count exactly like the
        #35 relation-target tests)."""
        monkeypatch.setattr(settings, "drain_defer_reject_threshold", 2)
        rec = _amend("u-ghost-amend", {"label": "x"})
        assert self._flush(client, app_key, [rec], "b1")[
            "u-ghost-amend"
        ]["status"] == "deferred"
        statuses = self._flush(client, app_key, [rec], "b2")
        assert statuses["u-ghost-amend"]["status"] == "rejected"
        assert statuses["u-ghost-amend"]["reason"] == (
            "relation target never drained after repeated flushes: "
            "u-ghost-amend"
        )

    def test_amend_held_by_wrong_type_importer_row_keeps_reject(
        self, client, app_key, auth_headers
    ):
        """The exists-but-foreign carve-out (the probe's source_id leg):
        the address IS held — an importer-era entity whose natural key
        matches but whose type differs from the record's rtype — so the
        amend keeps today's terminal reject instead of deferring into a
        ledger it could never exit by healing."""
        native = "native-held-wrong-type"
        global_uuid = _seed_entity(client, auth_headers, "Task", native)
        statuses = self._flush(
            client,
            app_key,
            [_amend(native, {"rrule": "FREQ=DAILY"}, rtype="Recurrence")],
            "b1",
        )
        assert statuses[native]["status"] == "rejected"
        assert "unknown internal uuid" in statuses[native]["reason"]
        # untouched, still live, still unstamped
        assert _entity_row(global_uuid)["superseded_by"] is None
        assert _entity_by_ref(APP, native) is None

    def test_retire_held_by_wrong_type_importer_row_keeps_reject(
        self, client, app_key, auth_headers
    ):
        """The carve-out on the retire miss site: a uid held by a
        different-type importer row is exists-but-foreign — terminal
        reject (today's verdict), never a defer."""
        native = "native-held-wrong-type-retire"
        global_uuid = _seed_entity(client, auth_headers, "Task", native)
        statuses = self._flush(
            client,
            app_key,
            [_retire(native, rtype="Recurrence")],
            "b1",
        )
        assert statuses[native]["status"] == "rejected"
        assert "unknown internal uuid" in statuses[native]["reason"]
        assert _entity_row(global_uuid)["superseded_by"] is None

    def test_amend_of_retired_refs_row_keeps_reject(
        self, client, app_key
    ):
        """The carve-out on the probe's superseded-refs leg: amending a
        uid whose holder was retired (live lookups miss by
        construction, the probe's include_superseded refs lookup hits)
        keeps the terminal reject — a retired row never heals back into
        an amendable entity."""
        _drain(client, app_key, _batch([_create("u-gone", type="Task")]))
        created = _entity_by_ref(APP, "u-gone")
        _drain(client, app_key, _batch([_retire("u-gone", rtype="Task")]))
        assert _entity_row(created["uuid"])["superseded_by"] is not None

        statuses = self._flush(
            client, app_key, [_amend("u-gone", {"label": "x"})], "b1"
        )
        assert statuses["u-gone"]["status"] == "rejected"
        assert "unknown internal uuid" in statuses["u-gone"]["reason"]

    def test_foreign_source_holder_keeps_reject(self, client, app_key, auth_headers):
        """The carve-out across the source boundary: the address is
        held by an importer row whose data.source names ANOTHER app —
        never adoptable through this app's drain (the natural key
        includes source), and never deferred either: exists-but-foreign
        keeps the terminal reject."""
        foreign_uuid = _seed_entity(
            client, auth_headers, "Task", "foreign-held-uid", source="other-app"
        )
        statuses = self._flush(
            client,
            app_key,
            [_amend("foreign-held-uid", {"label": "x"}, rtype="Task")],
            "b1",
        )
        assert statuses["foreign-held-uid"]["status"] == "rejected"
        assert "unknown internal uuid" in statuses["foreign-held-uid"]["reason"]
        # the foreign row is untouched, still unstamped
        assert _entity_row(foreign_uuid)["superseded_by"] is None
        assert _entity_by_ref(APP, "foreign-held-uid") is None
