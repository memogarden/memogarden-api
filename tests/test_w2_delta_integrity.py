"""W2 delta-integrity lane (spec B).

The KEY LOOP closes here: every entity mutation audits as the PRD
promises.

- handle_edit emits ONE EntityDelta per state-changing edit, in the same
  transaction as the state write (soil.write_txn wrapped around the core
  write_txn) — commit/parent match the entity's hash transition and
  ops.changed mirrors the set/unset fields exactly. No-op edits and
  governance denials write nothing.
- handle_fold emits the EntityDelta for the fold (the system-side fold()
  now refreshes the hash chain; the delta is emitted in the API handler
  inside the still-open core session).
- Chain integrity: edit-then-fold deltas reconstruct the entity's hash
  chain (parent → commit linkage, version history).
"""

import json
from unittest.mock import patch

import pytest

from system.core import get_core
from system.soil import get_soil
from utils import uid


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _facts(fact_type):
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
    plain = uid.strip_prefix(plain_uuid)
    return [
        d for d in _facts("EntityDelta")
        if d["data"].get("entity_id") == plain
    ]


def _entity_row(core, plain_uuid):
    return core.entity.get_by_id(plain_uuid)


def _create_log(client, auth_headers, data):
    response = client.post("/mg", json={
        "op": "create", "type": "ConversationLog", "data": data,
    }, headers=auth_headers)
    assert response.status_code == 200, response.get_json()
    return response.json["result"]["uuid"]  # core_-prefixed


# ---------------------------------------------------------------------------
# handle_edit → EntityDelta
# ---------------------------------------------------------------------------

class TestHandleEditDelta:
    def test_edit_emits_one_delta_with_matching_hashes(self, client, auth_headers, core):
        """Exactly one EntityDelta per state-changing edit; commit/parent
        match the entity's hash transition."""
        plain = core.entity.create("Artifact", data={"title": "before", "note": "n"})
        core._conn.commit()  # entity.create doesn't commit
        pre_hash = _entity_row(core, plain)["hash"]

        response = client.post("/mg", json={
            "op": "edit", "target": plain, "set": {"title": "after"},
        }, headers=auth_headers)
        assert response.status_code == 200, response.get_json()

        deltas = _deltas_for(plain)
        assert len(deltas) == 1
        delta = deltas[0]["data"]
        row = _entity_row(core, plain)
        assert delta["commit"] == row["hash"]
        assert delta["parent"] == pre_hash
        assert delta["ops"]["changed"] == {"title": {"from": "before", "to": "after"}}
        assert delta["entity_uuid"] == uid.add_core_prefix(plain)
        assert delta["entity_type"] == "Artifact"
        assert deltas[0]["metadata"]["source"] == "semantic_api"
        assert deltas[0]["metadata"]["lane"] == "entity_edit"

    def test_unset_delta_to_null(self, client, auth_headers, core):
        """Unset maps to {from: old, to: None}."""
        plain = core.entity.create("Artifact", data={"title": "t", "note": "x"})
        core._conn.commit()

        response = client.post("/mg", json={
            "op": "edit", "target": plain, "unset": ["note"],
        }, headers=auth_headers)
        assert response.status_code == 200, response.get_json()

        deltas = _deltas_for(plain)
        assert len(deltas) == 1
        assert deltas[0]["data"]["ops"]["changed"] == {
            "note": {"from": "x", "to": None},
        }

    def test_noop_edit_writes_no_delta(self, client, auth_headers, core):
        """A no-op edit (value identical) emits no EntityDelta."""
        plain = core.entity.create("Artifact", data={"title": "same"})
        core._conn.commit()

        response = client.post("/mg", json={
            "op": "edit", "target": plain, "set": {"title": "same"},
        }, headers=auth_headers)
        assert response.status_code == 200, response.get_json()

        assert _deltas_for(plain) == []

    def test_identity_guard_denial_writes_no_delta(self, client, auth_headers, core):
        """Denied edits (RFC-010 identity protection) write nothing."""
        from api.schemas.semantic import EditRequest
        from api.handlers.core import handle_edit

        agent_id = core.entity.create("Agent", data={"label": "no-edit"})
        core._conn.commit()

        with pytest.raises(Exception):
            handle_edit(EditRequest(target=agent_id, set={"label": "x"}),
                        actor="testactor")
        assert _deltas_for(agent_id) == []
        assert _entity_row(core, agent_id)["data"]["label"] == "no-edit"

    def test_scope_governance_denial_writes_no_delta(self, client, auth_headers_apikey, core):
        """Denied edits (RFC-011 D1 scope governance) write nothing."""
        scope_id = core.entity.create("Scope", data={"label": "governed"})
        core._conn.commit()

        response = client.post("/mg", json={
            "op": "edit", "target": scope_id, "set": {"label": "renamed"},
        }, headers=auth_headers_apikey)
        assert response.status_code == 403, response.get_json()

        assert _deltas_for(scope_id) == []
        assert _entity_row(core, scope_id)["data"]["label"] == "governed"

    def test_bulk_caller_rollback_leaves_no_delta(self, flask_app, core):
        """A bulk caller's failing transaction leaves NO EntityDelta: the
        delta rides the same transaction as the state write, so a failure
        mid-edit (after the primary delta write) rolls both back."""
        from api.handlers.core import handle_edit
        from api.schemas.semantic import EditRequest

        target = core.entity.create("Event", data={
            "source_id": "w2-1",
            "title": "Recurring",
            "recurring_event_id": "series-w2",
        })
        core._conn.commit()
        pre_hash = _entity_row(core, target)["hash"]

        def _boom(*args, **kwargs):
            raise RuntimeError("caller aborts mid-edit")

        with flask_app.test_request_context("/mg", method="POST"):
            from flask import g
            g.grants = None  # JWT-style: all-scope (gates pass)
            g.actor = "testactor"
            # Inject the failure AFTER the primary delta write: the series
            # sweep runs post-update inside the same write_txn.
            with patch("api.handlers.core.series_members", side_effect=_boom):
                with pytest.raises(RuntimeError, match="caller aborts"):
                    with core.write_txn():
                        handle_edit(
                            EditRequest(
                                target=target,
                                set={"scopes": ["scope-w2"]},
                                cascade_series=True,
                            ),
                            actor="testactor",
                            core=core,
                        )

        # the state rolled back AND no delta survived
        assert _deltas_for(target) == []
        row = _entity_row(core, target)
        assert row["hash"] == pre_hash
        assert row["data"].get("scopes") is None


# ---------------------------------------------------------------------------
# handle_fold → EntityDelta
# ---------------------------------------------------------------------------

class TestHandleFoldDelta:
    def test_fold_emits_delta_and_refreshes_hash_chain(self, client, auth_headers, core):
        """Fold writes the delta with matching commit/parent; the entity's
        hash chain is refreshed (previous_hash linkage + version bump)."""
        plain = _create_log(client, auth_headers, {"parent_uuid": None, "items": []})
        pre_hash = _entity_row(core, plain)["hash"]
        pre_version = _entity_row(core, plain)["version"]

        response = client.post("/mg", json={
            "op": "fold", "target": plain,
            "summary_content": "Folded", "author": "operator",
        }, headers=auth_headers)
        assert response.status_code == 200, response.get_json()

        deltas = _deltas_for(plain)
        assert len(deltas) == 1
        delta = deltas[0]["data"]
        row = _entity_row(core, plain)
        assert delta["commit"] == row["hash"]
        assert delta["parent"] == pre_hash
        assert row["previous_hash"] == pre_hash
        assert row["version"] == pre_version + 1
        assert delta["ops"]["changed"]["summary"]["to"]["content"] == "Folded"
        assert delta["ops"]["changed"]["collapsed"] == {"from": None, "to": True}
        assert deltas[0]["metadata"]["source"] == "semantic_api"
        assert deltas[0]["metadata"]["lane"] == "conversation_fold"

    def test_fold_resource_not_found_delta_free(self, client, auth_headers):
        """ResourceNotFound path is delta-free."""
        response = client.post("/mg", json={
            "op": "fold", "target": "core_nonexistent",
            "summary_content": "S", "author": "operator",
        }, headers=auth_headers)
        assert response.status_code == 404
        assert _facts("EntityDelta") == []

    def test_fold_empty_summary_delta_free(self, client, auth_headers, core):
        """Empty-summary ValueError path is delta-free."""
        plain = _create_log(client, auth_headers, {"parent_uuid": None, "items": []})
        pre_hash = _entity_row(core, plain)["hash"]

        response = client.post("/mg", json={
            "op": "fold", "target": plain,
            "summary_content": "", "author": "operator",
        }, headers=auth_headers)
        assert response.status_code == 400

        assert _deltas_for(plain) == []
        assert _entity_row(core, plain)["hash"] == pre_hash

    def test_fold_result_shape_unchanged(self, client, auth_headers):
        """The fold response contract is unchanged."""
        plain = _create_log(client, auth_headers, {"parent_uuid": None, "items": []})
        response = client.post("/mg", json={
            "op": "fold", "target": plain,
            "summary_content": "Shape", "author": "agent",
        }, headers=auth_headers)
        assert response.status_code == 200
        result = response.json["result"]
        assert result["collapsed"] is True
        assert result["summary"]["content"] == "Shape"
        assert result["summary"]["author"] == "agent"
        assert "timestamp" in result["summary"]


# ---------------------------------------------------------------------------
# Chain integrity: edit then fold reconstructs the hash chain
# ---------------------------------------------------------------------------

class TestEditFoldChainIntegrity:
    def test_delta_stream_reconstructs_hash_chain(self, client, auth_headers, core):
        """The EntityDelta stream chains parent → commit across an edit
        and a fold, matching the entity's hash/version history (the PRD's
        full-history-reconstruction property)."""
        plain = _create_log(client, auth_headers, {"parent_uuid": None, "items": []})
        hash_v0 = _entity_row(core, plain)["hash"]

        edit_resp = client.post("/mg", json={
            "op": "edit", "target": plain, "set": {"note": "edited"},
        }, headers=auth_headers)
        assert edit_resp.status_code == 200, edit_resp.get_json()

        fold_resp = client.post("/mg", json={
            "op": "fold", "target": plain,
            "summary_content": "Folded", "author": "operator",
        }, headers=auth_headers)
        assert fold_resp.status_code == 200, fold_resp.get_json()

        deltas = _deltas_for(plain)
        assert len(deltas) == 2
        edit_delta = next(
            d for d in deltas if d["metadata"]["lane"] == "entity_edit")
        fold_delta = next(
            d for d in deltas if d["metadata"]["lane"] == "conversation_fold")

        # each delta's commit equals the entity's hash at that step
        row = _entity_row(core, plain)
        assert edit_delta["data"]["parent"] == hash_v0
        assert fold_delta["data"]["parent"] == edit_delta["data"]["commit"]
        # the chain's head is the entity's current hash
        assert fold_delta["data"]["commit"] == row["hash"]
        assert row["previous_hash"] == edit_delta["data"]["commit"]
        # two state mutations → version 2 steps above the create version
        assert row["version"] >= 2
