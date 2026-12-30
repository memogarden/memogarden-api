"""Session-drain lane tests (client-platform spec §7.3 session-drain
block, provisional 2026-12-14; webapp write-lane memo §3, ruling 2).

Covers POST /mg/drain over the BFF cookie lane on the PLATFORM SURFACE:
the cookie+CSRF session (actor = operator) drains with ``app_id`` bound
to the Referer's ``/apps/<slug>/`` origin (slug = app_id — the origin IS
the binding; no Agent row / capability check), and every non-session
shape stays rejected with the app-key posture's ``drain_app_key_only``
code (JWT Bearer, sessions off the platform surface, no credential).
The app-key lane is regression-pinned by tests/test_drain.py (kept
green byte-identical); this file pins the lane-ADDITIVE surface:

- session-lane drain (entities + facts, mixed batches, replay,
  batch cap, relation remap to global uuids, cross-lane adopt);
- the Referer origin binding (present / slug match / trailing slash /
  cross-host — every degenerate shape fails closed with
  ``drain_session_origin_binding``);
- CSRF enforcement on the lane (the decorators middleware covers
  /mg/drain like every other cookie-authed unsafe method);
- the additive provenance ``lane`` stamp (session | app_key) + the
  session lane's ``actor`` handle (P13: operator attribution visible);
- the §7.3-adjacent amend-by-global-uuid extension (core_-prefixed
  internal uuid on an AMEND resolves directly; on a CREATE — entity or
  fact — it is rejected; creates keep internal-uuid idempotency).

House rules: no mocks — real Flask test client, real databases via the
conftest fixtures, real JWTs signed with the configured secret.
"""

import json

import pytest

from system.exceptions import PermissionDenied

from tests.test_drain import (
    _amend,
    _batch,
    _create,
    _entity_by_ref,
    _fact,
    _importer_event_payload,
    _retire,
    _status_map,
)
from tests.test_enroll_app_local import (
    _app_conn,
    _enroll_approve_claim,
)

APP = "tada"

# Test credentials (mirror conftest's test_user_app fixture) and the
# flask test client's default Host — a same-origin Referer/Origin is
# exactly "http://localhost/...".
TEST_USERNAME = "testuser"
TEST_PASSWORD = "TestPass123"
SAME_ORIGIN = "http://localhost"

_NOW = "2026-12-14T12:00:00+00:00"
_DAY = "2026-12-13"


@pytest.fixture(autouse=True)
def _isolated_rate_limiter():
    """Same per-test reset as test_drain.py — this file enrolls apps for
    the app-key-lane comparison tests."""
    from api import enrollments as enrollments_service

    enrollments_service.reset_rate_limiter()
    yield
    enrollments_service.reset_rate_limiter()


@pytest.fixture(autouse=True)
def _isolated_defer_ledger():
    """Same per-test reset as test_drain.py — the #35 defer ledger is
    in-memory process-global state, and since tada#10 this file's
    own-target-miss tests produce deferred verdicts that enter it."""
    from api.handlers import drain as drain_module

    drain_module._defer_ledger.clear()
    yield
    drain_module._defer_ledger.clear()


@pytest.fixture
def platform_client(flask_app):
    """Test client with the platform surface forced on (config
    override)."""
    flask_app.config["PLATFORM_SURFACE"] = True
    return flask_app.test_client()


@pytest.fixture
def bff(platform_client, test_user_app):
    """A logged-in BFF client: session + CSRF cookies in the jar.
    Returns (client, csrf_token)."""
    resp = platform_client.post(
        "/auth/session",
        json={"username": TEST_USERNAME, "password": TEST_PASSWORD},
        headers={"Origin": SAME_ORIGIN},
    )
    assert resp.status_code == 200
    return platform_client, resp.get_json()["csrf_token"]


@pytest.fixture
def app_key(client, auth_headers):
    """An enrolled client_app key carrying all three capabilities (the
    app-key-lane comparison arm; same recipe as test_drain.app_key)."""
    claimed = _enroll_approve_claim(
        client, auth_headers, APP, ["mg_api", "sse", "app_drain"]
    )
    return claimed["api_key"]


def _referer(app_id=APP, host="localhost", path=None):
    if path is None:
        path = f"/apps/{app_id}/"
    return f"http://{host}{path}"


def _sbatch(records, batch_id="sess-1", app_id=APP, device="phone"):
    return _batch(records, batch_id=batch_id, app_id=app_id, device=device)


def _event(internal_uuid, source_id, **kwargs):
    """A fact record whose payload carries THIS file's app_id as
    metadata.source (test_drain._event binds its own APP constant)."""
    kwargs.setdefault("source", APP)
    return _fact(
        internal_uuid, "Event", _importer_event_payload(source_id, **kwargs)
    )


def _drain_session(pc, body, csrf, referer=None, origin=SAME_ORIGIN):
    """POST /mg/drain over the cookie lane (Referer is the binding
    carrier; Origin/CSRF headers mirror the browser's unsafe-method
    set)."""
    headers = {"X-MG-CSRF": csrf}
    if origin is not None:
        headers["Origin"] = origin
    if referer is not None:
        headers["Referer"] = referer
    return pc.post("/mg/drain", json=body, headers=headers)


def _error_code(response):
    return response.get_json()["error"]["details"]["code"]


def _entity_by_uuid(global_uuid):
    plain = global_uuid.split("core_", 1)[-1]
    conn = _app_conn()
    try:
        row = conn.execute(
            "SELECT * FROM entity WHERE uuid = ?", (plain,)
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def _importer_entity(global_uuid):
    """The entity row with its data JSON parsed."""
    row = _entity_by_uuid(global_uuid)
    assert row is not None
    row["data"] = json.loads(row["data"])
    return row


def _seed_importer_event(source_id, source=APP):
    """Pre-seed an importer-lane Event shaped exactly like
    providers/tada-importer translate.py (the cross-lane adopt target).
    Local variant of test_drain._seed_importer_fact so the source slug
    matches THIS file's app_id."""
    from system.soil import Fact, generate_soil_uuid, get_soil

    with get_soil() as soil:
        fact = Fact(
            uuid=generate_soil_uuid(),
            _type="Event",
            realized_at=_NOW,
            canonical_at=_NOW,
            data={"source_id": source_id, "title": "Task", "kind": "task"},
            metadata={
                "source": source,
                "day": _DAY,
                "status": "completed",
                "resolved_at": _NOW,
            },
            integrity_hash=None,
            fidelity="full",
        )
        return soil.create_fact(fact)


def _login_jwt(client):
    """Password login; return the Bearer token (the /mg verb surface's
    operator credential for entity setup — the session cookie lane is
    not consulted when a Bearer header is presented)."""
    resp = client.post(
        "/auth/login",
        json={"username": TEST_USERNAME, "password": TEST_PASSWORD},
    )
    assert resp.status_code == 200
    return resp.get_json()["access_token"]


def _mint_entity_via_mg(client, data):
    """Create an entity through the /mg verb surface (operator JWT) and
    return its core_-prefixed global uuid — the post-flip webapp's view
    of never-drained importer-era records: global uuids only."""
    created = client.post(
        "/mg",
        json={"op": "create", "type": "Transaction", "data": data},
        headers={"Authorization": "Bearer " + _login_jwt(client)},
    )
    assert created.status_code == 200
    return created.get_json()["result"]["uuid"]


# ============================================================================
# 1. Session lane on the platform surface
# ============================================================================


class TestSessionLaneDrain:
    def test_mixed_batch_entities_and_facts(self, bff):
        """A session-authenticated mixed batch (entity + fact) drains on
        the platform surface: both lanes map, the entity keeps its
        refs.<app_id> idempotency key, and BOTH provenance blocks carry
        the lane stamp + operator handle (P13 attribution)."""
        pc, csrf = bff
        response = _drain_session(
            pc,
            _sbatch([_create("u-1"), _event("ev-1", "ev-1")]),
            csrf,
            referer=_referer(),
        )
        assert response.status_code == 200
        results = response.get_json()["results"]
        assert results[0]["status"] == "mapped"
        assert results[0]["global_uuid"].startswith("core_")
        assert results[1]["status"] == "mapped"
        assert results[1]["global_uuid"].startswith("soil_")
        assert results[1]["via"] == "mint"

        entity = _importer_entity(results[0]["global_uuid"])
        assert entity["data"]["refs"][APP] == "u-1"
        assert entity["data"]["drain"]["lane"] == "session"
        assert entity["data"]["drain"]["actor"] == TEST_USERNAME
        assert entity["data"]["drain"]["device"] == "phone"

        from system.soil import get_soil

        with get_soil() as soil:
            fact = soil.get_fact(results[1]["global_uuid"])
        assert fact.metadata["refs"][APP] == "ev-1"
        assert fact.metadata["drain"]["lane"] == "session"
        assert fact.metadata["drain"]["actor"] == TEST_USERNAME

    def test_replay_on_session_lane_is_duplicate(self, bff):
        """Idempotency is identical across lanes: replaying the same
        internal uuids through the session lane returns the same
        mappings without minting duplicates (spec §7.3 normative)."""
        pc, csrf = bff
        records = [_create("u-1"), _create("u-2")]
        first = _status_map(
            _drain_session(pc, _sbatch(records), csrf, referer=_referer())
        )
        replay = _status_map(
            _drain_session(
                pc,
                _sbatch(records, batch_id="sess-2"),
                csrf,
                referer=_referer(),
            )
        )
        for internal in ("u-1", "u-2"):
            assert replay[internal]["status"] == "duplicate"
            assert (
                replay[internal]["global_uuid"]
                == first[internal]["global_uuid"]
            )

    def test_batch_cap_on_session_lane(self, bff):
        """The 1000-record batch cap is lane-agnostic (spec §7.3)."""
        from api.handlers.drain import MAX_DRAIN_BATCH_RECORDS

        pc, csrf = bff
        records = [
            _create(f"u-{i}") for i in range(MAX_DRAIN_BATCH_RECORDS + 1)
        ]
        response = _drain_session(
            pc, _sbatch(records), csrf, referer=_referer()
        )
        assert response.status_code == 400
        assert _error_code(response) == "drain_batch_too_large"

    def test_relation_to_global_uuid_resolves(self, bff):
        """Relation remap is identical across lanes: a session-drained
        create referencing an existing entity by its global uuid (the
        post-flip webapp's shape — it hydrates global uuids from /mg
        queries, no remap) resolves and stores the relation."""
        pc, csrf = bff
        target_uuid = _mint_entity_via_mg(
            pc, {"label": "importer-era target"}
        )
        response = _drain_session(
            pc,
            _sbatch(
                [
                    _create(
                        "u-rel",
                        payload={
                            "label": "referencing",
                            "relations": [
                                {
                                    "relation_type": "depends_on",
                                    "target": target_uuid,
                                }
                            ],
                        },
                        rtype="Task",
                    )
                ]
            ),
            csrf,
            referer=_referer(),
        )
        result = response.get_json()["results"][0]
        assert result["status"] == "mapped"
        entity = _importer_entity(result["global_uuid"])
        assert entity["data"]["relations"][0]["target"] == target_uuid


# ============================================================================
# 2. Referer origin binding (the origin IS the app binding)
# ============================================================================


class TestSessionOriginBinding:
    def test_missing_referer_rejected_and_mints_nothing(self, bff):
        """Absent Referer → fail closed with the distinct binding code;
        nothing is minted (the batch is not partially applied)."""
        pc, csrf = bff
        response = _drain_session(
            pc, _sbatch([_create("u-1")]), csrf, referer=None
        )
        assert response.status_code == 403
        assert _error_code(response) == "drain_session_origin_binding"
        assert _entity_by_ref(APP, "u-1") is None

    def test_slug_mismatch_rejected(self, bff):
        """A Referer naming a DIFFERENT app's page never drains this
        app_id — cross-app drain is structurally impossible (P13: no
        cross-app drain in the audit trail)."""
        pc, csrf = bff
        response = _drain_session(
            pc, _sbatch([_create("u-1")]), csrf, referer=_referer("billy")
        )
        assert response.status_code == 403
        assert _error_code(response) == "drain_session_origin_binding"
        assert _entity_by_ref(APP, "u-1") is None

    def test_non_apps_path_rejected(self, bff):
        """A Referer outside the /apps/<slug>/ namespace binds no app."""
        pc, csrf = bff
        response = _drain_session(
            pc, _sbatch([_create("u-1")]), csrf, referer=_referer(path="/")
        )
        assert response.status_code == 403
        assert _error_code(response) == "drain_session_origin_binding"

    def test_missing_trailing_slash_rejected(self, bff):
        """The binding pattern is ^/apps/<slug>/ — a bare /apps/<slug>
        path (no trailing slash) does not match and fails closed."""
        pc, csrf = bff
        response = _drain_session(
            pc,
            _sbatch([_create("u-1")]),
            csrf,
            referer=_referer(path=f"/apps/{APP}"),
        )
        assert response.status_code == 403
        assert _error_code(response) == "drain_session_origin_binding"

    def test_cross_host_referer_rejected(self, bff):
        """A same-slug Referer from a DIFFERENT host fails closed
        (same-origin, consistent with the CSRF layer's host compare)."""
        pc, csrf = bff
        response = _drain_session(
            pc,
            _sbatch([_create("u-1")]),
            csrf,
            referer=_referer(host="evil.example.com"),
        )
        assert response.status_code == 403
        assert _error_code(response) == "drain_session_origin_binding"
        assert _entity_by_ref(APP, "u-1") is None

    def test_origin_header_absent_still_binds_via_referer(self, bff):
        """Origin carries no path, so Referer is the binding carrier:
        a request without an Origin header (CSRF same-origin is only
        enforced when the browser sends one) still binds — a matching
        Referer is what proves the calling app."""
        pc, csrf = bff
        response = _drain_session(
            pc,
            _sbatch([_create("u-1")]),
            csrf,
            referer=_referer(),
            origin=None,
        )
        assert response.status_code == 200
        assert response.get_json()["results"][0]["status"] == "mapped"

    def test_app_page_subpath_binds(self, bff):
        """The slug prefix binds the whole app page tree: deep routes of
        the app origin (/apps/<slug>/<route>) drain under that slug."""
        pc, csrf = bff
        response = _drain_session(
            pc,
            _sbatch([_create("u-1")]),
            csrf,
            referer=_referer(path=f"/apps/{APP}/outbox"),
        )
        assert response.status_code == 200
        assert response.get_json()["results"][0]["status"] == "mapped"


# ============================================================================
# 3. Lane sealing: CSRF, legacy surface, the defensive drain-level seal
# ============================================================================


class TestSessionLaneSealing:
    def test_missing_csrf_403(self, bff):
        """CSRF (spec §11.4) covers /mg/drain like every cookie-authed
        unsafe method — the decorators middleware runs before the drain
        handler, so a missing token is 403 csrf_failed, never a drain."""
        pc, _ = bff
        response = pc.post(
            "/mg/drain", json=_sbatch([]), headers={"Origin": SAME_ORIGIN}
        )
        assert response.status_code == 403
        assert _error_code(response) == "csrf_failed"

    def test_wrong_csrf_403(self, bff):
        pc, _ = bff
        response = _drain_session(
            pc, _sbatch([]), "wrong-token", referer=_referer()
        )
        assert response.status_code == 403
        assert _error_code(response) == "csrf_failed"

    def test_session_drain_on_legacy_surface_401(self, client, test_user_app):
        """Off the platform surface the cookie is never consulted
        (byte-identical legacy posture): a cookie+CSRF caller on the
        legacy lane gets the plain 401 missing_auth, exactly as before
        the session lane existed."""
        resp = client.post(
            "/auth/session",
            json={"username": TEST_USERNAME, "password": TEST_PASSWORD},
            headers={"Origin": SAME_ORIGIN},
        )
        assert resp.status_code == 200
        csrf = resp.get_json()["csrf_token"]
        response = client.post(
            "/mg/drain",
            json=_sbatch([]),
            headers={
                "X-MG-CSRF": csrf,
                "Origin": SAME_ORIGIN,
                "Referer": _referer(),
            },
        )
        assert response.status_code == 401
        assert _error_code(response) == "missing_auth"

    def test_defensive_drain_level_seal_off_platform(self, flask_app):
        """The handler's own platform-surface seal: a web_session
        identity evaluated OFF the platform surface raises the same
        drain_app_key_only code. Unreachable through HTTP today (the
        decorators never admit the cookie lane off-platform — the test
        above pins that), so this pins the drain posture directly: even
        if a future auth path widened session admission, drain stays
        platform-surface-only (spec §7.3 ruling)."""
        from flask import g

        from api.handlers import drain as drain_handlers

        flask_app.config["PLATFORM_SURFACE"] = False
        with flask_app.test_request_context(
            "/mg/drain",
            method="POST",
            headers={"Referer": _referer()},
        ):
            g.auth_method = "web_session"
            with pytest.raises(PermissionDenied) as excinfo:
                drain_handlers._authorize_drain_caller(None, APP)
        assert excinfo.value.details["code"] == "drain_app_key_only"

    def test_defensive_seal_admits_on_platform(self, flask_app):
        """Mirror of the seal: the SAME web_session identity on the
        platform surface passes the dispatcher into the binding (the
        HTTP-level happy path is pinned by TestSessionLaneDrain)."""
        from flask import g

        from api.handlers import drain as drain_handlers

        flask_app.config["PLATFORM_SURFACE"] = True
        with flask_app.test_request_context(
            "/mg/drain",
            method="POST",
            headers={"Referer": _referer()},
        ):
            g.auth_method = "web_session"
            g.username = TEST_USERNAME
            lane, actor = drain_handlers._authorize_drain_caller(None, APP)
        assert lane == "session"
        assert actor == TEST_USERNAME


# ============================================================================
# 4. Provenance lane stamp (P13: additive; app-key lane stamps too)
# ============================================================================


class TestProvenanceLaneStamp:
    def test_app_key_lane_stamps_lane_app_key(self, client, app_key):
        """The additive stamp lands on the app-key lane too — records
        drained through either lane are distinguishable in the audit
        trail; the app-key lane carries no actor handle (its attribution
        rides the key → Agent binding)."""
        response = client.post(
            "/mg/drain",
            json=_sbatch([_create("u-1"), _event("ev-1", "ev-1")]),
            headers={"X-API-Key": app_key},
        )
        assert response.status_code == 200
        results = response.get_json()["results"]
        assert results[0]["status"] == "mapped"
        assert results[1]["status"] == "mapped"

        entity = _importer_entity(results[0]["global_uuid"])
        assert entity["data"]["drain"]["lane"] == "app_key"
        assert "actor" not in entity["data"]["drain"]

        from system.soil import get_soil

        with get_soil() as soil:
            fact = soil.get_fact(results[1]["global_uuid"])
        assert fact.metadata["drain"]["lane"] == "app_key"
        assert "actor" not in fact.metadata["drain"]

    def test_amend_reasserts_lane_over_previous_stamp(
        self, client, flask_app, auth_headers
    ):
        """An amend set-merges the drain block over the record's
        previous stamp: a record created through the app-key lane and
        amended through the session lane now carries the session lane +
        operator handle — the audit trail shows the latest draining
        lane (and history rides the entity hash chain)."""
        # Enrollment + the app-key create ride the legacy lane FIRST
        # (the platform flip is in-test, after enrollment — same order
        # test_drain.py's surface-parity tests use).
        claimed = _enroll_approve_claim(
            client, auth_headers, APP, ["mg_api", "sse", "app_drain"]
        )
        created = client.post(
            "/mg/drain",
            json=_sbatch([_create("u-1", payload={"label": "v1"})]),
            headers={"X-API-Key": claimed["api_key"]},
        )
        assert created.get_json()["results"][0]["status"] == "mapped"
        first_uuid = created.get_json()["results"][0]["global_uuid"]

        flask_app.config["PLATFORM_SURFACE"] = True
        pc = flask_app.test_client()
        resp = pc.post(
            "/auth/session",
            json={"username": TEST_USERNAME, "password": TEST_PASSWORD},
            headers={"Origin": SAME_ORIGIN},
        )
        assert resp.status_code == 200
        csrf = resp.get_json()["csrf_token"]

        response = _drain_session(
            pc,
            _sbatch([_amend("u-1", {"label": "v2"})]),
            csrf,
            referer=_referer(),
        )
        result = response.get_json()["results"][0]
        assert result["status"] == "mapped"
        assert result["global_uuid"] == first_uuid

        entity = _importer_entity(first_uuid)
        assert entity["data"]["label"] == "v2"
        assert entity["data"]["drain"]["lane"] == "session"
        assert entity["data"]["drain"]["actor"] == TEST_USERNAME
        assert entity["data"]["refs"][APP] == "u-1"


# ============================================================================
# 5. Amend by global uuid (§7.3-adjacent extension, amended §5.2)
# ============================================================================


class TestAmendByGlobalUuid:
    def test_amend_by_global_uuid_on_session_lane(self, bff):
        """Happy path on the session lane: an AMEND keyed on a
        core_-prefixed internal uuid resolves DIRECTLY to the entity —
        merged with set semantics, drain block stamped, and NO
        refs.<app_id> write (a global uuid is not an app-local
        idempotency key)."""
        pc, csrf = bff
        target_uuid = _mint_entity_via_mg(
            pc, {"label": "importer-era", "amount": 10}
        )
        response = _drain_session(
            pc,
            _sbatch([_amend(target_uuid, {"label": "edited"})]),
            csrf,
            referer=_referer(),
        )
        result = response.get_json()["results"][0]
        assert result["status"] == "mapped"
        assert result["global_uuid"] == target_uuid

        entity = _importer_entity(target_uuid)
        assert entity["data"]["label"] == "edited"
        assert entity["data"]["amount"] == 10  # absent keys survive
        assert entity["data"]["drain"]["lane"] == "session"
        conn = _app_conn()
        try:
            refs_hit = conn.execute(
                "SELECT COUNT(*) FROM entity WHERE "
                "json_extract(data, '$.refs.\"tada\"') IS NOT NULL"
            ).fetchone()[0]
        finally:
            conn.close()
        assert refs_hit == 0  # the mapping namespace is untouched

    def test_amend_by_global_uuid_on_app_key_lane(self, client, app_key):
        """The extension is lane-agnostic: the desktop §6 store's
        post-flip redrain (app-key lane) edits by global uuid the same
        way."""
        target_uuid = _mint_entity_via_mg(client, {"label": "v1"})
        response = client.post(
            "/mg/drain",
            json=_sbatch([_amend(target_uuid, {"label": "v2"})]),
            headers={"X-API-Key": app_key},
        )
        result = response.get_json()["results"][0]
        assert result["status"] == "mapped"
        assert result["global_uuid"] == target_uuid
        entity = _importer_entity(target_uuid)
        assert entity["data"]["label"] == "v2"
        assert entity["data"]["drain"]["lane"] == "app_key"

    def test_amend_by_global_uuid_idempotent_replay(self, bff):
        """Replaying the same global-uuid amend re-merges the same set
        semantics — mapped again, same uuid, no duplicate mint."""
        pc, csrf = bff
        target_uuid = _mint_entity_via_mg(pc, {"label": "v1"})
        for _ in (1, 2):
            response = _drain_session(
                pc,
                _sbatch([_amend(target_uuid, {"label": "same"})]),
                csrf,
                referer=_referer(),
            )
            result = response.get_json()["results"][0]
            assert result["status"] == "mapped"
            assert result["global_uuid"] == target_uuid

    def test_amend_unknown_global_uuid_deferred(self, bff):
        """tada#10, the global-uuid address form: an amend naming a
        core_ uuid no entity holds defers into the #35 ledger with the
        same reason shape as the ref-keyed miss — the address rides the
        ledger's target recovery, and the threshold conversion is the
        terminal backstop (a client-named global uuid can never
        self-heal; Core mints them)."""
        pc, csrf = bff
        response = _drain_session(
            pc,
            _sbatch(
                [
                    _amend(
                        "core_00000000-0000-4000-8000-000000000000",
                        {"label": "x"},
                    )
                ]
            ),
            csrf,
            referer=_referer(),
        )
        result = response.get_json()["results"][0]
        assert result["status"] == "deferred"
        assert result["reason"] == (
            "relation target not yet drained: "
            "core_00000000-0000-4000-8000-000000000000"
        )

    def test_amend_global_uuid_type_mismatch_rejected(self, bff):
        """Protective reject, mirroring the ref-keyed amend: a record
        amends as the type it was minted as."""
        pc, csrf = bff
        target_uuid = _mint_entity_via_mg(pc, {"label": "importer-era"})
        response = _drain_session(
            pc,
            _sbatch([_amend(target_uuid, {"label": "x"}, rtype="Task")]),
            csrf,
            referer=_referer(),
        )
        result = response.get_json()["results"][0]
        assert result["status"] == "rejected"
        assert "type mismatch" in result["reason"]
        # Not applied.
        assert _importer_entity(target_uuid)["data"]["label"] == (
            "importer-era"
        )

    def test_create_with_core_prefixed_uuid_rejected(self, bff):
        """Creates keep internal-uuid idempotency: a core_-prefixed
        internal uuid on a CREATE is a rejected — global uuids are
        minted only by Core at drain (spec §7.3)."""
        pc, csrf = bff
        prefixed = "core_00000000-0000-4000-8000-000000000000"
        response = _drain_session(
            pc,
            _sbatch([_create(prefixed)]),
            csrf,
            referer=_referer(),
        )
        result = response.get_json()["results"][0]
        assert result["status"] == "rejected"
        assert "core_-prefixed" in result["reason"]
        assert _entity_by_ref(APP, prefixed) is None

    def test_fact_create_with_core_prefixed_uuid_rejected(self, bff):
        """Facts are create-only, so the rule collapses to one
        rejection on the fact lane too — a prefixed key would pollute
        metadata.refs.<app_id> with an idempotency key that can never
        be legitimately resolved as a relation target."""
        pc, csrf = bff
        prefixed = "core_00000000-0000-4000-8000-000000000001"
        response = _drain_session(
            pc,
            _sbatch([_event(prefixed, "ev-1")]),
            csrf,
            referer=_referer(),
        )
        result = response.get_json()["results"][0]
        assert result["status"] == "rejected"
        assert "core_-prefixed" in result["reason"]

    def test_outbox_shaped_mixed_batch(self, bff):
        """The 5.1c appkit outbox replay shape in one batch: a create
        keyed on a client uuid, an edit keyed on a global uuid, and a
        fact — all three apply in request order through the session
        lane."""
        pc, csrf = bff
        target_uuid = _mint_entity_via_mg(pc, {"label": "importer-era"})
        records = [
            _create("u-new", payload={"label": "outbox create"}, rtype="Task"),
            _amend(target_uuid, {"label": "outbox edit"}),
            _event("ev-outbox", "ev-outbox"),
        ]
        response = _drain_session(
            pc, _sbatch(records), csrf, referer=_referer()
        )
        assert response.status_code == 200
        results = response.get_json()["results"]
        assert [r["status"] for r in results] == ["mapped", "mapped", "mapped"]
        assert results[1]["global_uuid"] == target_uuid
        assert results[0]["global_uuid"].startswith("core_")
        assert results[2]["global_uuid"].startswith("soil_")


# ============================================================================
# 6. Cross-lane adopt on the session lane (identical across lanes)
# ============================================================================


class TestSessionLaneAdopt:
    def test_session_lane_adopts_importer_fact(self, bff):
        """The 5.1b adopt semantics hold on the session lane: a session
        drain of an importer-shaped Event ADOPTS the pre-existing
        importer fact (duplicate via="adopt", pre-existing uuid)."""
        pc, csrf = bff
        adopted_uuid = _seed_importer_event("ev-adopt")
        response = _drain_session(
            pc,
            _sbatch([_event("ev-adopt", "ev-adopt")]),
            csrf,
            referer=_referer(),
        )
        result = response.get_json()["results"][0]
        assert result["status"] == "duplicate"
        assert result["via"] == "adopt"
        assert result["global_uuid"] == adopted_uuid


# ============================================================================
# 7. Entity amend adopt-on-native-uid (the 2026-12-16 series-edit blocker)
# ============================================================================


def _seed_importer_entity(
    pc, rtype, source_id, source=APP, **extra
):
    """Pre-seed an importer-era ENTITY exactly like the provider runtime
    stores a tada-importer upsert: metadata merged FLAT into data
    (provider_runtime._upsert_entity — entities have one JSON data
    column), so data carries source_id + source = app_id and NO
    data.refs.<app_id> (the importer never wrote the stamp). Returns the
    core_-prefixed global uuid."""
    data = {
        "source_id": source_id,
        "source": source,
        "title": f"importer-era {rtype.lower()}",
    }
    data.update(extra)
    created = pc.post(
        "/mg",
        json={"op": "create", "type": rtype, "data": data},
        headers={"Authorization": "Bearer " + _login_jwt(pc)},
    )
    assert created.status_code == 200
    return created.get_json()["result"]["uuid"]


def _source_id_count(source_id):
    """Live entities sharing one data.source_id (the no-dup-mint guard)."""
    conn = _app_conn()
    try:
        return conn.execute(
            "SELECT COUNT(*) FROM entity WHERE "
            "json_extract(data, '$.source_id') = ? AND superseded_by IS NULL",
            (source_id,),
        ).fetchone()[0]
    finally:
        conn.close()


class TestSessionLaneNativeUidAdopt:
    def test_amend_native_uid_adopts_importer_entity_and_stamps_refs(self, bff):
        """The operator's live blocker, end to end: a series edit that
        addresses an importer-era Recurrence by its NATIVE uid (no
        data.refs.tada exists — the importer never wrote one) was
        rejected "amend for unknown internal uuid". Now the amend
        ADOPTS the entity via the (data.source, data.source_id) natural
        key: mapped to the pre-existing global uuid, payload merged, the
        drain block stamped, and — the point of the fix —
        data.refs.<app_id> = the native uid BACKFILLED, so the
        native-uid idempotency mapping starts existing."""
        pc, csrf = bff
        native_uid = "task-native-uid-0001"
        global_uuid = _seed_importer_entity(
            pc, "Recurrence", native_uid, rrule="FREQ=DAILY"
        )
        assert _entity_by_ref(APP, native_uid) is None  # the defect precondition

        response = _drain_session(
            pc,
            _sbatch(
                [
                    _amend(
                        native_uid,
                        {"title": "edited series", "rrule": "FREQ=WEEKLY;BYDAY=MO"},
                        rtype="Recurrence",
                    )
                ]
            ),
            csrf,
            referer=_referer(),
        )
        result = response.get_json()["results"][0]
        assert result["status"] == "mapped"
        assert result["global_uuid"] == global_uuid  # adopted, not re-minted

        entity = _importer_entity(global_uuid)
        # set-merge: payload fields won, importer keys survived...
        assert entity["data"]["title"] == "edited series"
        assert entity["data"]["rrule"] == "FREQ=WEEKLY;BYDAY=MO"
        assert entity["data"]["source_id"] == native_uid
        assert entity["data"]["source"] == APP
        # ...the drain provenance landed...
        assert entity["data"]["drain"]["lane"] == "session"
        # ...and the BACKFILL: the stamp the importer era never wrote.
        assert entity["data"]["refs"] == {APP: native_uid}

    def test_second_amend_resolves_via_refs_idempotent(self, bff):
        """After the adopt-amend backfilled data.refs.<app_id>, the NEXT
        amend resolves through find_by_ref like any drained record —
        mapped again to the same entity, no duplicate mint, and the
        backfilled stamp is stable (re-asserted, not duplicated)."""
        pc, csrf = bff
        native_uid = "task-native-uid-0002"
        global_uuid = _seed_importer_entity(pc, "Task", native_uid)
        for label in ("v2", "v3"):
            response = _drain_session(
                pc,
                _sbatch([_amend(native_uid, {"label": label}, rtype="Task")]),
                csrf,
                referer=_referer(),
            )
            result = response.get_json()["results"][0]
            assert result["status"] == "mapped"
            assert result["global_uuid"] == global_uuid
        entity = _importer_entity(global_uuid)
        assert entity["data"]["label"] == "v3"
        assert entity["data"]["refs"] == {APP: native_uid}
        assert _source_id_count(native_uid) == 1  # never re-minted

    def test_adopt_ambiguous_source_id_rejected(self, bff):
        """Never-mint-on-ambiguity (the find_fact_by_source discipline):
        two live entities sharing one (type, source, source_id) natural
        key is a contract violation — the amend is a per-record
        rejected, and neither entity is touched."""
        pc, csrf = bff
        _seed_importer_entity(pc, "Task", "dup-native-uid", title="first")
        second_uuid = _seed_importer_entity(
            pc, "Task", "dup-native-uid", title="second"
        )
        response = _drain_session(
            pc,
            _sbatch([_amend("dup-native-uid", {"label": "x"}, rtype="Task")]),
            csrf,
            referer=_referer(),
        )
        result = response.get_json()["results"][0]
        assert result["status"] == "rejected"
        assert "ambiguous" in result["reason"]
        # Neither candidate was amended.
        assert _importer_entity(second_uuid)["data"]["title"] == "second"
        assert _source_id_count("dup-native-uid") == 2

    def test_adopt_type_mismatch_rejected(self, bff):
        """The adopt lookup is type-filtered (find_fact_by_source's
        item_type discipline): a native uid that exists as a Task does
        NOT adopt for a Recurrence amend — rejected, not applied."""
        pc, csrf = bff
        native_uid = "task-native-uid-0003"
        task_uuid = _seed_importer_entity(pc, "Task", native_uid)
        response = _drain_session(
            pc,
            _sbatch(
                [
                    _amend(
                        native_uid,
                        {"rrule": "FREQ=DAILY"},
                        rtype="Recurrence",
                    )
                ]
            ),
            csrf,
            referer=_referer(),
        )
        result = response.get_json()["results"][0]
        assert result["status"] == "rejected"
        assert "unknown internal uuid" in result["reason"]
        # Not applied — the Task is untouched and gained no refs stamp.
        entity = _importer_entity(task_uuid)
        assert "rrule" not in entity["data"]
        assert "refs" not in entity["data"]

    def test_amend_unknown_native_uid_splits_defer_and_reject(self, bff):
        """tada#10 splits the old blanket "unknown internal uuid" reject
        on the native-uid amend: a COMPLETELY-unmapped uid (no entity
        holds the address in any form) now DEFERS into the #35 ledger —
        the composer-window heal — while an address HELD by an entity
        the record cannot touch keeps the terminal rejected
        (exists-but-foreign). The held case here: an importer row whose
        data.source names ANOTHER app — the natural key includes
        data.source = app_id, so it is no candidate and must never be
        adoptable through tada's drain."""
        pc, csrf = bff
        foreign_uuid = _seed_importer_entity(
            pc, "Task", "foreign-native-uid", source="other-app"
        )
        response = _drain_session(
            pc,
            _sbatch(
                [
                    _amend("no-such-native-uid", {"label": "x"}, rtype="Task"),
                    _amend("foreign-native-uid", {"label": "x"}, rtype="Task"),
                ]
            ),
            csrf,
            referer=_referer(),
        )
        results = response.get_json()["results"]
        assert results[0]["status"] == "deferred"
        assert results[0]["reason"] == (
            "relation target not yet drained: no-such-native-uid"
        )
        assert results[1]["status"] == "rejected"
        assert "no prior drained create" in results[1]["reason"]
        # The foreign entity is untouched, still unstamped.
        entity = _importer_entity(foreign_uuid)
        assert entity["data"]["title"] == "importer-era task"
        assert "refs" not in entity["data"]


# ============================================================================
# 8. Session-lane retire (the 2026-12-17 lane-completion slice): the
#    operator's own lane retires too, and operator sovereignty (grants
#    None) keeps the RFC-011 write gate inactive — a scoped entity is
#    still the operator's to retire through the session.
# ============================================================================


class TestSessionLaneRetire:
    def test_retire_by_refs_via_session_lane(self, bff):
        """A drained record retired through the session lane: mapped,
        superseded, one tombstone — lane-agnostic like the amend."""
        pc, csrf = bff
        created = _drain_session(
            pc,
            _sbatch([_create("u-retire", payload={"label": "v1"}, type="Task")]),
            csrf,
            referer=_referer(),
        )
        global_uuid = created.get_json()["results"][0]["global_uuid"]
        response = _drain_session(
            pc,
            _sbatch([_retire("u-retire", rtype="Task")]),
            csrf,
            referer=_referer(),
        )
        result = response.get_json()["results"][0]
        assert result["status"] == "mapped"
        assert result["global_uuid"] == global_uuid
        assert _importer_entity(global_uuid)["superseded_by"] is not None

    def test_retire_scoped_entity_allowed_for_operator_session(
        self, bff
    ):
        """With enforcement on, the session lane still retires a scoped
        entity: the BFF session rides operator identity (g.grants None —
        requester_has_all_scopes(), same as JWT), so forget's §4.9(2)
        gate is inactive here exactly as it is for forget itself."""
        pc, csrf = bff
        target_uuid = _mint_entity_via_mg(
            pc, {"label": "scoped", "scopes": ["scope-label-9"]}
        )
        response = _drain_session(
            pc,
            _sbatch([_retire(target_uuid, rtype="Transaction")]),
            csrf,
            referer=_referer(),
        )
        result = response.get_json()["results"][0]
        assert result["status"] == "mapped"
        assert _importer_entity(target_uuid)["superseded_by"] is not None

    def test_retire_unknown_deferred_on_session_lane(self, bff):
        """tada#10 on the session lane: a retire for a completely-
        unmapped uid defers into the #35 ledger — same verdict family
        as the app-key lane, the composer-window heal."""
        pc, csrf = bff
        response = _drain_session(
            pc,
            _sbatch([_retire("u-never", rtype="Task")]),
            csrf,
            referer=_referer(),
        )
        result = response.get_json()["results"][0]
        assert result["status"] == "deferred"
        assert result["reason"] == (
            "relation target not yet drained: u-never"
        )
