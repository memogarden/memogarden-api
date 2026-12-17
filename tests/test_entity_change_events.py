"""P6 entity-change SSE tests (tada sync lane, 2026-12-17).

The /mg/events vocabulary gains ``entity_changed`` / ``fact_changed`` —
NOTIFICATIONS, not a data channel (spec
notes/sync-reliability/tada-p6-sse-spec.md, push-as-trigger): the payload
names what changed (tbl/uuid/kind/seq off the trigger-maintained change
feed), carries no row data, and the subscriber reacts with its own scoped
delta pull. Emission brackets WRITE dispatches with the feed watermark;
read verbs emit nothing (their only feed movement is the audit trail's
own rows).

Covered here:
- the vocabulary extension is deliberate and asserted (the frozenset is
  a durable invariant — extending it is a tested change);
- a write publishes entity_changed (and the write's own audit facts as
  fact_changed), with NO row data in the payload;
- a read publishes NOTHING (audit-noise suppression — the invariant that
  keeps the push lane from re-creating the pointless-pull storm);
- a failed write publishes nothing (rollback removes feed rows; the
  emitter also refuses to fire on a failed dispatch);
- an emission failure never fails the write (best-effort posture);
- the drain lane emits like any write lane;
- the §4.9(5) suppress input rides the new publishers (invariant 3: no
  auth downgrade — a restricted connection hears nothing about a scoped
  change).
"""

import pytest

from api import change_events
from api.events import EVENT_TYPES, publish_entity_changes, sse_manager
from api.middleware import scope_access

BASELINE_VOCABULARY = {
    "artifact_delta",
    "message_sent",
    "context_updated",
    "frame_updated",
    "scope_created",
    "scope_modified",
    "relation_created",
    "relation_modified",
}
P6_VOCABULARY = {"entity_changed", "fact_changed"}

_TRANSACTION_CREATE = {
    "op": "create",
    "type": "Transaction",
    "data": {
        "date": "2026-12-17",
        "amount": 42.50,
        "currency": "USD",
        "account": "SSE Test Account",
        "category": "SSE Test Category",
    },
}


def drain_events(conn) -> list[dict]:
    """Read every queued event off a test connection (bounded waits)."""
    events = []
    while True:
        try:
            events.append(conn.queue.get(timeout=0.2))
        except Exception:
            return events


@pytest.fixture
def subscriber():
    """One registered SSE connection (global subscription), cleaned up."""
    _, conn = sse_manager.register("sse_user", "sseuser", set())
    yield conn
    sse_manager.unregister(conn.client_id)


# ============================================================================
# Vocabulary (the durable invariant, deliberately extended)
# ============================================================================


class TestEventVocabulary:
    def test_p6_types_are_in_the_vocabulary(self):
        assert P6_VOCABULARY <= EVENT_TYPES

    def test_vocabulary_is_exactly_baseline_plus_p6(self):
        assert EVENT_TYPES == BASELINE_VOCABULARY | P6_VOCABULARY

    def test_still_a_frozen_set(self):
        assert isinstance(EVENT_TYPES, frozenset)
        assert not hasattr(EVENT_TYPES, "add")


# ============================================================================
# Write-path emission (integration through POST /mg)
# ============================================================================


class TestWriteEmission:
    def test_create_publishes_entity_changed_without_row_data(
        self, client, auth_headers, subscriber
    ):
        response = client.post("/mg", json=_TRANSACTION_CREATE, headers=auth_headers)
        assert response.status_code == 200
        created = response.get_json()["result"]["uuid"]

        events = drain_events(subscriber)
        entity_events = [e for e in events if e["type"] == "entity_changed"]
        assert len(entity_events) == 1
        changes = entity_events[0]["data"]["changes"]
        # The created row is named — plain uuid (feed form), insert kind,
        # a real feed seq.
        assert any(
            c["uuid"] == created.removeprefix("core_") and c["kind"] == "insert"
            for c in changes
        )
        assert all(isinstance(c["seq"], int) and c["seq"] > 0 for c in changes)
        # NOTIFICATION, not a data channel: no row payload beyond the
        # naming fields.
        for c in changes:
            assert set(c) <= {"tbl", "uuid", "kind", "seq"}

    def test_create_publishes_its_audit_facts_as_fact_changed(
        self, client, auth_headers, subscriber
    ):
        """The write's own audit rows (Action/ActionResult, result_of edge)
        are real feed movement — a subscriber's delta would deliver them,
        so the notification names them too."""
        response = client.post("/mg", json=_TRANSACTION_CREATE, headers=auth_headers)
        assert response.status_code == 200

        events = drain_events(subscriber)
        fact_events = [e for e in events if e["type"] == "fact_changed"]
        assert len(fact_events) == 1
        assert len(fact_events[0]["data"]["changes"]) >= 1

    def test_read_publishes_nothing(self, client, auth_headers, subscriber):
        """Audit-noise suppression: a query writes audit facts, but the
        read verb takes no watermark and emits nothing — subscribers must
        not urgency-tick on someone else's read."""
        setup = client.post("/mg", json=_TRANSACTION_CREATE, headers=auth_headers)
        assert setup.status_code == 200
        drain_events(subscriber)  # clear the create's events

        response = client.post(
            "/mg",
            json={"op": "query", "target_type": "entity", "type": "Transaction"},
            headers=auth_headers,
        )
        assert response.status_code == 200
        assert drain_events(subscriber) == []

    def test_failed_write_publishes_nothing(self, client, auth_headers, subscriber):
        response = client.post(
            "/mg",
            json={"op": "edit", "target": "core_nonexistent", "set": {"title": "x"}},
            headers=auth_headers,
        )
        assert response.status_code == 404
        assert drain_events(subscriber) == []

    def test_emission_failure_never_fails_the_write(
        self, client, auth_headers, subscriber, monkeypatch
    ):
        def _boom(_before):
            raise RuntimeError("emission exploded")

        monkeypatch.setattr(change_events, "_publish_changes_since", _boom)
        response = client.post("/mg", json=_TRANSACTION_CREATE, headers=auth_headers)
        assert response.status_code == 200
        assert response.get_json()["ok"] is True

    def test_failed_dispatch_before_the_write_publishes_nothing(
        self, client, auth_headers, subscriber
    ):
        """An unknown entity type fails the handler (ValueError → 400)
        before anything commits — no watermark sweep may fire."""
        response = client.post(
            "/mg",
            json={"op": "create", "type": "NoSuchType", "data": {"a": 1}},
            headers=auth_headers,
        )
        assert response.status_code == 400
        assert drain_events(subscriber) == []


# ============================================================================
# Drain-lane emission
# ============================================================================


class TestDrainEmission:
    @pytest.fixture(autouse=True)
    def _isolated_rate_limiter(self):
        from api import enrollments as enrollments_service

        enrollments_service.reset_rate_limiter()
        yield
        enrollments_service.reset_rate_limiter()

    def test_drain_publishes_entity_changed(self, client, auth_headers, subscriber):
        from tests.test_drain import APP, _batch, _drain
        from tests.test_enroll_app_local import _enroll_approve_claim

        claimed = _enroll_approve_claim(
            client, auth_headers, APP, ["mg_api", "sse", "app_drain"]
        )
        response = _drain(
            client,
            claimed["api_key"],
            _batch(
                [
                    {
                        "internal_uuid": "sse-drain-1",
                        "type": "Transaction",
                        "op": "create",
                        "payload": {"label": "sse-drain-row"},
                    }
                ]
            ),
        )
        assert response.status_code == 200
        report = response.get_json()
        global_uuid = report["results"][0]["global_uuid"]
        assert report["results"][0]["status"] == "mapped"

        events = drain_events(subscriber)
        entity_events = [e for e in events if e["type"] == "entity_changed"]
        assert len(entity_events) == 1
        changes = entity_events[0]["data"]["changes"]
        assert any(
            c["kind"] == "insert"
            and c["uuid"] == global_uuid.removeprefix("core_")
            for c in changes
        )


# ============================================================================
# Scope suppress rides the new publishers (invariant 3, event half)
# ============================================================================


class TestScopeSuppressRidesNewEvents:
    def test_restricted_connection_hears_nothing_about_scoped_changes(
        self, monkeypatch
    ):
        monkeypatch.setenv("MEMOGARDEN_SCOPE_ENFORCEMENT", "1")
        monkeypatch.setattr(scope_access, "public_scope_uuids", frozenset)
        monkeypatch.setattr(scope_access, "active_scope_for", lambda actor: None)

        _, restricted = sse_manager.register(
            "u1", "user1", set(), actor="agent_restricted", sovereign=False
        )
        _, sovereign = sse_manager.register(
            "u2", "user2", set(), actor="op", sovereign=True
        )
        try:
            change = {"tbl": "entity", "uuid": "scoped_row", "kind": "update", "seq": 9}
            count = publish_entity_changes(
                [change], item_labels={"scoped_row": ["scope_private"]}
            )
            # Sovereign hears it; the restricted connection is suppressed.
            assert count == 1
            assert drain_events(restricted) == []
            heard = drain_events(sovereign)
            assert [e["type"] for e in heard] == ["entity_changed"]
            assert heard[0]["data"]["changes"] == [change]
        finally:
            sse_manager.unregister(restricted.client_id)
            sse_manager.unregister(sovereign.client_id)

    def test_unlabeled_changes_reach_everyone_when_enforcement_is_off(
        self, subscriber
    ):
        count = publish_entity_changes(
            [{"tbl": "entity", "uuid": "plain_row", "kind": "insert", "seq": 3}]
        )
        assert count == 1
        heard = drain_events(subscriber)
        assert [e["type"] for e in heard] == ["entity_changed"]
        assert heard[0]["data"]["changes"][0]["uuid"] == "plain_row"


# ============================================================================
# Emitter units
# ============================================================================


class TestEmitterUnits:
    def test_read_watermarks_survives_store_failure(self, monkeypatch):
        import system.core

        def _explode():
            raise RuntimeError("db gone")

        monkeypatch.setattr(system.core, "get_core", _explode)
        assert change_events.read_watermarks() is None

    def test_dedupe_keeps_max_seq_and_last_kind(self):
        rows = [
            {"tbl": "item", "uuid": "f1", "kind": "insert", "seq": 4},
            {"tbl": "item", "uuid": "f1", "kind": "update", "seq": 7},
            {"tbl": "item", "uuid": "f2", "kind": "insert", "seq": 5},
        ]
        assert change_events._dedupe(rows) == [
            {"tbl": "item", "uuid": "f2", "kind": "insert", "seq": 5},
            {"tbl": "item", "uuid": "f1", "kind": "update", "seq": 7},
        ]

    def test_payload_cap_truncates_without_dropping_the_notification(self):
        rows = [
            {"tbl": "item", "uuid": f"f{i}", "kind": "insert", "seq": i}
            for i in range(change_events.MAX_CHANGES_PER_EVENT + 50)
        ]
        changes = change_events._dedupe(rows)
        assert len(changes) == change_events.MAX_CHANGES_PER_EVENT + 1
        assert changes[-1] == {
            "truncated": 50,
        }

    def test_read_only_ops_cover_the_read_family(self):
        from api.semantic import READ_ONLY_OPS

        for op in (
            "get",
            "query",
            "get_relation",
            "query_relation",
            "explore",
            "track",
            "search",
            "match.candidates",
            "stmt.completeness",
        ):
            assert op in READ_ONLY_OPS
        # Writes stay OUT — a write mis-listed here would silently lose
        # its push (the interval tick would still converge it, but the
        # urgency is the point).
        for op in ("create", "edit", "add", "amend", "stmt.explain", "stmt.meaning"):
            assert op not in READ_ONLY_OPS
