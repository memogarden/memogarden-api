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

import jwt as pyjwt
import pytest

from api.config import APISettings, settings
from api.middleware.platform import (
    RESERVED_DEFENSIVE,
    SERVED_API_PREFIXES,
    SLUG_RESERVED_NAMES,
    is_platform_request,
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
    settings load with ValueError."""
    missing = tmp_path / "missing.toml"

    monkeypatch.setenv("MEMOGARDEN_IDENTITY_MODE", "accounts.memogarden.net")
    s = APISettings(config_path=missing, verb="run")
    assert s.identity_mode == "accounts.memogarden.net"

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
    """Drift guard: SERVED_API_PREFIXES admits ONLY artilab's three gated
    /api/v1 families (operator AUQ 2026-12-14, artilab option A; spec §11.1
    annotation). Defensive slug blocking of 'api' stays intact."""
    assert SERVED_API_PREFIXES == (
        "/api/v1/artifacts",
        "/api/v1/documents",
        "/api/v1/chains",
    )
    assert "api" in RESERVED_DEFENSIVE
    assert "api" in SLUG_RESERVED_NAMES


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
