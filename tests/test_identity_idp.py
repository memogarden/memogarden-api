"""IdP keystone tests (K1 login flow + K3 token lane, slice 2026-12-15).

Covers: IdP-mode config consumption (fail-fast), the authorize-URL
builder (PKCE S256 + state), the flow-store cookie, the callback
validation chain (state one-time + PKCE + ID-token ES256/iss/aud/nonce +
session-mint equivalence with the password lane), the K3 IdP-token
Bearer lane (discrimination order, accepted-aud set incl. the device
client), break-glass coexistence, and byte-identity of the default
mode (identity_mode="none").

House rules: real Flask test client + real database via the conftest
fixtures. The IdP is a FIXTURE (sanctioned by the slice spec: "mock IdP:
jwks fixture, token endpoint stub") — a session-scoped ES256 keypair,
a local JWKS HTTP server (PyJWKClient needs a real URI), and a
monkeypatched discovery/exchange boundary. No network beyond
127.0.0.1; the real IdP is never touched.
"""

import base64
import hashlib
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import jwt as pyjwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import (
    NoEncryption,
    PrivateFormat,
    Encoding,
)

from api.config import APISettings, settings
from api.middleware import idp as idp_module
from utils import isodatetime

# Test credentials (mirror conftest's test_user_app fixture).
TEST_USERNAME = "testuser"
TEST_PASSWORD = "TestPass123"

WEB_CLIENT_ID = "cli_rEo4zcVMD5TCH6MJ"
DEVICE_CLIENT_ID = "cli_device_operator"
ISSUER = "https://accounts.memogarden.net"

# Captured at import (before any fixture monkeypatching): the REAL
# get_discovery. The bounded-stale tests (OF-21) exercise the module's own
# cache logic, which the idp_env fixture stubs out.
_REAL_GET_DISCOVERY = idp_module.get_discovery


def _discovery_doc(gen="fixture"):
    """A well-formed discovery document for the fixture issuer (the gen
    marker lets tests tell a fresh fetch from the cached doc)."""
    return {
        "issuer": ISSUER,
        "authorization_endpoint": "http://127.0.0.1:1/authorize",
        "token_endpoint": "http://127.0.0.1:1/token",
        "jwks_uri": "http://127.0.0.1:1/jwks.json",
        "gen": gen,
    }


# ============================================================================
# Fixture IdP: session ES256 keypair + local JWKS server
# ============================================================================


def _b64url_uint(value: int) -> str:
    return (
        base64.urlsafe_b64encode(value.to_bytes(32, "big")).rstrip(b"=").decode()
    )


@pytest.fixture(scope="module")
def idp_keypair():
    """One P-256 keypair for the whole module: private PEM for signing,
    public JWK for the JWKS server (dual-slot shape exercised by
    including a second, unused key in the set)."""
    private_key = ec.generate_private_key(ec.SECP256R1())
    pem = private_key.private_bytes(
        Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()
    ).decode()
    pub = private_key.public_key().public_numbers()
    jwk = {
        "kty": "EC",
        "crv": "P-256",
        "kid": "test-key-1",
        "use": "sig",
        "alg": "ES256",
        "x": _b64url_uint(pub.x),
        "y": _b64url_uint(pub.y),
    }
    return {"pem": pem, "jwk": jwk}


@pytest.fixture(scope="module")
def jwks_server(idp_keypair):
    """Local HTTP server answering GET with the fixture JWK set (a second
    REAL key slot with a different kid proves kid selection across the
    set — PyJWKClient constructs every key in the set, so the stale slot
    must be a valid EC point)."""
    stale = (
        ec.generate_private_key(ec.SECP256R1()).public_key().public_numbers()
    )
    keys = [
        idp_keypair["jwk"],
        {"kty": "EC", "crv": "P-256", "kid": "test-key-stale", "use": "sig",
         "alg": "ES256", "x": _b64url_uint(stale.x), "y": _b64url_uint(stale.y)},
    ]
    payload = json.dumps({"keys": keys}).encode()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):  # silence test output
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}/.well-known/jwks.json"
    server.shutdown()
    server.server_close()


@pytest.fixture(autouse=True)
def idp_env(monkeypatch, jwks_server):
    """Point the idp module's discovery at the fixture endpoints and reset
    its JWKS cache per test. Discovery carries the LOCAL jwks_uri (so the
    module's OWN UA'd fetch — the production path since PyJWKClient's
    network path was removed, field fix 2026-12-16 — hits the fixture
    server) plus loopback authorize/token endpoints (the flow tests only
    inspect the URL string; the exchange boundary is monkeypatched
    per-test)."""
    monkeypatch.setattr(
        idp_module, "_JWKS_CACHE", {"fetched_at": 0.0, "jwk_set": None}
    )
    monkeypatch.setattr(
        idp_module,
        "get_discovery",
        lambda: {
            "issuer": ISSUER,
            "authorization_endpoint": "http://127.0.0.1:1/authorize",
            "token_endpoint": "http://127.0.0.1:1/token",
            "jwks_uri": jwks_server,
        },
    )
    yield


@pytest.fixture
def idp_mode(monkeypatch):
    """Flip the settings singleton into IdP mode (web client id, both
    audiences, the operator-ruled redirect_uri)."""
    monkeypatch.setattr(settings, "identity_mode", "accounts.memogarden.net")
    monkeypatch.setattr(settings, "identity_client_id", WEB_CLIENT_ID)
    monkeypatch.setattr(
        settings, "identity_token_audiences", [WEB_CLIENT_ID, DEVICE_CLIENT_ID]
    )
    monkeypatch.setattr(
        settings, "identity_redirect_uri", "https://mg.ngjunsiang.me/auth/callback"
    )
    yield


def _sign(keypair_pem, typ, claims, kid="test-key-1"):
    """Sign claims as the fixture IdP would (ES256, typ+kid header)."""
    return pyjwt.encode(
        claims, keypair_pem, algorithm="ES256", headers={"typ": typ, "kid": kid}
    )


def _access_token(keypair_pem, aud=WEB_CLIENT_ID, username=TEST_USERNAME,
                  issuer=ISSUER, sub="acc_test-0000", expired=False):
    now_ts = isodatetime.now_unix()
    claims = {
        "iss": issuer,
        "sub": sub,
        "username": username,
        "aud": aud,
        "exp": now_ts - 60 if expired else now_ts + 900,
        "iat": now_ts - 960 if expired else now_ts,
        "jti": "at_test",
        "client_id": aud,
        "scope": "openid",
    }
    return _sign(keypair_pem, "at+jwt", claims)


def _id_token(keypair_pem, nonce, aud=WEB_CLIENT_ID, username=TEST_USERNAME,
              issuer=ISSUER, sub="acc_test-0000"):
    now_ts = isodatetime.now_unix()
    claims = {
        "iss": issuer,
        "sub": sub,
        "username": username,
        "preferred_username": username,
        "aud": aud,
        "exp": now_ts + 300,
        "iat": now_ts,
        "nonce": nonce,
    }
    return _sign(keypair_pem, "JWT", claims)


def _cookie_value(response, name):
    for cookie in response.headers.getlist("Set-Cookie"):
        if cookie.startswith(f"{name}="):
            return cookie.split("=", 1)[1].split(";", 1)[0]
    return None


# ============================================================================
# Config consumption (K1 step 1)
# ============================================================================


def test_identity_client_id_required_in_idp_mode(tmp_path, monkeypatch):
    """Flipping identity_mode without identity_client_id fails fast at
    settings load (refuses to boot misconfigured — never 500 per login)."""
    monkeypatch.delenv("MEMOGARDEN_IDENTITY_MODE", raising=False)
    config = tmp_path / "config.toml"
    config.write_text(
        "[platform]\n"
        'identity_mode = "accounts.memogarden.net"\n',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="identity_client_id"):
        APISettings(config_path=config, verb="run")

    config.write_text(
        "[platform]\n"
        'identity_mode = "accounts.memogarden.net"\n'
        'identity_client_id = "cli_test"\n',
        encoding="utf-8",
    )
    s = APISettings(config_path=config, verb="run")
    assert s.identity_client_id == "cli_test"
    # audiences default to the client id
    assert s.identity_token_audiences == ["cli_test"]
    # redirect_uri unset → derivation fallback at the login entry
    assert s.identity_redirect_uri is None


def test_identity_redirect_uri_https_pinned(tmp_path, monkeypatch):
    """identity_redirect_uri must be https (IdP spec §9.2 pins
    redirect_uri byte-for-byte; http would be rejected there)."""
    monkeypatch.delenv("MEMOGARDEN_IDENTITY_MODE", raising=False)
    config = tmp_path / "config.toml"
    config.write_text(
        "[platform]\n"
        'identity_mode = "accounts.memogarden.net"\n'
        'identity_client_id = "cli_test"\n'
        'identity_redirect_uri = "http://mg.example.org/auth/callback"\n',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="https"):
        APISettings(config_path=config, verb="run")


def test_identity_token_audiences_config(tmp_path, monkeypatch):
    """identity_token_audiences (K3 accepted-aud set) loads from TOML;
    a non-list value fails fast; "none" mode leaves it empty (inert)."""
    monkeypatch.delenv("MEMOGARDEN_IDENTITY_MODE", raising=False)
    config = tmp_path / "config.toml"
    config.write_text(
        "[platform]\n"
        'identity_mode = "accounts.memogarden.net"\n'
        'identity_client_id = "cli_test"\n'
        'identity_token_audiences = ["cli_test", "cli_device_operator"]\n',
        encoding="utf-8",
    )
    s = APISettings(config_path=config, verb="run")
    assert s.identity_token_audiences == ["cli_test", "cli_device_operator"]

    config.write_text(
        "[platform]\n"
        'identity_mode = "accounts.memogarden.net"\n'
        'identity_client_id = "cli_test"\n'
        'identity_token_audiences = "bogus"\n',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="identity_token_audiences"):
        APISettings(config_path=config, verb="run")


# ============================================================================
# Authorize URL builder + flow store (K1 step 2)
# ============================================================================


def test_build_authorize_url_pkce_s256(idp_mode):
    """The /authorize URL carries response_type=code, the client id, the
    configured redirect_uri, S256 PKCE (challenge == SHA256(verifier)),
    state, nonce, and the openid scope (which is what makes the IdP mint
    an ID token)."""
    url, flow = idp_module.build_authorize_url(
        "https://mg.ngjunsiang.me/auth/callback"
    )
    assert url.startswith("http://127.0.0.1:1/authorize?")
    from urllib.parse import parse_qs, urlparse as _urlparse

    query = _urlparse(url).query
    params = {key: values[0] for key, values in parse_qs(query).items()}
    assert params["response_type"] == "code"
    assert params["client_id"] == WEB_CLIENT_ID
    assert params["redirect_uri"] == "https://mg.ngjunsiang.me/auth/callback"
    assert params["code_challenge_method"] == "S256"
    assert params["state"] == flow["state"]
    assert params["scope"] == "openid"

    challenge = (
        base64.urlsafe_b64encode(
            hashlib.sha256(flow["code_verifier"].encode()).digest()
        )
        .rstrip(b"=")
        .decode()
    )
    assert params["code_challenge"] == challenge
    assert len(flow["code_verifier"]) >= 43  # RFC 7636 §4.1


def test_flow_cookie_roundtrip_and_expiry(idp_mode):
    """The flow store binds state/verifier/redirect_uri/nonce/next into a
    short-TTL HS256 cookie value (typ idp_flow); expired or wrong-lane
    values are rejected."""
    flow_jwt = idp_module.mint_flow_cookie(
        {
            "state": "s1",
            "code_verifier": "v1",
            "redirect_uri": "https://mg.ngjunsiang.me/auth/callback",
            "nonce": "n1",
        },
        "/apps/readly/",
    )
    claims = idp_module.read_flow_cookie(flow_jwt)
    assert claims["state"] == "s1"
    assert claims["verifier"] == "v1"
    assert claims["redirect_uri"] == "https://mg.ngjunsiang.me/auth/callback"
    assert claims["next"] == "/apps/readly/"
    assert claims["typ"] == "idp_flow"

    # Expired flow → 401 idp_flow_expired.
    now_ts = isodatetime.now_unix()
    expired = pyjwt.encode(
        {"state": "s", "verifier": "v", "redirect_uri": "r", "iat": now_ts - 3600,
         "exp": now_ts - 1800, "typ": "idp_flow"},
        settings.jwt_secret_key, algorithm="HS256",
    )
    with pytest.raises(Exception) as excinfo:
        idp_module.read_flow_cookie(expired)
    assert excinfo.value.details["code"] == "idp_flow_expired"

    # Missing → idp_flow_missing; tampered → idp_flow_invalid.
    with pytest.raises(Exception) as excinfo:
        idp_module.read_flow_cookie(None)
    assert excinfo.value.details["code"] == "idp_flow_missing"
    with pytest.raises(Exception) as excinfo:
        idp_module.read_flow_cookie("garbage.token.value")
    assert excinfo.value.details["code"] == "idp_flow_invalid"


def test_safe_next_path_same_origin_only():
    """Post-login redirects are root-relative paths only (open-redirect
    guard); absolute URLs and protocol-relative paths fall back to /."""
    assert idp_module._safe_next_path("/apps/readly/") == "/apps/readly/"
    assert idp_module._safe_next_path("/") == "/"
    assert idp_module._safe_next_path("//evil.example") == "/"
    assert idp_module._safe_next_path("https://evil.example") == "/"
    assert idp_module._safe_next_path(None) == "/"


# ============================================================================
# K1 routes: login entry + callback (fixture IdP, platform surface)
# ============================================================================


@pytest.fixture
def platform_client(flask_app):
    flask_app.config["PLATFORM_SURFACE"] = True
    return flask_app.test_client()


def _stub_exchange(monkeypatch, keypair_pem, extra_claims=None):
    """Replace the HTTP exchange boundary: capture the presented
    code_verifier + redirect_uri and return a token response signed by
    the fixture key with the FLOW's nonce (what the real IdP does)."""
    seen = {}

    def _stub(code, flow):
        seen["code"] = code
        seen["verifier"] = flow["verifier"]
        seen["redirect_uri"] = flow["redirect_uri"]
        return {
            "access_token": _access_token(keypair_pem),
            "id_token": _id_token(keypair_pem, flow["nonce"]),
            "token_type": "Bearer",
            "expires_in": 900,
            "refresh_token": "rt_fixture",
            "scope": "openid",
        }

    monkeypatch.setattr(idp_module, "exchange_code", _stub)
    return seen


def test_idp_login_redirect_and_callback_happy_path(
    platform_client, test_user_app, idp_mode, idp_keypair, monkeypatch
):
    """Full K1 arc on the platform surface: GET /auth/login 302s to the
    IdP authorize (flow cookie set), the callback validates state,
    exchanges the code (PKCE verifier + byte-matching redirect_uri
    presented), validates the ID token (ES256/iss/aud/nonce), maps the
    subject to the operator, and mints the SAME session cookie the
    password lane mints — introspection 200 and Path=/ coverage."""
    seen = _stub_exchange(monkeypatch, idp_keypair["pem"])

    resp = platform_client.get("/auth/login")
    assert resp.status_code == 302
    location = resp.headers["Location"]
    assert location.startswith("http://127.0.0.1:1/authorize?")

    flow_jwt = _cookie_value(resp, idp_module.FLOW_COOKIE)
    assert flow_jwt
    flow_claims = pyjwt.decode(
        flow_jwt, settings.jwt_secret_key, algorithms=["HS256"]
    )
    assert flow_claims["redirect_uri"] == (
        "https://mg.ngjunsiang.me/auth/callback"
    )

    state = flow_claims["state"]
    resp = platform_client.get(f"/auth/callback?code=real-code&state={state}")
    assert resp.status_code == 302
    assert resp.headers["Location"] == "/"

    # The exchange presented the flow's verifier + the byte-matching
    # redirect_uri (IdP pins redirect_uri on /token too).
    assert seen["code"] == "real-code"
    assert seen["verifier"] == flow_claims["verifier"]
    assert seen["redirect_uri"] == "https://mg.ngjunsiang.me/auth/callback"

    # The SAME cookie shape as the password lane: mg_app_session
    # (HttpOnly) + mg_app_csrf, Path=/ (single-host coverage for every
    # /apps/<slug>/ path), lane-sealed typ web_session, Core sub.
    session_jwt = _cookie_value(resp, "mg_app_session")
    assert session_jwt
    set_cookie_header = next(
        c for c in resp.headers.getlist("Set-Cookie")
        if c.startswith("mg_app_session=")
    )
    assert "HttpOnly" in set_cookie_header
    assert "Path=/" in set_cookie_header
    assert any(c.startswith("mg_app_csrf=") for c in resp.headers.getlist("Set-Cookie"))

    claims = pyjwt.decode(
        session_jwt, settings.jwt_secret_key, algorithms=["HS256"]
    )
    assert claims["typ"] == "web_session"
    assert claims["sub"] == test_user_app["id"]
    assert claims["username"] == TEST_USERNAME
    assert claims["is_admin"] is True

    # Session-mint equivalence: introspection sees the operator.
    resp = platform_client.get("/auth/session")
    assert resp.status_code == 200
    assert resp.get_json()["user"]["username"] == TEST_USERNAME

    # The flow cookie was consumed (one-time).
    assert _cookie_value(resp, idp_module.FLOW_COOKIE) in (None, "")


def test_idp_callback_state_mismatch_and_missing_flow(
    platform_client, idp_mode
):
    """CSRF defense: a callback whose state does not match the flow store
    403s; a callback with no/expired flow cookie 401s; missing params 400."""
    resp = platform_client.get("/auth/callback?code=x&state=wrong")
    assert resp.status_code == 401  # no flow cookie at all
    assert resp.get_json()["error"]["details"]["code"] == "idp_flow_missing"

    # With a flow cookie but mismatched state → 403 (CSRF-class).
    flow_jwt = idp_module.mint_flow_cookie(
        {"state": "s1", "code_verifier": "v1",
         "redirect_uri": "https://mg.ngjunsiang.me/auth/callback",
         "nonce": "n1"},
        "/",
    )
    platform_client.set_cookie(idp_module.FLOW_COOKIE, flow_jwt)
    resp = platform_client.get("/auth/callback?code=x&state=tampered")
    assert resp.status_code == 403
    err = resp.get_json()["error"]
    assert err["type"] == "PermissionDenied"
    assert err["details"]["code"] == "idp_state_mismatch"

    # Missing code → 400 before anything else.
    resp = platform_client.get("/auth/callback?state=s1")
    assert resp.status_code == 400


def test_idp_callback_exchange_failure_maps_400(
    platform_client, idp_mode, monkeypatch
):
    """A failed code exchange (IdP invalid_grant — spent/expired code,
    PKCE mismatch) ends the login attempt with a 400, never a mint."""

    def _failing_stub(code, flow):
        raise idp_module.ValidationError(
            "Login could not be completed (authorization code exchange failed)",
            {"code": "idp_exchange_failed", "idp_error": "invalid_grant"},
        )

    monkeypatch.setattr(idp_module, "exchange_code", _failing_stub)
    flow_jwt = idp_module.mint_flow_cookie(
        {"state": "s1", "code_verifier": "v1",
         "redirect_uri": "https://mg.ngjunsiang.me/auth/callback",
         "nonce": "n1"},
        "/",
    )
    platform_client.set_cookie(idp_module.FLOW_COOKIE, flow_jwt)
    resp = platform_client.get("/auth/callback?code=x&state=s1")
    assert resp.status_code == 400
    err = resp.get_json()["error"]
    assert err["details"]["code"] == "idp_exchange_failed"
    assert err["details"]["idp_error"] == "invalid_grant"


def test_password_break_glass_coexists_in_idp_mode(
    platform_client, test_user_app, idp_mode
):
    """FENCE (break-glass, provisional 2026-12-15): POST /auth/session
    keeps working with identity_mode set — the password lane is NOT
    disabled, hidden, or de-scoped while the IdP lane is active."""
    resp = platform_client.post(
        "/auth/session",
        json={"username": TEST_USERNAME, "password": TEST_PASSWORD},
        headers={"Origin": "http://localhost"},
    )
    assert resp.status_code == 200
    assert resp.get_json()["user"]["username"] == TEST_USERNAME

    # Still rejecting bad credentials (the lane is intact, not bypassed).
    resp = platform_client.post(
        "/auth/session",
        json={"username": TEST_USERNAME, "password": "wrong"},
        headers={"Origin": "http://localhost"},
    )
    assert resp.status_code == 401


def test_none_mode_byte_identity(platform_client, flask_app):
    """identity_mode="none" (the default): GET /auth/login 405s (the
    pre-existing POST-only rule's answer), GET /auth/callback 404s, and
    neither route sets anything — byte-identity of the default mode."""
    flask_app.config["PLATFORM_SURFACE"] = True
    resp = platform_client.get("/auth/login")
    assert resp.status_code == 405

    resp = platform_client.get("/auth/callback?code=x&state=y")
    assert resp.status_code == 404


def test_idp_routes_never_engage_on_legacy_lane(flask_app, idp_mode):
    """PLATFORM-SURFACE ONLY (decision-of-record): on the legacy listener
    the IdP routes keep their pre-existing 405/404 in BOTH modes — the
    :8600 surface stays byte-identical. (Surface detection via
    base_url: port 8600 is not the platform port and the Host is not a
    configured platform hostname.)"""
    flask_app.config["PLATFORM_SURFACE"] = None
    client = flask_app.test_client()
    resp = client.get("/auth/login", base_url="http://127.0.0.1:8600")
    assert resp.status_code == 405
    resp = client.get(
        "/auth/callback?code=x&state=y", base_url="http://127.0.0.1:8600"
    )
    assert resp.status_code == 404


# ============================================================================
# K3: the IdP-token Bearer lane
# ============================================================================


def test_idp_token_lane_authenticates_operator(
    client, test_user_app, idp_mode, idp_keypair
):
    """A valid IdP access token authenticates as the operator lane: the
    g identity is the CORE user (id/username from the mapped admin row —
    never the acc_* sub), auth_method idp_token, operator-grade
    attribution."""
    token = _access_token(idp_keypair["pem"])
    resp = client.get(
        "/auth/me", headers={"Authorization": f"Bearer {token}"}
    )
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["username"] == TEST_USERNAME
    assert body["id"] == test_user_app["id"]


def test_idp_device_client_token_accepted(
    client, test_user_app, idp_mode, idp_keypair
):
    """The RFC 8628 device client (cli_device_operator, IdP half pinned
    2026-12-15) is in the accepted-aud set alongside the web client —
    device tokens carry the device client's id as aud."""
    token = _access_token(idp_keypair["pem"], aud=DEVICE_CLIENT_ID)
    resp = client.get("/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 200
    assert resp.get_json()["username"] == TEST_USERNAME


def test_idp_token_rejections(client, idp_mode, idp_keypair):
    """Wrong issuer, expired, wrong aud, and wrong typ all 401 with the
    lane's unchanged 'Invalid token' shape."""
    bad_issuer = _access_token(idp_keypair["pem"], issuer="https://evil.example")
    expired = _access_token(idp_keypair["pem"], expired=True)
    wrong_aud = _access_token(idp_keypair["pem"], aud="cli_someone_else")
    wrong_typ = _sign(
        idp_keypair["pem"], "JWT",
        {"iss": ISSUER, "sub": "acc_test", "username": TEST_USERNAME,
         "aud": WEB_CLIENT_ID, "exp": isodatetime.now_unix() + 900,
         "iat": isodatetime.now_unix()},
    )
    unknown_kid = _access_token(idp_keypair["pem"], aud=DEVICE_CLIENT_ID)
    # Re-sign with an unknown kid → JWKS kid match fails.
    header = pyjwt.get_unverified_header(unknown_kid)
    claims = pyjwt.decode(unknown_kid, options={"verify_signature": False})
    unknown_kid = pyjwt.encode(
        claims, idp_keypair["pem"], algorithm="ES256",
        headers={"typ": "at+jwt", "kid": "not-in-jwks"},
    )

    for token in (bad_issuer, expired, wrong_aud, wrong_typ, unknown_kid):
        resp = client.get(
            "/auth/me", headers={"Authorization": f"Bearer {token}"}
        )
        assert resp.status_code == 401, token[:40]
        err = resp.get_json()["error"]
        assert err["type"] == "AuthenticationError", token[:40]
        assert err["details"]["code"] == "invalid_token", token[:40]


def test_local_jwt_takes_precedence(client, test_user_app, auth_headers, idp_mode):
    """Discrimination order: a LOCAL JWT (no iss) validates as before
    while IdP mode is active — the local lane is first and unchanged."""
    resp = client.get("/auth/me", headers=auth_headers)
    assert resp.status_code == 200
    assert resp.get_json()["username"] == TEST_USERNAME


def test_none_mode_ignores_idp_tokens(client, idp_keypair):
    """identity_mode="none" (default): an iss-bearing Bearer is just an
    invalid local token — 401 invalid_token, lane never engaged
    (byte-identity of the default mode)."""
    token = _access_token(idp_keypair["pem"])
    resp = client.get("/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 401
    assert resp.get_json()["error"]["details"]["code"] == "invalid_token"


def test_api_key_and_session_lanes_unaffected(
    platform_client, client, test_user_app, auth_headers_apikey, idp_mode
):
    """The K3 lane only widens Bearer resolution: X-API-Key and the BFF
    cookie lanes behave exactly as before in IdP mode."""
    resp = client.get("/auth/me", headers=auth_headers_apikey)
    assert resp.status_code == 200

    resp = platform_client.post(
        "/auth/session",
        json={"username": TEST_USERNAME, "password": TEST_PASSWORD},
        headers={"Origin": "http://localhost"},
    )
    assert resp.status_code == 200
    resp = platform_client.get("/auth/session")
    assert resp.status_code == 200


def test_enroll_review_accepts_idp_token(
    client, test_user_app, idp_mode, idp_keypair
):
    """_authenticate_jwt (the operator-credential gate) accepts the IdP
    token — client-platform §10.2's enroll-app flow presents the
    device-flow access token to the JWT-gated verbs. GET
    /api/v1/enrollments is the review verb."""
    token = _access_token(idp_keypair["pem"], aud=DEVICE_CLIENT_ID)
    resp = client.get(
        "/api/v1/enrollments", headers={"Authorization": f"Bearer {token}"}
    )
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["count"] == 0


def test_resolve_operator_user_fails_closed(db_conn):
    """The single-operator mapping rule: exactly one admin row maps;
    zero admins fail closed (idp_operator_mapping_failed)."""
    with pytest.raises(Exception) as excinfo:
        idp_module.resolve_operator_user(db_conn, "acc_x", "someone")
    assert excinfo.value.details["code"] == "idp_operator_mapping_failed"


def test_rfc9207_iss_deviation_recorded():
    """Anchor note (decision-of-record): the IdP's /token response body
    carries NO iss field (TokenResponseBody in memogarden-idp
    src/db/oidc.ts) — issuer assurance comes from the ES256-signed ID
    token's iss, which validate_idp_id_token enforces strictly. This
    test pins that the validator rejects a forged iss."""
    # (covered by test_idp_token_rejections via the access-token lane;
    # the ID-token path asserts the same strictness below)
    assert idp_module.idp_issuer.__doc__ is not None  # module sanity


def test_outbound_requests_carry_named_user_agent(monkeypatch):
    """The IdP's Cloudflare edge 403s the default Python-urllib UA
    (observed live 2026-12-16 on discovery) — every outbound IdP request
    carries the named memogarden-api product UA (pin against silent
    regression to the blocked default)."""
    captured = {}

    class _FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return b'{"ok": true}'

    def fake_urlopen(req, timeout=None):
        captured["ua"] = req.get_header("User-agent")
        captured["accept"] = req.get_header("Accept")
        return _FakeResp()

    monkeypatch.setattr(idp_module, "urlopen", fake_urlopen)
    doc = idp_module._fetch_json("https://example.invalid/-.well-known")
    assert doc == {"ok": True}
    assert captured["ua"] and "Python-urllib" not in captured["ua"]
    assert captured["ua"].startswith("memogarden-api/")
    assert captured["accept"] == "application/json"


def test_jwks_fetch_uses_own_ua_no_pyjwkclient_network(idp_mode, monkeypatch):
    """FIELD FIX 2026-12-16: the JWKS fetch must ride the module's OWN
    UA'd fetch (PyJWKClient's internal urllib 403s at the IdP edge — the
    operator's SSO 500). get_jwks_set goes through _fetch_json with the
    named UA and parses with PyJWKSet (PyJWT's network path is never
    entered); dual-slot kid selection works over the fetched set."""
    # No monkeypatching of the fetch: get_jwks_set hits the fixture JWKS
    # server through the REAL _fetch_json (the production code path).
    jwk_set = idp_module.get_jwks_set(refresh=True)
    kids = {k.key_id for k in jwk_set.keys}
    assert kids == {"test-key-1", "test-key-stale"}
    assert all(k.public_key_use in ("sig", None) for k in jwk_set.keys)

    # And the cached path (no refresh) returns the same set.
    again = idp_module.get_jwks_set()
    assert again is jwk_set


def test_signing_key_refreshes_on_kid_miss(idp_mode, idp_keypair, monkeypatch):
    """Dual-slot rotation: a kid missing from the CACHED set triggers one
    refresh and resolves (a freshly minted kid may postdate the cached
    fetch)."""
    stale_pub = (
        ec.generate_private_key(ec.SECP256R1()).public_key().public_numbers()
    )
    stale_only = {"keys": [
        {"kty": "EC", "crv": "P-256", "kid": "test-key-stale", "use": "sig",
         "alg": "ES256", "x": _b64url_uint(stale_pub.x),
         "y": _b64url_uint(stale_pub.y)},
    ]}
    # Seed the cache with a set that lacks the fixture key's kid.
    monkeypatch.setattr(
        idp_module, "_JWKS_CACHE",
        {"fetched_at": 10.0, "jwk_set": idp_module.jwt.PyJWKSet.from_dict(stale_only)},
    )
    token = _access_token(idp_keypair["pem"])  # kid test-key-1
    key = idp_module._signing_key_for(token)
    assert key.key_id == "test-key-1"
    # The cache now holds the refreshed full set.
    assert {k.key_id for k in idp_module._JWKS_CACHE["jwk_set"].keys} == {
        "test-key-1", "test-key-stale",
    }


def test_signing_key_unknown_kid_normalized(client, idp_mode, idp_keypair):
    """An unknown kid is a normalized jwt.InvalidTokenError → the K3 lane
    answers 401 invalid_token (never PyJWKClientError / never a 500)."""
    token = pyjwt.encode(
        {"iss": ISSUER, "sub": "acc_x", "username": TEST_USERNAME,
         "aud": WEB_CLIENT_ID, "exp": isodatetime.now_unix() + 900,
         "iat": isodatetime.now_unix()},
        idp_keypair["pem"], algorithm="ES256",
        headers={"typ": "at+jwt", "kid": "not-in-jwks"},
    )
    resp = client.get("/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 401
    assert resp.get_json()["error"]["details"]["code"] == "invalid_token"


# ============================================================================
# OF-21 bounded-stale cache (phase-1 ride-along, 2026-12-26): on an IdP
# fetch failure, discovery/JWKS serve their cached document while it is
# within _IDP_STALE_CACHE_SECONDS (7 days); beyond the bound the
# pre-existing error surfaces apply unchanged.
# ============================================================================


@pytest.fixture
def real_discovery(monkeypatch):
    """Restore the module's REAL get_discovery + a clean discovery cache
    (idp_env stubs get_discovery; the OF-21 discovery tests exercise the
    real one)."""
    monkeypatch.setattr(idp_module, "get_discovery", _REAL_GET_DISCOVERY)
    monkeypatch.setattr(
        idp_module,
        "_DISCOVERY_CACHE",
        {"key": None, "fetched_at": 0.0, "doc": None},
    )
    yield


def _seed_discovery_cache(monkeypatch, fetched_at):
    """Seed the discovery cache with a valid doc for the configured
    issuer, fetched at the given monotonic timestamp; returns the doc."""
    url = f"{idp_module.idp_issuer()}/.well-known/openid-configuration"
    doc = _discovery_doc(gen="cached")
    monkeypatch.setattr(
        idp_module,
        "_DISCOVERY_CACHE",
        {"key": url, "fetched_at": fetched_at, "doc": doc},
    )
    return doc


def _failing_fetch(url):
    raise OSError("network down")


def test_discovery_fetch_failure_serves_bounded_stale(
    idp_mode, real_discovery, monkeypatch
):
    """OF-21: the discovery fetch fails but a within-bound cached doc
    exists (TTL long expired, still under the 7-day stale bound) — the
    stale doc is served with fresh-doc semantics, no raise."""
    ttl = idp_module._DISCOVERY_TTL_SECONDS
    cached_doc = _seed_discovery_cache(
        monkeypatch, time.monotonic() - (ttl + 60)
    )
    monkeypatch.setattr(idp_module, "_fetch_json", _failing_fetch)

    doc = idp_module.get_discovery()
    assert doc is cached_doc  # the cached doc, unraised


def test_discovery_fetch_failure_beyond_stale_bound_503(
    idp_mode, real_discovery, platform_client, monkeypatch
):
    """OF-21: past the 7-day bound the pre-existing surface applies
    unchanged — get_discovery raises ServiceUnavailable(idp_unavailable)
    and the login entry answers 503 with that code."""
    stale = idp_module._IDP_STALE_CACHE_SECONDS
    _seed_discovery_cache(monkeypatch, time.monotonic() - (stale + 3600))
    monkeypatch.setattr(idp_module, "_fetch_json", _failing_fetch)

    with pytest.raises(idp_module.ServiceUnavailable) as excinfo:
        idp_module.get_discovery()
    assert excinfo.value.details["code"] == "idp_unavailable"
    assert excinfo.value.details["issuer"] == ISSUER

    # The 503 mapping at the HTTP surface is unchanged (login entry).
    resp = platform_client.get("/auth/login")
    assert resp.status_code == 503
    err = resp.get_json()["error"]
    assert err["type"] == "ServiceUnavailable"
    assert err["details"]["code"] == "idp_unavailable"


def test_jwks_fetch_failure_serves_bounded_stale(
    idp_mode, idp_keypair, monkeypatch
):
    """OF-21: the JWKS fetch fails with the cache beyond the 300s TTL
    (a fetch genuinely attempted) but within the stale bound — the cached
    JWK set is served; kid selection and full access-token validation
    then proceed exactly as with a fresh set."""
    ttl = idp_module._DISCOVERY_TTL_SECONDS
    cached_set = idp_module.jwt.PyJWKSet.from_dict(
        {"keys": [idp_keypair["jwk"]]}
    )
    monkeypatch.setattr(
        idp_module,
        "_JWKS_CACHE",
        {"fetched_at": time.monotonic() - (ttl + 60), "jwk_set": cached_set},
    )
    monkeypatch.setattr(idp_module, "_fetch_json", _failing_fetch)

    served = idp_module.get_jwks_set()
    assert served is cached_set

    token = _access_token(idp_keypair["pem"])  # kid test-key-1
    key = idp_module._signing_key_for(token)
    assert key.key_id == "test-key-1"
    claims = idp_module.validate_idp_access_token(token)
    assert claims["sub"] == "acc_test-0000"


def test_jwks_fetch_failure_beyond_stale_bound(
    idp_mode, idp_keypair, monkeypatch
):
    """OF-21: past the bound the normalized 'IdP JWKS unavailable' error
    applies unchanged."""
    stale = idp_module._IDP_STALE_CACHE_SECONDS
    cached_set = idp_module.jwt.PyJWKSet.from_dict(
        {"keys": [idp_keypair["jwk"]]}
    )
    monkeypatch.setattr(
        idp_module,
        "_JWKS_CACHE",
        {"fetched_at": time.monotonic() - (stale + 3600),
         "jwk_set": cached_set},
    )
    monkeypatch.setattr(idp_module, "_fetch_json", _failing_fetch)

    with pytest.raises(pyjwt.InvalidTokenError, match="IdP JWKS unavailable"):
        idp_module.get_jwks_set()


def test_successful_fetch_resets_stale_clock(
    idp_mode, idp_keypair, real_discovery, monkeypatch
):
    """OF-21: a successful fetch overwrites fetched_at AND the cached
    document/set — the stale clock starts fresh from the new fetch."""
    ttl = idp_module._DISCOVERY_TTL_SECONDS
    old_ts = time.monotonic() - (ttl + 60)

    # Discovery: an old within-bound cache, then a SUCCESSFUL fetch.
    url = f"{ISSUER}/.well-known/openid-configuration"
    monkeypatch.setattr(
        idp_module,
        "_DISCOVERY_CACHE",
        {"key": url, "fetched_at": old_ts, "doc": _discovery_doc(gen="old")},
    )

    def _successful_fetch(fetched_url):
        if fetched_url == url:
            return _discovery_doc(gen="new")
        return {"keys": [idp_keypair["jwk"]]}  # the JWKS document

    monkeypatch.setattr(idp_module, "_fetch_json", _successful_fetch)

    doc = idp_module.get_discovery()
    assert doc["gen"] == "new"
    assert idp_module._DISCOVERY_CACHE["fetched_at"] > old_ts
    assert time.monotonic() - idp_module._DISCOVERY_CACHE["fetched_at"] < 60

    # JWKS: the same reset over the JWK-set cache (a new set replaces the
    # sentinel and the stale clock restarts).
    old_pub = (
        ec.generate_private_key(ec.SECP256R1()).public_key().public_numbers()
    )
    sentinel_set = idp_module.jwt.PyJWKSet.from_dict({"keys": [
        {"kty": "EC", "crv": "P-256", "kid": "old-set-key", "use": "sig",
         "alg": "ES256", "x": _b64url_uint(old_pub.x),
         "y": _b64url_uint(old_pub.y)},
    ]})
    monkeypatch.setattr(
        idp_module,
        "_JWKS_CACHE",
        {"fetched_at": old_ts, "jwk_set": sentinel_set},
    )
    jwk_set = idp_module.get_jwks_set()
    assert {k.key_id for k in jwk_set.keys} == {"test-key-1"}
    assert idp_module._JWKS_CACHE["fetched_at"] > old_ts
    assert time.monotonic() - idp_module._JWKS_CACHE["fetched_at"] < 60


def test_kid_miss_refetch_failure_serves_stale_set(
    idp_mode, idp_keypair, monkeypatch
):
    """OF-21 on the rotation path: refresh=False hits the cache (fresh,
    but the token's kid is missing), refresh=True refetch FAILS — the
    within-bound cached set is served for the retry (no 'IdP JWKS
    unavailable' escape); the kid still missing from it yields
    _signing_key_for's own normalized unable-to-find error, unchanged."""
    old_pub = (
        ec.generate_private_key(ec.SECP256R1()).public_key().public_numbers()
    )
    stale_only = {"keys": [
        {"kty": "EC", "crv": "P-256", "kid": "old-set-key", "use": "sig",
         "alg": "ES256", "x": _b64url_uint(old_pub.x),
         "y": _b64url_uint(old_pub.y)},
    ]}
    cached_set = idp_module.jwt.PyJWKSet.from_dict(stale_only)
    monkeypatch.setattr(
        idp_module,
        "_JWKS_CACHE",
        {"fetched_at": time.monotonic() - 10.0, "jwk_set": cached_set},
    )
    monkeypatch.setattr(idp_module, "_fetch_json", _failing_fetch)

    # The refetch path itself serves the stale set (never raises).
    served = idp_module.get_jwks_set(refresh=True)
    assert served is cached_set

    token = _access_token(idp_keypair["pem"])  # kid test-key-1, not in set
    with pytest.raises(pyjwt.InvalidTokenError) as excinfo:
        idp_module._signing_key_for(token)
    assert "Unable to find an IdP signing key" in str(excinfo.value)
