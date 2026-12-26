"""Authentication decorators for protected endpoints.

This module provides decorators for enforcing security constraints on endpoints:
- @auth_required - Requires valid JWT token or API key
- @localhost_only - Restricts access to localhost only
- @first_time_only - Restricts access to first-time setup (no admin exists)

These decorators follow the project's pattern of declarative endpoint security
and can be composed together for multiple constraints.
"""

import logging
from functools import wraps
from types import SimpleNamespace

import jwt
from flask import g, request

from system.core import get_core
from system.exceptions import AuthenticationError, PermissionDenied
from utils import isodatetime

from . import api_keys, service, token
from .capabilities import CAPABILITY_ROUTES

logger = logging.getLogger(__name__)


# ============================================================================
# Shared Authentication Logic
# ============================================================================


def _authenticate_request():
    """
    Shared authentication logic for requests.

    Supports three authentication methods:
    1. JWT Token via Authorization: Bearer <token>
    2. API Key via X-API-Key: <api_key>
    3. BFF web session cookie (mg_app_session, client-platform spec
       §11.4) — platform-surface requests only; RFC-019 §3.4: a
       password-minted session is an operator credential

    K3 (slice spec 2026-12-15): a Bearer that fails local-JWT validation
    but discriminates as an IdP access token (iss match, IdP mode only)
    authenticates via the IdP-token lane (g.auth_method "idp_token") —
    same operator-grade authority as the JWT lane.

    Stores authenticated user information in flask.g:
    - g.user_id: User ID (UUID)
    - g.username: Username
    - g.is_admin: Admin status
    - g.auth_method: "jwt", "api_key", "web_session", or "idp_token"
    - g.actor: Audit identity (RFC-010) — Agent entity uuid for
      bound-key requests, username otherwise
    - g.actor_type: "agent" (bound key), "api_key" (unbound key),
      "operator" (JWT session)

    Identity resolution is read-only: authentication never writes
    identity state (RFC-010 INV-1).

    Raises:
        AuthenticationError: If no valid authentication provided

    This function is called by both @auth_required decorator and
    the transactions blueprint's before_request:authenticate handler.
    """
    # Try JWT token authentication first
    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        token_str = auth_header[7:]  # Remove "Bearer " prefix
        try:
            payload = token.validate_access_token(token_str)

            # Store user info in flask.g
            g.user_id = payload.sub
            g.username = payload.username
            g.is_admin = payload.is_admin
            g.auth_method = "jwt"
            # RFC-010: operators attribute to their username until
            # Operator entities land (attribution unchanged from v1)
            g.actor = payload.username
            g.actor_type = "operator"
            # RFC-011 SG-11: JWT operator sessions hold implicit all-grants
            # (None = sovereignty bypass, not an empty grant set)
            g.grants = None

            logger.debug(f"JWT authentication successful for user {g.username}")
            return  # Authentication succeeded

        except jwt.ExpiredSignatureError:
            logger.warning("JWT token expired")
            raise AuthenticationError("Token has expired", {"code": "token_expired"})  # noqa: B904
        except jwt.InvalidTokenError as e:
            # K3 IdP-token lane (slice spec 2026-12-15): a presented Bearer
            # that fails local validation may be an IdP access token —
            # discriminate on iss (local tokens carry none; the IdP always
            # stamps its issuer). Only engages in IdP mode; a failed IdP
            # validation 401s with the SAME "Invalid token" shape as a
            # failed local JWT — the lanes never widen the error surface.
            # Discrimination order decision-of-record: local HS256 first
            # (secret-validated), then IdP ES256 when the UNVERIFIED iss
            # matches the configured issuer (unverified decoding is
            # discrimination only — whichever lane validates still checks
            # the signature), else the unchanged local-lane error.
            if _try_authenticate_idp_token(token_str):
                return  # Authentication succeeded via the IdP lane
            logger.warning(f"Invalid JWT token: {e}")
            raise AuthenticationError("Invalid token", {"code": "invalid_token"})  # noqa: B904

    # Try API key authentication
    api_key = request.headers.get("X-API-Key", "")
    if api_key:
        with get_core() as core:
            result = api_keys.verify_api_key_and_get_user(core._conn, api_key, core=core)
            user = service.get_user_by_id(core._conn, result[0]) if result else None
        if result and user:
            user_id, api_key_id, agent_entity_id, grants, capabilities = result

            # Store user info in flask.g
            g.user_id = user.id
            g.username = user.username
            g.is_admin = user.is_admin
            g.auth_method = "api_key"
            g.api_key_id = api_key_id
            # RFC-011 §4.3: the presenting key's scope grants ([] =
            # unscoped-only; JWT sessions carry None = sovereignty)
            g.grants = grants
            # E3: restricted key classes — non-empty capabilities limit
            # the key to the capabilities' endpoint surface (checked
            # below, before dispatch)
            g.key_capabilities = capabilities
            # RFC-010: bound keys attribute to the Agent entity;
            # unbound keys attribute to the owning username with
            # actor_type "api_key" (the queryable attribution gap)
            if agent_entity_id:
                g.actor = agent_entity_id
                g.actor_type = "agent"
            else:
                g.actor = user.username
                g.actor_type = "api_key"

            # E3 enforcement: a restricted key may only call endpoints
            # covered by its capabilities' route sets. JWT sessions are
            # operator-sovereign and skip this gate. Read-only over the
            # key row (auth hot-path invariant).
            if capabilities:
                allowed: set[str] = set()
                for cap in capabilities:
                    allowed |= CAPABILITY_ROUTES.get(cap, frozenset())
                if request.endpoint not in allowed:
                    raise PermissionDenied(
                        "API key capabilities do not cover this endpoint",
                        {
                            "code": "capability_denied",
                            "capabilities": capabilities,
                            "endpoint": request.endpoint,
                        },
                    )

            logger.debug(f"API key authentication successful for user {g.username}")
            return  # Authentication succeeded

        logger.warning("Invalid API key")
        raise AuthenticationError("Invalid API key", {"code": "invalid_api_key"})

    # BFF session cookie lane (client-platform spec §11.4): platform
    # surface only. On the legacy listener the cookie is never consulted —
    # CLI/api-key/Bearer behavior is byte-identical to pre-platform builds.
    if _authenticate_web_session() is not None:
        return  # Authentication succeeded

    # No authentication provided
    logger.warning("Unauthenticated request to protected endpoint")
    raise AuthenticationError(
        "Authentication required",
        {"code": "missing_auth"}
    )


def _authenticate_web_session():
    """BFF-cookie authentication lane (client-platform spec §11.4):
    validate the mg_app_session cookie, enforce CSRF on unsafe methods,
    resolve the session user, and set the flask.g identity — the same
    behavior and g.* assignments as when this lane lived inline in
    _authenticate_request (extracted verbatim, phase 2).

    Returns:
        dict: The validated session claims, when the lane applies (a
        session cookie is present AND the request is on the platform
        surface) and validates.

        None: When the lane does not apply (no session cookie, or the
        request is off the platform surface) — the caller falls through
        to its own no-credential handling.

    Raises:
        AuthenticationError: A present-but-invalid session (expired,
            malformed, or the session user no longer exists), or a CSRF
            failure on an unsafe method.
    """
    # Lazy imports: decorators.py is imported early (events.py imports it)
    # and the platform modules pull more of the package; importing inside
    # the branch keeps module-load order unaffected.
    from .platform import is_platform_request
    from .web_session import (
        SESSION_COOKIE,
        SESSION_ROLLOVER_THRESHOLD_DAYS,
        SessionLifetimeExceeded,
        enforce_session_csrf,
        mint_session_renewal,
        session_expiry_details,
        validate_session,
    )

    cookie_token = request.cookies.get(SESSION_COOKIE)
    if cookie_token and is_platform_request():
        try:
            claims = validate_session(cookie_token)
        except jwt.ExpiredSignatureError:
            logger.warning("Web session cookie expired")
            raise AuthenticationError(  # noqa: B904
                "Session has expired", session_expiry_details(cookie_token)
            )
        except SessionLifetimeExceeded as e:
            # OF-34: the absolute cap is expiry, not malformation — same
            # session_expired discriminator, with the cap timestamps.
            logger.warning("Web session cookie past its absolute lifetime cap")
            raise AuthenticationError(  # noqa: B904
                "Session has expired",
                session_expiry_details(
                    cookie_token,
                    expires_at=e.session_expires_at,
                    last_refreshed_at=e.session_last_refreshed_at,
                ),
            )
        except jwt.InvalidTokenError as e:
            logger.warning(f"Invalid web session cookie: {e}")
            raise AuthenticationError(  # noqa: B904
                "Invalid session", {"code": "invalid_session"}
            )

        # CSRF (spec §11.4: same-origin enforcement + token) gates every
        # cookie-authenticated unsafe-method request.
        if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
            enforce_session_csrf()

        with get_core() as core:
            user = service.get_user_by_id(core._conn, claims["sub"])
        if user is None:
            raise AuthenticationError(
                "Session user no longer exists",
                {"code": "invalid_session", "user_id": claims["sub"]},
            )

        # The Core users row is THE principal (RFC-019 §3.4): a password-
        # minted BFF session is an operator credential — authorization
        # NEVER branches on this lane's locality.
        g.user_id = user.id
        g.username = user.username
        g.is_admin = user.is_admin
        g.auth_method = "web_session"
        g.actor = user.username
        g.actor_type = "operator"
        g.grants = None  # operator sovereignty, same as JWT

        # Rolling renewal (RFC-019 §7, provisional: 30d rolling / 90d
        # absolute): less than half the rolling window left → re-mint
        # with the anchor (absolute cap) and CSRF token preserved; the
        # after_request hook in platform.py sets the new cookie.
        remaining = claims["exp"] - isodatetime.now_unix()
        if remaining < SESSION_ROLLOVER_THRESHOLD_DAYS * 24 * 60 * 60:
            g._mg_session_renew = (mint_session_renewal(claims), claims["csrf"])

        logger.debug(f"Web session authentication successful for user {g.username}")
        return claims  # lane applied and validated

    return None  # lane does not apply


def _try_authenticate_idp_token(token_str: str) -> bool:
    """K3 IdP-token lane (slice spec 2026-12-15): authenticate a Bearer
    that is an IdP ACCESS token as the operator.

    Engagement (decision-of-record): only when identity_mode selects the
    IdP AND the token's UNVERIFIED iss equals the configured issuer —
    local tokens never carry iss, so a present-and-matching iss is the
    discriminator. Signature verification happens here (validate_idp_
    access_token: ES256 via the IdP JWKS, typ at+jwt, iss strict-equal,
    exp, aud ∈ settings.identity_token_audiences — the web client and
    the RFC 8628 device client are both accepted; the set is config,
    decision-of-record provisional(2026-12-15)).

    The mapped principal is the operator via the SAME single-operator
    rule K1 uses (service.get_admin_user — exactly one admin row), with
    g.user_id set to the CORE user uuid (the IdP sub acc_* is not a Core
    uuid). Authority: identical to the JWT lane — actor_type "operator",
    grants None (sovereignty); never wider than the operator lane holds.

    Returns:
        True when the lane authenticated the request (flask.g populated).

        False when the token is not an IdP token (no iss match, none-
        mode) — the caller keeps its own error path with unchanged
        shapes. A PRESENT-iss-matching token that FAILS validation
        raises AuthenticationError (the presented credential failed as
        its own format — no silent fallback to another lane).
    """
    # Lazy imports: decorators.py is imported early (events.py imports it);
    # the idp module pulls Flask blueprints + web_session — same pattern as
    # the platform/web_session lazy imports above.
    from . import idp as idp_module

    try:
        looks_idp = idp_module.looks_like_idp_token(token_str)
    except Exception:  # noqa: BLE001 — discrimination must never crash auth
        return False
    if not looks_idp:
        return False

    # A presented-iss-matching token that FAILS validation is exactly the
    # local lane's failure: AuthenticationError 401, SAME "Invalid token"
    # shape (never a raw PyJWT error 500, never a silent fallback).
    try:
        claims = idp_module.validate_idp_access_token(token_str)
    except jwt.InvalidTokenError as e:
        logger.warning(f"IdP token validation failed: {e}")
        raise AuthenticationError("Invalid token", {"code": "invalid_token"})  # noqa: B904

    with get_core() as core:
        user = idp_module.resolve_operator_user(
            core._conn, claims["sub"], claims.get("username", "")
        )

    g.user_id = user.id
    g.username = user.username
    g.is_admin = user.is_admin
    g.auth_method = "idp_token"
    g.actor = user.username
    g.actor_type = "operator"
    # Operator sovereignty, identical to the JWT lane (RFC-011 SG-11)
    g.grants = None

    logger.debug(
        "IdP token authentication successful for user %s (idp_sub=%s)",
        g.username, claims["sub"],
    )
    return True


def _authenticate_jwt():
    """
    Operator authentication for sensitive operations — the operator
    credential in ANY format (client-platform spec §10.3/§10.6): a
    password-derived Bearer JWT (the v1 format), an IdP access token
    (K3 lane — the §10.2 enroll-app flow presents the device-flow
    token here), or, on the platform surface only, the BFF web session
    cookie (RFC-019 §3.4: a password-minted session is an operator
    credential). API keys are never accepted here.

    Phase 2 makes exactly the enrollment review verbs cookie-reachable on
    the platform surface (the /auth/enrollments twin); phase 6 will
    consolidate this widening when the console re-homes off the legacy
    lane.

    Stores authenticated user information in flask.g:
    - g.user_id: User ID (UUID)
    - g.username: Username
    - g.is_admin: Admin status
    - g.auth_method: "jwt" (Bearer lane) or "web_session" (cookie lane)
    - g.actor / g.actor_type: RFC-010 attribution (username / "operator")

    Returns:
        TokenPayload: The validated JWT token payload (Bearer lane), or a
        types.SimpleNamespace(sub=..., username=..., is_admin=...) built
        from the cookie lane's flask.g values (the only attributes any
        caller reads; payload.exp is read only inside token.py itself).

    Raises:
        AuthenticationError: If no valid operator credential provided. A
            PRESENT-but-invalid Bearer header fails as itself (no cookie
            fallback — a presented credential fails as its own format).
    """
    auth_header = request.headers.get("Authorization")

    # Check for missing header
    if auth_header is None:
        # Operator credential widening (client-platform spec §10.3): no
        # Bearer presented — on the platform surface a BFF session cookie
        # is also an operator credential. Off the platform surface the
        # cookie is never consulted (legacy lane sealing, spec §11.4).
        from .platform import is_platform_request
        from .web_session import SESSION_COOKIE

        cookie_token = request.cookies.get(SESSION_COOKIE)
        if cookie_token and is_platform_request():
            _authenticate_web_session()
            return SimpleNamespace(
                sub=g.user_id,
                username=g.username,
                is_admin=g.is_admin,
            )
        raise AuthenticationError(
            "Missing authorization header",
            {"code": "missing_auth", "expected": "Authorization: Bearer <token>"},
        )

    # Parse Bearer token
    parts = auth_header.split(" ")
    if len(parts) != 2 or parts[0].lower() != "bearer":
        raise AuthenticationError(
            "Invalid authorization header format",
            {"expected": "Authorization: Bearer <token>"}
        )

    jwt_token = parts[1]

    # Validate token and get user ID
    try:
        payload = token.validate_access_token(jwt_token)
    except Exception as e:
        # K3 IdP-token lane: an IdP access token is an operator credential
        # in the §10.3/§10.6 "any format" sense — client-platform §10.2's
        # enroll-app flow presents the device-flow access token HERE (the
        # JWT-gated operator verbs). Same discrimination order as
        # _authenticate_request; a token that is neither format fails with
        # this lane's unchanged error shape.
        if _try_authenticate_idp_token(jwt_token):
            return SimpleNamespace(
                sub=g.user_id,
                username=g.username,
                is_admin=g.is_admin,
            )
        logger.warning(f"Invalid JWT token: {e}")
        raise AuthenticationError(  # noqa: B904
            "Invalid or expired token",
            {"token": jwt_token[:20] + "..."}
        )

    # Store user info in flask.g for consistency with _authenticate_request()
    g.user_id = payload.sub
    g.username = payload.username
    g.is_admin = payload.is_admin
    g.auth_method = "jwt"
    g.actor = payload.username
    g.actor_type = "operator"

    return payload


# ============================================================================
# Auth Required Decorator
# ============================================================================


def auth_required(f):
    """
    Decorator to require authentication for endpoint access.

    Supports two authentication methods:
    1. JWT Token via Authorization: Bearer <token>
    2. API Key via X-API-Key: <api_key>

    Stores authenticated user information in flask.g:
    - g.user_id: User ID (UUID)
    - g.username: Username
    - g.is_admin: Admin status
    - g.auth_method: "jwt" or "api_key"

    Raises:
        AuthenticationError: If no valid authentication provided

    Example:
    ```python
    @auth_required
    def protected_endpoint():
        # Access authenticated user via flask.g
        user_id = g.user_id
        username = g.username
        ...
    ```
    """
    @wraps(f)
    def wrapper(*args, **kwargs):
        # Call shared authentication logic
        _authenticate_request()
        return f(*args, **kwargs)

    return wrapper


# ============================================================================
# Localhost-Only Decorator
# ============================================================================


def localhost_only(f):
    """
    Decorator to restrict endpoint access to localhost only.

    Checks that the request originates from localhost (127.0.0.1, ::1).
    When config.bypass_localhost_check is True, treats requests as non-localhost.

    Raises:
        AuthenticationError: If request is not from localhost

    Example:
    ```python
    @localhost_only
    def sensitive_setup():
        # Only accessible from localhost
        ...
    ```
    """
    @wraps(f)
    def wrapper(*args, **kwargs):
        from ..config import settings

        # When bypass is enabled, skip the localhost check (for testing)
        if settings.bypass_localhost_check:
            return f(*args, **kwargs)

        # Check remote address
        remote_addr = request.remote_addr or ""
        if remote_addr not in {"127.0.0.1", "::1", "localhost"}:
            logger.warning(f"Protected endpoint accessed from non-localhost: {remote_addr}")
            raise AuthenticationError(
                "This endpoint is only accessible from localhost",
                {"remote_addr": remote_addr}
            )

        return f(*args, **kwargs)

    return wrapper


# ============================================================================
# First-Time-Only Decorator
# ============================================================================


def first_time_only(f):
    """
    Decorator to restrict endpoint access to first-time setup only.

    Checks that no admin user exists in the database.
    Used for one-time setup operations like admin registration.

    Raises:
        AuthenticationError: If an admin user already exists

    Example:
    ```python
    @first_time_only
    def admin_registration():
        # Only accessible when no admin exists
        ...
    ```
    """
    @wraps(f)
    def wrapper(*args, **kwargs):
        with get_core() as core:
            has_admin = service.has_admin_user(core._conn)

        # Check if admin already exists
        if has_admin:
            logger.warning("First-time endpoint accessed after setup completed")
            raise AuthenticationError(
                "Setup has already been completed. This endpoint is disabled."
            )

        return f(*args, **kwargs)

    return wrapper
