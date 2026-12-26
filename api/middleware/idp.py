"""IdP keystone machinery (K1 login flow + K3 token lane).

Client-platform spec §10 (identity modes) + IdP spec §7 (OIDC surface):
when ``identity_mode = "accounts.memogarden.net"``, the platform login can
redirect to the IdP's /authorize (authorization code + PKCE S256 + state)
and the callback validates and mints the SAME ``mg_app_session`` cookie the
password lane mints (apps need zero changes); independently, the auth
middleware accepts IdP ACCESS tokens as an operator-grade Bearer lane
(K3, slice spec 2026-12-15 — RFC 8628 device-flow clients).

Everything here is INERT while ``identity_mode = "none"`` (the instance
default): the routes 404/405 exactly as before this module existed and the
token lane never engages — the none-mode behavior is byte-identical.

Token reality (verified against memogarden-idp ``mintTokenPair``,
src/db/oidc.ts at 752195f, 2026-12-15):
  - access tokens: ES256 JWTs, JOSE header ``typ: at+jwt`` (plus kid),
    claims iss/sub/username/aud/exp/iat/jti/client_id/scope (+ device_id
    on device-flow tokens); ``aud`` is the MINTING client's id — a string,
    NOT a fixed platform value (web client vs device client differ), so
    the accepted-aud set is config (settings.identity_token_audiences).
  - ID tokens: ES256, header typ "JWT", claims iss/sub/username/
    preferred_username/aud/exp/iat (+ nonce when supplied).
  - the /token response body carries NO ``iss`` field (the IdP applies
    RFC 9207 iss to its /authorize redirect responses, not the token
    body) — issuer assurance comes from the ES256-signed ID token's iss.
  - the token endpoint requires ``token_endpoint_auth_method = "none"``
    (public clients only, IdP spec §7.2): the code exchange sends only
    client_id + code_verifier, no secret.

State/PKCE flow store (mechanism decision-of-record,
provisional(2026-12-15)): a short-TTL signed cookie (``mg_idp_flow``,
HS256 with the Core JWT secret, 10 min, HttpOnly, SameSite=Lax,
Path=/auth) carries {state, verifier, redirect_uri, nonce, next} between
the login entry and the callback. Stateless by choice: gunicorn runs ONE
worker (gunicorn.conf.py), but a restart mid-login would lose an
in-memory store, and a server-side store would need either DDL (fenced)
or Core state. The cookie is bound to the browser that started the flow
(state = CSRF defense, RFC 6749 §10.12); one-time consumption = the
callback clears it, and a replayed code fails single-use at the IdP
(auth codes are 60s, single-use — IdP spec §6.1).
"""

import base64
import hashlib
import json
import logging
import secrets
import time
from urllib.parse import urlencode, urlparse
from urllib.request import Request, urlopen

import jwt
from flask import Blueprint, redirect, request
from werkzeug.exceptions import MethodNotAllowed, NotFound

from system.exceptions import (
    AuthenticationError,
    PermissionDenied,
    ServiceUnavailable,
    ValidationError,
)
from utils import isodatetime

from ..config import settings
from .platform import API_VERSION, is_platform_request
from .web_session import _secure_now, mint_session, set_session_cookies

# Outbound UA: the IdP's Cloudflare edge 403s the default Python-urllib
# user-agent (observed live 2026-12-16 — discovery + token exchange both
# blocked); a named product UA passes. Kept truthful and specific.
_HTTP_UA = f"memogarden-api/{API_VERSION} (IdP keystone)"

logger = logging.getLogger(__name__)

# Flow-store cookie (see module docstring): Path=/auth covers the login
# entry (/auth/login) and the callback (/auth/callback); never leaves that
# prefix. Name is namespaced away from the session/CSRF cookies.
FLOW_COOKIE = "mg_idp_flow"
FLOW_TTL_SECONDS = 600  # 10 min: authorize → consent → callback
_DISCOVERY_TTL_SECONDS = 300  # IdP sends Cache-Control: max-age=300

# Bounded-stale serving (OF-21, phase-1 ride-along 2026-12-26): when an IdP
# fetch fails, the cached discovery document / JWK set keeps being served
# up to this bound — our own IdP, key rotation under our control and rare,
# and the bound covers multi-day WAN loss; beyond it the pre-existing
# error surfaces apply unchanged.
_IDP_STALE_CACHE_SECONDS = 7 * 86400

_HTTP_TIMEOUT_SECONDS = 10

# RFC 8628 device-flow client (IdP half, slice 2026-12-15): pinned by the
# IdP executor and relayed via the parent — deliberately NOT the web
# client (cli_rEo4zcVMD5TCH6MJ). Public in OIDC; the accepted-aud set for
# the K3 lane lives in settings.identity_token_audiences (live config
# carries both ids; this constant is documentation of the second member).
DEVICE_FLOW_CLIENT_ID = "cli_device_operator"

idp_bp = Blueprint("idp", __name__)


# ============================================================================
# Issuer, discovery, JWKS
# ============================================================================


def idp_issuer() -> str:
    """The configured IdP issuer URL.

    identity_mode's non-none value IS the issuer host (spec §3.1: mode
    "accounts.memogarden.net" selects the self-hosted IdP; issuer
    https://accounts.memogarden.net per IdP spec §7.2). Raises when
    identity_mode is "none" — callers only reach this in IdP mode.
    """
    if settings.identity_mode == "none":
        raise RuntimeError("idp_issuer() called with identity_mode='none'")
    return f"https://{settings.identity_mode}"


def _fetch_json(url: str) -> dict:
    """Minimal stdlib HTTP GET → JSON dict (no requests dependency)."""
    req = Request(url, headers={"Accept": "application/json", "User-Agent": _HTTP_UA})
    with urlopen(req, timeout=_HTTP_TIMEOUT_SECONDS) as resp:
        return json.loads(resp.read().decode("utf-8"))


_DISCOVERY_CACHE: dict = {"key": None, "fetched_at": 0.0, "doc": None}


def get_discovery() -> dict:
    """OIDC discovery document (RFC 8414), cached process-local for the
    IdP's Cache-Control TTL (300s).

    Validates that the document's issuer equals the configured issuer
    (mix-up defense) and that the three endpoints K1/K3 need exist.
    Fetch failures serve the cached document while it is bounded-stale
    (within _IDP_STALE_CACHE_SECONDS — the IdP is the online-enhancement
    plane, ruling R2: its unreachability must not degrade localhost/LAN
    operation); beyond the bound they map to ServiceUnavailable (503 +
    Retry-After — the IdP is down or unreachable and nothing served is
    trustworthy; login is a transient failure then).
    """
    issuer = idp_issuer()
    url = f"{issuer}/.well-known/openid-configuration"

    now = time.monotonic()
    if (
        _DISCOVERY_CACHE["key"] == url
        and _DISCOVERY_CACHE["doc"] is not None
        and now - _DISCOVERY_CACHE["fetched_at"] < _DISCOVERY_TTL_SECONDS
    ):
        return _DISCOVERY_CACHE["doc"]

    try:
        doc = _fetch_json(url)
    except Exception as e:  # noqa: BLE001 — bounded-stale or 503 below
        logger.warning("IdP discovery fetch failed for %s: %s", url, e)
        cached_doc = _DISCOVERY_CACHE["doc"]
        if (
            _DISCOVERY_CACHE["key"] == url
            and cached_doc is not None
            and now - _DISCOVERY_CACHE["fetched_at"] < _IDP_STALE_CACHE_SECONDS
        ):
            logger.info(
                "IdP discovery fetch failed; serving bounded-stale discovery "
                "for %s (age %ds)",
                issuer,
                int(now - _DISCOVERY_CACHE["fetched_at"]),
            )
            return cached_doc
        raise ServiceUnavailable(  # noqa: B904
            "Identity provider is unreachable",
            {"code": "idp_unavailable", "issuer": issuer},
        )

    if doc.get("issuer") != issuer:
        logger.warning(
            "IdP discovery issuer mismatch: %r != %r", doc.get("issuer"), issuer
        )
        raise ServiceUnavailable(  # noqa: B904
            "Identity provider issuer mismatch",
            {"code": "idp_issuer_mismatch"},
        )
    for field in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
        if not doc.get(field):
            raise ServiceUnavailable(  # noqa: B904
                "Identity provider discovery document is incomplete",
                {"code": "idp_discovery_incomplete", "missing": field},
            )

    _DISCOVERY_CACHE["key"] = url
    _DISCOVERY_CACHE["fetched_at"] = now
    _DISCOVERY_CACHE["doc"] = doc
    return doc


_JWKS_CACHE: dict = {"fetched_at": 0.0, "jwk_set": None}


def get_jwks_set(refresh: bool = False):
    """The IdP JWK set, fetched through OUR UA'd fetch helper and cached
    process-local for the IdP's Cache-Control TTL (300s).

    FIELD FIX (2026-12-16, operator SSO 500): PyJWKClient's INTERNAL
    fetch runs bare urllib with the default Python-urllib user-agent,
    which the IdP's Cloudflare edge 403s (same block class as the
    discovery finding in decision-11 — the named-UA fix covered only OUR
    fetches; PyJWKClient's network path slipped through). The fetch now
    rides _fetch_json (named UA) and PyJWT's network path is never
    entered: jwt.PyJWKSet.from_dict parses the fetched document and kid
    selection happens here (dual-slot rotation, IdP spec §7.1: active +
    previous key both live in the set).

    OF-21 bounded-stale serving: a failed fetch/parse (including the
    refresh=True unknown-kid refetch) serves the cached set while it is
    within _IDP_STALE_CACHE_SECONDS — token validation then proceeds
    exactly as with a fresh set — and raises the normalized error only
    past the bound.

    Raises:
        jwt.InvalidTokenError: Fetch or parse failure with no
            bounded-stale cache to serve (normalized so every caller's
            error mapping stays single-type).
    """
    jwks_uri = get_discovery()["jwks_uri"]
    now = time.monotonic()
    if (
        not refresh
        and _JWKS_CACHE["jwk_set"] is not None
        and now - _JWKS_CACHE["fetched_at"] < _DISCOVERY_TTL_SECONDS
    ):
        return _JWKS_CACHE["jwk_set"]

    try:
        doc = _fetch_json(jwks_uri)
        jwk_set = jwt.PyJWKSet.from_dict(doc)
    except Exception as e:  # noqa: BLE001 — normalized below
        logger.warning("IdP JWKS fetch failed for %s: %s", jwks_uri, e)
        cached_set = _JWKS_CACHE["jwk_set"]
        if (
            cached_set is not None
            and now - _JWKS_CACHE["fetched_at"] < _IDP_STALE_CACHE_SECONDS
        ):
            logger.info(
                "IdP JWKS fetch failed; serving bounded-stale JWK set "
                "(age %ds)",
                int(now - _JWKS_CACHE["fetched_at"]),
            )
            return cached_set
        raise jwt.InvalidTokenError(f"IdP JWKS unavailable: {e}")  # noqa: B904

    _JWKS_CACHE["fetched_at"] = now
    _JWKS_CACHE["jwk_set"] = jwk_set
    return jwk_set


# ============================================================================
# K3: IdP access-token validation (the operator-grade token lane)
# ============================================================================


def validate_idp_access_token(token: str) -> dict:
    """Validate an IdP ACCESS token (ES256 via JWKS) and return its claims.

    Checks: JOSE header typ == "at+jwt" (RFC 9068 — IdP signJwt), ES256
    signature against the IdP JWKS (kid selection), iss strict-equal the
    configured issuer, exp (PyJWT), aud ∈ the accepted-aud set
    (settings.identity_token_audiences), and the claim shape the IdP
    mints (sub acc_*, username present). NO scope/grant claims are read
    (IdP spec §7.2: tokens carry no RFC-011 grants) — the mapped
    principal gets exactly the operator lane's authority.

    Raises:
        jwt.InvalidTokenError: Anything invalid (expired, wrong issuer,
            wrong aud, bad signature, wrong typ, malformed claims).
    """
    issuer = idp_issuer()

    header = jwt.get_unverified_header(token)
    if header.get("typ") != "at+jwt":
        raise jwt.InvalidTokenError("not an IdP access token (typ at+jwt)")

    signing_key = _signing_key_for(token)

    claims = jwt.decode(
        token,
        signing_key.key,
        algorithms=["ES256"],
        audience=settings.identity_token_audiences,
        issuer=issuer,
        options={
            "require": ["iss", "sub", "aud", "exp", "iat", "username"],
        },
        leeway=30,
    )

    sub = claims.get("sub", "")
    if not isinstance(sub, str) or not sub.startswith("acc_"):
        raise jwt.InvalidTokenError("IdP access token sub is not an account id")

    return claims


def _signing_key_for(token: str):
    """Resolve the IdP signing key for a token's kid over the fetched JWK
    set (no PyJWT network path — see get_jwks_set).

    Selection mirrors PyJWKClient.get_signing_key: match kid across the
    set's sig keys; on a miss, refresh the set ONCE and retry — a kid
    freshly minted by a rotation may postdate the cached fetch (dual-slot
    rotation, IdP spec §7.1). Every failure is a jwt.InvalidTokenError
    (one error type for all callers' mappings).
    """
    kid = jwt.get_unverified_header(token).get("kid")
    if not kid:
        raise jwt.InvalidTokenError("token header has no kid; cannot select the IdP signing key")

    for refresh in (False, True):
        jwk_set = get_jwks_set(refresh=refresh)
        for jwk in jwk_set.keys:
            if jwk.key_id == kid and jwk.public_key_use in ("sig", None):
                return jwk

    raise jwt.InvalidTokenError(f"Unable to find an IdP signing key that matches: {kid!r}")


def looks_like_idp_token(token: str) -> bool:
    """Discriminate (UNVERIFIED) whether a Bearer is an IdP token.

    The K3 lane's discriminator: local access tokens carry NO iss claim;
    IdP tokens always stamp iss = the configured issuer. A signature is
    NEVER trusted here — this only routes the Bearer to the lane that
    will verify it. False for any undecodable token and always in
    none-mode (the lane does not engage off IdP mode).
    """
    if settings.identity_mode == "none":
        return False
    try:
        claims = jwt.decode(token, options={"verify_signature": False})
    except jwt.InvalidTokenError:
        return False
    return claims.get("iss") == idp_issuer()


# ============================================================================
# K1: authorization-code + PKCE flow (login entry, flow store, callback)
# ============================================================================


def build_authorize_url(redirect_uri: str) -> tuple[str, dict]:
    """Build the IdP /authorize redirect (authorization code + PKCE S256).

    Args:
        redirect_uri: The byte-exact redirect_uri to present (one of the
            client's registered URIs — the IdP pins it byte-for-byte on
            /authorize AND /token, IdP spec §9.2).

    Returns:
        (authorize_url, flow) where flow carries the server-side values
        the callback must verify: state, code_verifier, nonce, and the
        redirect_uri used.
    """
    discovery = get_discovery()

    # RFC 7636 §4.1: verifier = 43-128 chars of the unreserved set;
    # token_urlsafe(64) → 86 chars. Challenge = BASE64URL(SHA256(verifier)).
    code_verifier = secrets.token_urlsafe(64)
    code_challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(code_verifier.encode()).digest())
        .rstrip(b"=")
        .decode("ascii")
    )
    state = secrets.token_urlsafe(32)
    nonce = secrets.token_urlsafe(16)

    params = {
        "response_type": "code",
        "client_id": settings.identity_client_id,
        "redirect_uri": redirect_uri,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
        # state REQUIRED for browser clients (IdP §7.1, stricter than RFC
        # 6749); nonce echoed in the ID token for replay binding.
        "state": state,
        "nonce": nonce,
        # openid scope is what makes the IdP mint an ID token (§7.2
        # mintTokenPair: idToken only when the grant has openid).
        "scope": "openid",
    }
    url = f"{discovery['authorization_endpoint']}?{urlencode(params)}"
    flow = {
        "state": state,
        "code_verifier": code_verifier,
        "nonce": nonce,
        "redirect_uri": redirect_uri,
    }
    return url, flow


def mint_flow_cookie(flow: dict, next_path: str) -> str:
    """Sign the flow values into the short-TTL flow-store cookie value."""
    now_ts = isodatetime.now_unix()
    payload = {
        "state": flow["state"],
        "verifier": flow["code_verifier"],
        "redirect_uri": flow["redirect_uri"],
        "nonce": flow["nonce"],
        "next": next_path,
        "iat": now_ts,
        "exp": now_ts + FLOW_TTL_SECONDS,
        "typ": "idp_flow",
    }
    return jwt.encode(payload, settings.jwt_secret_key, algorithm="HS256")


def read_flow_cookie(value: str | None) -> dict:
    """Validate and unwrap the flow-store cookie.

    Raises AuthenticationError when absent/expired/tampered/wrong-lane —
    the callback cannot proceed without the values it must verify.
    """
    if not value:
        raise AuthenticationError(
            "Login flow expired or missing", {"code": "idp_flow_missing"}
        )
    try:
        claims = jwt.decode(
            value,
            settings.jwt_secret_key,
            algorithms=["HS256"],
            options={"require": ["state", "verifier", "redirect_uri", "exp", "iat"]},
        )
    except jwt.ExpiredSignatureError:
        raise AuthenticationError(  # noqa: B904
            "Login flow has expired", {"code": "idp_flow_expired"}
        )
    except jwt.InvalidTokenError:
        raise AuthenticationError(  # noqa: B904
            "Invalid login flow", {"code": "idp_flow_invalid"}
        )
    if claims.get("typ") != "idp_flow":
        raise AuthenticationError(
            "Invalid login flow", {"code": "idp_flow_invalid"}
        )
    return claims


def set_flow_cookie(response, flow_jwt: str) -> None:
    """Attach the flow-store cookie (Path=/auth, HttpOnly, 10 min)."""
    response.set_cookie(
        FLOW_COOKIE,
        value=flow_jwt,
        max_age=FLOW_TTL_SECONDS,
        httponly=True,
        samesite="Lax",
        secure=_secure_now(),
        path="/auth",
    )


def clear_flow_cookie(response) -> None:
    """Consume the flow-store cookie (the callback's one-time consumption:
    a replayed callback has no flow values to verify and no code to
    exchange — the auth code is single-use at the IdP)."""
    response.set_cookie(
        FLOW_COOKIE,
        value="",
        max_age=0,
        expires=0,
        httponly=True,
        samesite="Lax",
        secure=_secure_now(),
        path="/auth",
    )


def exchange_code(code: str, flow: dict) -> dict:
    """Exchange the authorization code at the IdP /token (PKCE, public
    client — no secret; token_endpoint_auth_methods_supported ["none"],
    IdP spec §7.1).

    The redirect_uri must byte-match the one presented at /authorize —
    it rides the flow store (minted at the login entry, byte-identical
    round trip).

    Raises:
        ValidationError: The IdP rejected the exchange (invalid/expired
            code, PKCE mismatch — mapped to a 400 for the browser).
        ServiceUnavailable: The IdP is unreachable.
    """
    discovery = get_discovery()

    body = urlencode({
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": flow["redirect_uri"],
        "client_id": settings.identity_client_id,
        "code_verifier": flow["verifier"],
    }).encode("utf-8")
    req = Request(  # noqa: S310 — fixed https issuer-pinned endpoint
        discovery["token_endpoint"],
        data=body,
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
            "User-Agent": _HTTP_UA,
        },
        method="POST",
    )
    try:
        with urlopen(req, timeout=_HTTP_TIMEOUT_SECONDS) as resp:
            token_resp = json.loads(resp.read().decode("utf-8"))
    except Exception as e:  # noqa: BLE001 — mapped below
        # The IdP's RFC 6749 §5.2 error bodies (invalid_grant for a spent/
        # expired code or PKCE mismatch) and network failures alike end
        # the login attempt; the browser gets a 400 with the IdP's error
        # code when one was returned.
        logger.warning("IdP token exchange failed: %s", e)
        idp_error = None
        try:
            idp_error = json.loads(e.read().decode("utf-8")).get("error")
        except Exception:  # noqa: BLE001 — best-effort error code extraction
            idp_error = None
        raise ValidationError(  # noqa: B904
            "Login could not be completed (authorization code exchange failed)",
            {"code": "idp_exchange_failed", "idp_error": idp_error},
        )

    if not token_resp.get("access_token") or not token_resp.get("id_token"):
        raise ValidationError(
            "Login could not be completed (no tokens returned)",
            {"code": "idp_exchange_failed"},
        )
    return token_resp


def validate_idp_id_token(id_token: str, expected_nonce: str) -> dict:
    """Validate the ID token (the authentication proof) and return claims.

    ES256 via the IdP JWKS, iss strict-equal, aud == the instance's
    client id, exp (5 min TTL, IdP spec §6.1), nonce echo-bound to the
    flow store. The iss check here is the RFC 9207-grade issuer anchor:
    the IdP's token response body carries no iss (see module docstring),
    so the ES256-signed ID token iss IS the mix-up defense.
    """
    issuer = idp_issuer()

    header = jwt.get_unverified_header(id_token)
    if header.get("typ") != "JWT":
        raise jwt.InvalidTokenError("not an IdP ID token")

    signing_key = _signing_key_for(id_token)

    claims = jwt.decode(
        id_token,
        signing_key.key,
        algorithms=["ES256"],
        audience=settings.identity_client_id,
        issuer=issuer,
        options={"require": ["iss", "sub", "aud", "exp", "iat"]},
        leeway=30,
    )

    if expected_nonce and claims.get("nonce") != expected_nonce:
        raise jwt.InvalidTokenError("ID token nonce mismatch")

    return claims


def resolve_operator_user(conn, idp_sub: str, idp_username: str):
    """Map an IdP subject to the Core operator (single-operator rule).

    provisional(2026-12-15), decision-of-record: the IdP's first-party
    user IS the operator — a fully-validated IdP token/ID token maps to
    THE admin users row (service.get_admin_user: exactly one must exist).
    idp_sub/idp_username are accepted for logging only — the users table
    has no idp_sub column (IdP spec §5.4's projection is not landed; NO
    DDL on this store) so nothing is bound yet. Revisit triggers: any
    second IdP user, a second admin row, or the idp_sub migration.
    """
    from . import service

    user = service.get_admin_user(conn)
    if user is None:
        logger.error(
            "IdP login subject mapping failed: no unambiguous admin user "
            "(idp_sub=%s idp_username=%s)", idp_sub, idp_username,
        )
        raise AuthenticationError(
            "IdP identity does not map to an operator account",
            {"code": "idp_operator_mapping_failed"},
        )
    return user


def _safe_next_path(raw: str | None) -> str:
    """Same-origin post-login redirect target: root-relative paths only
    (never protocol-relative "//", never absolute URLs — open-redirect
    guard). Anything else falls back to /."""
    if raw and raw.startswith("/") and not raw.startswith("//"):
        return raw
    return "/"


def _request_origin() -> str:
    """The request's browser-visible origin (https behind the tunnel:
    TLS terminates at cloudflared, which sets X-Forwarded-Proto)."""
    if _secure_now():
        return f"https://{request.host}"
    return f"http://{request.host}"


@idp_bp.route("/auth/login", methods=["GET"])
def idp_login():
    """IdP-mode login entry: 302 to the IdP /authorize (K1 step 2).

    The browser-visible login redirect for IdP mode — webapps point their
    "sign in" lane here (the password lane, POST /auth/session, stays
    fully functional as break-glass in BOTH modes; the fence forbids
    disabling it). PLATFORM-SURFACE ONLY (decision-of-record, cookie-lane
    precedent): on the legacy listener the routes never engage — the
    :8600 surface keeps byte-identical behavior (GET /auth/login 405,
    GET /auth/callback 404) in BOTH modes. redirect_uri:
    settings.identity_redirect_uri when configured, else derived from
    the request origin + /auth/callback (the client-platform §10.4
    shape — it MUST be one of the client's registered URIs or the IdP
    rejects the flow, which is the correct fail-closed answer to a
    mis-registration).

    identity_mode="none" or legacy lane: 405 (the path's pre-existing
    behavior — the legacy POST-only /auth/login rule answers GET with
    MethodNotAllowed).
    """
    if settings.identity_mode == "none" or not is_platform_request():
        raise MethodNotAllowed()

    redirect_uri = settings.identity_redirect_uri or (
        _request_origin() + "/auth/callback"
    )
    authorize_url, flow = build_authorize_url(redirect_uri)
    next_path = _safe_next_path(request.args.get("next"))

    response = redirect(authorize_url, code=302)
    set_flow_cookie(response, mint_flow_cookie(flow, next_path))
    return response


@idp_bp.route("/auth/callback", methods=["GET"])
def idp_callback():
    """OIDC callback (K1 step 3): validate, exchange, mint the SAME BFF
    session cookie the password lane mints, 302 to the app entry.

    Validation order: state (one-time, flow-store bound — CSRF defense),
    code exchange (PKCE verifier + byte-matching redirect_uri), ID token
    (ES256/JWKS, iss, aud, exp, nonce), subject→operator mapping, session
    mint. identity_mode="none" or legacy lane: 404 (no route existed
    here before — byte-identity of the default mode AND the legacy
    surface).
    """
    if settings.identity_mode == "none" or not is_platform_request():
        raise NotFound()

    code = request.args.get("code", "")
    state = request.args.get("state", "")
    if not code or not state:
        raise ValidationError(
            "Callback is missing code/state",
            {"code": "idp_callback_invalid"},
        )

    flow = read_flow_cookie(request.cookies.get(FLOW_COOKIE))

    # State is the flow's CSRF defense (RFC 6749 §10.12): mismatch means
    # this callback did not answer OUR authorize redirect.
    if not secrets.compare_digest(state, flow["state"]):
        raise PermissionDenied(
            "OAuth state mismatch", {"code": "idp_state_mismatch"}
        )

    token_resp = exchange_code(code, flow)
    # ID-token validation failure = failed login (401 AuthenticationError),
    # NEVER a raw 500: a validation trip here — expired token, issuer/
    # audience mismatch, nonce echo failure, or a JWKS fetch failure
    # (normalized to InvalidTokenError by get_jwks_set) — is the login
    # attempt ending, not a server fault. FIELD FIX 2026-12-16: the
    # operator's SSO check 500'd exactly here when the blocked JWKS fetch
    # escaped as an unhandled exception; the Bearer lane already mapped
    # InvalidTokenError to 401 — the callback now does the same.
    try:
        id_claims = validate_idp_id_token(token_resp["id_token"], flow["nonce"])
    except jwt.InvalidTokenError as e:
        logger.warning("IdP login ID-token validation failed: %s", e)
        raise AuthenticationError(  # noqa: B904
            "Login could not be completed (token validation failed)",
            {"code": "idp_token_invalid"},
        )

    from system.core import get_core

    with get_core() as core:
        user = resolve_operator_user(
            core._conn, id_claims["sub"], id_claims.get("username", "")
        )

    session_jwt, csrf_token = mint_session(user)

    target = _safe_next_path(flow.get("next"))
    response = redirect(target, code=302)
    set_session_cookies(response, session_jwt, csrf_token)
    clear_flow_cookie(response)
    logger.info(
        "IdP login completed: user=%s idp_sub=%s", user.username, id_claims["sub"]
    )
    return response


def blueprint_diagnostics() -> dict:  # pragma: no cover — debug helper
    """Non-secret diagnostics for ops (issuer + whether configured)."""
    if settings.identity_mode == "none":
        return {"identity_mode": "none", "issuer": None}
    return {
        "identity_mode": settings.identity_mode,
        "issuer": idp_issuer(),
        "redirect_uri": settings.identity_redirect_uri,
        "audiences": settings.identity_token_audiences,
        "urlparse_sanity": bool(urlparse(idp_issuer()).hostname),
    }
