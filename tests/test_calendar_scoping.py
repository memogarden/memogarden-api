"""Calendar container scoping (Calendar entity slice, 2026-12-04).

The Calendar entity is the container analogue for an event stream
(ConversationLog precedent). Three directions, one belief:

- Ingestion: an Event inherits its calendar's decision — [] included
  (whole calendar public, e.g. holidays) — unless a more specific
  series/instance decision exists (api#94). The fail-closed Triage stamp
  is NOT a decision, so a decided calendar reaches recurring instances
  that were seeded under the policy default instead of being locked to it
  by their series key.
- Survival: a decided Calendar keeps its decision across Google-side
  etag bumps (the update path strips stored scopes; calendar
  self-lookup restores them) — and a provider's fail-closed stamp never
  overrides a stored decision.
- Backfill: a scope edit on a Calendar may sweep its members — OPT-IN
  via cascade_members (the api#94 series sweep with an operator gate,
  because a calendar's blast radius is a whole calendar).
"""

import json
import time
import uuid

import pytest


# ---------------------------------------------------------------------------
# apply-time member cascade (handle_edit cascade_members)
# ---------------------------------------------------------------------------

def _make_calendar(core, calendar_id="cal-1", scopes=None, source="google_calendar",
                   account="me@gmail.com"):
    """Create a Calendar entity; returns the stored uuid (plain)."""
    data = {
        "source": source,
        "account": account,
        "calendar_id": calendar_id,
        "title": f"Cal {calendar_id}",
    }
    if scopes is not None:
        data["scopes"] = scopes
    uuid_ = core.entity.create(entity_type="Calendar", data=data)
    core._conn.commit()
    return uuid_


def _make_member(core, source_id, calendar_id="cal-1", series_key=None, scopes=None,
                 superseded=False):
    """Create a gcal-shaped member Event; returns the stored uuid (plain)."""
    data = {
        "source_id": source_id,
        "title": f"Event {source_id}",
        "starts_at": "2026-12-04T09:00:00+00:00",
        "source": "google_calendar",
        "account": "me@gmail.com",
        "calendar_id": calendar_id,
    }
    if series_key is not None:
        data["recurring_event_id"] = series_key
    if scopes is not None:
        data["scopes"] = scopes
    uuid_ = core.entity.create(entity_type="Event", data=data)
    if superseded:
        core._conn.execute(
            "UPDATE entity SET superseded_by = ? WHERE uuid = ?", ("core_ghost", uuid_)
        )
    core._conn.commit()
    return uuid_


def _data_field(core, entity_uuid, field):
    row = core._conn.execute(
        "SELECT data FROM entity WHERE uuid = ?", (entity_uuid,)
    ).fetchone()
    data = json.loads(row["data"]) if isinstance(row["data"], str) else (row["data"] or {})
    return data.get(field)


def _scopes_of(core, entity_uuid):
    return _data_field(core, entity_uuid, "scopes")


def _hash_of(core, entity_uuid):
    """(hash, version) of an entity row — churn detection for the sweep."""
    row = core._conn.execute(
        "SELECT hash, version FROM entity WHERE uuid = ?", (entity_uuid,)
    ).fetchone()
    return row["hash"], row["version"]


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
    from utils import uid

    plain = uid.strip_prefix(plain_uuid)
    return [
        d for d in _facts("EntityDelta")
        if d["data"].get("entity_id") == plain
    ]


class TestMemberCascade:
    def test_backfill_sweeps_all_live_members(self, client, auth_headers, core):
        cal = _make_calendar(core, scopes=["scope-household"])
        m1 = _make_member(core, "m-1")
        m2 = _make_member(core, "m-2", series_key="ser-1")  # recurring instance
        m3 = _make_member(core, "m-3", scopes=["scope-ns"])  # earlier decision
        dead = _make_member(core, "m-4", superseded=True)
        other = _make_member(core, "m-5", calendar_id="cal-other")

        response = client.post(
            "/mg",
            json={"op": "edit", "target": cal, "set": {"scopes": ["scope-household"]},
                  "cascade_members": True},
            headers=auth_headers,
        )
        assert response.status_code == 200, response.get_json()
        assert _scopes_of(core, m1) == ["scope-household"]
        assert _scopes_of(core, m2) == ["scope-household"]  # recurring included
        assert _scopes_of(core, m3) == ["scope-household"]  # backfill overwrites
        assert _scopes_of(core, dead) is None               # superseded untouched
        assert _scopes_of(core, other) is None              # other calendar untouched

    def test_without_cascade_members_members_untouched(self, client, auth_headers, core):
        cal = _make_calendar(core, scopes=["scope-household"])
        m1 = _make_member(core, "s-1")
        response = client.post(
            "/mg",
            json={"op": "edit", "target": cal, "set": {"scopes": ["scope-household"]}},
            headers=auth_headers,
        )
        assert response.status_code == 200, response.get_json()
        assert _scopes_of(core, m1) is None

    def test_make_public_backfill_clears_members(self, client, auth_headers, core):
        triage = _triage_uuid(core)
        cal = _make_calendar(core, scopes=[])
        m1 = _make_member(core, "p-1", scopes=[triage])
        m2 = _make_member(core, "p-2", scopes=["scope-ns"])
        response = client.post(
            "/mg",
            json={"op": "edit", "target": cal, "set": {"scopes": []},
                  "cascade_members": True},
            headers=auth_headers,
        )
        assert response.status_code == 200, response.get_json()
        assert _scopes_of(core, m1) == []
        assert _scopes_of(core, m2) == []

    def test_non_scope_edit_never_sweeps(self, client, auth_headers, core):
        cal = _make_calendar(core)
        m1 = _make_member(core, "t-1")
        response = client.post(
            "/mg",
            json={"op": "edit", "target": cal, "set": {"title": "renamed"},
                  "cascade_members": True},
            headers=auth_headers,
        )
        assert response.status_code == 200, response.get_json()
        assert _scopes_of(core, m1) is None

    def test_cascade_is_transactional(self, client, auth_headers, core):
        # a poisoned member fails the sweep mid-way; write_txn rolls back
        # the whole edit — the calendar keeps its prior scopes
        cal = _make_calendar(core, scopes=[])
        good = _make_member(core, "x-1")
        bad = _make_member(core, "x-2")
        core._conn.execute(
            "UPDATE entity SET data = '{corrupt' WHERE uuid = ?", (bad,)
        )
        core._conn.commit()
        response = client.post(
            "/mg",
            json={"op": "edit", "target": cal, "set": {"scopes": ["scope-household"]},
                  "cascade_members": True},
            headers=auth_headers,
        )
        assert response.status_code >= 400
        assert _scopes_of(core, cal) == []          # primary rolled back too
        assert _scopes_of(core, good) is None       # member untouched
        # api#118: the sweep's deltas ride the same txn — nothing survives
        assert _deltas_for(cal) == []
        assert _deltas_for(good) == []
        assert _deltas_for(bad) == []

    def test_non_calendar_target_ignores_flag(self, client, auth_headers, core):
        evt = _make_member(core, "solo-1", calendar_id="cal-x")
        m1 = _make_member(core, "solo-2", calendar_id="cal-x")
        response = client.post(
            "/mg",
            json={"op": "edit", "target": evt, "set": {"scopes": ["scope-household"]},
                  "cascade_members": True},
            headers=auth_headers,
        )
        assert response.status_code == 200, response.get_json()
        assert _scopes_of(core, m1) is None


# ---------------------------------------------------------------------------
# member sweep deltas (api#118)
# ---------------------------------------------------------------------------

class TestCascadeDeltas:
    """api#118: the member backfill mints ONE EntityDelta per changed
    member inside the edit's transaction; converged members are true
    no-ops (no write, no hash churn, no delta)."""

    def test_backfill_emits_one_delta_per_changed_member(self, client, auth_headers, core):
        from utils import uid

        cal = _make_calendar(core)
        m1 = _make_member(core, "dm-1")                        # unlabeled
        m2 = _make_member(core, "dm-2", scopes=["scope-ns"])   # earlier decision
        pre = {u: _hash_of(core, u) for u in (m1, m2)}

        response = client.post(
            "/mg",
            json={"op": "edit", "target": cal, "set": {"scopes": ["scope-household"]},
                  "cascade_members": True},
            headers=auth_headers,
        )
        assert response.status_code == 200, response.get_json()

        assert len(_deltas_for(m1)) == 1
        assert len(_deltas_for(m2)) == 1
        d1 = _deltas_for(m1)[0]
        d2 = _deltas_for(m2)[0]
        assert {d1["data"]["entity_id"], d2["data"]["entity_id"]} == {m1, m2}
        assert d1["data"]["ops"]["changed"] == {
            "scopes": {"from": [], "to": ["scope-household"]}}
        assert d2["data"]["ops"]["changed"] == {
            "scopes": {"from": ["scope-ns"], "to": ["scope-household"]}}
        for uuid_, d in ((m1, d1), (m2, d2)):
            assert d["data"]["entity_uuid"] == uid.add_core_prefix(uuid_)
            assert d["data"]["entity_type"] == "Event"
            assert d["metadata"]["source"] == "semantic_api"
            assert d["metadata"]["lane"] == "entity_edit"
            pre_hash, _ = pre[uuid_]
            post_hash, _ = _hash_of(core, uuid_)
            assert d["data"]["parent"] == pre_hash
            assert d["data"]["commit"] == post_hash
        # the Calendar's own edit is audited by exactly one delta of its own
        assert len(_deltas_for(cal)) == 1

    def test_converged_member_not_written_and_delta_free(self, client, auth_headers, core):
        cal = _make_calendar(core)
        m1 = _make_member(core, "cm-1")                             # changed
        m2 = _make_member(core, "cm-2", scopes=["scope-household"])  # converged
        pre_hash, pre_version = _hash_of(core, m2)

        response = client.post(
            "/mg",
            json={"op": "edit", "target": cal, "set": {"scopes": ["scope-household"]},
                  "cascade_members": True},
            headers=auth_headers,
        )
        assert response.status_code == 200, response.get_json()

        assert _scopes_of(core, m2) == ["scope-household"]
        assert _hash_of(core, m2) == (pre_hash, pre_version)  # not written at all
        assert _deltas_for(m2) == []
        assert len(_deltas_for(m1)) == 1   # the changed member is audited
        assert len(_deltas_for(cal)) == 1  # primary delta still minted

    def test_delta_stream_reconstructs_member_hash_chains(self, client, auth_headers, core):
        """Two successive backfills chain per member: delta2.parent ==
        delta1.commit and the last commit is the row's current hash
        (mirrors test_delta_stream_reconstructs_hash_chain)."""
        cal = _make_calendar(core)
        member = _make_member(core, "hm-1")
        _, pre_version = _hash_of(core, member)

        for scopes in (["scope-a"], ["scope-b"]):
            response = client.post(
                "/mg",
                json={"op": "edit", "target": cal, "set": {"scopes": scopes},
                      "cascade_members": True},
                headers=auth_headers,
            )
            assert response.status_code == 200, response.get_json()

        deltas = _deltas_for(member)
        assert len(deltas) == 2
        first = next(d for d in deltas
                     if d["data"]["ops"]["changed"]["scopes"]["to"] == ["scope-a"])
        second = next(d for d in deltas
                      if d["data"]["ops"]["changed"]["scopes"]["to"] == ["scope-b"])
        assert first["data"]["ops"]["changed"] == {
            "scopes": {"from": [], "to": ["scope-a"]}}
        assert second["data"]["ops"]["changed"] == {
            "scopes": {"from": ["scope-a"], "to": ["scope-b"]}}
        assert second["data"]["parent"] == first["data"]["commit"]
        row = core._conn.execute(
            "SELECT hash, previous_hash FROM entity WHERE uuid = ?", (member,)
        ).fetchone()
        assert second["data"]["commit"] == row["hash"]
        assert second["data"]["parent"] == row["previous_hash"]
        assert _hash_of(core, member)[1] == pre_version + 2  # exactly the two writes

    def test_without_cascade_no_member_deltas(self, client, auth_headers, core):
        cal = _make_calendar(core)
        member = _make_member(core, "nm-1")
        response = client.post(
            "/mg",
            json={"op": "edit", "target": cal, "set": {"scopes": ["scope-household"]}},
            headers=auth_headers,
        )
        assert response.status_code == 200, response.get_json()
        assert _scopes_of(core, member) is None
        assert _deltas_for(member) == []
        assert len(_deltas_for(cal)) == 1  # primary edit still audited


# ---------------------------------------------------------------------------
# member-stats route (backfill dialog blast radius)
# ---------------------------------------------------------------------------

class TestMemberStats:
    def test_counts_live_members_only(self, client, auth_headers, core):
        cal = _make_calendar(core, calendar_id="stats-cal")
        _make_member(core, "st-1", calendar_id="stats-cal")
        _make_member(core, "st-2", calendar_id="stats-cal", series_key="ser-st")
        _make_member(core, "st-3", calendar_id="stats-cal", superseded=True)
        _make_member(core, "st-4", calendar_id="elsewhere")
        response = client.get(
            f"/api/v1/calendars/{cal}/member-stats", headers=auth_headers
        )
        assert response.status_code == 200, response.get_json()
        body = response.get_json()
        assert body["members"] == {"count": 2}
        assert body["calendar_id"] == "stats-cal"
        assert body["type"] == "Calendar"

    def test_prefixed_uuid_resolves(self, client, auth_headers, core):
        cal = _make_calendar(core, calendar_id="stats-cal2")
        response = client.get(
            f"/api/v1/calendars/core_{cal}/member-stats", headers=auth_headers
        )
        assert response.status_code == 200, response.get_json()
        assert response.get_json()["members"]["count"] == 0

    def test_non_calendar_404s(self, client, auth_headers, core):
        evt = _make_member(core, "nc-1", calendar_id="cal-nc")
        response = client.get(
            f"/api/v1/calendars/{evt}/member-stats", headers=auth_headers
        )
        assert response.status_code == 404


# ---------------------------------------------------------------------------
# ingestion inheritance (provider_runtime._upsert_entity)
# ---------------------------------------------------------------------------

CAL_MODULE_TEMPLATE = '''
import json


class CalendarUpsertProvider:
    ENTITY_UPSERTS = True

    def __init__(self, config=None):
        self.config = config or {}

    def sync(self, since=None):
        # calendars FIRST: events inherit from committed Calendar entities
        with open(self.config["calendars_file"]) as fh:
            for cal in json.load(fh):
                data = {
                    "source": "google_calendar",
                    "account": "me@gmail.com",
                    "calendar_id": cal["calendar_id"],
                    "title": cal.get("title"),
                    "access_role": cal.get("access_role"),
                }
                if cal.get("etag"):
                    data["etag"] = cal["etag"]
                yield {
                    "op": "upsert_entity",
                    "type": "Calendar",
                    "key": {
                        "source": "google_calendar",
                        "account": "me@gmail.com",
                        "calendar_id": cal["calendar_id"],
                    },
                    "data": data,
                    "metadata": {
                        "provider": "gcal-importer",
                        "stream": "calendar_entity",
                    },
                }
        with open(self.config["events_file"]) as fh:
            for event in json.load(fh):
                data = dict(event.get("data") or {})
                metadata = {
                    "source": "google_calendar",
                    "account": "me@gmail.com",
                    "calendar_id": event["calendar_id"],
                }
                if event.get("etag"):
                    metadata["etag"] = event["etag"]
                yield {
                    "op": "upsert_entity",
                    "type": "Event",
                    "key": {
                        "source": "google_calendar",
                        "account": "me@gmail.com",
                        "calendar_id": event["calendar_id"],
                        "source_id": event["source_id"],
                    },
                    "data": data,
                    "metadata": metadata,
                }
'''


@pytest.fixture
def calendar_module(tmp_path, monkeypatch):
    module_name = f"calendar_provider_{uuid.uuid4().hex[:8]}"
    (tmp_path / f"{module_name}.py").write_text(CAL_MODULE_TEMPLATE)
    calendars_file = tmp_path / "calendars.json"
    events_file = tmp_path / "events.json"
    calendars_file.write_text("[]")
    events_file.write_text("[]")
    monkeypatch.syspath_prepend(str(tmp_path))
    return {
        "module": module_name,
        "calendars_file": str(calendars_file),
        "events_file": str(events_file),
    }


def _triage_uuid(core):
    """Mint the builtin triage scope — the default scope policy routes
    unmatched entities to it, and the stamp tests need its uuid."""
    uuid_ = core.entity.create(
        entity_type="Scope",
        data={"label": "Triage / Untrusted", "active_participants": [],
              "artifact_uuids": []},
    )
    core._conn.commit()
    return uuid_


@pytest.fixture
def triage_uuid(core):
    return _triage_uuid(core)


def _register(client, auth_headers, calendar_module):
    payload = {
        "name": "calprov",
        "module": calendar_module["module"],
        "class": "CalendarUpsertProvider",
        "interval": 3600,
        "config": {
            "calendars_file": calendar_module["calendars_file"],
            "events_file": calendar_module["events_file"],
        },
    }
    response = client.post("/api/v1/providers", json=payload, headers=auth_headers)
    assert response.status_code == 201, response.get_json()


def _run_and_wait(client, auth_headers, name="calprov", timeout=5.0):
    started = client.post(f"/api/v1/providers/{name}/run", headers=auth_headers)
    assert started.status_code == 202, started.get_json()
    run_id = started.get_json()["run_id"]
    deadline = time.time() + timeout
    while time.time() < deadline:
        body = client.get(f"/api/v1/providers/{name}", headers=auth_headers).get_json()
        if body.get("last_run_id") == run_id and body.get("last_status") in (
            "success",
            "failed",
        ):
            return body
        time.sleep(0.05)
    raise AssertionError(f"run {run_id} did not finish within {timeout}s")


def _set_files(calendar_module, calendars, events):
    with open(calendar_module["calendars_file"], "w") as fh:
        json.dump(calendars, fh)
    with open(calendar_module["events_file"], "w") as fh:
        json.dump(events, fh)


def _cal(calendar_id, etag=None, title="My Calendar"):
    cal = {"calendar_id": calendar_id, "title": title, "access_role": "owner"}
    if etag is not None:
        cal["etag"] = etag
    return cal


def _event(source_id, calendar_id="cal-1", etag=None, series=None, extra=None):
    data = {
        "source_id": source_id,
        "title": f"Event {source_id}",
        "starts_at": "2027-01-01T09:00:00+00:00",
    }
    if series is not None:
        data["recurring_event_id"] = series
    if extra:
        data.update(extra)
    event = {"source_id": source_id, "calendar_id": calendar_id, "data": data}
    if etag is not None:
        event["etag"] = etag
    return event


def _entity_scopes(core, entity_type, match_field, match_value):
    from system.core import get_core

    with get_core() as c:
        row = c._conn.execute(
            f"SELECT data FROM entity WHERE type = ? "
            f"AND json_extract(data, '$.{match_field}') = ? "
            f"AND superseded_by IS NULL LIMIT 1",
            (entity_type, match_value),
        ).fetchone()
    assert row is not None, f"{entity_type} {match_value} not stored"
    data = json.loads(row["data"])
    return data.get("scopes", "__absent__")


def _decide(client, auth_headers, uuid_, scopes):
    response = client.post(
        "/mg", json={"op": "edit", "target": uuid_, "set": {"scopes": scopes}},
        headers=auth_headers,
    )
    assert response.status_code == 200, response.get_json()


def _find_uuid(core, entity_type, match_field, match_value):
    from system.core import get_core

    with get_core() as c:
        return c._conn.execute(
            f"SELECT uuid FROM entity WHERE type = ? "
            f"AND json_extract(data, '$.{match_field}') = ? "
            f"AND superseded_by IS NULL LIMIT 1",
            (entity_type, match_value),
        ).fetchone()[0]


class TestIngestionInheritance:
    def test_calendar_seeds_and_noops(self, client, auth_headers, core,
                                      calendar_module, triage_uuid):
        _register(client, auth_headers, calendar_module)
        _set_files(calendar_module, [_cal("cal-1", etag="e1")], [])
        assert _run_and_wait(client, auth_headers)["last_status"] == "success"
        # fresh calendar: policy-stamped triage (undecided)
        assert _entity_scopes(core, "Calendar", "calendar_id", "cal-1") == [triage_uuid]

        # unchanged etag: noop — no churn, decision untouched
        body = _run_and_wait(client, auth_headers)
        assert body.get("entities_created") in (0, None)

    def test_standalone_event_inherits_decided_calendar(self, client, auth_headers,
                                                        core, calendar_module,
                                                        triage_uuid):
        _register(client, auth_headers, calendar_module)
        _set_files(calendar_module, [_cal("cal-1", etag="e1")], [])
        assert _run_and_wait(client, auth_headers)["last_status"] == "success"
        cal_uuid = _find_uuid(core, "Calendar", "calendar_id", "cal-1")
        _decide(client, auth_headers, cal_uuid, ["scope-household"])

        _set_files(calendar_module, [_cal("cal-1", etag="e1")],
                   [_event("ev-1", etag="e1")])
        assert _run_and_wait(client, auth_headers)["last_status"] == "success"
        assert _entity_scopes(core, "Event", "source_id", "ev-1") == ["scope-household"]

    def test_public_calendar_inherits_cleared(self, client, auth_headers,
                                              core, calendar_module, triage_uuid):
        """The operator's headline case: a whole-public calendar (holidays)
        decided [] — new events inherit the cleared list, not triage."""
        _register(client, auth_headers, calendar_module)
        _set_files(calendar_module, [_cal("cal-pub", etag="e1", title="Holidays")], [])
        assert _run_and_wait(client, auth_headers)["last_status"] == "success"
        cal_uuid = _find_uuid(core, "Calendar", "calendar_id", "cal-pub")
        _decide(client, auth_headers, cal_uuid, [])

        _set_files(calendar_module, [_cal("cal-pub", etag="e1")],
                   [_event("hol-1", calendar_id="cal-pub", etag="e1")])
        assert _run_and_wait(client, auth_headers)["last_status"] == "success"
        assert _entity_scopes(core, "Event", "source_id", "hol-1") == []

    def test_recurring_instance_inherits_calendar_not_stamp(self, client, auth_headers,
                                                            core, calendar_module,
                                                            triage_uuid):
        """The wrinkle: existing series instances carry the fail-closed
        Triage stamp, but the stamp is not a decision — a new occurrence
        follows the decided calendar instead of being locked to triage."""
        _register(client, auth_headers, calendar_module)
        _set_files(calendar_module, [_cal("cal-1", etag="e1")],
                   [_event("r1", etag="e1", series="ser-r")])
        assert _run_and_wait(client, auth_headers)["last_status"] == "success"
        assert _entity_scopes(core, "Event", "source_id", "r1") == [triage_uuid]
        cal_uuid = _find_uuid(core, "Calendar", "calendar_id", "cal-1")
        _decide(client, auth_headers, cal_uuid, ["scope-household"])

        # a NEW occurrence of the same series — siblings stamped, calendar decided
        _set_files(calendar_module, [_cal("cal-1", etag="e1")],
                   [_event("r2", etag="e1", series="ser-r")])
        assert _run_and_wait(client, auth_headers)["last_status"] == "success"
        assert _entity_scopes(core, "Event", "source_id", "r2") == ["scope-household"]

    def test_series_decision_refines_calendar(self, client, auth_headers,
                                              core, calendar_module, triage_uuid):
        """A specifically-decided series beats the calendar's blanket."""
        _register(client, auth_headers, calendar_module)
        _set_files(calendar_module, [_cal("cal-1", etag="e1")],
                   [_event("f1", etag="e1", series="ser-f")])
        assert _run_and_wait(client, auth_headers)["last_status"] == "success"
        f1 = _find_uuid(core, "Event", "source_id", "f1")
        _decide(client, auth_headers, f1, ["scope-finances"])

        _set_files(calendar_module, [_cal("cal-1", etag="e1")],
                   [_event("f2", etag="e1", series="ser-f")])
        assert _run_and_wait(client, auth_headers)["last_status"] == "success"
        assert _entity_scopes(core, "Event", "source_id", "f2") == ["scope-finances"]

    def test_decided_calendar_survives_etag_bump(self, client, auth_headers,
                                                 core, calendar_module, triage_uuid):
        """The drift kill for the container itself: the update path strips
        stored scopes; calendar self-lookup restores the decision."""
        _register(client, auth_headers, calendar_module)
        _set_files(calendar_module, [_cal("cal-1", etag="e1")], [])
        assert _run_and_wait(client, auth_headers)["last_status"] == "success"
        cal_uuid = _find_uuid(core, "Calendar", "calendar_id", "cal-1")
        _decide(client, auth_headers, cal_uuid, ["scope-household"])

        _set_files(calendar_module, [_cal("cal-1", etag="e2", title="Renamed")], [])
        assert _run_and_wait(client, auth_headers)["last_status"] == "success"
        assert _entity_scopes(core, "Calendar", "calendar_id", "cal-1") == ["scope-household"]
        from system.core import get_core

        with get_core() as c:
            title = c._conn.execute(
                "SELECT json_extract(data, '$.title') FROM entity WHERE uuid = ?",
                (cal_uuid,),
            ).fetchone()[0]
        assert title == "Renamed"  # the merge still applied source changes

    def test_undecided_calendar_follows_policy(self, client, auth_headers,
                                               core, calendar_module, triage_uuid):
        _register(client, auth_headers, calendar_module)
        _set_files(calendar_module, [_cal("cal-1", etag="e1")],
                   [_event("u-ev", etag="e1")])
        assert _run_and_wait(client, auth_headers)["last_status"] == "success"
        scopes = _entity_scopes(core, "Event", "source_id", "u-ev")
        assert scopes != "__absent__" and scopes != []

    def test_stamp_never_overrides_decision(self, client, auth_headers,
                                            core, triage_uuid):
        """A provider re-upsert carrying the fail-closed stamp (e.g. a
        chat-style metadata.scopes=[triage]) must not wipe the operator's
        stored decision."""
        from system.core import get_core
        from system.soil import get_soil

        from api.provider_runtime import _upsert_entity

        with get_core() as c:
            chat = c.entity.create(
                entity_type="ConversationLog",
                data={"source": "whatsapp", "chat": "jid-1", "parent_uuid": None,
                      "items": [], "title": "Chat", "scopes": ["scope-nyjc"]},
            )
            c._conn.commit()
        # re-upsert with a provider-set triage stamp + a changed etag so
        # the update path (merge + ladder) runs
        with get_core() as c, get_soil() as s:
            result = _upsert_entity(
                {
                    "op": "upsert_entity",
                    "type": "ConversationLog",
                    "key": {"source": "whatsapp", "chat": "jid-1"},
                    "data": {"source": "whatsapp", "chat": "jid-1",
                             "parent_uuid": None, "items": [], "title": "Chat v2",
                             "etag": "chatter-1"},
                    "metadata": {"provider": "whatsapp-importer",
                                 "stream": "chat_entity",
                                 "scopes": [triage_uuid]},
                },
                s, c, "whatsapp-importer", "run-1",
                None, lambda ref: triage_uuid,
            )
        assert result == "updated"
        assert _scopes_of(core, chat) == ["scope-nyjc"]
        from system.core import get_core as _gc

        with _gc() as c:
            title = c._conn.execute(
                "SELECT json_extract(data, '$.title') FROM entity WHERE uuid = ?",
                (chat,),
            ).fetchone()[0]
        assert title == "Chat v2"  # source change still applied
