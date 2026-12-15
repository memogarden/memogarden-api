"""Client-app local-mode enrollment (client-platform spec §10.2-§10.5,
phase 2): target_class="client_app" through the RFC-018 native flow.

Covers (interface testing per the house rule — every assertion rides
HTTP responses or direct SQLite row reads, never service internals):

- client_app E2E: intake → poll → approve (JWT) → claim with agent_id;
  Agent entity shape (core_-prefixed uuid, data.app_id/owner), key
  bound to the Agent, NO providers row, claim locks the row
- Agent identity idempotent per app (same slug, different devices →
  same Agent, both keys live)
- re-enrollment: same device re-enrolling revokes the prior device key
  at the second mint; the Agent and grants persist
- wire-compat default: no target_class → provider_node (providers row
  minted, no agent_id in the claim response, no Agent entity)
- class-consistency validation 400s (intake + mint-time shrink)
- platform twin (/auth/enrollments): intake/poll on the twin, legacy
  /api/v1 lane 404s on the platform surface, cookie review flow
  (login → cookie → CSRF) AND Bearer JWT both operate the twin
- capability gate: mg_api/sse/app_drain enforcement on POST /mg and
  GET /mg/events via the claimed client-app keys
- legacy lane sealing: a session cookie is never consulted off-platform
  (PLATFORM_SURFACE=False) — review verbs 401 without the Bearer JWT
"""

import json

import jwt as pyjwt
import pytest

from api.config import settings
from utils import isodatetime

# Test credentials (mirror conftest's test_user_app fixture).
TEST_USERNAME = "testuser"
TEST_PASSWORD = "TestPass123"

# The test client's default base URL is http://localhost, so a
# same-origin Origin header is exactly "http://localhost".
SAME_ORIGIN = "http://localhost"

_DAY = 24 * 60 * 60


# ============================================================================
# Helpers (conventions from test_enrollment_flow / test_platform_surface)
# ============================================================================


def _app_conn():
    """A connection to the flask_app fixture's database.

    Resolved at CALL time (not import time): conftest patches
    system.core._create_connection for the duration of each test, and an
    import-time binding would capture the unpatched production resolver.
    """
    from system.core import _create_connection

    return _create_connection()


def _enroll(client, name="test-app", target_class=None, fingerprint="fp-123",
            wants=None):
    """Public intake; target_class=None omits the field (the wire-compat
    default under test) — a str value pins the class explicitly."""
    body = {
        "provider_name": name,
        "display_name": "Test App",
        "device_fingerprint": fingerprint,
        "wants": wants if wants is not None
        else {"capabilities": ["mg_api", "sse"]},
    }
    if target_class is not None:
        body["target_class"] = target_class
    return client.post("/api/v1/enrollments", json=body)


def _approve(client, auth_headers, enrollment_id, body=None):
    return client.post(
        f"/api/v1/enrollments/{enrollment_id}/approve",
        json=body if body is not None else {},
        headers=auth_headers,
    )


def _claim(client, enrollment_id, token):
    return client.post(
        f"/api/v1/enrollments/{enrollment_id}/claim",
        json={"claim_token": token},
    )


def _enrollment_row(enrollment_id):
    conn = _app_conn()
    try:
        return conn.execute(
            "SELECT * FROM enrollments WHERE id = ?", (enrollment_id,)
        ).fetchone()
    finally:
        conn.close()


def _key_row(key_id):
    conn = _app_conn()
    try:
        return conn.execute(
            "SELECT * FROM api_keys WHERE id = ?", (key_id,)
        ).fetchone()
    finally:
        conn.close()


def _agent_by_app_id(app_id):
    """The Agent entity minted for an app slug (D3's lookup, from the
    outside: direct SQL over the entity table)."""
    conn = _app_conn()
    try:
        return conn.execute(
            "SELECT * FROM entity WHERE type = 'Agent' "
            "AND json_extract(data, '$.app_id') = ?",
            (app_id,),
        ).fetchone()
    finally:
        conn.close()


def _provider_exists(name):
    conn = _app_conn()
    try:
        return conn.execute(
            "SELECT 1 FROM providers WHERE name = ?", (name,)
        ).fetchone() is not None
    finally:
        conn.close()


def _enroll_approve_claim(client, auth_headers, name, capabilities):
    """The full client_app arc for one app: intake → approve → claim.
    Returns the claim response dict."""
    response = _enroll(
        client, name=name, target_class="client_app",
        wants={"capabilities": list(capabilities)},
    )
    assert response.status_code == 201, response.get_json()
    body = response.get_json()
    assert _approve(client, auth_headers, body["id"]).status_code == 200
    claimed = _claim(client, body["id"], body["claim_token"])
    assert claimed.status_code == 200, claimed.get_json()
    return claimed.get_json()


@pytest.fixture(autouse=True)
def _isolated_rate_limiter():
    """The intake limiter is a module-level window keyed by the test
    client's constant source IP — clear it around every test."""
    from api import enrollments as enrollments_service

    enrollments_service.reset_rate_limiter()
    yield
    enrollments_service.reset_rate_limiter()


@pytest.fixture
def platform_client(flask_app):
    """Test client with the platform surface forced on (config override,
    test_platform_surface.py's recipe)."""
    flask_app.config["PLATFORM_SURFACE"] = True
    return flask_app.test_client()


def _login(platform_client):
    """Log the fixture user in over the BFF lane; return the response."""
    return platform_client.post(
        "/auth/session",
        json={"username": TEST_USERNAME, "password": TEST_PASSWORD},
        headers={"Origin": SAME_ORIGIN},
    )


# ============================================================================
# 1. Client-app E2E happy path (legacy lane)
# ============================================================================


class TestClientAppE2E:
    def test_client_app_e2e_happy_path(self, client, auth_headers,
                                       test_user_app):
        # intake: target_class=client_app, wants {mg_api, sse}
        response = _enroll(
            client, name="happy-app", target_class="client_app",
            wants={"capabilities": ["mg_api", "sse"]},
        )
        assert response.status_code == 201, response.get_json()
        body = response.get_json()
        enrollment_id, token = body["id"], body["claim_token"]

        # poll pending (public)
        poll = client.get(f"/api/v1/enrollments/{enrollment_id}")
        assert poll.status_code == 200
        assert poll.get_json()["status"] == "pending"

        # approve with the Bearer JWT, empty body = as-requested
        response = _approve(client, auth_headers, enrollment_id)
        assert response.status_code == 200, response.get_json()
        manifest = response.get_json()["enrollment"]
        assert manifest["target_class"] == "client_app"
        assert manifest["approved"]["target_class"] == "client_app"
        assert manifest["approved"]["capabilities"] == ["mg_api", "sse"]

        # claim → 200 with agent_id (single-show completion)
        claimed = _claim(client, enrollment_id, token)
        assert claimed.status_code == 200, claimed.get_json()
        claimed_body = claimed.get_json()
        agent_id = claimed_body["agent_id"]
        assert agent_id

        # Agent entity row: type 'Agent', core_-prefixed uuid,
        # data.app_id == slug, data.owner == operator user id (D3)
        agent = _agent_by_app_id("happy-app")
        assert agent is not None
        assert agent["uuid"].startswith("core_")
        assert agent["uuid"] == agent_id
        agent_data = json.loads(agent["data"])
        assert agent_data["app_id"] == "happy-app"
        assert agent_data["owner"] == test_user_app["id"]
        assert agent_data["label"] == "Test App"
        assert "happy-app" in agent_data["description"]

        # the key is bound to the Agent and carries the client-app caps
        key_row = _key_row(claimed_body["key_id"])
        assert key_row["agent_entity_id"] == agent_id
        assert json.loads(key_row["capabilities"]) == ["mg_api", "sse"]

        # NO providers row with that name (apps are clients, not nodes)
        assert _provider_exists("happy-app") is False

        # enrollment locks to 'claimed'; the claim token is gone
        row = _enrollment_row(enrollment_id)
        assert row["status"] == "claimed"
        assert row["claim_token_hash"] is None


# ============================================================================
# 2-3. Agent idempotency + re-enrollment revocation
# ============================================================================


class TestAgentIdentity:
    def test_agent_idempotent_per_app(self, client, auth_headers):
        # same slug, two devices: one Agent, both keys live
        first = _enroll(client, name="idem-app", target_class="client_app",
                        fingerprint="fp-a",
                        wants={"capabilities": ["mg_api"]})
        second = _enroll(client, name="idem-app", target_class="client_app",
                         fingerprint="fp-b",
                         wants={"capabilities": ["sse"]})
        first_body, second_body = first.get_json(), second.get_json()
        assert first_body["id"] != second_body["id"]

        assert _approve(client, auth_headers, first_body["id"]).status_code == 200
        assert _approve(client, auth_headers, second_body["id"]).status_code == 200

        claim1 = _claim(client, first_body["id"], first_body["claim_token"])
        claim2 = _claim(client, second_body["id"], second_body["claim_token"])
        assert claim1.status_code == 200, claim1.get_json()
        assert claim2.status_code == 200, claim2.get_json()

        # SAME agent uuid for both keys
        agent_id_1 = claim1.get_json()["agent_id"]
        agent_id_2 = claim2.get_json()["agent_id"]
        assert agent_id_1 == agent_id_2
        assert len([r for r in [_agent_by_app_id("idem-app")]]) == 1

        # different device labels: neither key revokes the other
        assert _key_row(claim1.get_json()["key_id"])["revoked_at"] is None
        assert _key_row(claim2.get_json()["key_id"])["revoked_at"] is None

    def test_reenroll_revokes_prior_device_key(self, client, auth_headers):
        # same slug + same device_fingerprint twice (reinstall/key rotation)
        first = _enroll(client, name="reenroll-app", target_class="client_app",
                        fingerprint="fp-same",
                        wants={"capabilities": ["mg_api"]})
        second = _enroll(client, name="reenroll-app", target_class="client_app",
                         fingerprint="fp-same",
                         wants={"capabilities": ["mg_api", "sse"]})
        first_body, second_body = first.get_json(), second.get_json()

        assert _approve(client, auth_headers, first_body["id"]).status_code == 200
        # the second MINT revokes the first device's key (at mint time,
        # inside the approval txn — spec §10.2)
        assert _approve(client, auth_headers, second_body["id"]).status_code == 200

        claim1 = _claim(client, first_body["id"], first_body["claim_token"])
        claim2 = _claim(client, second_body["id"], second_body["claim_token"])
        assert claim1.status_code == 200
        assert claim2.status_code == 200

        # prior key revoked at the second mint; the new key is live
        assert _key_row(claim1.get_json()["key_id"])["revoked_at"] is not None
        assert _key_row(claim2.get_json()["key_id"])["revoked_at"] is None

        # the Agent persists across re-enrollment (one row, reused)
        agent = _agent_by_app_id("reenroll-app")
        assert agent is not None
        assert claim2.get_json()["agent_id"] == agent["uuid"]


# ============================================================================
# 4. Wire-compat default: no target_class → provider_node
# ============================================================================


class TestDefaultClass:
    def test_default_class_is_provider_node(self, client, auth_headers):
        response = _enroll(
            client, name="legacy-app",
            wants={"capabilities": ["provider_push"]},
            # NO target_class field — the landed Android app's intake
        )
        assert response.status_code == 201, response.get_json()
        body = response.get_json()
        enrollment_id, token = body["id"], body["claim_token"]

        assert _approve(client, auth_headers, enrollment_id).status_code == 200
        claimed = _claim(client, enrollment_id, token)
        assert claimed.status_code == 200, claimed.get_json()

        # claim response has NO agent_id key (Android parses this dict)
        assert "agent_id" not in claimed.get_json()
        # providers row minted; no Agent entity for the slug
        assert _provider_exists("legacy-app") is True
        assert _agent_by_app_id("legacy-app") is None


# ============================================================================
# 5. Class-consistency validation (400s)
# ============================================================================


class TestClassValidation:
    def test_client_app_rejects_provider_capabilities(self, client):
        response = _enroll(client, name="val-app", target_class="client_app",
                           wants={"capabilities": ["mg_api"],
                                  "provider_capabilities": ["upsert_entities"]})
        assert response.status_code == 400
        assert "provider_capabilities" in response.get_json()["error"]["message"]

    def test_client_app_requires_at_least_one_capability(self, client):
        response = _enroll(client, name="val-app", target_class="client_app",
                           wants={"capabilities": []})
        assert response.status_code == 400
        error = response.get_json()["error"]
        assert "at least one capability" in error["message"]
        assert error["details"]["target_class"] == "client_app"

    def test_client_app_unknown_capability_400(self, client):
        # provider_push is a provider vocabulary name — Pydantic passes
        # the union; the service class check rejects it
        response = _enroll(client, name="val-app", target_class="client_app",
                           wants={"capabilities": ["provider_push"]})
        assert response.status_code == 400
        error = response.get_json()["error"]
        assert error["message"] == "unknown capabilities requested"
        assert error["details"]["capabilities"] == ["provider_push"]
        assert error["details"]["allowed"] == ["app_drain", "mg_api", "sse"]

    def test_provider_node_rejects_client_app_capabilities(self, client):
        response = _enroll(
            client, name="val-app",
            wants={"capabilities": ["mg_api"]},  # no target_class → provider
        )
        assert response.status_code == 400
        assert response.get_json()["error"]["message"] == (
            "unknown capabilities requested"
        )

    def test_approve_shrink_client_app_to_subset(self, client, auth_headers):
        response = _enroll(client, name="shrink-app",
                           target_class="client_app",
                           wants={"capabilities": ["mg_api", "sse"]})
        body = response.get_json()
        response = _approve(client, auth_headers, body["id"],
                            body={"capabilities": ["mg_api"]})
        assert response.status_code == 200, response.get_json()
        manifest = response.get_json()["enrollment"]
        assert manifest["approved"]["capabilities"] == ["mg_api"]

        claimed = _claim(client, body["id"], body["claim_token"])
        assert claimed.status_code == 200
        assert claimed.get_json()["capabilities"] == ["mg_api"]
        key_row = _key_row(claimed.get_json()["key_id"])
        assert json.loads(key_row["capabilities"]) == ["mg_api"]
        assert claimed.get_json()["agent_id"] == key_row["agent_entity_id"]

    def test_approve_shrink_client_app_off_class_400_stays_pending(
        self, client, auth_headers
    ):
        response = _enroll(client, name="shrink-bad-app",
                           target_class="client_app",
                           wants={"capabilities": ["mg_api", "sse"]})
        body = response.get_json()
        response = _approve(client, auth_headers, body["id"],
                            body={"capabilities": ["provider_push"]})
        assert response.status_code == 400
        # the row stays pending — re-reviewable
        assert _enrollment_row(body["id"])["status"] == "pending"

    def test_approve_provider_capabilities_override_on_client_app_400(
        self, client, auth_headers
    ):
        response = _enroll(client, name="pcap-override-app",
                           target_class="client_app",
                           wants={"capabilities": ["mg_api"]})
        body = response.get_json()
        response = _approve(client, auth_headers, body["id"],
                            body={"provider_capabilities": ["upsert_entities"]})
        assert response.status_code == 400
        assert _enrollment_row(body["id"])["status"] == "pending"

    def test_client_app_approve_empty_capabilities_rejected(self, client,
                                                            auth_headers):
        # An EXPLICIT empty approved set would mint an UNRESTRICTED key
        # (empty capabilities list skips the E3 gate everywhere) — the
        # client_app mint shape is capability-scoped by normative
        # definition (spec §10.2/§10.5); intake already rejects empty and
        # the mint-time check is its mirror.
        response = _enroll(client, name="empty-shrink-app",
                           target_class="client_app",
                           wants={"capabilities": ["mg_api", "sse"]})
        assert response.status_code == 201, response.get_json()
        body = response.get_json()

        response = _approve(client, auth_headers, body["id"],
                            body={"capabilities": []})
        assert response.status_code == 400
        error = response.get_json()["error"]
        assert "at least one capability" in error["message"]
        assert error["details"]["target_class"] == "client_app"
        assert error["details"]["enrollment_id"] == body["id"]

        # the row STAYS pending (re-reviewable), and nothing was minted:
        # no api_keys row, no Agent entity
        assert _enrollment_row(body["id"])["status"] == "pending"
        conn = _app_conn()
        try:
            key_row = conn.execute(
                "SELECT 1 FROM api_keys WHERE name = ?",
                ("enrolled:empty-shrink-app",),
            ).fetchone()
            agent_row = conn.execute(
                "SELECT 1 FROM entity WHERE type = 'Agent' "
                "AND json_extract(data, '$.app_id') = ?",
                ("empty-shrink-app",),
            ).fetchone()
        finally:
            conn.close()
        assert key_row is None
        assert agent_row is None


# ============================================================================
# 6. Platform twin (/auth/enrollments) — forced platform surface
# ============================================================================


class TestPlatformTwin:
    def test_twin_intake_poll_and_legacy_404_on_platform(self, platform_client):
        response = platform_client.post(
            "/auth/enrollments",
            json={
                "provider_name": "twin-app",
                "display_name": "Twin App",
                "device_fingerprint": "fp-twin",
                "target_class": "client_app",
                "wants": {"capabilities": ["mg_api"]},
            },
        )
        assert response.status_code == 201, response.get_json()
        body = response.get_json()
        assert body["claim_token"]  # intake token present
        enrollment_id = body["id"]

        # poll on the twin
        poll = platform_client.get(f"/auth/enrollments/{enrollment_id}")
        assert poll.status_code == 200
        assert poll.get_json()["status"] == "pending"

        # the legacy lane on the platform surface: K2 (2026-12-15) serves
        # the enrollments family there as a key/public subset — the
        # review verbs are auth-gated (401 unauth), never the router 404;
        # a still-blocked /api/v1 family proves the guard is real.
        legacy = platform_client.get("/api/v1/enrollments")
        assert legacy.status_code == 401
        blocked = platform_client.get("/api/v1/transactions")
        assert blocked.status_code == 404

    def test_cookie_review_flow_on_twin(self, platform_client, test_user_app):
        response = platform_client.post(
            "/auth/enrollments",
            json={
                "provider_name": "cookie-app",
                "display_name": "Cookie App",
                "device_fingerprint": "fp-cookie",
                "target_class": "client_app",
                "wants": {"capabilities": ["mg_api", "sse"]},
            },
        )
        assert response.status_code == 201, response.get_json()
        body = response.get_json()
        enrollment_id, token = body["id"], body["claim_token"]

        # login → cookie jar carries the session; CSRF token from the body
        resp = _login(platform_client)
        assert resp.status_code == 200
        csrf = resp.get_json()["csrf_token"]

        # GET review queue with the cookie (no Bearer header at all)
        resp = platform_client.get("/auth/enrollments")
        assert resp.status_code == 200, resp.get_json()
        listing = resp.get_json()
        assert listing["count"] >= 1
        item = next(e for e in listing["enrollments"] if e["id"] == enrollment_id)
        assert item["target_class"] == "client_app"

        # approve with cookie + CSRF header
        resp = platform_client.post(
            f"/auth/enrollments/{enrollment_id}/approve",
            json={},
            headers={"X-MG-CSRF": csrf, "Origin": SAME_ORIGIN},
        )
        assert resp.status_code == 200, resp.get_json()

        # claim → the Agent minted
        claimed = platform_client.post(
            f"/auth/enrollments/{enrollment_id}/claim",
            json={"claim_token": token},
        )
        assert claimed.status_code == 200, claimed.get_json()
        assert claimed.get_json()["agent_id"]
        assert _agent_by_app_id("cookie-app") is not None

    def test_bearer_jwt_review_on_twin(self, platform_client, auth_headers):
        response = platform_client.post(
            "/auth/enrollments",
            json={
                "provider_name": "bearer-twin-app",
                "display_name": "Bearer Twin App",
                "device_fingerprint": "fp-bearer",
                "target_class": "client_app",
                "wants": {"capabilities": ["sse"]},
            },
        )
        assert response.status_code == 201, response.get_json()
        enrollment_id = response.get_json()["id"]

        # the widened review verbs still accept the Bearer JWT on the twin
        resp = platform_client.get("/auth/enrollments", headers=auth_headers)
        assert resp.status_code == 200
        resp = platform_client.post(
            f"/auth/enrollments/{enrollment_id}/reject", headers=auth_headers
        )
        assert resp.status_code == 200

    def test_twin_review_requires_credential(self, platform_client):
        # no cookie, no Bearer → 401 (operator gate holds on the twin)
        resp = platform_client.get("/auth/enrollments")
        assert resp.status_code == 401


# ============================================================================
# 7. Capability gate (client-app vocabulary enforcement)
# ============================================================================


class TestCapabilityGate:
    _MG_QUERY = {"op": "query", "target_type": "fact", "type": "Note"}

    def test_key_with_mg_api_and_sse_calls_mg(self, client, auth_headers):
        claimed = _enroll_approve_claim(
            client, auth_headers, "gate-full-app", ["mg_api", "sse"]
        )
        response = client.post(
            "/mg", json=self._MG_QUERY,
            headers={"X-API-Key": claimed["api_key"]},
        )
        assert response.status_code == 200, response.get_json()

    def test_sse_only_key_403_on_mg(self, client, auth_headers):
        claimed = _enroll_approve_claim(
            client, auth_headers, "gate-sse-app", ["sse"]
        )
        response = client.post(
            "/mg", json=self._MG_QUERY,
            headers={"X-API-Key": claimed["api_key"]},
        )
        assert response.status_code == 403
        error = response.get_json()["error"]
        assert error["details"]["code"] == "capability_denied"
        assert error["details"]["capabilities"] == ["sse"]

    def test_sse_key_opens_events_stream(self, client, auth_headers):
        claimed = _enroll_approve_claim(
            client, auth_headers, "gate-sse-stream-app", ["sse"]
        )
        resp = client.get("/mg/events", headers={"X-API-Key": claimed["api_key"]})
        assert resp.status_code == 200
        # it's a stream: close WITHOUT reading .data (consuming it would
        # block on the keepalive loop)
        resp.close()

    def test_mg_api_only_key_403_on_events(self, client, auth_headers):
        claimed = _enroll_approve_claim(
            client, auth_headers, "gate-mg-events-app", ["mg_api"]
        )
        resp = client.get("/mg/events", headers={"X-API-Key": claimed["api_key"]})
        assert resp.status_code == 403
        assert resp.get_json()["error"]["details"]["code"] == "capability_denied"

    def test_app_drain_only_key_fails_closed(self, client, auth_headers):
        # phase 2 reserves the name; no endpoint maps to it — a key with
        # only app_drain is 403 everywhere (fail-closed, spec §10.2)
        claimed = _enroll_approve_claim(
            client, auth_headers, "gate-drain-app", ["app_drain"]
        )
        response = client.post(
            "/mg", json=self._MG_QUERY,
            headers={"X-API-Key": claimed["api_key"]},
        )
        assert response.status_code == 403
        assert response.get_json()["error"]["details"]["code"] == (
            "capability_denied"
        )


# ============================================================================
# 8. Legacy lane sealing: cookie never consulted off-platform
# ============================================================================


def test_legacy_lane_review_rejects_cookie(flask_app, auth_headers,
                                           test_user_app):
    flask_app.config["PLATFORM_SURFACE"] = False
    client = flask_app.test_client()

    # A valid web-session JWT placed directly in the jar (the login
    # endpoint is not the point here — lane sealing is; the session
    # token shape mirrors test_platform_surface's hand-minted tokens).
    now_ts = isodatetime.now_unix()
    session_jwt = pyjwt.encode(
        {
            "sub": test_user_app["id"],
            "username": test_user_app["username"],
            "is_admin": True,
            "iat": now_ts,
            "exp": now_ts + 30 * _DAY,
            "anchor": now_ts,
            "csrf": "csrf-legacy",
            "typ": "web_session",
        },
        settings.jwt_secret_key,
        algorithm="HS256",
    )
    client.set_cookie("mg_app_session", session_jwt)

    response = _enroll(client, name="seal-app", target_class="client_app",
                       wants={"capabilities": ["mg_api"]})
    assert response.status_code == 201, response.get_json()

    # Cookie on the legacy lane → 401: the cookie is never consulted
    # off-platform (spec §11.4 lane sealing — the widened review verb
    # included).
    response = client.get("/api/v1/enrollments")
    assert response.status_code == 401

    # Bearer JWT → 200 (the legacy credential format still works)
    response = client.get("/api/v1/enrollments", headers=auth_headers)
    assert response.status_code == 200
