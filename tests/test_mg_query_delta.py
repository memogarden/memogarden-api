"""P4 slice C — /mg delta walks (since_seq + vanished + next_seq) and the
F fold-in (fact query rows gain `relations`).

Spec: notes/sync-reliability/tada-p4-delta-spec.md §Design api items 1-4
and 8 (ratified 2026-12-17). §4's test list is the checklist and this
file follows it: delta-vs-full equivalence is the correctness keystone
and runs for BOTH planes; vanished covers forget + hard delete +
supersede; the §6(a) empty-range fast path is asserted at the SQL level
(no item/entity statement executes); legacy pulls (no since_seq) omit
the delta fields entirely.

Audit-feed note (shapes every delta expectation): with_audit writes an
Action + ActionResult fact and a result_of relation to SOIL around every
/mg request, so a fact-plane pull's own audit trail lands in
soil.change_log AFTER the next_seq that pull returns. Filtered
assertions here are therefore always made through metadata.source /
_type filters (audit facts carry neither), and the fact-plane fast-path
test pulls with bypass_semantic_api to keep the range genuinely empty —
the api-side §6(a) semantics are what this slice pins; whether a client
bypasses audit is slice B's choice. The entity plane has no such noise
(audit lives in soil.db), so its fast-path test needs no bypass.
"""

import time

from system.soil import (
    SystemRelation,
    current_day,
    generate_soil_uuid,
    get_soil,
)
from utils import uid


# ============================================================================
# Helpers
# ============================================================================

def _mg(client, headers, body):
    response = client.post("/mg", json=body, headers=headers)
    assert response.status_code == 200, response.get_json()
    return response.get_json()["result"]


def _add_fact(client, headers, ftype, data, metadata=None, audit=True):
    body = {"op": "add", "type": ftype, "data": data}
    if metadata is not None:
        body["metadata"] = metadata
    if not audit:
        body["bypass_semantic_api"] = True
    return _mg(client, headers, body)


def _amend_fact(client, headers, target, data):
    return _mg(
        client, headers, {"op": "amend", "target": target, "data": data}
    )


def _query_facts(client, headers, since_seq=None, audit=True, **params):
    body = {"op": "query", "target_type": "fact", **params}
    if since_seq is not None:
        body["since_seq"] = since_seq
    if not audit:
        body["bypass_semantic_api"] = True
    return _mg(client, headers, body)


def _create_entity(client, headers, etype, data=None):
    body = {"op": "create", "type": etype}
    if data is not None:
        body["data"] = data
    return _mg(client, headers, body)


def _edit_entity(client, headers, target, fields):
    return _mg(
        client, headers, {"op": "edit", "target": target, "set": fields}
    )


def _forget_entity(client, headers, target):
    return _mg(client, headers, {"op": "forget", "target": target})


def _query_entities(client, headers, since_seq=None, **params):
    body = {"op": "query", **params}
    if since_seq is not None:
        body["since_seq"] = since_seq
    return _mg(client, headers, body)


def _hard_delete_item(stored_uuid):
    """Raw-SQL hard delete of an item row (fires item_change_delete).

    Addresses the row by its STORED form — soil item uuids are prefixed
    (unlike core, whose entity uuids are bare). No api verb hard-deletes
    facts today — the delete trigger exists for raw writers (migrations,
    repairs), which is exactly the writer class the change feed covers
    (soil.sql §CHANGE FEED rationale)."""
    with get_soil() as soil:
        soil._get_connection().execute(
            "DELETE FROM item WHERE uuid = ?", (stored_uuid,)
        )


def _hard_delete_entity(bare_uuid):
    from system.core import _create_connection

    conn = _create_connection()
    try:
        conn.execute("DELETE FROM entity WHERE uuid = ?", (bare_uuid,))
        conn.commit()
    finally:
        conn.close()


def _add_relation(source, target, kind, source_type="item", target_type="item"):
    """One system_relation edge; endpoints are stored exactly as passed —
    most tests here pass bare (importer-era idiom), one passes prefixed
    (modern writers) — the api must match both."""
    with get_soil() as soil:
        soil.create_relation(SystemRelation(
            uuid=generate_soil_uuid(),
            kind=kind,
            source=source,
            source_type=source_type,
            target=target,
            target_type=target_type,
            created_at=current_day(),
        ))


# ============================================================================
# Fact-plane delta walks (soil.change_log)
# ============================================================================

TADA = {"metadata.source": "tada"}


class TestFactDeltaWalk:
    def test_delta_from_zero_equals_full_answer(self, client, auth_headers):
        """§4 keystone: walking the delta from seq 0 must reproduce the
        full answer exactly (same rows, same total, same ordering)."""
        a = _add_fact(client, auth_headers, "Event", {"summary": "a"},
                      {"source": "tada"})
        time.sleep(0.02)
        b = _add_fact(client, auth_headers, "Event", {"summary": "b"},
                      {"source": "tada"})
        _add_fact(client, auth_headers, "Event", {"summary": "g"},
                  {"source": "gmail"})

        full = _query_facts(client, auth_headers, filters=dict(TADA))
        delta = _query_facts(client, auth_headers, since_seq=0,
                             filters=dict(TADA))

        assert full["total"] == delta["total"] == 2
        # newest-first (realized_at DESC) — b was realized after a
        assert [r["uuid"] for r in delta["results"]] == \
            [r["uuid"] for r in full["results"]] == [b["uuid"], a["uuid"]]
        assert delta["vanished"] == []
        assert isinstance(delta["next_seq"], int) and delta["next_seq"] > 0
        # The cursor covers every change through query time — but NOT the
        # pull's own audit trail, which with_audit writes to soil AFTER
        # the handler read the watermark (the next pull re-examines it).
        with get_soil() as soil:
            assert delta["next_seq"] <= soil.max_change_seq()

    def test_delta_after_cursor_returns_only_changes(
        self, client, auth_headers
    ):
        """Mutate (amend) + add after a stamp: the delta from next_seq
        carries exactly the changed rows in results and the superseded
        predecessor in vanished."""
        a = _add_fact(client, auth_headers, "Event", {"summary": "a"},
                      {"source": "tada"})
        stamp = _query_facts(client, auth_headers, since_seq=0,
                             filters=dict(TADA))["next_seq"]

        a2 = _amend_fact(client, auth_headers, a["uuid"],
                         {"summary": "amended"})
        c = _add_fact(client, auth_headers, "Event", {"summary": "c"},
                      {"source": "tada"})

        delta = _query_facts(client, auth_headers, since_seq=stamp,
                             filters=dict(TADA))
        assert {r["uuid"] for r in delta["results"]} == \
            {a2["uuid"], c["uuid"]}
        assert delta["vanished"] == [a["uuid"]]
        assert delta["total"] == 2
        assert delta["next_seq"] >= stamp

    def test_empty_range_fast_path_skips_item(
        self, client, auth_headers, monkeypatch
    ):
        """§6(a), load-bearing: with no change_log rows beyond the cursor
        the handler answers from one MAX query and never touches `item`."""
        from system.soil.database import Soil

        _add_fact(client, auth_headers, "Event", {"summary": "a"},
                  {"source": "tada"})
        stamp = _query_facts(client, auth_headers, since_seq=0,
                             filters=dict(TADA), audit=False)["next_seq"]

        statements = []
        original_get_connection = Soil._get_connection

        def _traced(soil):
            conn = original_get_connection(soil)
            conn.set_trace_callback(statements.append)
            return conn

        monkeypatch.setattr(Soil, "_get_connection", _traced)

        delta = _query_facts(client, auth_headers, since_seq=stamp,
                             filters=dict(TADA), audit=False)

        assert delta["results"] == []
        assert delta["vanished"] == []
        assert delta["next_seq"] == stamp
        assert statements, "fast path must still read the feed watermark"
        assert all("FROM item" not in s for s in statements), statements
        assert any("change_log" in s for s in statements)

    def test_pagination_with_since_seq(self, client, auth_headers):
        """since_seq composes with start_index/count: paging a delta
        accumulates exactly the full delta answer, each page reporting
        the same change-range total."""
        added = []
        for i in range(5):
            added.append(_add_fact(client, auth_headers, "Event",
                                   {"summary": f"p{i}"}, {"source": "tada"}))
            time.sleep(0.02)

        full = _query_facts(client, auth_headers, since_seq=0,
                            filters=dict(TADA), count=100)
        full_uuids = [r["uuid"] for r in full["results"]]
        assert full_uuids == [a["uuid"] for a in reversed(added)]
        assert full["total"] == 5

        paged = []
        for start in (0, 2, 4):
            page = _query_facts(client, auth_headers, since_seq=0,
                                filters=dict(TADA), count=2,
                                start_index=start)
            assert page["total"] == 5
            assert page["count"] == len(page["results"])
            paged.extend(r["uuid"] for r in page["results"])
            assert page["next_seq"] >= full["next_seq"]
        assert paged == full_uuids

    def test_filter_scope_composes_with_delta(self, client, auth_headers):
        """The delta's filter scope bounds BOTH results and vanished:
        a foreign-source add and a foreign-source amend predecessor
        never surface in a tada-scoped delta."""
        a = _add_fact(client, auth_headers, "Event", {"summary": "a"},
                      {"source": "tada"})
        stamp = _query_facts(client, auth_headers, since_seq=0,
                             filters=dict(TADA))["next_seq"]

        _add_fact(client, auth_headers, "Event", {"summary": "g-new"},
                  {"source": "gmail"})
        _amend_fact(client, auth_headers, a["uuid"], {"summary": "a2"})

        delta = _query_facts(client, auth_headers, since_seq=stamp,
                             filters=dict(TADA))
        assert delta["total"] == 1
        assert len(delta["results"]) == 1
        assert delta["results"][0]["data"]["summary"] == "a2"
        # the amended row's predecessor stays in scope; the gmail row
        # (live, out of scope) appears in neither list
        assert delta["vanished"] == [a["uuid"]]

    def test_vanished_covers_hard_delete(self, client, auth_headers):
        """A raw-SQL DELETE fires item_change_delete; the delta must hand
        the client an explicit drop entry (no tombstone table — the
        change_log row IS the tombstone)."""
        a = _add_fact(client, auth_headers, "Event", {"summary": "a"},
                      {"source": "tada"})
        b = _add_fact(client, auth_headers, "Event", {"summary": "b"},
                      {"source": "tada"})
        stamp = _query_facts(client, auth_headers, since_seq=0,
                             filters=dict(TADA))["next_seq"]

        _hard_delete_item(a["uuid"])

        delta = _query_facts(client, auth_headers, since_seq=stamp,
                             filters=dict(TADA))
        # b was already held from the initial walk and did not change —
        # the delta returns nothing to upsert and a to drop.
        assert delta["results"] == []
        assert delta["vanished"] == [a["uuid"]]

    def test_vanished_hides_scoped_rows_from_outside_frame(
        self, client, auth_headers, monkeypatch
    ):
        """SG-10 parity for the drop list: a superseded candidate whose
        labels the requester may not see must not surface its uuid —
        same posture as results (judged by the row's own labels)."""
        monkeypatch.setenv("MEMOGARDEN_SCOPE_ENFORCEMENT", "1")

        scope_response = client.post(
            "/mg",
            json={"op": "create", "type": "Scope",
                  "data": {"label": "DeltaVanishedFrame"}},
            headers=auth_headers,
        )
        assert scope_response.status_code == 200
        scope_uuid = scope_response.get_json()["result"]["uuid"]

        agent_response = client.post(
            "/agents", json={"label": "delta-vanished-agent"},
            headers=auth_headers,
        )
        assert agent_response.status_code == 201
        agent_id = agent_response.get_json()["agent_id"]
        key_response = client.post(
            "/api-keys/",
            json={"name": "delta-vanished-key", "agent_id": agent_id},
            headers=auth_headers,
        )
        agent_key = {"X-API-Key": key_response.get_json()["key"],
                     "Content-Type": "application/json"}

        assert client.post(
            "/mg", json={"op": "enter", "scope": scope_uuid},
            headers=auth_headers,
        ).status_code == 200
        scoped = _add_fact(client, auth_headers, "Note",
                           {"description": "scoped"},
                           {"scopes": [scope_uuid]})
        assert client.post(
            "/mg", json={"op": "leave", "scope": scope_uuid},
            headers=auth_headers,
        ).status_code == 200

        stamp = _query_facts(client, auth_headers, since_seq=0,
                             filters={"_type": "Note"},
                             audit=False)["next_seq"]
        _amend_fact(client, auth_headers, scoped["uuid"],
                    {"description": "scoped v2"})

        # Operator (sovereign): sees the successor in results and the
        # predecessor in vanished.
        operator_delta = _query_facts(client, auth_headers,
                                      since_seq=stamp,
                                      filters={"_type": "Note"})
        assert len(operator_delta["results"]) == 1
        assert operator_delta["vanished"] == [scoped["uuid"]]

        # Agent outside the frame: neither version may surface.
        agent_response = client.post(
            "/mg",
            json={"op": "query", "target_type": "fact",
                  "since_seq": stamp, "filters": {"_type": "Note"}},
            headers=agent_key,
        )
        assert agent_response.status_code == 200
        agent_delta = agent_response.get_json()["result"]
        assert agent_delta["results"] == []
        assert agent_delta["vanished"] == []


# ============================================================================
# Entity-plane delta walks (core.change_log)
# ============================================================================

class TestEntityDeltaWalk:
    def test_delta_from_zero_equals_full_answer(self, client, auth_headers):
        """Cross-plane keystone: the same equivalence holds over
        core.change_log for entity queries."""
        a = _create_entity(client, auth_headers, "Transaction",
                           {"amount": -10})
        b = _create_entity(client, auth_headers, "Transaction",
                           {"amount": -20})
        _create_entity(client, auth_headers, "Task", {"title": "not a tx"})

        full = _query_entities(client, auth_headers, type="Transaction")
        delta = _query_entities(client, auth_headers, since_seq=0,
                                type="Transaction")

        assert full["total"] == delta["total"] == 2
        assert {r["uuid"] for r in delta["results"]} == \
            {r["uuid"] for r in full["results"]} == {a["uuid"], b["uuid"]}
        assert delta["vanished"] == []
        assert isinstance(delta["next_seq"], int) and delta["next_seq"] > 0

    def test_create_edit_forget_delta_returns_only_changes(
        self, client, auth_headers
    ):
        """Entity mutations land with uuid STABILITY (edit-in-place stays
        in results, never vanished) while forget (supersede) drops the
        row out of liveness and into vanished."""
        a = _create_entity(client, auth_headers, "Transaction",
                           {"amount": -10})
        b = _create_entity(client, auth_headers, "Transaction",
                           {"amount": -20})
        stamp = _query_entities(client, auth_headers, since_seq=0,
                                type="Transaction")["next_seq"]

        c = _create_entity(client, auth_headers, "Transaction",
                           {"amount": -30})
        _edit_entity(client, auth_headers, b["uuid"], {"amount": -25})
        _forget_entity(client, auth_headers, a["uuid"])

        delta = _query_entities(client, auth_headers, since_seq=stamp,
                                type="Transaction")
        assert {r["uuid"] for r in delta["results"]} == \
            {c["uuid"], b["uuid"]}
        edited = next(r for r in delta["results"] if r["uuid"] == b["uuid"])
        assert edited["data"]["amount"] == -25
        assert delta["vanished"] == [a["uuid"]]
        assert delta["total"] == 2

    def test_empty_range_fast_path_skips_entity(
        self, client, auth_headers
    ):
        """§6(a) on the entity plane: no core.change_log rows beyond the
        cursor → answered from one MAX query, `entity` untouched. Audit
        facts live in soil.db, so no bypass is needed here.

        The trace patch is a `mock.patch.object` CONTEXT MANAGER, not
        pytest monkeypatch, deliberately: conftest's flask_app fixture
        patches this same attribute, and on Python 3.14's sticky patch
        teardown a monkeypatch restored AFTER the fixture's finalizer
        would resurrect the (dead) conftest mock permanently — a context
        manager unwinds before any fixture teardown under both the old
        and the sticky semantics."""
        import system.core as system_core
        from unittest.mock import patch as mock_patch

        _create_entity(client, auth_headers, "Transaction",
                       {"amount": -10})
        stamp = _query_entities(client, auth_headers, since_seq=0,
                                type="Transaction")["next_seq"]

        statements = []
        original_create = system_core._create_connection

        def _traced():
            conn = original_create()
            conn.set_trace_callback(statements.append)
            return conn

        with mock_patch.object(system_core, "_create_connection", _traced):
            delta = _query_entities(client, auth_headers, since_seq=stamp,
                                    type="Transaction")

        assert delta["results"] == []
        assert delta["vanished"] == []
        assert delta["next_seq"] == stamp
        assert statements, "fast path must still read the feed watermark"
        assert all("FROM entity" not in s.upper() for s in statements), \
            statements
        assert any("change_log" in s for s in statements)

    def test_vanished_covers_hard_delete(self, client, auth_headers):
        """Raw-SQL entity deletes fire entity_change_delete; the entity
        delta hands back the drop entry."""
        a = _create_entity(client, auth_headers, "Transaction",
                           {"amount": -10})
        b = _create_entity(client, auth_headers, "Transaction",
                           {"amount": -20})
        stamp = _query_entities(client, auth_headers, since_seq=0,
                                type="Transaction")["next_seq"]

        _hard_delete_entity(uid.strip_prefix(a["uuid"]))

        delta = _query_entities(client, auth_headers, since_seq=stamp,
                                type="Transaction")
        # b was already held from the initial walk and did not change.
        assert delta["results"] == []
        assert delta["vanished"] == [a["uuid"]]


# ============================================================================
# Cross-plane + contract shapes
# ============================================================================

class TestDeltaContract:
    def test_cross_plane_delta_in_one_scenario(self, client, auth_headers):
        """A tada-shaped walk touches BOTH planes: the entity delta and
        the fact delta each return only their plane's changes from the
        same wall-clock moment, and neither plane's watermark covers the
        other's writes."""
        task = _create_entity(client, auth_headers, "Task",
                              {"title": "file the receipts"})
        note = _add_fact(client, auth_headers, "Event",
                         {"summary": "receipt"}, {"source": "tada"})

        entity_stamp = _query_entities(
            client, auth_headers, since_seq=0, type="Task")["next_seq"]
        fact_stamp = _query_facts(
            client, auth_headers, since_seq=0, filters=dict(TADA))["next_seq"]

        task2 = _create_entity(client, auth_headers, "Task",
                               {"title": "second task"})
        note2 = _add_fact(client, auth_headers, "Event",
                          {"summary": "receipt 2"}, {"source": "tada"})

        entity_delta = _query_entities(client, auth_headers,
                                       since_seq=entity_stamp, type="Task")
        fact_delta = _query_facts(client, auth_headers,
                                  since_seq=fact_stamp, filters=dict(TADA))

        assert {r["uuid"] for r in entity_delta["results"]} == {task2["uuid"]}
        assert entity_delta["vanished"] == []
        assert {r["uuid"] for r in fact_delta["results"]} == {note2["uuid"]}
        assert fact_delta["vanished"] == []
        assert task["uuid"] not in {r["uuid"] for r in fact_delta["results"]}
        assert note["uuid"] not in \
            {r["uuid"] for r in entity_delta["results"]}

    def test_legacy_query_omits_delta_fields(self, client, auth_headers):
        """Byte-compat: without since_seq the response carries neither
        next_seq nor vanished — legacy callers see the exact legacy
        shape (a null field would still change the shape)."""
        _add_fact(client, auth_headers, "Event", {"summary": "a"},
                  {"source": "tada"})
        _create_entity(client, auth_headers, "Task", {"title": "t"})

        legacy_fact = _query_facts(client, auth_headers, filters=dict(TADA))
        assert "next_seq" not in legacy_fact
        assert "vanished" not in legacy_fact

        legacy_entity = _query_entities(client, auth_headers, type="Task")
        assert "next_seq" not in legacy_entity
        assert "vanished" not in legacy_entity

    def test_negative_since_seq_rejected(self, client, auth_headers):
        """ge=0 on the cursor: a negative seq is a validation error, not
        a silent full walk."""
        response = client.post(
            "/mg",
            json={"op": "query", "since_seq": -1},
            headers=auth_headers,
        )
        assert response.status_code == 400

    def test_empty_feed_delta_reports_zero_cursor(
        self, client, auth_headers
    ):
        """MAX(seq) of an empty feed is 0 (COALESCE, matching the
        system's max_change_seq): a delta over a virgin plane still
        returns a usable integer cursor."""
        delta = _query_facts(client, auth_headers, since_seq=0,
                             filters={"_type": "Event"}, audit=False)
        assert delta["results"] == []
        assert delta["vanished"] == []
        assert delta["next_seq"] == 0


# ============================================================================
# F fold-in: fact query rows carry their system_relation edges
# ============================================================================

class TestFactQueryRelations:
    def test_fact_rows_carry_relations(self, client, auth_headers):
        """Item 8: each returned fact row gains `relations` — its
        system_relation edges as {relation_type, target}, targets
        prefixed per their target_type (item → soil_, entity → core_)."""
        note = _add_fact(client, auth_headers, "Note",
                         {"description": "the note"})
        message = _add_fact(client, auth_headers, "Message",
                            {"content": "the message"})
        task = _create_entity(client, auth_headers, "Task",
                              {"title": "the task"})

        _add_relation(uid.strip_prefix(note["uuid"]),
                      uid.strip_prefix(message["uuid"]), "contained_by")
        _add_relation(uid.strip_prefix(note["uuid"]),
                      uid.strip_prefix(task["uuid"]), "triggers",
                      target_type="entity")

        result = _query_facts(client, auth_headers,
                              filters={"_type": "Note"})
        assert result["total"] == 1
        relations = result["results"][0]["relations"]
        assert {(r["relation_type"], r["target"]) for r in relations} == {
            ("contained_by", message["uuid"]),
            ("triggers", task["uuid"]),
        }

    def test_fact_without_relations_gets_empty_list(
        self, client, auth_headers
    ):
        _add_fact(client, auth_headers, "Note", {"description": "plain"})
        result = _query_facts(client, auth_headers,
                              filters={"_type": "Note"})
        assert result["results"][0]["relations"] == []

    def test_relations_match_prefixed_writer_idiom_too(
        self, client, auth_headers
    ):
        """Soil item rows store their uuids PREFIXED and modern writers
        (audit result_of, amend supersedes) write relation endpoints
        prefixed; importer-era rows wrote them bare. The batched match
        must admit both spellings — this pins the prefixed one (the
        other tests write bare, the importer-era idiom)."""
        note = _add_fact(client, auth_headers, "Note",
                         {"description": "the note"})
        message = _add_fact(client, auth_headers, "Message",
                            {"content": "m"})
        _add_relation(note["uuid"], message["uuid"], "contained_by")

        result = _query_facts(client, auth_headers,
                              filters={"_type": "Note"})
        assert result["results"][0]["relations"] == [
            {"relation_type": "contained_by", "target": message["uuid"]},
        ]

    def test_relations_present_on_delta_pulls_too(
        self, client, auth_headers
    ):
        """The fold-in is unconditional: delta pulls (since_seq) attach
        the same relation edges."""
        note = _add_fact(client, auth_headers, "Note",
                         {"description": "the note"})
        message = _add_fact(client, auth_headers, "Message",
                            {"content": "m"})
        _add_relation(uid.strip_prefix(note["uuid"]),
                      uid.strip_prefix(message["uuid"]), "contained_by")

        delta = _query_facts(client, auth_headers, since_seq=0,
                             filters={"_type": "Note"})
        assert delta["results"][0]["relations"] == [
            {"relation_type": "contained_by", "target": message["uuid"]},
        ]

    def test_entity_rows_stay_without_relations(self, client, auth_headers):
        """Entities are unchanged by the fold-in — no relations field on
        entity query rows."""
        _create_entity(client, auth_headers, "Task", {"title": "t"})
        result = _query_entities(client, auth_headers, type="Task")
        assert "relations" not in result["results"][0]

    def test_relations_scoped_to_returned_page(self, client, auth_headers):
        """One batched query per PAGE: rows outside the returned page
        (pagination) contribute no rows to the relations query — pinned
        by checking a page that excludes the related fact still reports
        the related fact's edges only for the row it returns."""
        related = _add_fact(client, auth_headers, "Note",
                            {"description": "related"})
        message = _add_fact(client, auth_headers, "Message",
                            {"content": "m"})
        time.sleep(0.02)
        other = _add_fact(client, auth_headers, "Note",
                          {"description": "other"})
        _add_relation(uid.strip_prefix(related["uuid"]),
                      uid.strip_prefix(message["uuid"]), "contained_by")

        # newest-first: `other` is page 1 alone (count=1) — its relations
        # are empty even though `related` (page 2) carries an edge.
        page = _query_facts(client, auth_headers, filters={"_type": "Note"},
                            count=1, start_index=0)
        assert [r["uuid"] for r in page["results"]] == [other["uuid"]]
        assert page["results"][0]["relations"] == []

        page2 = _query_facts(client, auth_headers, filters={"_type": "Note"},
                             count=1, start_index=1)
        assert page2["results"][0]["relations"] == [
            {"relation_type": "contained_by", "target": message["uuid"]},
        ]
