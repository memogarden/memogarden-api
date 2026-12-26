"""BFF web session (client-platform spec §11.4; RFC-019 §7).

A webapp session is a Core-signed JWT carried in an HttpOnly cookie —
the Backend-For-Frontend pattern: the browser never holds a token it
could leak via JS or a hostile redirect, it holds a cookie the server
minted after a password login.

Two properties matter:

Lane sealing — the session JWT carries ``typ = "web_session"`` so it
can never be replayed as a Bearer token on the API lanes
(token.validate_access_token rejects it) and an API access token
(``typ = "api"``) can never be validated as a session
(validate_session rejects it). The two token audiences never blur.

Statelessness — the house posture is stateless JWTs with
revocation-by-password-rotation accepted house-wide (see the
change_password docstring in api/middleware/api.py); sessions follow
the same posture. Lifetime per RFC-019 §7
``provisional(2026-12-13):`` 30d rolling / 90d absolute: activity
re-mints the cookie (rolling), but an ``anchor`` claim caps any
session's total life at 90 days (absolute) regardless of activity.

CSRF follows spec §11.4 "same-origin enforcement + token (BFF
pattern)": a double-submit token (X-MG-CSRF header must equal the
mg_app_csrf cookie) plus a same-origin check on the Origin header
when the browser sends one. Token bootstrap is NOT in phase 1.
"""

import secrets
from urllib.parse import urlparse

import jwt
from flask import Blueprint, jsonify, request

from system.core import get_core
from system.exceptions import AuthenticationError, PermissionDenied
from utils import isodatetime

from ..config import settings
from ..validation import validate_request
from . import service
from .schemas import UserLogin

# Cookie names (spec §11.4): session cookie is HttpOnly; the CSRF token
# is deliberately readable by JS (double-submit pattern).
SESSION_COOKIE = "mg_app_session"
CSRF_COOKIE = "mg_app_csrf"

# Lifetime (RFC-019 §7, provisional): 30d rolling / 90d absolute. A
# session is re-minted when less than half its rolling window remains
# (15d) — activity extends the session, the anchor holds the cap.
SESSION_ROLLING_DAYS = 30
SESSION_ABSOLUTE_DAYS = 90
SESSION_ROLLOVER_THRESHOLD_DAYS = 15

_DAY_SECONDS = 24 * 60 * 60


# ============================================================================
# Session expiry discrimination (OF-34)
# ============================================================================


class SessionLifetimeExceeded(jwt.InvalidTokenError):
    """A session is past its absolute lifetime cap (anchor +
    SESSION_ABSOLUTE_DAYS) — expiry, not malformation (OF-34).

    Subclasses ``jwt.InvalidTokenError`` so callers that catch the
    generic failure keep working; callers that discriminate (the 401
    mapping below) catch it BEFORE the generic branch and map it to the
    ``session_expired`` discriminator with the cap timestamps.

    Attributes:
        session_expires_at: When the cap bites (anchor + 90d), unix ts.
        session_last_refreshed_at: The session's ``iat`` (last rolling
            renewal), unix ts.
    """

    def __init__(self, session_expires_at: int, session_last_refreshed_at: int):
        super().__init__("session exceeded its absolute lifetime cap")
        self.session_expires_at = session_expires_at
        self.session_last_refreshed_at = session_last_refreshed_at


def session_expiry_details(
    token_str: str | None,
    expires_at: int | None = None,
    last_refreshed_at: int | None = None,
) -> dict:
    """AuthenticationError details for the ``session_expired``
    discriminator (OF-34): the legacy ``code`` plus the session's
    expiry / last-refresh timestamps, so apps can render "offline
    since X — sign in to resume sync" instead of a dead-end 401.

    Args:
        token_str: The expired session JWT. When the timestamps are not
            supplied directly, they are read from the token's ``exp`` /
            ``iat`` claims — ExpiredSignatureError only fires AFTER the
            signature validated, so the claims are trustworthy; they
            are decoded unverified here purely because PyJWT does not
            hand them back through the exception.
        expires_at: Session expiry as a unix timestamp (overrides the
            token's exp — the absolute-cap caller passes anchor + 90d).
        last_refreshed_at: Session last refresh as a unix timestamp
            (rolling renewal re-mints iat, so iat IS last refresh).

    Returns:
        ``{"code": "session_expired"}`` plus ``sessionExpiresAt`` /
        ``sessionLastRefreshedAt`` (ISO 8601 UTC strings) when the
        values are recoverable. Timestamps are best-effort copy inputs:
        an unreadable token still ships the discriminator, never a
        failure of the 401 itself.
    """
    if token_str and (expires_at is None or last_refreshed_at is None):
        try:
            claims = jwt.decode(token_str, options={"verify_signature": False})
            expires_at = claims.get("exp")
            last_refreshed_at = claims.get("iat")
        except jwt.InvalidTokenError:
            pass  # unreadable token — the discriminator alone still ships

    details: dict = {"code": "session_expired"}
    if expires_at is not None:
        details["sessionExpiresAt"] = isodatetime.to_timestamp(
            isodatetime.from_unix_timestamp(expires_at)
        )
    if last_refreshed_at is not None:
        details["sessionLastRefreshedAt"] = isodatetime.to_timestamp(
            isodatetime.from_unix_timestamp(last_refreshed_at)
        )
    return details


# ============================================================================
# Session Token Minting / Validation
# ============================================================================


def mint_session(user) -> tuple[str, str]:
    """Mint a (session_jwt, csrf_token) pair for a user.

    Args:
        user: UserResponse-like object with .id, .username, .is_admin

    Returns:
        Tuple of (signed session JWT, CSRF token to hand to the browser)

    Claims: sub, username, is_admin, iat, exp (= now + 30d rolling),
    anchor (= now, the absolute-cap base), csrf (the double-submit
    token bound into the session), typ = "web_session" (lane sealing).
    """
    now_ts = isodatetime.now_unix()
    csrf_token = secrets.token_urlsafe(32)

    payload = {
        "sub": user.id,
        "username": user.username,
        "is_admin": user.is_admin,
        "iat": now_ts,
        "exp": now_ts + SESSION_ROLLING_DAYS * _DAY_SECONDS,
        "anchor": now_ts,
        "csrf": csrf_token,
        "typ": "web_session",
    }

    session_jwt = jwt.encode(payload, settings.jwt_secret_key, algorithm="HS256")
    return session_jwt, csrf_token


def mint_session_renewal(claims: dict) -> str:
    """Re-mint a session JWT from validated claims (rolling renewal).

    exp extends to now + 30d; anchor and csrf are preserved from the
    original claims — the absolute cap and the CSRF token survive every
    renewal. Uses the claims values (not a user object): the user row
    was already fetched and checked by the caller (decorators cookie
    lane); renewal is pure claim transformation.

    Args:
        claims: Validated session claims (from validate_session)

    Returns:
        Signed session JWT
    """
    now_ts = isodatetime.now_unix()

    payload = {
        "sub": claims["sub"],
        "username": claims["username"],
        "is_admin": claims["is_admin"],
        "iat": now_ts,
        "exp": now_ts + SESSION_ROLLING_DAYS * _DAY_SECONDS,
        "anchor": claims["anchor"],
        "csrf": claims["csrf"],
        "typ": "web_session",
    }

    return jwt.encode(payload, settings.jwt_secret_key, algorithm="HS256")


def validate_session(token_str: str) -> dict:
    """Validate a web session JWT and return its claims.

    Verifies the HS256 signature with the Core secret, requires the
    full session claim set, and requires ``typ == "web_session"`` —
    anything else (including an API access token, ``typ = "api"``) is
    rejected: lane sealing runs both directions.

    Belt-and-braces absolute cap: a session whose ``anchor`` is older
    than SESSION_ABSOLUTE_DAYS is rejected even if its exp is still in
    the future (exp never exceeds the cap at mint; this guards hand-
    crafted tokens).

    Args:
        token_str: Session JWT string (from the mg_app_session cookie)

    Returns:
        The validated claims dict

    Raises:
        jwt.ExpiredSignatureError: Session expired (caller maps to 401)
        SessionLifetimeExceeded: Past the absolute cap — expiry, not
            malformation (caller maps to the session_expired 401 with
            the cap timestamps)
        jwt.InvalidTokenError: Not a session token, missing claims, or
            bad signature
    """
    decoded = jwt.decode(
        token_str,
        settings.jwt_secret_key,
        algorithms=["HS256"],
        options={
            "require": [
                "sub", "username", "is_admin", "exp", "iat", "anchor", "csrf",
            ],
        },
    )

    if decoded.get("typ") != "web_session":
        raise jwt.InvalidTokenError("token is not a web session token")

    now_ts = isodatetime.now_unix()
    if now_ts > decoded["anchor"] + SESSION_ABSOLUTE_DAYS * _DAY_SECONDS:
        # OF-34: the cap is EXPIRY (the travel-absence case the apps must
        # recognize), not malformation — raise the dedicated subclass so
        # the 401 mapping discriminates session_expired with timestamps.
        raise SessionLifetimeExceeded(
            session_expires_at=decoded["anchor"] + SESSION_ABSOLUTE_DAYS * _DAY_SECONDS,
            session_last_refreshed_at=decoded.get("iat", decoded["anchor"]),
        )

    return decoded


# ============================================================================
# Cookie Handling
# ============================================================================


def _secure_now() -> bool:
    """True when the request arrived over TLS (directly or behind a
    proxy that set X-Forwarded-Proto: https) — Secure cookies only on
    TLS surfaces (spec §11.4)."""
    return request.is_secure or (
        request.headers.get("X-Forwarded-Proto", "").lower() == "https"
    )


def set_session_cookies(response, session_jwt: str, csrf_token: str) -> None:
    """Set the BFF session + CSRF cookies on a Flask response.

    Cookies are host-only: `domain` is never passed, so the browser
    scopes them to the exact origin that served them (spec §11.4 —
    never set Domain). The session cookie is HttpOnly (no JS access);
    the CSRF cookie is readable (double-submit).

    Args:
        response: Flask response to attach Set-Cookie headers to
        session_jwt: Signed session JWT (mint_session / mint_session_renewal)
        csrf_token: CSRF token bound into the session claims
    """
    secure = _secure_now()
    response.set_cookie(
        SESSION_COOKIE,
        value=session_jwt,
        max_age=SESSION_ROLLING_DAYS * _DAY_SECONDS,
        httponly=True,
        samesite="Lax",
        secure=secure,
    )
    response.set_cookie(
        CSRF_COOKIE,
        value=csrf_token,
        max_age=SESSION_ABSOLUTE_DAYS * _DAY_SECONDS,
        httponly=False,
        samesite="Lax",
        secure=secure,
    )


def clear_session_cookies(response) -> None:
    """Delete both session cookies (empty value, max_age=0, expires=0,
    same flags as set_session_cookies so the removal matches the set)."""
    secure = _secure_now()
    response.set_cookie(
        SESSION_COOKIE,
        value="",
        max_age=0,
        expires=0,
        httponly=True,
        samesite="Lax",
        secure=secure,
    )
    response.set_cookie(
        CSRF_COOKIE,
        value="",
        max_age=0,
        expires=0,
        httponly=False,
        samesite="Lax",
        secure=secure,
    )


# ============================================================================
# CSRF
# ============================================================================


def _origin_matches_request(origin: str) -> bool:
    """True when an Origin header is same-origin with this request.

    Scheme-aware: the request scheme is adjusted by X-Forwarded-Proto
    when present (TLS terminates at the tunnel in webapp mode).
    Compares scheme + hostname + port, with scheme-default ports
    filled in on both sides (an Origin without an explicit port of
    its default scheme port matches a Host without an explicit port).
    """
    try:
        origin_parsed = urlparse(origin)
        if not origin_parsed.hostname:
            return False
        request_parsed = urlparse(f"//{request.host}")
    except ValueError:
        return False

    origin_scheme = (origin_parsed.scheme or "").lower()
    origin_hostname = origin_parsed.hostname.lower()
    origin_port = origin_parsed.port
    if origin_port is None:
        origin_port = 443 if origin_scheme == "https" else 80

    req_scheme = request.headers.get("X-Forwarded-Proto", request.scheme).lower()
    req_hostname = (request_parsed.hostname or "").lower()
    req_port = request_parsed.port
    if req_port is None:
        req_port = 443 if req_scheme == "https" else 80

    return (
        origin_scheme == req_scheme
        and origin_hostname == req_hostname
        and origin_port == req_port
    )


def enforce_session_csrf() -> None:
    """CSRF protection for cookie-authenticated unsafe-method requests.

    Spec §11.4: "same-origin enforcement + token (BFF pattern)".

    1. Double-submit token: the X-MG-CSRF header must equal the
       mg_app_csrf cookie. Missing either side or mismatch → reject.
    2. Same-origin: when an Origin header is present (browsers always
       send it on unsafe methods), it must match the request.

    A request carrying a session cookie but no Origin and no token is
    treated as a CSRF risk and rejected — a non-browser client that
    legitimately holds the cookie also holds the CSRF token
    (introspection returns it).

    Raises:
        PermissionDenied: Token missing/mismatched or cross-origin.
    """
    cookie_token = request.cookies.get(CSRF_COOKIE)
    header_token = request.headers.get("X-MG-CSRF")
    if not cookie_token or not header_token or header_token != cookie_token:
        raise PermissionDenied(
            "CSRF token missing or invalid",
            {"code": "csrf_failed"},
        )

    origin = request.headers.get("Origin")
    if origin and not _origin_matches_request(origin):
        raise PermissionDenied(
            "Cross-origin request rejected",
            {"code": "cross_origin", "origin": origin},
        )


# ============================================================================
# BFF Session Endpoints
# ============================================================================


web_session_bp = Blueprint("web_session", __name__)


def _validate_session_or_401(token_str: str | None) -> dict:
    """Validate a session cookie, mapping JWT failures to 401 with the
    OF-34 machine-readable discriminator (details.code): missing_auth
    (no cookie) vs session_expired (rolling exp past OR the 90d
    absolute cap — expiry, not malformation) vs invalid_session
    (anything else). The expiry answers additionally carry
    sessionExpiresAt / sessionLastRefreshedAt (ISO 8601 UTC)."""
    if not token_str:
        raise AuthenticationError(
            "Authentication required",
            {"code": "missing_auth"},
        )
    try:
        return validate_session(token_str)
    except jwt.ExpiredSignatureError:
        raise AuthenticationError(  # noqa: B904
            "Session has expired",
            session_expiry_details(token_str),
        )
    except SessionLifetimeExceeded as e:
        raise AuthenticationError(  # noqa: B904
            "Session has expired",
            session_expiry_details(
                token_str,
                expires_at=e.session_expires_at,
                last_refreshed_at=e.session_last_refreshed_at,
            ),
        )
    except jwt.InvalidTokenError:
        raise AuthenticationError(  # noqa: B904
            "Invalid session",
            {"code": "invalid_session"},
        )


@web_session_bp.route("/auth/session", methods=["POST"])
@validate_request
def session_login(data: UserLogin):
    """BFF password login (identity=none daily lane; RFC-019 §3.4;
    client-platform spec §10.6).

    The webapp equivalent of POST /auth/login: verifies credentials,
    mints a session, and sets the mg_app_session + mg_app_csrf
    cookies instead of returning a Bearer token. The BFF session is
    minted by password login and counts as an operator-role
    credential (spec §10.3) — authorization never branches on this
    lane's locality.

    Pre-session CSRF: no session exists yet, so there is no token to
    double-submit; the same-origin half of the check applies when the
    browser sends an Origin header (it always does on POST).

    Returns:
        200: {"message", "user", "csrf_token"} + Set-Cookie headers

    Raises:
        AuthenticationError: Invalid credentials (401)
        PermissionDenied: Cross-origin Origin header (403)
    """
    origin = request.headers.get("Origin")
    if origin and not _origin_matches_request(origin):
        raise PermissionDenied(
            "Cross-origin request rejected",
            {"code": "cross_origin", "origin": origin},
        )

    with get_core() as core:
        user = service.verify_credentials(core._conn, data.username, data.password)

    if user is None:
        raise AuthenticationError(
            "Invalid username or password",
            {"username": data.username},
        )

    session_jwt, csrf_token = mint_session(user)

    response = jsonify({
        "message": "Logged in",
        "user": user.model_dump(),
        "csrf_token": csrf_token,
    })
    set_session_cookies(response, session_jwt, csrf_token)
    return response, 200


@web_session_bp.route("/auth/session", methods=["GET"])
def session_introspect():
    """Whoami for webapps: read the session cookie, return the user.

    The webapp's first call after a page load — it recovers the
    session state (and the CSRF token for later unsafe calls) without
    the page ever seeing the token itself. Validates the full session
    (signature, lane seal, rolling expiry, absolute cap).

    Returns:
        200: {"user": {id, username, is_admin, created_at}, "csrf_token"}

    Raises:
        AuthenticationError: No/invalid/expired cookie (401)
    """
    claims = _validate_session_or_401(request.cookies.get(SESSION_COOKIE))

    with get_core() as core:
        user = service.get_user_by_id(core._conn, claims["sub"])

    if user is None:
        raise AuthenticationError(
            "Session user no longer exists",
            {"code": "invalid_session", "user_id": claims["sub"]},
        )

    return jsonify({
        "user": user.model_dump(),
        "csrf_token": claims["csrf"],
    }), 200


@web_session_bp.route("/auth/session", methods=["DELETE"])
def session_logout():
    """Logout: clear the session cookies.

    Authenticates the cookie lane (an invalid/expired cookie is a 401,
    not a silent success), enforces CSRF (unsafe method), then clears
    both cookies. The JWT itself remains technically valid until expiry
    (stateless posture — see module docstring); discarding the cookie
    is the logout.

    Returns:
        200: {"message": "Logged out"} + expired Set-Cookie headers

    Raises:
        AuthenticationError: No/invalid/expired cookie (401)
        PermissionDenied: CSRF token missing/mismatched (403)
    """
    _validate_session_or_401(request.cookies.get(SESSION_COOKIE))
    enforce_session_csrf()

    response = jsonify({"message": "Logged out"})
    clear_session_cookies(response)
    return response, 200
