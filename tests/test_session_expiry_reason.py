"""OF-34 — session-expiry machine-readable reason (BFF/auth lanes).

The BFF session is 30d rolling / 90d absolute (web_session.py): after a
travel-length offline absence the session has expired and the apps get
a bare 401. OF-34 gives every session-auth-failure response on the
BFF/auth lanes a machine-readable discriminator in the error body's
``details.code`` — expiry vs invalid vs missing — and, on expiry,
``sessionExpiresAt`` / ``sessionLastRefreshedAt`` (ISO 8601 UTC) so
apps can render "offline since X — sign in to resume sync" instead of
a dead-end 401.

Backward compatibility is part of the contract (the apps' fetch
wrappers parse ``details.code`` — artilab's parseApiError — and treat
any 401 as session-death): the legacy strings (missing_auth,
invalid_session, session_expired), the envelope shape
``{error: {type, message, details}}``, and the message texts are
unchanged; the timestamps are additive fields only. The absolute
lifetime cap (anchor + 90d) is reclassified from invalid_session to
session_expired — the cap is expiry, not malformation, and it is
exactly the travel-absence case OF-34 exists for.

House rules: no mocks — real Flask test client, real database via the
conftest fixtures, real JWTs signed with the configured secret.
"""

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


@pytest.fixture
def platform_client(flask_app):
    """Test client with the platform surface forced on (config override)."""
    flask_app.config["PLATFORM_SURFACE"] = True
    return flask_app.test_client()


def _login(platform_client):
    """Log the fixture user in over the BFF lane; return the response."""
    body = {"username": TEST_USERNAME, "password": TEST_PASSWORD}
    return platform_client.post(
        "/auth/session", json=body, headers={"Origin": SAME_ORIGIN}
    )


def _session_token(platform_client):
    """Log in and return the minted session JWT (from Set-Cookie)."""
    resp = _login(platform_client)
    assert resp.status_code == 200
    for cookie in resp.headers.getlist("Set-Cookie"):
        if cookie.startswith("mg_app_session="):
            return cookie.split("=", 1)[1].split(";", 1)[0]
    raise AssertionError("login did not set mg_app_session")


def _craft_token(user_id, username, *, iat, exp, anchor, csrf="of34-csrf"):
    """Hand-craft a session JWT with explicit claim timestamps (real
    signature, real claim set — only the clock positions vary)."""
    payload = {
        "sub": user_id,
        "username": username,
        "is_admin": True,
        "iat": iat,
        "exp": exp,
        "anchor": anchor,
        "csrf": csrf,
        "typ": "web_session",
    }
    return pyjwt.encode(payload, settings.jwt_secret_key, algorithm="HS256")


def _error_body(resp, status=401):
    """Assert the auth-failure status + envelope type, return the error
    object (the envelope shape itself is part of the OF-34 contract)."""
    assert resp.status_code == status
    body = resp.get_json()
    assert body["error"]["type"] == "AuthenticationError"
    return body["error"]


# ============================================================================
# The three discriminators
# ============================================================================


def test_missing_discriminator(platform_client):
    """No session cookie → 401 details.code "missing_auth" (the legacy
    string, unchanged message, no extra keys) — on the introspection
    lane and on the /mg platform data lane."""
    resp = platform_client.get("/auth/session")
    error = _error_body(resp)
    assert error["message"] == "Authentication required"
    assert error["details"] == {"code": "missing_auth"}

    resp = platform_client.post("/mg", json={"op": "query"})
    error = _error_body(resp)
    assert error["message"] == "Authentication required"
    assert error["details"] == {"code": "missing_auth"}


def test_invalid_discriminator(platform_client, auth_headers):
    """A present-but-not-a-session cookie → 401 details.code
    "invalid_session" (legacy string, unchanged message) with NO expiry
    timestamps — the expiry fields belong to the expiry discriminator
    alone. Both a garbage JWT and a real API access token (typ "api",
    lane-sealed) land here."""
    platform_client.set_cookie("mg_app_session", "not-a-jwt")
    resp = platform_client.get("/auth/session")
    error = _error_body(resp)
    assert error["message"] == "Invalid session"
    assert error["details"] == {"code": "invalid_session"}

    access_jwt = auth_headers["Authorization"].split(" ", 1)[1]
    platform_client.set_cookie("mg_app_session", access_jwt)
    resp = platform_client.get("/auth/session")
    error = _error_body(resp)
    assert error["message"] == "Invalid session"
    assert error["details"] == {"code": "invalid_session"}


def test_expired_discriminator_rolling(platform_client, test_user_app):
    """Rolling expiry (exp past) → 401 details.code "session_expired"
    (legacy string, unchanged message) PLUS sessionExpiresAt == the
    token's exp claim and sessionLastRefreshedAt == its iat claim, as
    ISO 8601 UTC — the "offline since X" copy inputs."""
    now_ts = isodatetime.now_unix()
    iat = now_ts - 29 * _DAY  # minted 29d ago (rolling renewal = iat)
    exp = now_ts - _DAY  # expired yesterday
    token = _craft_token(
        test_user_app["id"], test_user_app["username"], iat=iat, exp=exp, anchor=iat
    )
    platform_client.set_cookie("mg_app_session", token)

    resp = platform_client.get("/auth/session")
    error = _error_body(resp)
    assert error["message"] == "Session has expired"
    details = error["details"]
    assert details["code"] == "session_expired"
    assert set(details.keys()) == {
        "code", "sessionExpiresAt", "sessionLastRefreshedAt",
    }
    assert isodatetime.to_datetime(details["sessionExpiresAt"]) == (
        isodatetime.from_unix_timestamp(exp)
    )
    assert isodatetime.to_datetime(details["sessionLastRefreshedAt"]) == (
        isodatetime.from_unix_timestamp(iat)
    )


def test_expired_discriminator_absolute_cap(platform_client, test_user_app):
    """Past the 90d absolute cap with exp still in the future (the
    travel-absence shape) → session_expired — NOT invalid_session: the
    cap is expiry, not malformation (OF-34). sessionExpiresAt is the
    cap itself (anchor + 90d), lastRefreshed the anchor-era iat. Both
    lanes: the /auth/session introspection and the decorators cookie
    lane (/auth/me)."""
    now_ts = isodatetime.now_unix()
    anchor = now_ts - 95 * _DAY  # anchor 95d ago — past the 90d cap
    exp = now_ts + 10 * _DAY  # rolling exp still future
    token = _craft_token(
        test_user_app["id"],
        test_user_app["username"],
        iat=anchor,
        exp=exp,
        anchor=anchor,
    )
    platform_client.set_cookie("mg_app_session", token)

    resp = platform_client.get("/auth/session")
    error = _error_body(resp)
    assert error["message"] == "Session has expired"
    details = error["details"]
    assert details["code"] == "session_expired"
    assert isodatetime.to_datetime(details["sessionExpiresAt"]) == (
        isodatetime.from_unix_timestamp(anchor + 90 * _DAY)
    )
    assert isodatetime.to_datetime(details["sessionLastRefreshedAt"]) == (
        isodatetime.from_unix_timestamp(anchor)
    )

    # The decorators cookie lane answers identically.
    resp = platform_client.get("/auth/me")
    error = _error_body(resp)
    assert error["message"] == "Session has expired"
    assert error["details"]["code"] == "session_expired"
    assert "sessionExpiresAt" in error["details"]
    assert "sessionLastRefreshedAt" in error["details"]


def test_expired_discriminator_on_mg_lane(platform_client, test_user_app):
    """The decorators cookie lane on the apps' data lane (POST /mg):
    an expired cookie → 401 session_expired + timestamps (session
    validation precedes CSRF, so no CSRF header is needed to see the
    discriminator)."""
    now_ts = isodatetime.now_unix()
    iat = now_ts - 29 * _DAY
    exp = now_ts - _DAY
    token = _craft_token(
        test_user_app["id"], test_user_app["username"], iat=iat, exp=exp, anchor=iat
    )
    platform_client.set_cookie("mg_app_session", token)

    resp = platform_client.post("/mg", json={"op": "query"})
    error = _error_body(resp)
    assert error["message"] == "Session has expired"
    details = error["details"]
    assert details["code"] == "session_expired"
    assert "sessionExpiresAt" in details
    assert "sessionLastRefreshedAt" in details


def test_expired_discriminator_on_logout(platform_client, test_user_app):
    """DELETE /auth/session with an expired cookie → the same
    session_expired discriminator (introspection lane covers all three
    verbs)."""
    now_ts = isodatetime.now_unix()
    iat = now_ts - 29 * _DAY
    token = _craft_token(
        test_user_app["id"], test_user_app["username"], iat=iat, exp=iat, anchor=iat
    )
    platform_client.set_cookie("mg_app_session", token)

    resp = platform_client.delete("/auth/session")
    error = _error_body(resp)
    assert error["details"]["code"] == "session_expired"


def test_session_user_gone_is_invalid(platform_client, test_user_app):
    """A session that validates but whose user row is gone →
    invalid_session (unusable, not expired); the legacy message is
    unchanged. Exercises the third raise site on the introspection
    lane."""
    # Mint while the user row still exists (login needs it), THEN
    # remove the row the session points at.
    token = _session_token(platform_client)

    from system.core import _create_connection

    conn = _create_connection()
    try:
        conn.execute("DELETE FROM users WHERE id = ?", (test_user_app["id"],))
        conn.commit()
    finally:
        conn.close()

    platform_client.set_cookie("mg_app_session", token)
    resp = platform_client.get("/auth/session")
    error = _error_body(resp)
    assert error["message"] == "Session user no longer exists"
    assert error["details"]["code"] == "invalid_session"
    assert error["details"]["user_id"] == test_user_app["id"]


def test_operator_lane_missing_discriminator(platform_client):
    """The operator lanes discriminate "missing" too: no credential at
    all on GET /grants (the _authenticate_jwt lane — platform surface,
    no cookie, no Bearer) → 401 details.code missing_auth alongside the
    legacy expected hint."""
    resp = platform_client.get("/grants")
    error = _error_body(resp)
    assert error["message"] == "Missing authorization header"
    assert error["details"]["code"] == "missing_auth"
    assert error["details"]["expected"] == "Authorization: Bearer <token>"


# ============================================================================
# Backward-compat proof (the strings the apps key on are unchanged)
# ============================================================================


def test_backward_compat_app_matched_strings(platform_client, test_user_app):
    """The exact strings the apps' fetch wrappers/tests key on are
    unchanged — OF-34 extends, never renames:

    - artilab ``api.ts`` parseApiError carries ``details.code`` through
      and its suite keys on ``missing_auth`` / ``invalid_session`` /
      ``session_expired`` (all mocked in that exact envelope shape);
    - artilab ``isCsrfError``/outbox key on ``csrf_failed`` (403);
    - tada/billy probe on HTTP status 401 only (never broken by an
      additive details field).

    This test pins all four codes, the envelope shape, and the legacy
    message texts in one place."""
    # missing (introspection lane)
    resp = platform_client.get("/auth/session")
    error = _error_body(resp)
    assert error["details"]["code"] == "missing_auth"

    # invalid (introspection lane)
    platform_client.set_cookie("mg_app_session", "garbage")
    resp = platform_client.get("/auth/session")
    error = _error_body(resp)
    assert error["details"]["code"] == "invalid_session"

    # expiry (introspection lane)
    now_ts = isodatetime.now_unix()
    token = _craft_token(
        test_user_app["id"],
        test_user_app["username"],
        iat=now_ts - _DAY,
        exp=now_ts - 60,
        anchor=now_ts - _DAY,
    )
    platform_client.set_cookie("mg_app_session", token)
    resp = platform_client.get("/auth/session")
    error = _error_body(resp)
    assert error["details"]["code"] == "session_expired"

    # csrf (the 403 lane artilab retries on — shape untouched)
    fresh = _session_token(platform_client)
    platform_client.set_cookie("mg_app_session", fresh)
    resp = platform_client.post(
        "/mg", json={"op": "query"}, headers={"Origin": SAME_ORIGIN}
    )
    assert resp.status_code == 403
    body = resp.get_json()
    assert body["error"]["type"] == "PermissionDenied"
    assert body["error"]["details"]["code"] == "csrf_failed"

    # bad credentials at login (the pre-session 401 the login panels
    # map to a form error) — message unchanged
    resp = platform_client.post(
        "/auth/session",
        json={"username": TEST_USERNAME, "password": "wrong-password"},
        headers={"Origin": SAME_ORIGIN},
    )
    error = _error_body(resp)
    assert error["message"] == "Invalid username or password"
