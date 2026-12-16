"""Tests for the client-platform surface (Phase 1).

Covers: instance advertisement (spec §8.2), the Host allowlist (§11.3),
the reserved-path router + legacy /console redirect (RFC-019 §11.1),
the BFF web session lane (§11.4, RFC-019 §7), JWT lane sealing, the
session rolling renewal, and platform config (§3.1).

App hosting (/apps/*) is covered separately (its own test file/agent).
Legacy-lane invariance is asserted throughout: every platform guard
must be a no-op off the platform surface.

House rules: no mocks — real Flask test client, real database via the
conftest fixtures, real JWTs signed with the configured secret.
"""

import json as _json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import jwt as pyjwt
import pytest

from api.config import APISettings, settings
from api.middleware.platform import (
    RESERVED_DEFENSIVE,
    SERVED_API_PREFIXES,
    SLUG_RESERVED_NAMES,
    is_platform_request,
    is_served_api_path,
)
from utils import isodatetime

# Test credentials (mirror conftest's test_user_app fixture).
TEST_USERNAME = "testuser"
TEST_PASSWORD = "TestPass123"

# The test client's default base URL is http://localhost, so a
# same-origin Origin header is exactly "http://localhost".
SAME_ORIGIN = "http://localhost"

_DAY = 24 * 60 * 60


@pytest.fixture
def platform_client(flask_app):
    """Test client with the platform surface forced on (config override)."""
    flask_app.config["PLATFORM_SURFACE"] = True
    return flask_app.test_client()


def _login(platform_client, **overrides):
    """Log the fixture user in over the BFF lane; return the response."""
    body = {"username": TEST_USERNAME, "password": TEST_PASSWORD}
    headers = {"Origin": SAME_ORIGIN}
    body.update(overrides.get("body", {}))
    headers.update(overrides.get("headers", {}))
    return platform_client.post("/auth/session", json=body, headers=headers)


def _cookie_value(response, name):
    """Extract a cookie value from a response's Set-Cookie headers."""
    for cookie in response.headers.getlist("Set-Cookie"):
        if cookie.startswith(f"{name}="):
            return cookie.split("=", 1)[1].split(";", 1)[0]
    return None


def _set_session_cookie(client, token):
    """Place a session token in the client's cookie jar (werkzeug 3.x)."""
    client.set_cookie("mg_app_session", token)


# ============================================================================
# Instance advertisement (spec §8.2)
# ============================================================================


def test_health_advertisement(platform_client, client):
    """/-/health returns the exact advertisement shape, unauthenticated
    (spec §8.2). Works on the platform surface and on the legacy lane
    (the route is registered app-wide)."""
    for resp in (platform_client.get("/-/health"), client.get("/-/health")):
        assert resp.status_code == 200
        body = resp.get_json()
        assert set(body.keys()) == {
            "status", "instance_id", "identity_mode", "api_version", "instance_name",
        }
        assert body["status"] == "ok"
        assert isinstance(body["instance_id"], str) and len(body["instance_id"]) > 0
        # Phase 1 implements the identity=none lane; the instance runs
        # with no IdP configured (spec §3.1/§3.2).
        assert body["identity_mode"] == "none"
        assert body["api_version"] == "0.11"
        assert isinstance(body["instance_name"], str) and len(body["instance_name"]) > 0


def test_health_instance_id_stable(platform_client):
    """instance_id is stable within the process (spec §8.1): two
    advertisements report the same id."""
    first = platform_client.get("/-/health").get_json()["instance_id"]
    second = platform_client.get("/-/health").get_json()["instance_id"]
    assert first == second


# ============================================================================
# Host allowlist (spec §11.3)
# ============================================================================


def test_host_allowlist_fail_closed(platform_client):
    """Any Host outside the allowlist fails closed with 403 InvalidHost
    (spec §11.3); loopback and *.memogarden.localhost hosts pass the
    host check (a 401/405 downstream proves the guard let it through)."""
    resp = platform_client.get("/mg", headers={"Host": "evil.example.com"})
    assert resp.status_code == 403
    assert resp.get_json()["error"]["type"] == "InvalidHost"

    # Wildcard subdomain of memogarden.localhost: allowed by host.
    resp = platform_client.get(
        "/mg", headers={"Host": "readly.memogarden.localhost:7400"}
    )
    assert resp.status_code != 403

    # Bare loopback with the platform port: allowed by host.
    resp = platform_client.get("/mg", headers={"Host": "127.0.0.1:7400"})
    assert resp.status_code != 403


# ============================================================================
# Reserved-path router + defensive reservation (RFC-019 §11.1)
# ============================================================================


def test_reserved_paths_pass(platform_client):
    """Served-reserved paths reach their handlers on the platform
    surface; defensively-reserved (unserved) and unreserved paths 404
    (RFC-019 §11.1: 'Any unreserved top-level path → 404')."""
    # /mg is reserved-served: dispatch reaches the auth gate, not the
    # router (401 unauthenticated, NOT 404).
    resp = platform_client.post("/mg", json={})
    assert resp.status_code == 401

    # /auth is reserved-served: the BFF session endpoint exists (401
    # without a session cookie).
    resp = platform_client.get("/auth/session")
    assert resp.status_code == 401

    # /api is defensively reserved (unserved): 404 even though the
    # legacy /api/v1 routes exist app-wide.
    resp = platform_client.get("/api/v1/items/search")
    assert resp.status_code == 404
    assert resp.get_json()["error"]["message"] == "unreserved top-level path"

    # Unreserved top-level paths 404 (legacy-lane routes included).
    for path in ("/grants", "/random"):
        resp = platform_client.get(path)
        assert resp.status_code == 404, path
        assert resp.get_json()["error"]["message"] == "unreserved top-level path"


def test_defensive_reserved(platform_client):
    """Defensively-reserved names are unserved on the platform surface
    (RFC-019 §11.1): they 404 even though legacy-lane handlers exist
    for /settings (console) — reserved for slug-blocking, not serving."""
    for path in ("/settings", "/account", "/help"):
        resp = platform_client.get(path)
        assert resp.status_code == 404, path
        assert resp.get_json()["error"]["message"] == "unreserved top-level path"


# ============================================================================
# Legacy-lane invariance (spec §11 scoping decision)
# ============================================================================


def test_legacy_lane_unaffected(client, auth_headers):
    """Off the platform surface, every platform guard is a no-op: the
    legacy listener keeps its superset, unknown Hosts are accepted, and
    unreserved paths keep Flask's normal routing (spec §11)."""
    # Top-level legacy routes work.
    resp = client.get("/auth/me", headers=auth_headers)
    assert resp.status_code == 200

    # /api/v1/* untouched (exists; auth required → 401, never the
    # router's 404).
    resp = client.get("/api/v1/items/search")
    assert resp.status_code == 401
    assert resp.get_json()["error"]["type"] == "AuthenticationError"

    # Unknown paths: Flask's normal 404, NOT the platform router's.
    resp = client.get("/random-nonsense")
    assert resp.status_code == 404
    body = resp.get_data(as_text=True)
    assert "unreserved top-level path" not in body

    # No host allowlist on the legacy lane.
    resp = client.get("/health", headers={"Host": "evil.example.com"})
    assert resp.status_code == 200

    # Legacy lane: console pages keep working — /console 302s to its
    # own default screen (pre-existing handler behavior, not the
    # migration redirect), and the screen itself renders 200.
    resp = client.get("/console")
    assert resp.status_code == 302
    assert "console/triage" in resp.headers["Location"]
    assert client.get("/console/triage").status_code == 200


# ============================================================================
# Legacy console redirect (RFC-019 §11.1)
# ============================================================================


def test_console_redirect(platform_client):
    """/console/* MUST 302 to /operator/* on the platform surface
    (migration redirect). The legacy-lane counterpart lives in
    test_legacy_lane_unaffected (fixtures share one app, so the two
    lanes are exercised from separate clients/tests)."""
    resp = platform_client.get("/console/triage")
    assert resp.status_code == 302
    assert "/operator/triage" in resp.headers["Location"]

    resp = platform_client.get("/console")
    assert resp.status_code == 302
    assert "/operator" in resp.headers["Location"]

    # Query string preserved by the redirect.
    resp = platform_client.get("/console/triage?x=1")
    assert "x=1" in resp.headers["Location"]


# ============================================================================
# BFF web session (spec §11.4, RFC-019 §7)
# ============================================================================


def test_session_login_logout_cycle(platform_client, test_user_app):
    """Full BFF cycle: password login sets HttpOnly session + CSRF
    cookies (spec §11.4), GET /auth/session introspects, DELETE clears.

    RFC-019 §3.4: the session is minted by password login — the local
    daily lane for the operator principal."""
    resp = _login(platform_client)
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["message"] == "Logged in"
    assert body["user"]["username"] == TEST_USERNAME
    csrf = body["csrf_token"]
    assert isinstance(csrf, str) and len(csrf) > 0

    cookies = resp.headers.getlist("Set-Cookie")
    session_cookie = next(c for c in cookies if c.startswith("mg_app_session="))
    assert "HttpOnly" in session_cookie
    assert any(c.startswith("mg_app_csrf=") for c in cookies)

    # Introspection: the cookie jar carries the session automatically.
    resp = platform_client.get("/auth/session")
    assert resp.status_code == 200
    assert resp.get_json()["user"]["username"] == TEST_USERNAME
    assert resp.get_json()["csrf_token"] == csrf

    # Logout: CSRF-gated unsafe method.
    resp = platform_client.delete(
        "/auth/session",
        headers={"X-MG-CSRF": csrf, "Origin": SAME_ORIGIN},
    )
    assert resp.status_code == 200
    assert resp.get_json()["message"] == "Logged out"

    # Session gone.
    resp = platform_client.get("/auth/session")
    assert resp.status_code == 401


def test_session_enables_mg_with_csrf(platform_client, flask_app, test_user_app):
    """The BFF cookie lane authenticates /mg (with CSRF + same-origin),
    CSRF failures are 403, and without the cookie nothing authenticates
    (spec §11.4). Authentication runs before verb dispatch, so an
    unknown op proves the lane: 400 (dispatch), never 401/403."""
    resp = _login(platform_client)
    csrf = resp.get_json()["csrf_token"]

    authed_headers = {"X-MG-CSRF": csrf, "Origin": SAME_ORIGIN}
    resp = platform_client.post(
        "/mg", json={"op": "__nonexistent__"}, headers=authed_headers
    )
    assert resp.status_code == 400  # authenticated; verb dispatch rejected
    assert resp.get_json()["error"]["message"].startswith("Unsupported operation")

    # Missing CSRF token → 403.
    resp = platform_client.post(
        "/mg", json={"op": "__nonexistent__"}, headers={"Origin": SAME_ORIGIN}
    )
    assert resp.status_code == 403

    # Wrong CSRF token → 403.
    resp = platform_client.post(
        "/mg",
        json={"op": "__nonexistent__"},
        headers={"X-MG-CSRF": "wrong-token", "Origin": SAME_ORIGIN},
    )
    assert resp.status_code == 403

    # No session cookie → 401 (nothing authenticates).
    bare = flask_app.test_client()
    resp = bare.post("/mg", json={"op": "query"})
    assert resp.status_code == 401


def test_session_token_not_usable_as_bearer(platform_client, auth_headers):
    """Lane sealing (spec §11.4): a web session JWT is rejected as a
    Bearer access token, and an API access JWT is rejected as a session
    cookie — the token lanes never blur."""
    resp = _login(platform_client)
    session_jwt = _cookie_value(resp, "mg_app_session")
    assert session_jwt

    # Session token as Bearer → 401 (validate_access_token rejects
    # typ "web_session").
    resp = platform_client.get(
        "/auth/me", headers={"Authorization": f"Bearer {session_jwt}"}
    )
    assert resp.status_code == 401

    # API access token (conftest fixture JWT, no typ → "api" lane) as
    # session cookie → 401 (validate_session requires typ web_session
    # plus the session-only claims).
    access_jwt = auth_headers["Authorization"].split(" ", 1)[1]
    _set_session_cookie(platform_client, access_jwt)
    resp = platform_client.get("/auth/session")
    assert resp.status_code == 401


def test_rolling_renewal(platform_client, test_user_app):
    """Rolling renewal (RFC-019 §7 provisional: 30d rolling / 90d
    absolute): a session with < 15d remaining re-mints a new cookie on
    the next authenticated call; a session past the 90d absolute cap is
    rejected outright (anchor holds regardless of activity)."""
    now_ts = isodatetime.now_unix()

    def _near_expiry_token(anchor_offset_days, exp_offset_days, csrf):
        payload = {
            "sub": test_user_app["id"],
            "username": test_user_app["username"],
            "is_admin": True,
            "iat": now_ts + anchor_offset_days * _DAY,
            "exp": now_ts + exp_offset_days * _DAY,
            "anchor": now_ts + anchor_offset_days * _DAY,
            "csrf": csrf,
            "typ": "web_session",
        }
        return pyjwt.encode(payload, settings.jwt_secret_key, algorithm="HS256")

    # exp in 10d (< 15d rollover threshold), anchor 80d ago (within the
    # 90d cap): valid, and the renewal must fire — the decorators cookie
    # lane flags the re-mint and the after_request hook ships the new
    # cookie. /auth/me rides the decorators lane (unlike /auth/session,
    # which introspects the cookie directly).
    token = _near_expiry_token(-80, 10, "csrf-near-expiry")
    _set_session_cookie(platform_client, token)
    resp = platform_client.get("/auth/me")
    assert resp.status_code == 200
    assert resp.get_json()["username"] == TEST_USERNAME
    renewed = _cookie_value(resp, "mg_app_session")
    assert renewed is not None
    # The renewal preserved the anchor and csrf; only exp moved.
    renewed_claims = pyjwt.decode(
        renewed, settings.jwt_secret_key, algorithms=["HS256"]
    )
    assert renewed_claims["anchor"] == now_ts + (-80 * _DAY)
    assert renewed_claims["csrf"] == "csrf-near-expiry"
    assert renewed_claims["exp"] > now_ts + 29 * _DAY

    # anchor 95d ago, exp still future: past the absolute cap → 401
    # (belt-and-braces validation in validate_session).
    token = _near_expiry_token(-95, 10, "csrf-past-cap")
    _set_session_cookie(platform_client, token)
    resp = platform_client.get("/auth/me")
    assert resp.status_code == 401


# ============================================================================
# Platform config (spec §3.1/§8/§11)
# ============================================================================


def test_identity_mode_env(monkeypatch, tmp_path):
    """identity_mode resolution (spec §3.1): env MEMOGARDEN_IDENTITY_MODE
    takes precedence, TOML absent → "none"; invalid values fail fast at
    settings load with ValueError. K1 (slice spec 2026-12-15): IdP mode
    additionally REQUIRES identity_client_id — a flip without it refuses
    to boot (fail-closed, never 500 per login later)."""
    missing = tmp_path / "missing.toml"
    config = tmp_path / "config.toml"
    config.write_text('[platform]\nidentity_client_id = "cli_test"\n')

    monkeypatch.setenv("MEMOGARDEN_IDENTITY_MODE", "accounts.memogarden.net")
    with pytest.raises(ValueError, match="identity_client_id"):
        APISettings(config_path=missing, verb="run")
    s = APISettings(config_path=config, verb="run")
    assert s.identity_mode == "accounts.memogarden.net"
    assert s.identity_client_id == "cli_test"
    # audiences default to the client id when unset
    assert s.identity_token_audiences == ["cli_test"]

    monkeypatch.setenv("MEMOGARDEN_IDENTITY_MODE", "bogus-mode")
    with pytest.raises(ValueError):
        APISettings(config_path=missing, verb="run")

    monkeypatch.delenv("MEMOGARDEN_IDENTITY_MODE", raising=False)
    s = APISettings(config_path=missing, verb="run")
    assert s.identity_mode == "none"
    assert s.platform_port == 7400


def test_platform_toml_section(tmp_path, monkeypatch):
    """The [platform] TOML section loads: port, hostnames, instance_name,
    apps_dir (spec §3.1/§8/§11); env MEMOGARDEN_APPS_DIR overrides TOML."""
    config = tmp_path / "config.toml"
    config.write_text(
        "[platform]\n"
        'identity_mode = "none"\n'
        "port = 7500\n"
        'hostnames = ["mg.example.org"]\n'
        'instance_name = "garden-one"\n'
        'apps_dir = "/srv/mg-apps"\n',
        encoding="utf-8",
    )
    s = APISettings(config_path=config, verb="run")
    assert s.platform_port == 7500
    assert s.platform_hostnames == ["mg.example.org"]
    assert s.instance_name == "garden-one"
    assert s.apps_dir == "/srv/mg-apps"

    monkeypatch.setenv("MEMOGARDEN_APPS_DIR", "/elsewhere/apps")
    s = APISettings(config_path=config, verb="run")
    assert s.apps_dir == "/elsewhere/apps"


# ============================================================================
# Surface detection (spec §11)
# ============================================================================


def test_platform_surfaces_only_port_scoped(flask_app, monkeypatch):
    """Auto-detection is listener-scoped: SERVER_PORT matching the
    platform port (or a configured platform hostname) marks a request
    as platform; the legacy port does not. The PLATFORM_SURFACE config
    override beats detection (spec §11 scoping)."""
    flask_app.config["PLATFORM_SURFACE"] = None

    with flask_app.test_request_context("/", base_url="http://127.0.0.1:7400/"):
        assert is_platform_request() is True

    with flask_app.test_request_context("/", base_url="http://127.0.0.1:8600/"):
        assert is_platform_request() is False

    # Hostname branch: a configured public hostname marks the request
    # platform regardless of port.
    monkeypatch.setattr(settings, "platform_hostnames", ["readly.ngjunsiang.me"])
    with flask_app.test_request_context(
        "/", base_url="http://readly.ngjunsiang.me/"
    ):
        assert is_platform_request() is True
    monkeypatch.undo()

    # Config override wins over detection.
    flask_app.config["PLATFORM_SURFACE"] = True
    with flask_app.test_request_context("/", base_url="http://127.0.0.1:8600/"):
        assert is_platform_request() is True

    flask_app.config["PLATFORM_SURFACE"] = False
    with flask_app.test_request_context("/", base_url="http://127.0.0.1:7400/"):
        assert is_platform_request() is False


# ============================================================================
# Served /api/v1 prefixes on the platform surface (operator ruling 2026-12-14)
# ============================================================================


def test_served_api_prefixes_pinned():
    """Drift guard: SERVED_API_PREFIXES admits ONLY the artilab gated
    families (operator AUQ 2026-12-14, artilab option A; spec §11.1
    annotation), the K2 enrollments family (slice spec 2026-12-15:
    fresh pairings from anywhere), and the billy reverse-proxy prefix
    (billy 5.2 P1b, impl spec notes/billy-impl-spec.md §WORK P1b).
    Defensive slug blocking of 'api' stays intact."""
    assert SERVED_API_PREFIXES == (
        "/api/v1/artifacts",
        "/api/v1/documents",
        "/api/v1/chains",
        "/api/v1/enrollments",
        "/api/v1/billy",
    )
    assert "api" in RESERVED_DEFENSIVE
    assert "api" in SLUG_RESERVED_NAMES


def test_served_api_push_pattern_pinned():
    """Drift guard: the exact-shape served pattern is ONLY the push
    endpoint — /files (artifact_write) and /run stay fail-closed on the
    platform surface (K2, slice spec 2026-12-15)."""
    assert is_served_api_path("/api/v1/providers/mg-android/push") is True
    assert is_served_api_path("/api/v1/providers/mg-android/files") is False
    assert is_served_api_path("/api/v1/providers/mg-android/run") is False
    assert is_served_api_path("/api/v1/providers") is False
    assert is_served_api_path("/api/v1/providers/mg-android") is False
    assert is_served_api_path("/api/v1/providers/mg-android/push/extra") is False
    assert is_served_api_path("/api/v1/providers/a/b/push") is False
    assert is_served_api_path("/api/v1/enrollments") is True
    assert is_served_api_path("/api/v1/enrollments/xyz/claim") is True
    assert is_served_api_path("/api/v1/enrollments-bogus") is False
    assert is_served_api_path("/api/v1/facts") is False


def test_served_api_artifacts_cookie_auth_and_csrf(
    platform_client, flask_app, test_user_app, auth_headers_apikey
):
    """On the platform surface, /api/v1/artifacts rides the BFF cookie lane
    (zero new auth code): unauth → 401 missing_auth, valid session cookie →
    200, API key still blocked (operator-only), and POST /flag without
    X-MG-CSRF → 403 csrf_failed before the route body runs."""
    # Unauthenticated → 401 missing_auth (never router 404).
    resp = platform_client.get("/api/v1/artifacts")
    assert resp.status_code == 401
    err = resp.get_json()["error"]
    assert err["type"] == "AuthenticationError"
    assert err["details"]["code"] == "missing_auth"

    # API keys remain rejected by the operator-only _authenticate_jwt check.
    resp = platform_client.get("/api/v1/artifacts", headers=auth_headers_apikey)
    assert resp.status_code == 401

    # Valid BFF session cookie → 200.
    login_resp = _login(platform_client)
    assert login_resp.status_code == 200
    csrf = login_resp.get_json()["csrf_token"]

    resp = platform_client.get("/api/v1/artifacts")
    assert resp.status_code == 200
    body = resp.get_json()
    assert isinstance(body["artifacts"], list)
    assert body["total"] == 0

    missing_uuid = "core_00000000-0000-0000-0000-000000000000"

    # CSRF negative: session cookie present, NO X-MG-CSRF header → 403
    # csrf_failed raised in the auth layer before the route body runs
    # (no seeded artifact required).
    resp = platform_client.post(
        f"/api/v1/artifacts/{missing_uuid}/flag",
        json={"reason": "bad ocr"},
        headers={"Origin": SAME_ORIGIN},
    )
    assert resp.status_code == 403
    err = resp.get_json()["error"]
    assert err["type"] == "PermissionDenied"
    assert err["details"]["code"] == "csrf_failed"

    # Wrong CSRF token → 403 csrf_failed.
    resp = platform_client.post(
        f"/api/v1/artifacts/{missing_uuid}/flag",
        json={"reason": "bad ocr"},
        headers={"X-MG-CSRF": "wrong-token", "Origin": SAME_ORIGIN},
    )
    assert resp.status_code == 403
    assert resp.get_json()["error"]["details"]["code"] == "csrf_failed"

    # Valid CSRF token + same-origin → passes auth + CSRF and reaches the
    # handler (ResourceNotFound 404 for missing uuid, not 401/403/router-404).
    resp = platform_client.post(
        f"/api/v1/artifacts/{missing_uuid}/flag",
        json={"reason": "bad ocr"},
        headers={"X-MG-CSRF": csrf, "Origin": SAME_ORIGIN},
    )
    assert resp.status_code == 404
    err = resp.get_json()["error"]
    assert err["type"] == "ResourceNotFound"
    assert err["message"] != "unreserved top-level path"


def test_served_api_documents_and_chains_prefixes(
    platform_client, flask_app, test_user_app
):
    """All three SERVED_API_PREFIXES pass through to Flask routing on the
    platform surface: missing uuids are auth-gated (401 unauth) and reach
    their handler's ResourceNotFound 404 when authenticated — never the
    platform router's 'unreserved top-level path' 404."""
    missing_soil = "soil_00000000-0000-0000-0000-000000000000"
    missing_core = "core_00000000-0000-0000-0000-000000000000"

    bare = flask_app.test_client()
    for path in (
        "/api/v1/documents",
        f"/api/v1/documents/{missing_soil}",
        f"/api/v1/chains/{missing_soil}",
        f"/api/v1/artifacts/{missing_core}/spans",
        f"/api/v1/artifacts/{missing_core}/file",
    ):
        resp = bare.get(path)
        assert resp.status_code == 401, path
        assert resp.get_json()["error"]["details"]["code"] == "missing_auth", path

    assert _login(platform_client).status_code == 200

    # /api/v1/documents list → 200.
    resp = platform_client.get("/api/v1/documents")
    assert resp.status_code == 200
    assert isinstance(resp.get_json()["documents"], list)

    # /api/v1/documents/<missing> → handler ResourceNotFound (not router 404).
    resp = platform_client.get(f"/api/v1/documents/{missing_soil}")
    assert resp.status_code == 404
    err = resp.get_json()["error"]
    assert err["type"] == "ResourceNotFound"
    assert err["message"] == "Document not found"

    # /api/v1/chains/<missing> → handler ResourceNotFound (not router 404).
    resp = platform_client.get(f"/api/v1/chains/{missing_soil}")
    assert resp.status_code == 404
    err = resp.get_json()["error"]
    assert err["type"] == "ResourceNotFound"
    assert err["message"] != "unreserved top-level path"

    # /api/v1/artifacts/<missing>/spans & /file → handler ResourceNotFound.
    for path in (
        f"/api/v1/artifacts/{missing_core}/spans",
        f"/api/v1/artifacts/{missing_core}/file",
    ):
        resp = platform_client.get(path)
        assert resp.status_code == 404, path
        assert resp.get_json()["error"]["type"] == "ResourceNotFound", path


def test_unadmitted_api_paths_remain_404_on_platform(
    platform_client, test_user_app
):
    """Everything under /api outside SERVED_API_PREFIXES keeps the defensive
    404 'unreserved top-level path' on the platform surface (both unauth and
    with a valid session cookie), including sibling-name prefix boundaries."""
    blocked_paths = (
        "/api",
        "/api/other",
        "/api/v1/transactions",
        "/api/v1/recurrences",
        "/api/v1/providers",
        "/api/v1/runs",
        "/api/v1/operator/triage",
        "/api/v1/artifacts-evil",
        "/api/v1/documents2",
        "/api/v1/chains_extra",
    )

    for path in blocked_paths:
        resp = platform_client.get(path)
        assert resp.status_code == 404, path
        err = resp.get_json()["error"]
        assert err["type"] == "NotFound", path
        assert err["message"] == "unreserved top-level path", path

    # Even with an authenticated session cookie, the guard rejects before auth.
    assert _login(platform_client).status_code == 200
    for path in blocked_paths:
        resp = platform_client.get(path)
        assert resp.status_code == 404, path
        assert resp.get_json()["error"]["message"] == "unreserved top-level path", path


def test_served_api_surface_isolation_port_and_host(
    flask_app, test_user_app, auth_headers, monkeypatch
):
    """End-to-end surface detection (PLATFORM_SURFACE=None, SERVER_PORT and
    platform_hostnames): platform listener (:7400 and configured public host)
    serves SERVED_API_PREFIXES over the BFF cookie lane and 404s other /api;
    legacy listener (:8600) is byte-compatible — never consults the session
    cookie, keeps Bearer JWT working, and keeps /api/v1/transactions live."""
    flask_app.config["PLATFORM_SURFACE"] = None

    platform_url = "http://127.0.0.1:7400"
    legacy_url = "http://127.0.0.1:8600"

    # Mint a real BFF session on the platform port.
    plat = flask_app.test_client()
    login_resp = plat.post(
        "/auth/session",
        base_url=platform_url,
        json={"username": TEST_USERNAME, "password": TEST_PASSWORD},
        headers={"Origin": platform_url},
    )
    assert login_resp.status_code == 200
    session_jwt = _cookie_value(login_resp, "mg_app_session")
    assert session_jwt

    # Platform port (:7400): cookie auth works on /api/v1/artifacts, CSRF
    # still gates POST /flag, and /api/v1/transactions stays defensive-404.
    assert plat.get("/api/v1/artifacts", base_url=platform_url).status_code == 200
    csrf_resp = plat.post(
        "/api/v1/artifacts/core_00000000-0000-0000-0000-000000000000/flag",
        base_url=platform_url,
        json={"reason": "check csrf"},
        headers={"Origin": platform_url},
    )
    assert csrf_resp.status_code == 403
    assert csrf_resp.get_json()["error"]["details"]["code"] == "csrf_failed"

    tx_plat = plat.get("/api/v1/transactions", base_url=platform_url)
    assert tx_plat.status_code == 404
    assert tx_plat.get_json()["error"]["message"] == "unreserved top-level path"

    # Platform public Host header (webapp-over-tunnel mode): same behavior.
    monkeypatch.setattr(settings, "platform_hostnames", ["garden.example.test"])
    host_client = flask_app.test_client()
    host_client.set_cookie("mg_app_session", session_jwt, domain="garden.example.test")
    assert (
        host_client.get(
            "/api/v1/artifacts", base_url="http://garden.example.test"
        ).status_code
        == 200
    )
    tx_host = host_client.get(
        "/api/v1/transactions", base_url="http://garden.example.test"
    )
    assert tx_host.status_code == 404
    assert tx_host.get_json()["error"]["message"] == "unreserved top-level path"
    monkeypatch.undo()

    # Legacy port (:8600): byte-compatible — unauth → 401, session cookie is
    # NOT consulted (still 401), Bearer JWT still works (200), and legacy
    # /api/v1/transactions stays reachable (not router-404).
    legacy = flask_app.test_client()
    unauth = legacy.get("/api/v1/artifacts", base_url=legacy_url)
    assert unauth.status_code == 401
    assert unauth.get_json()["error"]["details"]["code"] == "missing_auth"

    legacy.set_cookie("mg_app_session", session_jwt, domain="127.0.0.1")
    cookie_on_legacy = legacy.get("/api/v1/artifacts", base_url=legacy_url)
    assert cookie_on_legacy.status_code == 401
    assert cookie_on_legacy.get_json()["error"]["details"]["code"] == "missing_auth"

    jwt_on_legacy = legacy.get(
        "/api/v1/artifacts", base_url=legacy_url, headers=auth_headers
    )
    assert jwt_on_legacy.status_code == 200

    tx_legacy_unauth = legacy.get("/api/v1/transactions", base_url=legacy_url)
    assert tx_legacy_unauth.status_code == 401
    tx_legacy_jwt = legacy.get(
        "/api/v1/transactions", base_url=legacy_url, headers=auth_headers
    )
    assert tx_legacy_jwt.status_code == 200


# ============================================================================
# K2: the phone's public API subset on the platform surface (slice spec
# 2026-12-15): POST /api/v1/providers/<name>/push (key-gated, provider_push)
# + the /api/v1/enrollments family (public intake/status/claim; JWT-gated
# list/approve/reject). Legacy :8600 semantics unchanged — the SAME handlers
# answer on both surfaces.
#
# These tests use REAL surface detection (PLATFORM_SURFACE=None): the
# legacy client rides base_url 127.0.0.1:8600, the platform client the
# mg.ngjunsiang.me public hostname — the same mechanism the tunnel requests
# take. (The PLATFORM_SURFACE=True force is app-global, so a forced app
# cannot host both lanes in one test.)
# ============================================================================

_MG_HOST = "mg.ngjunsiang.me"
_PLATFORM_URL = f"http://{_MG_HOST}"
_LEGACY_URL = "http://127.0.0.1:8600"


@pytest.fixture
def k2_clients(flask_app, monkeypatch):
    """(legacy_client, platform_client) via hostname/port surface
    detection: settings.platform_hostnames pinned to the K2 public
    hostname, PLATFORM_SURFACE detection reset to auto."""
    flask_app.config["PLATFORM_SURFACE"] = None
    monkeypatch.setattr(settings, "platform_hostnames", [_MG_HOST])
    return flask_app.test_client(), flask_app.test_client()


def _register_push_provider(client, auth_headers_bearer, name="mg-k2"):
    """Register the push provider on the LEGACY lane (registration is not
    part of the served subset); the fixtures share one app DB, so the
    platform surface sees it."""
    payload = {
        "name": name,
        "transport": "push",
        "description": "k2 platform subset test provider",
    }
    response = client.post("/api/v1/providers", json=payload,
                           headers=auth_headers_bearer, base_url=_LEGACY_URL)
    assert response.status_code == 201, response.get_json()
    return response.get_json()


def _mint_restricted_key(client, auth_headers_bearer, capabilities):
    """Mint a restricted key on the LEGACY lane (the api-keys surface is
    legacy-only)."""
    response = client.post("/api-keys/", json={
        "name": "k2-phone-lane", "capabilities": list(capabilities),
    }, headers=auth_headers_bearer, base_url=_LEGACY_URL)
    assert response.status_code == 201, response.get_json()
    return {"X-API-Key": response.get_json()["key"],
            "Content-Type": "application/json"}


def _push_event():
    return {"type": "Message", "data": {"text": "k2 platform subset push"}}


def test_k2_push_reachable_and_auth_semantics(
    k2_clients, test_user_app, auth_headers
):
    """POST /api/v1/providers/<name>/push passes the router on the platform
    surface with EXACTLY the legacy auth semantics: unauth → 401, restricted
    key without provider_push → 403 capability_denied, restricted key with
    provider_push and an unrestricted key reach the handler (404 unknown
    provider), Bearer JWT reaches the handler."""
    legacy, platform = k2_clients
    # Unauthenticated → the v1 auth gate (never the router 404).
    resp = platform.post("/api/v1/providers/x/push", json={"events": []},
                         base_url=_PLATFORM_URL)
    assert resp.status_code == 401
    err = resp.get_json()["error"]
    assert err["type"] == "AuthenticationError"
    assert err["details"]["code"] == "missing_auth"

    # Restricted key WITHOUT provider_push → capability gate (proves router
    # pass-through reached the auth layer + E3 check).
    no_push_key = _mint_restricted_key(legacy, auth_headers, ["mg_api"])
    resp = platform.post("/api/v1/providers/x/push",
                         json={"events": []}, headers=no_push_key,
                         base_url=_PLATFORM_URL)
    assert resp.status_code == 403
    err = resp.get_json()["error"]
    assert err["type"] == "PermissionDenied"
    assert err["details"]["code"] == "capability_denied"

    # Restricted key WITH provider_push reaches the handler: unknown
    # provider → handler ResourceNotFound 404 (not the router 404).
    push_key = _mint_restricted_key(legacy, auth_headers, ["provider_push"])
    resp = platform.post("/api/v1/providers/never-registered/push",
                         json={"events": [_push_event()]}, headers=push_key,
                         base_url=_PLATFORM_URL)
    assert resp.status_code == 404
    err = resp.get_json()["error"]
    assert err["type"] == "ResourceNotFound"

    # Unrestricted key + Bearer JWT also reach the handler (unknown provider
    # 404 — auth passed).
    unrestricted = _mint_restricted_key(legacy, auth_headers, [])
    resp = platform.post("/api/v1/providers/never-registered/push",
                         json={"events": [_push_event()]},
                         headers=unrestricted, base_url=_PLATFORM_URL)
    assert resp.status_code == 404
    resp = platform.post("/api/v1/providers/never-registered/push",
                         json={"events": [_push_event()]},
                         headers=auth_headers, base_url=_PLATFORM_URL)
    assert resp.status_code == 404


def test_k2_push_happy_path_on_platform(
    k2_clients, test_user_app, auth_headers
):
    """Full push arc on the platform surface with a provider_push key: the
    SAME handler as the legacy surface (RFC-018 phone lane, at-least-once
    delivery, triggered_by_key attribution)."""
    legacy, platform = k2_clients
    _register_push_provider(legacy, auth_headers, name="mg-k2")
    push_key = _mint_restricted_key(legacy, auth_headers, ["provider_push"])
    resp = platform.post("/api/v1/providers/mg-k2/push",
                         json={"events": [_push_event()]}, headers=push_key,
                         base_url=_PLATFORM_URL)
    assert resp.status_code == 200, resp.get_json()
    body = resp.get_json()
    assert body["status"] == "success"
    assert body["detail"]["facts_inserted"] == 1
    assert body["facts"][0]["deduped"] is False

    # Wrong method → Flask 405 on BOTH surfaces (methods are
    # Flask-routing-owned; the router never 404s an admitted path).
    assert platform.get("/api/v1/providers/mg-k2/push",
                        base_url=_PLATFORM_URL).status_code == 405
    assert legacy.get("/api/v1/providers/mg-k2/push",
                      base_url=_LEGACY_URL).status_code == 405


def test_k2_enrollments_family_on_platform(k2_clients, test_user_app, auth_headers):
    """/api/v1/enrollments + its family pass the router on the platform
    surface: intake public-by-design (validation 400 on {}, 201 happy path),
    status/claim reachable (404 unknown id), review verbs JWT-gated (401
    unauth, 200 with Bearer)."""
    legacy, platform = k2_clients
    # Intake: empty body → handler validation error (NOT router 404).
    resp = platform.post("/api/v1/enrollments", json={}, base_url=_PLATFORM_URL)
    assert resp.status_code == 400
    assert resp.get_json()["error"]["type"] == "ValidationError"

    # Intake happy path: 201 with a claim token.
    resp = platform.post("/api/v1/enrollments", json={
        "provider_name": "k2-phone",
        "display_name": "K2 platform phone",
    }, base_url=_PLATFORM_URL)
    assert resp.status_code == 201, resp.get_json()
    manifest = resp.get_json()
    enrollment_id = manifest["id"]
    claim_token = manifest["claim_token"]

    # Status poll: public.
    resp = platform.get(f"/api/v1/enrollments/{enrollment_id}",
                        base_url=_PLATFORM_URL)
    assert resp.status_code == 200
    assert resp.get_json()["status"] == "pending"

    # Unknown id → handler ResourceNotFound.
    missing = "00000000-0000-0000-0000-000000000000"
    resp = platform.get(f"/api/v1/enrollments/{missing}", base_url=_PLATFORM_URL)
    assert resp.status_code == 404
    assert resp.get_json()["error"]["type"] == "ResourceNotFound"

    # Review verbs: JWT-gated — unauth → 401.
    resp = platform.get("/api/v1/enrollments", base_url=_PLATFORM_URL)
    assert resp.status_code == 401
    resp = platform.post(f"/api/v1/enrollments/{enrollment_id}/approve",
                         json={}, base_url=_PLATFORM_URL)
    assert resp.status_code == 401
    resp = platform.post(f"/api/v1/enrollments/{enrollment_id}/reject",
                         base_url=_PLATFORM_URL)
    assert resp.status_code == 401

    # CSRF-lane ruling (K2 record): the family rides key/public lanes —
    # enforce_session_csrf applies ONLY to BFF-cookie-authenticated unsafe
    # requests. A cookie-lane approve without X-MG-CSRF → 403 csrf_failed;
    # X-API-Key/Bearer lanes never consult cookies → no CSRF.
    login_resp = platform.post(
        "/auth/session", base_url=_PLATFORM_URL,
        json={"username": TEST_USERNAME, "password": TEST_PASSWORD},
        headers={"Origin": _PLATFORM_URL},
    )
    assert login_resp.status_code == 200
    resp = platform.post(f"/api/v1/enrollments/{enrollment_id}/approve",
                         json={}, base_url=_PLATFORM_URL)
    assert resp.status_code == 403
    err = resp.get_json()["error"]
    assert err["type"] == "PermissionDenied"
    assert err["details"]["code"] == "csrf_failed"

    # With Bearer JWT: list 200; approve 200 ({} = approve as-requested).
    resp = platform.get("/api/v1/enrollments", headers=auth_headers,
                        base_url=_PLATFORM_URL)
    assert resp.status_code == 200
    resp = platform.post(f"/api/v1/enrollments/{enrollment_id}/approve",
                         json={}, headers=auth_headers, base_url=_PLATFORM_URL)
    assert resp.status_code == 200, resp.get_json()

    # Claim (public, single-show) completes the pairing from the platform
    # surface.
    resp = platform.post(f"/api/v1/enrollments/{enrollment_id}/claim",
                         json={"claim_token": claim_token},
                         base_url=_PLATFORM_URL)
    assert resp.status_code == 200, resp.get_json()
    assert resp.get_json()["provider_name"] == "k2-phone"


def test_k2_fail_closed_paths_remain_router_404(
    k2_clients, test_user_app, auth_headers
):
    """Everything OUTSIDE the K2 subset stays fail-closed on the platform
    surface — authenticated or not: /files and /run (sibling push-provider
    lanes), the bare providers prefix, and unrelated /api/v1 families."""
    legacy, platform = k2_clients
    blocked = (
        "/api/v1/providers/mg-k2/files",
        "/api/v1/providers/mg-k2/run",
        "/api/v1/providers",
        "/api/v1/providers/mg-k2",
        "/api/v1/providers/mg-k2/push/extra",
        "/api/v1/facts",
        "/api/v1/transactions",
    )
    for path in blocked:
        resp = platform.get(path, base_url=_PLATFORM_URL)
        assert resp.status_code == 404, path
        assert resp.get_json()["error"]["message"] == "unreserved top-level path", path

    # POST variant of the same fail-closed set (the methods the phone or a
    # provider would actually use), authenticated.
    for path in (
        "/api/v1/providers/mg-k2/files",
        "/api/v1/providers/mg-k2/run",
        "/api/v1/facts",
    ):
        resp = platform.post(path, json={}, headers=auth_headers,
                             base_url=_PLATFORM_URL)
        assert resp.status_code == 404, path
        assert resp.get_json()["error"]["message"] == "unreserved top-level path", path

    # Host allowlist still gates FIRST on the platform surface: a request
    # arriving on the platform PORT with a forged Host 403s even on an
    # admitted path (the rebinding defense — §11.3; a forged Host on the
    # tunnel hostname instead fails surface detection and rides the legacy
    # lane, which is its own pre-existing posture).
    resp = platform.post(
        "/api/v1/providers/x/push", json={"events": []},
        headers={"Host": "evil.example.com"}, base_url="http://127.0.0.1:7400",
    )
    assert resp.status_code == 403
    assert resp.get_json()["error"]["type"] == "InvalidHost"

    # And the same blocked paths on the legacy lane were ALWAYS served
    # (files/run reach handlers; unknown provider → handler 404) — the
    # legacy superset is untouched.
    resp = legacy.post("/api/v1/providers/never-registered/files",
                       headers=auth_headers, base_url=_LEGACY_URL)
    assert resp.status_code == 404
    assert resp.get_json()["error"]["type"] == "ResourceNotFound"
    resp = legacy.get("/api/v1/transactions", headers=auth_headers,
                      base_url=_LEGACY_URL)
    assert resp.status_code == 200


def test_k2_legacy_lane_byte_identical(k2_clients, test_user_app, auth_headers):
    """The legacy surface keeps its existing superset: push + enrollments
    were ALREADY reachable there and keep the same auth semantics; nothing
    about the K2 router extension touches the legacy lane."""
    legacy, platform = k2_clients
    # Push: legacy lane already required auth (v1 before_request) — 401
    # unauth, handler 404 unknown provider with JWT.
    resp = legacy.post("/api/v1/providers/x/push", json={"events": []},
                       base_url=_LEGACY_URL)
    assert resp.status_code == 401
    resp = legacy.post("/api/v1/providers/never-registered/push",
                       json={"events": [_push_event()]}, headers=auth_headers,
                       base_url=_LEGACY_URL)
    assert resp.status_code == 404
    assert resp.get_json()["error"]["type"] == "ResourceNotFound"

    # Enrollments: intake 201, review JWT-gated (unchanged behavior).
    resp = legacy.post("/api/v1/enrollments", json={
        "provider_name": "legacy-k2",
        "display_name": "legacy lane K2",
    }, base_url=_LEGACY_URL)
    assert resp.status_code == 201
    resp = legacy.get("/api/v1/enrollments", base_url=_LEGACY_URL)
    assert resp.status_code == 401


# ============================================================================
# Launcher home page at GET / (operator ruling 2026-12-16,
# provisional(2026-12-16)): the callback's default post-login landing —
# hosted apps from the SAME registry /apps/<slug>/ serves from, plus the
# sign-in state. Platform surface only; the legacy root keeps its
# RFC-015 redirect byte-identically.
# ============================================================================


@pytest.fixture
def hosted_apps(tmp_path, monkeypatch):
    """Two real installed apps (manifests + web dirs) in a temp apps_dir;
    the hosting registry cache is reset around the test."""
    from api import apps as apps_module

    root = tmp_path / "apps"
    for slug, name in (("readly", "Readly"), ("artilab", "Artilab")):
        app_dir = root / slug
        (app_dir / "web").mkdir(parents=True)
        (app_dir / "memogarden.app.yaml").write_text(
            f"slug: {slug}\nname: {name}\nversion: \"1.0.0\"\n"
            "modes: [webapp]\n"
            "grants:\n  request:\n    grants: []\n    capabilities: []\n"
            "entry:\n  webapp: web\n",
            encoding="utf-8",
        )
    monkeypatch.setattr(settings, "apps_dir", str(root))
    apps_module.reset_registry_cache()
    yield root
    apps_module.reset_registry_cache()


def test_launcher_unauth(platform_client, hosted_apps):
    """Unauthenticated launcher: 200 HTML with the Sign-in link to
    /auth/login and every hosted app linked at /apps/<slug>/ (labeled by
    its manifest name) — the router passes "/" (no unreserved-path 404)."""
    resp = platform_client.get("/")
    assert resp.status_code == 200
    assert resp.mimetype == "text/html"
    body = resp.get_data(as_text=True)
    assert 'href="/auth/login">Sign in</a>' in body
    assert 'href="/apps/readly/">' in body and "Readly" in body
    assert 'href="/apps/artilab/">' in body and "Artilab" in body
    assert "Signed in as" not in body


def test_launcher_signed_in(platform_client, hosted_apps, test_user_app):
    """With a valid BFF session the launcher shows the signed-in indicator
    (username from the cookie claims) instead of the Sign-in link."""
    assert _login(platform_client).status_code == 200
    resp = platform_client.get("/")
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    assert f"Signed in as <strong>{TEST_USERNAME}</strong>" in body
    assert "/auth/login" not in body
    assert 'href="/apps/readly/">' in body


def test_launcher_empty_apps_dir(platform_client, tmp_path, monkeypatch):
    """No installed apps → the launcher renders an explicit empty note (and
    never 500s on a missing/unreadable apps root)."""
    from api import apps as apps_module

    missing = tmp_path / "no-apps-here"
    monkeypatch.setattr(settings, "apps_dir", str(missing))
    apps_module.reset_registry_cache()
    resp = platform_client.get("/")
    assert resp.status_code == 200
    assert "No apps installed" in resp.get_data(as_text=True)
    apps_module.reset_registry_cache()


def test_launcher_legacy_root_untouched(client):
    """Legacy surface: GET / keeps its RFC-015 behavior byte-identically —
    the 302 to /console (the launcher branch never engages off the
    platform surface)."""
    resp = client.get("/")
    assert resp.status_code == 302
    assert resp.headers["Location"].startswith("/console")


def test_launcher_hostname_detected_surface(k2_clients):
    """Real surface detection (hostname branch): GET / on the configured
    public hostname serves the launcher; on the legacy port it stays the
    console redirect."""
    legacy, platform = k2_clients
    resp = platform.get("/", base_url=_PLATFORM_URL)
    assert resp.status_code == 200
    assert "MemoGarden" in resp.get_data(as_text=True)
    resp = legacy.get("/", base_url=_LEGACY_URL)
    assert resp.status_code == 302
    assert resp.headers["Location"].startswith("/console")


# ============================================================================
# Billy reverse proxy (billy 5.2 webapp migration P1b — impl spec
# notes/billy-impl-spec.md §WORK P1b): "/api/v1/billy" rides
# SERVED_API_PREFIXES (the artilab option-A mechanism, commit ac67add);
# api/billy_proxy.py owns exactly three routes gated by the BFF cookie
# lane, forwarding to billy's backend over stdlib http.client. The stub
# backend below binds 127.0.0.1:0 (ephemeral) and is closed in teardown
# — never the live :7430; proxy key files live in tmp_path — never the
# real agents.d custody file.
# ============================================================================

_BILLY_STUB_KEY = "billy-stub-proxy-key-0123456789abcdef"

# How long the stub holds the /events stream open after writing its one
# small frame (well under the ~2s ceiling for a sleep-based test).
_EVENTS_HOLD_S = 0.6


class _StubBillyHandler(BaseHTTPRequestHandler):
    """Loopback stub of billy's backend route map (serve.ts:127-215):
    POST /cmd, GET /health, GET /events. Records every request for
    header/body assertions. HTTP/1.1: /cmd and /health answer with an
    explicit Content-Length; /events deliberately reproduces billy's
    real SSE shape — one small close-delimited burst, connection held
    open (see _stream_events)."""

    protocol_version = "HTTP/1.1"

    def _record(self, body: bytes = b"") -> None:
        self.server.requests.append({
            "method": self.command,
            "path": self.path,
            "body": body,
            "headers": {k.lower(): v for k, v in self.headers.items()},
        })

    def _reply(self, status: int, content_type: str, payload: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length)
        self._record(body)
        # A NON-200 status proves the proxy preserves the upstream status
        # verbatim; the response body is the request body verbatim
        # (pass-through fidelity in both directions).
        self._reply(201, "application/json", body)

    def do_GET(self):
        self._record()
        if self.path.startswith("/events"):
            self._stream_events()
        else:
            self._reply(200, "application/json", b'{"status": "ok", "backend": "stub"}')

    def _stream_events(self):
        """Real billy /events shape (the live-found P1b bug, reproduced):
        ONE small frame (< 8 KiB) with NO Content-Length — the stream is
        close-delimited and the connection is then HELD OPEN for
        _EVENTS_HOLD_S before closing. A proxy that reads with
        HTTPResponse.read(n) blocks until n bytes or EOF and cannot
        deliver the frame while the stream is open; read1 must."""
        frame = b'retry: 3000\n\nevent: changed\ndata: {"backend": "stub"}\n\n'
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        self.wfile.write(frame)
        self.wfile.flush()
        time.sleep(_EVENTS_HOLD_S)  # hold the stream open past first byte
        self.server.events_closed.set()  # closed BEFORE the socket closes
        self.close_connection = True  # close-delimited body ends at EOF

    def log_message(self, format, *args):  # noqa: A002 — stdlib signature
        pass  # keep the stub silent on stderr


@pytest.fixture
def billy_stub():
    """A live loopback stub of billy's backend on an ephemeral port,
    closed in teardown (shell discipline: never bind the live :7430)."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), _StubBillyHandler)
    server.requests = []
    server.events_closed = threading.Event()  # set BEFORE the socket closes
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)


@pytest.fixture
def billy_proxy(billy_stub, monkeypatch, tmp_path):
    """Proxy env wiring for tests: BILLY_PROXY_TARGET at the stub, the
    proxy key file at a 0600 tmp file (never the real custody lane).
    Returns the stub server (its .requests list carries the forwarded
    requests the proxy made)."""
    monkeypatch.setenv(
        "BILLY_PROXY_TARGET", f"http://127.0.0.1:{billy_stub.server_port}"
    )
    key_file = tmp_path / "billy-proxy.env"
    key_file.write_text(
        f"BILLY_PROXY_KEY={_BILLY_STUB_KEY}\n", encoding="utf-8"
    )
    key_file.chmod(0o600)
    monkeypatch.setenv("BILLY_PROXY_KEY_FILE", str(key_file))
    return billy_stub


def _closed_loopback_port() -> int:
    """A port that is (near-certainly) closed: bind ephemeral, release."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def test_billy_prefix_admitted_cookie_lane_only(platform_client, test_user_app):
    """The prefix passes the reserved-path router (a request under
    /api/v1/billy reaches the blueprint's auth gate, never the router
    404) and the gate is the BFF COOKIE lane only: no cookie → 401
    missing_auth, and API-key / Bearer JWT credentials are rejected too
    — the proxy lane exists for the hosted webapp, not CLI/console
    clients."""
    # Prefix admission (is_served_api_path boundaries).
    assert is_served_api_path("/api/v1/billy") is True
    assert is_served_api_path("/api/v1/billy/cmd") is True
    assert is_served_api_path("/api/v1/billy/events") is True
    assert is_served_api_path("/api/v1/billy-evil") is False
    assert is_served_api_path("/api/v1/billy2/health") is False

    # No cookie → the blueprint gate's 401 missing_auth (NOT the router's
    # 'unreserved top-level path' 404 — the prefix was admitted).
    resp = platform_client.get("/api/v1/billy/health")
    assert resp.status_code == 401
    err = resp.get_json()["error"]
    assert err["type"] == "AuthenticationError"
    assert err["details"]["code"] == "missing_auth"

    # POST /cmd unauthenticated → same gate (never a router 404).
    resp = platform_client.post("/api/v1/billy/cmd", json={"op": "inventory"})
    assert resp.status_code == 401
    assert resp.get_json()["error"]["details"]["code"] == "missing_auth"

    # API key lane → rejected (cookie lane only, zero new auth code).
    resp = platform_client.post(
        "/api/v1/billy/cmd", json={"op": "inventory"},
        headers={"X-API-Key": "any-key"},
    )
    assert resp.status_code == 401


def test_billy_cmd_pass_through_fidelity(
    platform_client, billy_proxy, test_user_app
):
    """POST /api/v1/billy/cmd passes the BFF gate and forwards verbatim
    to the stub backend: method and sub-path (/api/v1/billy/cmd → /cmd),
    JSON body byte-identical upstream, upstream status (201) and body
    preserved verbatim downstream, and X-Billy-Proxy-Key attached from
    the custody file."""
    assert _login(platform_client).status_code == 200
    csrf = platform_client.get("/auth/session").get_json()["csrf_token"]

    sent = {"op": "inventory", "args": {"cursor": "1700000000|abc", "limit": 50}}
    sent_body = _json.dumps(sent).encode()
    resp = platform_client.post(
        "/api/v1/billy/cmd", data=sent_body,
        headers={"X-MG-CSRF": csrf, "Origin": SAME_ORIGIN,
                 "Content-Type": "application/json"},
    )

    # Upstream status + body verbatim (the stub echoes 201 + the request
    # bytes back — no re-serialization anywhere in the proxy).
    assert resp.status_code == 201
    assert resp.data == sent_body
    assert resp.headers["Content-Type"].startswith("application/json")

    # What the stub received: method, sub-path, body, forwarded headers.
    assert len(billy_proxy.requests) == 1
    seen = billy_proxy.requests[0]
    assert seen["method"] == "POST"
    assert seen["path"] == "/cmd"
    assert seen["body"] == sent_body
    assert seen["headers"]["content-type"] == "application/json"
    assert seen["headers"]["x-billy-proxy-key"] == _BILLY_STUB_KEY


def test_billy_health_pass_through(platform_client, billy_proxy, test_user_app):
    """GET /api/v1/billy/health passes through to the backend's /health
    with the query string preserved and the proxy key attached (cookie
    lane needs no CSRF on safe methods)."""
    assert _login(platform_client).status_code == 200

    resp = platform_client.get("/api/v1/billy/health?probe=1")
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["status"] == "ok"
    assert body["backend"] == "stub"

    assert len(billy_proxy.requests) == 1
    seen = billy_proxy.requests[0]
    assert seen["method"] == "GET"
    assert seen["path"] == "/health?probe=1"
    assert seen["headers"]["x-billy-proxy-key"] == _BILLY_STUB_KEY


def test_billy_events_streaming(platform_client, billy_proxy, test_user_app):
    """GET /api/v1/billy/events streams the upstream SSE response BEFORE
    the upstream closes — the live-found P1b regression (impl-spec
    follow-up): billy's /events writes one small connect burst (< 8 KiB,
    no Content-Length) and then holds the stream open, so the proxy must
    deliver the frame while the upstream is still open. The stub
    reproduces that shape exactly; the old ``read(_SSE_READ_CHUNK)`` is
    BufferedReader.read — it blocks until a full 8 KiB or EOF and the
    client saw nothing until the upstream went away. read1 returns the
    available bytes at once. Also pins the pass-through surface:
    text/event-stream content type + upstream status, chunk-by-chunk via
    stream_with_context/direct_passthrough (the test consumes the raw
    app iterator — direct passthrough never buffers)."""
    assert _login(platform_client).status_code == 200

    resp = platform_client.get("/api/v1/billy/events")
    assert resp.status_code == 200
    assert resp.headers["Content-Type"].startswith("text/event-stream")
    assert resp.headers["Cache-Control"] == "no-cache"

    # Direct passthrough: consume the raw iterator (get_data would raise).
    # Read chunks until the data frame arrives, then check WHEN it
    # arrived: the stub must still be holding the stream open.
    chunks = iter(resp.response)
    received = b""
    for chunk in chunks:
        received += chunk
        if b'data: {"backend": "stub"}' in received:
            break
    assert not billy_proxy.events_closed.is_set(), (
        "first SSE chunk arrived only after the upstream closed — the "
        "proxy is waiting for a full read chunk instead of streaming "
        "with read1"
    )

    # The stream then runs to the stub's close (close-delimited body);
    # EOF is observable only after the stub's close, which happens after
    # events_closed is set — so a set flag here proves the hold really
    # elapsed (the test is not vacuous).
    body = received + b"".join(chunks)
    assert billy_proxy.events_closed.is_set()
    assert b"retry: 3000" in body
    assert b"event: changed" in body

    assert len(billy_proxy.requests) == 1
    assert billy_proxy.requests[0]["path"] == "/events"


def test_billy_csrf_negative(platform_client, billy_proxy, test_user_app):
    """CSRF negative on the one unsafe proxied method: a session cookie
    without X-MG-CSRF (or with a wrong token) → 403 csrf_failed raised
    in the auth layer BEFORE the route body runs — nothing reaches the
    backend."""
    assert _login(platform_client).status_code == 200

    for csrf_header in (None, {"X-MG-CSRF": "wrong-token"}):
        headers = {"Origin": SAME_ORIGIN}
        headers.update(csrf_header or {})
        resp = platform_client.post(
            "/api/v1/billy/cmd", json={"op": "tx.add"}, headers=headers
        )
        assert resp.status_code == 403
        err = resp.get_json()["error"]
        assert err["type"] == "PermissionDenied"
        assert err["details"]["code"] == "csrf_failed"

    # The backend never saw a request: the gate stopped both.
    assert billy_proxy.requests == []


def test_billy_backend_down_502(platform_client, monkeypatch, test_user_app):
    """Backend connection failure → 502 with the pinned JSON error body
    (the client's outbox pause semantics treat it like a network error).
    BILLY_PROXY_TARGET pointed at a closed loopback port; both the GET
    and the POST lanes fail identically, after auth."""
    monkeypatch.setenv(
        "BILLY_PROXY_TARGET", f"http://127.0.0.1:{_closed_loopback_port()}"
    )
    monkeypatch.setenv("BILLY_PROXY_KEY_FILE", "/nonexistent/billy-proxy.env")

    assert _login(platform_client).status_code == 200
    csrf = platform_client.get("/auth/session").get_json()["csrf_token"]

    expected = {
        "ok": False,
        "error": "billy backend unreachable",
        "code": "billy_backend_unreachable",
    }

    resp = platform_client.get("/api/v1/billy/health")
    assert resp.status_code == 502
    assert resp.get_json() == expected

    resp = platform_client.post(
        "/api/v1/billy/cmd", json={"op": "inventory"},
        headers={"X-MG-CSRF": csrf, "Origin": SAME_ORIGIN},
    )
    assert resp.status_code == 502
    assert resp.get_json() == expected


def test_billy_key_file_absent_header_not_attached(
    platform_client, billy_proxy, monkeypatch, tmp_path, test_user_app
):
    """Key custody fail-open contract (impl spec P1b: enforcement off by
    design): an absent/unreadable key file → the proxy STILL forwards
    (pass-through unaffected) but X-Billy-Proxy-Key is NOT attached, and
    nothing about the key material is ever surfaced."""
    monkeypatch.setenv(
        "BILLY_PROXY_KEY_FILE", str(tmp_path / "absent-billy-proxy.env")
    )
    assert _login(platform_client).status_code == 200
    csrf = platform_client.get("/auth/session").get_json()["csrf_token"]

    sent_body = b'{"op": "inventory"}'
    resp = platform_client.post(
        "/api/v1/billy/cmd", data=sent_body,
        headers={"X-MG-CSRF": csrf, "Origin": SAME_ORIGIN,
                 "Content-Type": "application/json"},
    )
    assert resp.status_code == 201  # forwarding unaffected
    assert resp.data == sent_body

    seen = billy_proxy.requests[0]
    assert "x-billy-proxy-key" not in seen["headers"]


def test_billy_fail_closed_subpaths_and_methods(
    platform_client, billy_proxy, test_user_app
):
    """The blueprint owns EXACTLY three routes (fail-closed): anything
    else under the admitted prefix hits Flask's natural 404 (not the
    router's JSON shape, and not the backend), sibling-name prefixes
    stay router-404, and wrong methods are Flask 405 (methods are
    Flask-routing-owned, never a router 404)."""
    assert _login(platform_client).status_code == 200
    csrf = platform_client.get("/auth/session").get_json()["csrf_token"]

    # Unowned sub-path: admitted by the router, then Flask's natural 404.
    resp = platform_client.get("/api/v1/billy/anything-else")
    assert resp.status_code == 404
    assert "unreserved top-level path" not in resp.get_data(as_text=True)
    assert billy_proxy.requests == []

    # Sibling-name boundary: never admitted by the prefix.
    resp = platform_client.get("/api/v1/billy-evil")
    assert resp.status_code == 404
    assert resp.get_json()["error"]["message"] == "unreserved top-level path"

    # Wrong methods → 405 (the routes exist; the method does not). The
    # POST probes carry valid CSRF: the blueprint gate runs before
    # Flask's routing 405, so an unsafe method must clear CSRF to reach it.
    assert platform_client.get("/api/v1/billy/cmd").status_code == 405
    assert platform_client.post(
        "/api/v1/billy/health",
        headers={"X-MG-CSRF": csrf, "Origin": SAME_ORIGIN},
    ).status_code == 405
    assert platform_client.post(
        "/api/v1/billy/events",
        headers={"X-MG-CSRF": csrf, "Origin": SAME_ORIGIN},
    ).status_code == 405


def test_billy_proxy_platform_surface_only(
    k2_clients, test_user_app, auth_headers, monkeypatch
):
    """Real surface detection: the proxy lane answers on the platform
    hostname (cookie lane) and is sealed off the legacy listener — the
    cookie is never consulted there and the gate fails closed 401 even
    for a Bearer JWT (the legacy superset does not grow)."""
    legacy, platform = k2_clients
    # Keep the proxy OFF the live backend: point it at a closed loopback
    # port (never :7430) and a nonexistent key file for this test.
    monkeypatch.setenv(
        "BILLY_PROXY_TARGET", f"http://127.0.0.1:{_closed_loopback_port()}"
    )
    monkeypatch.setenv("BILLY_PROXY_KEY_FILE", "/nonexistent/billy-proxy.env")

    login_resp = platform.post(
        "/auth/session", base_url=_PLATFORM_URL,
        json={"username": TEST_USERNAME, "password": TEST_PASSWORD},
        headers={"Origin": _PLATFORM_URL},
    )
    assert login_resp.status_code == 200

    # Platform hostname + cookie → the gate passes (502 backend-down
    # proves the request went THROUGH the gate to the proxy).
    resp = platform.get("/api/v1/billy/health", base_url=_PLATFORM_URL)
    assert resp.status_code == 502
    assert resp.get_json()["code"] == "billy_backend_unreachable"

    # Legacy listener: cookie NOT consulted, Bearer NOT accepted — 401
    # with a credential presented (the lane does not apply off-platform).
    resp = legacy.get("/api/v1/billy/health", base_url=_LEGACY_URL)
    assert resp.status_code == 401
    assert resp.get_json()["error"]["details"]["code"] == "missing_auth"
    resp = legacy.get(
        "/api/v1/billy/health", headers=auth_headers, base_url=_LEGACY_URL
    )
    assert resp.status_code == 401
    assert resp.get_json()["error"]["details"]["code"] == "missing_auth"
