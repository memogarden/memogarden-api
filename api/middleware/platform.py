"""Platform surface middleware + instance advertisement.

Client-platform spec §3.1/§8/§11 + RFC-019 §11.1: the unified ":7400"
platform surface — one origin serving apps, auth, and platform plumbing
— guarded by a Host allowlist (§11.3), a legacy /console redirect and a
reserved-path router (RFC-019 §11.1), plus the unauthenticated
instance advertisement endpoint (§8.2 GET /-/health).

SCOPING (deliberate, client-platform spec §11): the guards apply ONLY
to platform-surface requests. A request is on the platform surface when
it arrived on the platform listener (request SERVER_PORT ==
settings.platform_port) or its Host hostname is one of the instance's
configured public hostnames (settings.platform_hostnames, webapp mode
over the tunnel). The legacy listener (:8600 gunicorn + :5000 dev) is
NOT the platform surface: it keeps serving its existing superset
(console at /console/*, /api/v1/*, /static/*, /item/*, top-level
/grants /api-keys /agents /health /status) untouched — CLI and console
clients are unaffected until their phases migrate. A config key
``PLATFORM_SURFACE`` on app.config (None = auto-detect, True/False =
force) lets tests and the deploy override detection.
"""

import re
import time
from pathlib import Path
from socket import create_connection
from urllib.parse import urlparse

from flask import Blueprint, Response, current_app, g, jsonify, redirect, request
from werkzeug.exceptions import HTTPException, MethodNotAllowed, NotFound
from werkzeug.routing import RequestRedirect

from utils import uid

from ..config import get_configured_binds, settings

# PRD v0.11 (spec §8.2: api_version in the instance advertisement)
API_VERSION = "0.11"

# ============================================================================
# Reserved namespaces (RFC-019 §11.1 + spec §4.2)
# ============================================================================

# Served-reserved first path segments (RFC-019 §11.1): these route to a
# platform component (present now — /mg /auth /operator — or a later
# phase — /mcp /apps /docs /events /_assets /-). ".well-known" is the
# first segment of /.well-known/... paths (RFC 8615), reserved with
# them. "static" is a REGISTRY EXTENSION (operator-console re-home,
# 2026-12-17): the console page shells (the /operator surface) load the
# precompiled Tailwind bundle at /static/console.css (base.html) and
# Flask's static route is the serving mechanism — the first shared-UI
# asset the platform surface serves (spec §11.1's /_assets role, riding
# the existing route until a move is wanted).
RESERVED_TOP_LEVEL = frozenset({
    "mg", "auth", "mcp", "operator", "apps", "docs", "events",
    "_assets", "-", ".well-known", "static",
})

# Reserved exact paths served by platform plumbing (RFC-019 §11.1; the
# launcher home "/" joins them by operator ruling 2026-12-16 — the
# callback's default post-login landing needs a served root, decision
# provisional(2026-12-16)).
RESERVED_TOP_LEVEL_EXACT = frozenset({"/favicon.ico", "/robots.txt", "/"})

# Defensively reserved (RFC-019 §11.1): UNSERVED — they 404 like every
# unreserved path (they are reserved for slug-blocking, not serving), so
# a legacy /api/... or /settings link can never silently mean something
# else under the new surface.
RESERVED_DEFENSIVE = frozenset({"api", "admin", "settings", "account", "help"})

# Served /api/v1 subsets (operator ruling 2026-12-14, artilab option A; spec
# §11.1 annotation): the reservation protects the API's OWN surface, not a
# wall against first-party apps — artilab's seven gated route families ride
# the BFF cookie lane (auth + CSRF via decorators._authenticate_web_session,
# zero new auth code). /mg verb extensions absorb these families eventually
# (memogarden-api#110 — see the ruling); this lane retires then.
#
# K2 extension (slice spec 2026-12-15, remote-phone pairings-from-anywhere):
# the enrollments blueprint passes as a PREFIX — the blueprint IS the family
# (intake/status/claim public-by-design; list/approve/reject JWT-gated at
# handler top), so every registered path under it is exactly the served set.
# The providers push endpoint does NOT get a prefix (a bare "/api/v1/
# providers" would also pass /run, /files and the registry reads): it is
# matched by the exact-shape pattern below. Mechanism decision-of-record:
# prefix entries for whole-blueprint families, exact-shape regex for
# single-endpoint subsets; methods stay Flask-routing-owned so both surfaces
# answer identically (405 for a wrong method, never a router 404).
#
# Billy extension (billy 5.2 webapp migration P1b, impl spec
# notes/billy-impl-spec.md §WORK P1b): the billy reverse-proxy blueprint
# passed as a PREFIX (same mechanism as the artilab families, commit
# ac67add) — the platform-hosted billy webapp reached billy's backend
# (:7430) through api/billy_proxy.py, gated by the BFF cookie lane. The
# blueprint owns exactly three routes (cmd/events/health). RETIRED at the
# P4 cutover (2026-12-16, flip_id 2b2a26da): Core is write-truth for
# billy (/-/health advertises apps.billy.write_lane), the backend is
# retired, and the prefix admission is removed — the router 404s the
# prefix defensively; the blueprint module was removed outright in the
# post-success cleanup commit (nothing under the prefix is routable on
# either surface).
#
# Operator-console extension (client-platform spec §10.6/§13.1 re-home,
# 2026-12-17): the console's JSON families — every fetch site in
# console_base.html + the console_*.html templates — ride the BFF
# cookie lane on the platform surface. Two /api/v1 read+review families
# (triage incl. provenance/eval; items incl. search — the latter also
# serves missy's GET /api/v1/items/<uuid> inspector lane by design),
# the read-only scopes/reconciliation overviews, the calendar Event
# review blueprint (pending-review + mark-occurred + dismiss), and the
# ROOT-level identity families on auth_bp (the Key&agents + Scopes
# pages fetch /agents /api-keys /grants directly — not under /api/v1).
# The same ruling covers them: session-gated, CSRF on unsafe methods,
# and the operator cookie resolves sovereign exactly like the JWT.
# /api/v1/runs and the notification/trigger families stay fail-closed
# (the console fetches run history via /api/v1/providers/<name>/runs).
SERVED_API_PREFIXES = (
    "/api/v1/artifacts",
    "/api/v1/documents",
    "/api/v1/chains",
    "/api/v1/enrollments",
    "/api/v1/triage",
    "/api/v1/items",
    "/api/v1/scopes",
    "/api/v1/calendars",
    "/api/v1/reconciliation",
    "/api/v1/events",
    "/api-keys",
    "/agents",
    "/grants",
)

# Exact-shape served paths. The mechanism decision-of-record: prefix
# entries for whole-blueprint families, exact-shape regexes for
# single-endpoint subsets (K2, slice spec 2026-12-15). Two regexes:
#
# 1. POST /api/v1/providers/<name>/push — the phone's key-gated ingest
#    endpoint (RFC-018 provider keys carrying the provider_push
#    capability).
#
# 2. The providers console family (operator-console extension,
#    2026-12-17): the Providers page lists providers, reads account/
#    run state, and fires the manual run/verify actions. Shape-matched
#    rather than prefix-admitted so /api/v1/providers/<name>/files
#    (the artifact_write lane, fail-closed by the K2 ruling) STAYS
#    out; the push shape stays regex 1's business. Method admission
#    stays Flask-routing-owned (house rule: a wrong method is a 405,
#    never a router 404) — so the bare shape admits POST (register)
#    too, exactly like every prefix-admitted family.
_SERVED_API_PATH_PATTERNS = (
    re.compile(r"^/api/v1/providers/[^/]+/push$"),
    re.compile(
        r"^/api/v1/providers"
        r"(?:/[^/]+(?:/accounts(?:/[^/]+(?:/(?:verify|run))?)?"
        r"|/runs|/run|/scope-policy)?)?$"
    ),
)


def is_served_api_path(path: str) -> bool:
    """True when path is one of the platform surface's served /api/v1
    subsets: a SERVED_API_PREFIXES prefix (whole-blueprint families) or
    an exact-shape pattern (single-endpoint subsets)."""
    if any(path == p or path.startswith(p + "/") for p in SERVED_API_PREFIXES):
        return True
    return any(p.fullmatch(path) for p in _SERVED_API_PATH_PATTERNS)

# Platform-path slug block (client-platform spec §4.2): names a hosted
# app slug must never take, because platform routing owns them.
PLATFORM_PATH_NAMES = frozenset({
    "mg", "auth", "mcp", "operator", "assets", "apps", "api", "console",
    "admin", "health", "static", "login", "logout", "settings",
})

# RFC-019 §11.2 reserved names — the original list a hostname (or app
# slug, which defers to §11 by name) must avoid, plus the RFC-019
# additions. One combined frozenset.
_RFC_019_S112_ORIGINAL = frozenset({
    "www", "root", "admin", "accounts", "api", "mail", "mx", "smtp",
    "imap", "pop3", "ns1", "ns2", "cdn", "status", "blog", "docs",
    "help", "support", "app", "apps", "auth", "id", "sso", "login",
    "staging", "dev", "vpn", "git", "test", "autodiscover", "autoconfig",
    "schemas",
})
_RFC_019_S112_ADDITIONS = frozenset({
    "wpad", "webmail", "ftp", "sftp", "ssh", "ntp", "time", "oauth",
    "oidc", "token", "static", "assets", "cache", "db", "sql", "ci",
    "build", "gw", "gateway", "home", "lan", "cloud", "remote", "monitor",
    "ns", "rss", "feed",
})
RFC_019_S112_RESERVED_NAMES = _RFC_019_S112_ORIGINAL | _RFC_019_S112_ADDITIONS

# The union a slug must avoid (spec §4.2 defers to RFC-019 §11 by name).
# "-" and ".well-known" can never match a slug regex anyway; subtract
# them for cleanliness.
SLUG_RESERVED_NAMES = (
    PLATFORM_PATH_NAMES
    | RFC_019_S112_RESERVED_NAMES
    | RESERVED_TOP_LEVEL
    | RESERVED_DEFENSIVE
) - {"-", ".well-known"}

# Host allowlist fixed entries (spec §11.3): the loopback names, exact;
# plus the *.memogarden.localhost wildcard below.
_LOCAL_HOSTNAMES = frozenset({"127.0.0.1", "localhost", "memogarden.localhost"})
_LOCALHOST_WILDCARD_SUFFIX = ".memogarden.localhost"


# ============================================================================
# Request Surface Detection
# ============================================================================


def _request_hostname() -> str:
    """The request's Host header hostname, lowercased, port stripped."""
    return (urlparse(f"//{request.host}").hostname or "").lower()


def is_platform_request() -> bool:
    """True if this request arrived on the platform surface listener.

    Order: app.config["PLATFORM_SURFACE"] (None = auto-detect, bool =
    force). Auto-detect: request.environ SERVER_PORT ==
    str(settings.platform_port), or the Host header's hostname (via
    urlparse(f"//{request.host}").hostname, lowercased) is in
    settings.platform_hostnames.
    """
    forced = current_app.config.get("PLATFORM_SURFACE")
    if forced is not None:
        return bool(forced)

    server_port = request.environ.get("SERVER_PORT")
    if server_port is not None and server_port == str(settings.platform_port):
        return True

    return _request_hostname() in {
        h.lower() for h in settings.platform_hostnames
    }


def hostname_allowed(hostname: str) -> bool:
    """Host allowlist (spec §11.3), lowercase compare.

    Allowed: the exact loopback set {127.0.0.1, localhost,
    memogarden.localhost}, any *.memogarden.localhost subdomain
    (endswith ".memogarden.localhost"), or a hostname listed in
    settings.platform_hostnames (the instance's public hostname(s) in
    webapp-over-tunnel mode). Anything else fails closed.
    """
    hostname = (hostname or "").lower()
    if hostname in _LOCAL_HOSTNAMES:
        return True
    if hostname.endswith(_LOCALHOST_WILDCARD_SUFFIX):
        return True
    return hostname in {h.lower() for h in settings.platform_hostnames}


def _path_routes(path: str) -> bool:
    """True when Flask routing serves (or redirects to a served shape
    for) ``path`` — the productivity check behind the trailing-slash
    normalizer (operator-entry fix 2026-12-17). Matched against the
    full app url_map (both lanes' rules are registered app-wide; the
    surface guards decide who serves them).

    Counted as routable: a direct match, a MethodNotAllowed (the path
    SHAPE is served — method admission stays Flask-routing-owned, house
    rule "a wrong method is a 405, never a router 404"), and a
    RequestRedirect (Werkzeug's own slash normalization for slashful
    rules — e.g. the /api-keys consolidation rule). NotFound → False.
    """
    adapter = current_app.url_map.bind("localhost")
    try:
        adapter.match(path)
    except MethodNotAllowed:
        return True
    except RequestRedirect:
        return True
    except NotFound:
        return False
    except HTTPException:  # noqa: BLE001 — any other routing-level error: not routable
        return False
    return True


# ============================================================================
# Middleware
# ============================================================================


def register_platform_middleware(app) -> None:
    """Register the platform-surface before_request/after_request hooks.

    before_request (platform requests only; the legacy lane returns
    None immediately so legacy behavior is untouched):
      1. Host allowlist (§11.3) — fail closed with 403 InvalidHost.
      2. Legacy redirect (RFC-019 §11.1) — /console/* 302s to /operator/*.
      3. Trailing-slash normalization (operator-entry fix 2026-12-17) —
         a slashed form of a slashless reserved rule (/operator/,
         /operator/triage/) 302s to its slashless canonical form.
      4. Reserved-path router (RFC-019 §11.1) — served-reserved (plus
         SERVED_API_PREFIXES) passes through to Flask routing; everything
         else (including the remaining defensively-reserved names, which
         are unserved) 404s.
    after_request — rolling session renewal: when the cookie authn lane
    (decorators.py) flagged g._mg_session_renew (a (session_jwt,
    csrf_token) pair), re-set the session cookies from that value.
    """

    @app.before_request
    def _platform_guard():
        if not is_platform_request():
            return None  # legacy lane — untouched

        # 1. Host allowlist (spec §11.3): any other Host header fails
        #    closed. DNS-rebinding and cross-host scripting stop here.
        if not hostname_allowed(_request_hostname()):
            return jsonify({
                "error": {
                    "type": "InvalidHost",
                    "message": f"Host not allowed: {request.host}",
                }
            }), 403

        # 2. Legacy redirects (RFC-019 §11.1): /console/* MUST 302 to
        #    /operator/* during migration; query string preserved.
        path = request.path
        if path == "/console":
            target = "/operator"
        elif path.startswith("/console/"):
            target = "/operator" + path[len("/console"):]
        else:
            target = None
        if target is not None:
            if request.query_string:
                target = f"{target}?{request.query_string.decode('utf-8', 'replace')}"
            return redirect(target, code=302)

        # 3. Trailing-slash normalization (operator-entry fix
        #    2026-12-17): the console page rules are registered
        #    slashless, so a slashed form (/operator/, /operator/
        #    triage/) fell through this guard (its first segment is
        #    served-reserved → pass) into a Werkzeug HTML 404. When the
        #    STRIPPED path routes and the slashed form itself does not,
        #    302 to the canonical slashless form (query preserved).
        #    Slash-served shapes are never stripped — the /operator/
        #    agents/ consolidation alias and the /apps/<slug>/ hosting
        #    rules register slashful, so both forms route and the check
        #    passes them to Flask untouched (no redirect loop). Paths
        #    whose stripped form doesn't route either (e.g.
        #    /nonsense/) skip the strip and keep their immediate
        #    router 404 in step 4. Known edge: /operator/item/ (the
        #    query-string inspector form with NO uuid) strips to
        #    /operator/item, whose handler redirects back to
        #    /operator/item/ — a browser redirect-guard loop for a
        #    malformed deep link only (every real inspector link
        #    carries a uuid); pre-fix it was a bare 404.
        if path != "/" and path.endswith("/"):
            stripped = path.rstrip("/") or "/"
            if _path_routes(stripped) and not _path_routes(path):
                target = stripped
                if request.query_string:
                    target = (
                        f"{target}?{request.query_string.decode('utf-8', 'replace')}"
                    )
                return redirect(target, code=302)

        # 4. Reserved-path router (RFC-019 §11.1): served-reserved
        #    segments / exact paths (and the narrow served /api/v1
        #    subsets — is_served_api_path: prefix families + the
        #    exact-shape push pattern) pass through to Flask routing;
        #    any unreserved top-level path (and the remaining
        #    defensively-reserved ones, which are unserved) → 404.
        first_segment = path.lstrip("/").split("/", 1)[0]
        if (
            path in RESERVED_TOP_LEVEL_EXACT
            or first_segment in RESERVED_TOP_LEVEL
            or is_served_api_path(path)
        ):
            return None
        return jsonify({
            "error": {
                "type": "NotFound",
                "message": "unreserved top-level path",
            }
        }), 404

    @app.after_request
    def _platform_session_renew(response):
        # Rolling renewal (RFC-019 §7): the cookie authn lane re-minted
        # a near-expiry session; ship the new cookie on the way out.
        renew = getattr(g, "_mg_session_renew", None)
        if renew:
            from . import web_session  # lazy: avoid import cycle at module load

            web_session.set_session_cookies(response, renew[0], renew[1])
        return response


# ============================================================================
# Instance Identity
# ============================================================================

# Per-process memo (spec §8.1/§8.2): stable within the process; the
# on-disk marker makes it stable across processes for a database file.
_INSTANCE_ID: str | None = None


def get_instance_id() -> str:
    """Stable instance identity (spec §8.1/§8.2), memoized per-process.

    The id persists as a uuid4 string in a sibling `instance_id` file
    next to the runtime database (effective_db_path — the db path is
    resolved into settings.database_path at config load, api/config.py,
    so the marker stays next to the runtime db). For ":memory:"
    (tests), a fresh uuid4 per process — module-level memo, stable
    within the process, never touches disk.
    """
    global _INSTANCE_ID
    if _INSTANCE_ID is not None:
        return _INSTANCE_ID

    from ..instance_identity import effective_db_path

    db_path = effective_db_path()
    if db_path and db_path != ":memory:":
        db_file = Path(db_path)
        if db_file.is_file():
            marker = db_file.parent / "instance_id"
            try:
                if marker.is_file():
                    _INSTANCE_ID = marker.read_text(encoding="utf-8").strip()
                if not _INSTANCE_ID:
                    _INSTANCE_ID = uid.generate_uuid()
                    marker.write_text(_INSTANCE_ID, encoding="utf-8")
                return _INSTANCE_ID
            except OSError:
                # Unreadable/unwritable marker: fall back to a
                # process-local id rather than failing /-/health.
                _INSTANCE_ID = uid.generate_uuid()
                return _INSTANCE_ID

    _INSTANCE_ID = uid.generate_uuid()
    return _INSTANCE_ID


# ============================================================================
# Launcher home page (GET /, platform surface only — operator ruling
# 2026-12-16, provisional(2026-12-16))
# ============================================================================


def platform_home_response() -> Response:
    """The platform launcher: the root the callback's default post-login
    landing needs. Minimal inline HTML (no templating introduced — the
    house pattern for platform plumbing pages is the plain-string
    /robots.txt / favicon shape; the auth state reads the session cookie
    read-only).

    App listing comes from the SAME registry /apps/<slug>/ serves from
    (apps.list_installed_apps — apps_dir scan, one bad install skipped),
    so the launcher can never link an app the hosting doesn't serve.

    Above the apps, a "Platform" section lists the operator-facing
    platform services: the Operator console at /operator (operator-entry
    fix 2026-12-17 — the discoverable entry point). /operator is a
    RESERVED platform path (RFC-019 §11.1), not an /apps slug — it lives
    in this section rather than the hosted-apps listing.

    Auth shape: a valid mg_app_session cookie shows a signed-in
    indicator (username from the claims); absent/invalid/expired shows a
    "Sign in" link to /auth/login (the IdP-mode entry; the password lane
    stays reachable from the webapps' own forms).
    """
    import html as _html

    from .web_session import SESSION_COOKIE, validate_session

    signed_in_username: str | None = None
    cookie_token = request.cookies.get(SESSION_COOKIE)
    if cookie_token:
        try:
            claims = validate_session(cookie_token)
            signed_in_username = claims.get("username")
        except Exception:  # noqa: BLE001 — any invalid/expired cookie = signed out
            signed_in_username = None

    # The hosting registry (same source /apps/<slug>/ serves from).
    from ..apps import list_installed_apps

    try:
        installed = list_installed_apps()
    except Exception:  # noqa: BLE001 — the launcher must never 500 on apps
        installed = {}
    app_items = "".join(
        f'<li><a href="/apps/{_html.escape(app.slug)}/">'
        f'{_html.escape(str(app.manifest.get("name") or app.slug))}</a></li>'
        for app in installed.values()
    )
    if not app_items:
        app_items = '<li class="empty">No apps installed</li>'

    # The Operator console (operator-entry fix 2026-12-17): static
    # strings — no user-controlled interpolation, nothing to escape.
    platform_items = (
        '<li><a href="/operator">Operator console</a>'
        ' <span class="note">reserved platform path, not an /apps slug</span></li>'
    )

    if signed_in_username:
        auth_html = (
            f'<p class="auth">Signed in as <strong>'
            f"{_html.escape(signed_in_username)}</strong></p>"
        )
    else:
        auth_html = '<p class="auth"><a href="/auth/login">Sign in</a></p>'

    return Response(
        (
            "<!DOCTYPE html>\n"
            '<html lang="en">\n'
            "<head>\n"
            '<meta charset="utf-8">\n'
            '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
            "<title>MemoGarden</title>\n"
            "<style>\n"
            "body{font-family:system-ui,sans-serif;max-width:40rem;"
            "margin:4rem auto;padding:0 1rem;color:#1a1a1a}\n"
            "h1{font-size:1.6rem}h2{font-size:1.15rem;margin-bottom:.3rem}\n"
            "ul{list-style:none;padding:0}\n"
            "li{margin:.4rem 0}li a{font-size:1.1rem;text-decoration:none}\n"
            "li a:hover{text-decoration:underline}li.empty{color:#666}\n"
            "li .note{color:#666;font-size:.85rem}\n"
            "</style>\n"
            "</head>\n"
            "<body>\n"
            "<h1>MemoGarden</h1>\n"
            f"{auth_html}\n"
            "<h2>Platform</h2>\n"
            "<ul>\n"
            f"{platform_items}\n"
            "</ul>\n"
            "<h2>Apps</h2>\n"
            "<ul>\n"
            f"{app_items}\n"
            "</ul>\n"
            "</body>\n"
            "</html>\n"
        ),
        mimetype="text/html",
    )


# ============================================================================
# Health posture (RFC-007 §3.2 + amendment A8, offline-first Phase-1)
# ============================================================================

# R2 connectivity-mode axis: the instance is online (enhancement) or
# offline (the default stance, fully functional) based on internet
# reachability; degraded is reserved for local data-health impairment
# (see _impairment_active). Probed via plain TCP connects — no DNS, no
# HTTP, no payload: an unreachable internet must cost the probe nothing
# but the connect timeout.
_PROBE_TARGETS = (("1.1.1.1", 443), ("9.9.9.9", 443))
_PROBE_TIMEOUT_S = 2.0
_PROBE_CACHE_TTL_S = 60.0

# Module-level {ts, online} cache: single gthread worker ⇒ per-process
# global is correct (gunicorn.conf.py workers = 1). ts 0.0 = never probed.
_PROBE_CACHE = {"ts": 0.0, "online": False}


def reset_probe_cache():
    """Drop the cached probe result (next /-/health re-probes)."""
    _PROBE_CACHE["ts"] = 0.0
    _PROBE_CACHE["online"] = False


def internet_online() -> bool:
    """One uncached internet-reachability probe.

    TCP connect to 1.1.1.1:443; on failure retry 9.9.9.9:443; 2 s
    timeout per attempt. NEVER raises: a connect failure (or anything
    unexpected) is simply offline — R2's default stance, not an error.

    create_connection is imported at module level precisely so tests
    can stub the connect seam (tests/conftest.py hermetic_health_probe)
    without patching the global socket module.
    """
    try:
        for host, port in _PROBE_TARGETS:
            try:
                conn = create_connection((host, port), timeout=_PROBE_TIMEOUT_S)
            except OSError:
                continue
            try:
                conn.close()
            except OSError:
                pass
            return True
        return False
    except Exception:
        return False


def _cached_online() -> bool:
    """internet_online() behind the 60 s TTL cache (never raises)."""
    now = time.time()
    if now - _PROBE_CACHE["ts"] < _PROBE_CACHE_TTL_S:
        return _PROBE_CACHE["online"]
    try:
        online = internet_online()
    except Exception:
        online = False
    _PROBE_CACHE["ts"] = now
    _PROBE_CACHE["online"] = online
    return online


def _impairment_active() -> bool:
    """True when the server's data-health impairment flag is active —
    the runtime state that puts the api in safe/consistency mode
    (system SystemStatus non-normal: inconsistent / read_only /
    safe_mode), which R2 maps to "degraded" (local server impaired,
    temporary operation only).

    FINDING (Phase-1 spec asked this be verified, not invented): there
    is NO in-process accessor for that flag. init_system() computes the
    status at startup and api/main.py::initialize_database logs it and
    DISCARDS the value; the /status route recomputes it per request
    with schema/migration side effects — not callable from a cheap,
    side-effect-free health handler — and hardcodes "normal" under
    TESTING. Until a startup status holder lands (W4 follow-up), this
    returns False and /-/health can never truthfully report "degraded";
    the arm below stays so the R2 vocabulary is already wired. Tests
    exercise the arm by monkeypatching THIS seam — not by fabricating
    state elsewhere.
    """
    return False


def _connectivity_mode() -> str:
    """The R2 mode for the advertisement: "degraded" outranks the
    connectivity axis; otherwise the cached probe decides
    "online" / "offline". Never raises — a probe failure degrades to
    "offline" (the default stance) and never touches the rest of the
    response."""
    if _impairment_active():
        return "degraded"
    try:
        return "online" if _cached_online() else "offline"
    except Exception:
        return "offline"


# ============================================================================
# Platform Blueprint
# ============================================================================


platform_bp = Blueprint("platform", __name__)


@platform_bp.route("/-/health", methods=["GET"])
def instance_health():
    """Instance advertisement (spec §8.2) — unauthenticated by design.

    The first thing any client-platform app calls: it learns the
    instance's identity (instance_id), which identity lane is active
    (identity_mode — clients MUST learn it from here, spec §3.1), the
    platform API version, and a display name. No credential required:
    the advertisement is public plumbing.

    Slice 5.1c C4 (additive, provisional(2026-12-14) flip contract §7.2):
    when the operator has flipped at least one app (`[apps.<slug>]
    write_lane = true` in the platform config.toml), the payload gains
    ``apps: {<slug>: {"write_lane": true}}`` — ONLY flipped apps are
    listed (a configured app with write_lane false is omitted, and the
    whole ``apps`` key is omitted when none is flipped). The webapp
    write lane activates ONLY when advertised; un-flipped payloads are
    byte-identical to the pre-C4 shape.

    Offline-first Phase-1 posture fields (RFC-007 §3.2 + amendment A8;
    R2 vocabulary):
    - ``binds``: the configured "host:port" binds, parsed exactly like
      gunicorn.conf.py (see api.config.get_configured_binds).
    - ``mode``: "online" | "offline" | "degraded". Degraded = the
      data-health impairment flag is active (_impairment_active — no
      live accessor yet, so unreachable today); otherwise the cached
      internet probe decides online/offline (60 s TTL, never raises,
      never affects the rest of the response).

    Returns exactly:
        {"status": "ok", "instance_id": "<uuid>",
         "identity_mode": "none" | "accounts.memogarden.net",
         "api_version": "0.11", "instance_name": "...",
         "binds": ["host:port", …], "mode": "online"|"offline"|"degraded"}
        [+ "apps": {"<slug>": {"write_lane": true}}, …]   # flipped apps only
    """
    flipped_apps = {
        slug: {"write_lane": bool(cfg.get("write_lane"))}
        for slug, cfg in getattr(settings, "apps", {}).items()
        if isinstance(cfg, dict) and cfg.get("write_lane")
    }
    payload = {
        "status": "ok",
        "instance_id": get_instance_id(),
        "identity_mode": settings.identity_mode,
        "api_version": API_VERSION,
        "instance_name": settings.instance_name,
        "binds": get_configured_binds(),
        "mode": _connectivity_mode(),
    }
    if flipped_apps:
        payload["apps"] = flipped_apps
    return jsonify(payload), 200


@platform_bp.route("/-/identity", methods=["GET"])
def instance_identity_document():
    """The identity document (server-identity spec §4) — unauthenticated
    reserved path, Cache-Control: no-store.

    The VERIFY step of the server-identity handshake: clients match
    every pinned field (instance_id, pubkey, tls_ca_fingerprint) against
    their pin; tls_leaf_fingerprint is informative (leaf re-mints are
    normal). With ``?nonce=<hex>`` (32-128 LOWERCASE hex, uppercase
    rejected without normalization — the grammar of record) the payload
    gains the ACTIVE PROOF: an Ed25519 signature over the exact ASCII
    string ``"<nonce-hex>:<instance_id>"`` with the instance identity
    key — the holder-of-key check that makes loopback recognition
    handshake-only. Malformed nonce → 400; absent nonce → the document
    without proof (the discovery shape; clients ALWAYS send the nonce
    when establishing or refreshing a pin, spec §4 usage rule).

    TLS fingerprints read ca.crt/leaf.crt under settings.tls_dir and are
    null when absent (documented deviation — the document stays servable
    before CA provisioning).
    """
    import base64

    from ..instance_identity import (
        get_instance_identity,
        identity_proof_string,
        sign_with_instance_key,
        tls_cert_fingerprints,
        validate_nonce,
    )

    # Grammar gate BEFORE any signature is produced — the endpoint is a
    # signing oracle for caller-chosen nonces, so the grammar caps what
    # it will sign (spec §3 nonce rule; satellite spec §7's gate order
    # is the satellite's own listener, Phase 2 — this surface keeps the
    # platform Host allowlist as its outer gate).
    nonce = request.args.get("nonce")
    if nonce is not None:
        validate_nonce(nonce)

    identity = get_instance_identity()
    ca_fingerprint, leaf_fingerprint = tls_cert_fingerprints()
    payload = {
        "instance_id": get_instance_id(),
        "pubkey": identity.pubkey_b64,
        "key_id": identity.key_id,
        "tls_ca_fingerprint": ca_fingerprint,
        "tls_leaf_fingerprint": leaf_fingerprint,
        "api_version": API_VERSION,
        "identity_mode": settings.identity_mode,
    }
    if nonce is not None:
        sig = sign_with_instance_key(
            identity_proof_string(nonce, payload["instance_id"]).encode("ascii")
        )
        payload["proof"] = {
            "nonce": nonce,
            "sig": base64.b64encode(sig).decode("ascii"),
        }
    response = jsonify(payload)
    # Identity documents are never cached (spec §4).
    response.headers["Cache-Control"] = "no-store"
    return response, 200


@platform_bp.route("/robots.txt", methods=["GET"])
def robots_txt():
    """robots.txt (RFC-019 §11.1 reserved-exact): a personal system —
    disallow everything."""
    return Response("User-agent: *\nDisallow: /\n", mimetype="text/plain")


@platform_bp.route("/favicon.ico", methods=["GET"])
def favicon_ico():
    """favicon.ico (RFC-019 §11.1 reserved-exact): the route exists so
    the reserved path is served explicitly by the platform (not left to
    the unreserved-path 404); a real icon is phase-3 polish."""
    return ("", 404)
