"""Billy reverse proxy — the platform-surface pass-through to billy's
backend (billy 5.2 webapp migration P1b; impl spec
``notes/billy-impl-spec.md`` §WORK P1b, api-side commit of record: the
P1b ``feat(platform):`` commit on ``feat/billy-proxy``).

The design tension (survey §3–§6, impl spec P1b preamble): pre-flip,
billy's backend stays write-truth while the platform-hosted webapp at
``/apps/billy/`` must reach it for reads (inventory), writes (/cmd) and
SSE. The mechanism derives from artilab option A (commit ``ac67add``):
a served prefix on the platform surface gated by the BFF cookie lane —
adapted from in-process blueprints to a REVERSE PROXY, because billy's
backend is a separate process on ``127.0.0.1:7430``.

Routes (exactly three — fail-closed: anything else under the prefix
passes the reserved-path router and then hits Flask's natural 404):

- ``POST /api/v1/billy/cmd``     — JSON pass-through (body verbatim)
- ``GET  /api/v1/billy/events``  — SSE streaming pass-through
- ``GET  /api/v1/billy/health``  — JSON pass-through

Auth: every proxied route rides the BFF cookie lane via the blueprint's
before_request gate on ``decorators._authenticate_web_session`` — the
artilab pattern with zero new auth code (cookie validation, CSRF
double-submit + same-origin on unsafe methods, g.* identity, rolling
renewal all live there). The lane does not apply (no session cookie, or
off the platform surface) → fail closed 401 ``missing_auth``. API keys
and Bearer JWTs are deliberately NOT accepted: this lane exists for the
hosted webapp, never for CLI/console clients.

Proxy semantics: method, JSON body and upstream status pass verbatim;
SSE streams chunk-by-chunk with no read timeout once headers arrive.
stdlib ``http.client`` only — the api has NO requests/httpx dependency
and gains none. Original request headers are NOT forwarded wholesale
(the platform session cookie must never leak upstream): a deliberate
allowlist (Content-Type / Accept) plus the proxy key header.

Service credential (impl spec P1b, decision-of-record wiring): every
forwarded request carries ``X-Billy-Proxy-Key`` when the key file is
readable. The key lives in a 0600 env file (default
``~/.config/memogarden/agents.d/billy-proxy.env``, credential lane —
same class as ``tada-serve.env``; env var ``BILLY_PROXY_KEY_FILE``
overrides, for tests), read at USE TIME so a rotation lands without a
restart. File format: the first ``BILLY_PROXY_KEY=<hex>`` line wins.
The value is never logged, never echoed, never committed. A read
failure / absent file / missing key line → the header is NOT attached
(enforcement off by design — billy's serve.ts verifies the header WHEN
PRESENT and allows absent, so the legacy lanes keep working) + ONE
once-per-process log line naming the file, never any value.
"""

import http.client
import logging
import os
from pathlib import Path
from urllib.parse import urlsplit

from flask import Blueprint, Response, jsonify, request, stream_with_context

from system.exceptions import AuthenticationError

from .middleware.decorators import _authenticate_web_session

logger = logging.getLogger(__name__)

billy_proxy_bp = Blueprint("billy_proxy", __name__, url_prefix="/api/v1/billy")

# The served prefix this blueprint owns (must stay in lockstep with
# SERVED_API_PREFIXES in middleware/platform.py — the drift-guard test
# pins both).
BILLY_API_PREFIX = "/api/v1/billy"

# Proxy target (impl spec P1b): billy's loopback backend; env override
# exists for tests and scratch runs only.
DEFAULT_TARGET = "http://127.0.0.1:7430"
TARGET_ENV = "BILLY_PROXY_TARGET"

# Key custody (see module docstring).
KEY_FILE_ENV = "BILLY_PROXY_KEY_FILE"
DEFAULT_KEY_FILE = Path("~/.config/memogarden/agents.d/billy-proxy.env")
KEY_LINE_PREFIX = "BILLY_PROXY_KEY="
KEY_HEADER = "X-Billy-Proxy-Key"

# Timeouts (impl spec P1b): connect/first-byte waits are bounded; the
# SSE body stream is long-lived with NO read timeout.
_CONNECT_TIMEOUT_S = 3.05
_FIRST_BYTE_TIMEOUT_S = 30.0
_SSE_READ_CHUNK = 8192

# Anything raised by a connect/request/read against the upstream maps to
# the 502 contract: OSError covers ConnectionRefusedError/TimeoutError,
# http.client.HTTPException covers the protocol-level failures.
_UPSTREAM_ERRORS = (OSError, http.client.HTTPException)

# Once-per-process marker for the key-file-unavailable warning (no value
# is ever logged; see _read_proxy_key).
_KEY_FILE_WARNED = False


# ============================================================================
# Proxy plumbing
# ============================================================================


def _upstream_target() -> tuple[str, int]:
    """The (host, port) to forward to: BILLY_PROXY_TARGET when set, else
    billy's loopback backend."""
    target = os.environ.get(TARGET_ENV) or DEFAULT_TARGET
    parsed = urlsplit(target)
    return parsed.hostname or "127.0.0.1", parsed.port or 80


def _upstream_path() -> str:
    """The upstream sub-path: this request's path with the /api/v1/billy
    prefix stripped (billy serves /cmd /events /health at root), query
    string preserved verbatim when present."""
    sub_path = request.path[len(BILLY_API_PREFIX):] or "/"
    if request.query_string:
        return f"{sub_path}?{request.query_string.decode('utf-8', 'replace')}"
    return sub_path


def _read_proxy_key() -> str | None:
    """Read the proxy key from its custody file at use time.

    Returns the value from the first ``BILLY_PROXY_KEY=`` line, or None
    when the file is absent/unreadable/empty (header not attached —
    enforcement off by design). Never logs, echoes or caches the value;
    the unavailable-file warning fires once per process and names only
    the path.
    """
    global _KEY_FILE_WARNED  # noqa: PLW0603 — deliberate per-process memo

    override = os.environ.get(KEY_FILE_ENV)
    key_file = (
        Path(override).expanduser() if override else DEFAULT_KEY_FILE.expanduser()
    )
    try:
        text = key_file.read_text(encoding="utf-8")
    except OSError:
        if not _KEY_FILE_WARNED:
            _KEY_FILE_WARNED = True
            logger.warning(
                "billy proxy key file unavailable (%s) — %s header not "
                "attached (enforcement off by design)",
                key_file,
                KEY_HEADER,
            )
        return None

    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith(KEY_LINE_PREFIX):
            value = stripped[len(KEY_LINE_PREFIX):].strip()
            if value:
                return value

    if not _KEY_FILE_WARNED:
        _KEY_FILE_WARNED = True
        logger.warning(
            "billy proxy key file has no %s line (%s) — %s header not "
            "attached (enforcement off by design)",
            KEY_LINE_PREFIX.rstrip("="),
            key_file,
            KEY_HEADER,
        )
    return None


def _upstream_headers() -> dict[str, str]:
    """The deliberate forward allowlist: never forward the original
    request's headers wholesale (the platform session cookie and CSRF
    token must not leak upstream). Content-Type / Accept ride verbatim
    for billy's JSON parsing and content negotiation; the proxy key is
    attached when its custody file is readable."""
    headers: dict[str, str] = {"Accept": request.headers.get("Accept", "*/*")}
    content_type = request.headers.get("Content-Type")
    if content_type:
        headers["Content-Type"] = content_type
    key = _read_proxy_key()
    if key is not None:
        headers[KEY_HEADER] = key
    return headers


def _open_upstream(method: str, body: bytes | None = None):
    """Open the upstream connection and send the request.

    Connect bounded at _CONNECT_TIMEOUT_S; the first byte (response
    status line + headers) bounded at _FIRST_BYTE_TIMEOUT_S. Returns
    (conn, response, sock) — sock is the upstream socket captured while
    conn.sock is still attached: for a close-delimited response (no
    Content-Length — exactly billy's /events) py3.13+/3.14's http.client
    decides ``will_close`` and getresponse() "passes the connection to
    the response", detaching conn.sock; the captured socket object stays
    live (the response's fp holds the fd open) and still accepts timeout
    changes, so the caller lifts the SSE read timeout on it. The caller
    owns closing conn and response (both idempotent).

    Raises _UPSTREAM_ERRORS on connect/request/first-byte failure.
    """
    host, port = _upstream_target()
    conn = http.client.HTTPConnection(host, port, timeout=_CONNECT_TIMEOUT_S)
    try:
        conn.connect()
        sock = conn.sock
        sock.settimeout(_FIRST_BYTE_TIMEOUT_S)
        conn.request(method, _upstream_path(), body=body, headers=_upstream_headers())
        response = conn.getresponse()
    except _UPSTREAM_ERRORS:
        conn.close()
        raise
    return conn, response, sock


def _backend_unreachable(exc: Exception) -> tuple[Response, int]:
    """The 502 contract (impl spec P1b): the client's outbox pause
    semantics treat this like a network error. Logged without any key
    material (class name + message only — loopback OSError text)."""
    logger.warning(
        "billy proxy: backend unreachable (%s: %s) — 502",
        type(exc).__name__,
        exc,
    )
    return (
        jsonify(
            ok=False,
            error="billy backend unreachable",
            code="billy_backend_unreachable",
        ),
        502,
    )


# ============================================================================
# Auth gate (the artilab pattern — zero new auth code)
# ============================================================================


@billy_proxy_bp.before_request
def _require_bff_session():
    """Gate EVERY proxied route with the BFF cookie lane.

    decorators._authenticate_web_session validates the mg_app_session
    cookie, enforces CSRF (double-submit + same-origin) on unsafe
    methods, resolves the operator identity into flask.g and flags
    rolling renewal — all zero new auth code. The lane does not apply
    (no session cookie, or off the platform surface) → fail closed 401
    missing_auth: API keys and Bearer JWTs are deliberately not a
    proxy credential (this lane exists for the hosted webapp).
    """
    if _authenticate_web_session() is None:
        raise AuthenticationError(
            "Authentication required",
            {"code": "missing_auth"},
        )


# ============================================================================
# The three proxied routes (fail-closed: nothing else under the prefix)
# ============================================================================


def _proxy_json(method: str) -> Response | tuple[Response, int]:
    """JSON pass-through shared by /cmd (POST) and /health (GET): method,
    body and upstream status verbatim; the upstream body bytes are
    returned as-is (no re-serialization)."""
    body = request.get_data() if method == "POST" else None
    try:
        conn, upstream, _sock = _open_upstream(method, body=body)
    except _UPSTREAM_ERRORS as exc:
        return _backend_unreachable(exc)
    try:
        payload = upstream.read()
        status = upstream.status
        content_type = upstream.getheader("Content-Type") or "application/json"
    except _UPSTREAM_ERRORS as exc:
        return _backend_unreachable(exc)
    finally:
        conn.close()
    return Response(payload, status=status, content_type=content_type)


@billy_proxy_bp.route("/cmd", methods=["POST"])
def proxy_cmd():
    """POST /api/v1/billy/cmd — billy's /cmd op lane (serve.ts:150-215),
    JSON body verbatim, upstream status verbatim."""
    return _proxy_json("POST")


@billy_proxy_bp.route("/health", methods=["GET"])
def proxy_health():
    """GET /api/v1/billy/health — billy's /health (serve.ts:127-134),
    JSON pass-through."""
    return _proxy_json("GET")


@billy_proxy_bp.route("/events", methods=["GET"])
def proxy_events():
    """GET /api/v1/billy/events — billy's SSE stream (serve.ts:136-148),
    chunk-by-chunk pass-through.

    Headers (the first-byte moment) are bounded by
    _FIRST_BYTE_TIMEOUT_S; once they arrive the socket read timeout is
    lifted — the stream is long-lived (impl spec P1b: "SSE long-lived,
    no read timeout"). stream_with_context keeps the request context
    alive across the lazy iteration; direct_passthrough hands the raw
    chunks to the WSGI server without Flask buffering them.
    """
    try:
        conn, upstream, sock = _open_upstream("GET")
    except _UPSTREAM_ERRORS as exc:
        return _backend_unreachable(exc)

    status = upstream.status
    content_type = upstream.getheader("Content-Type") or "text/event-stream"
    # Lift the read timeout on the CAPTURED socket, never conn.sock: for
    # a close-delimited response (no Content-Length — billy's /events)
    # py3.13+/3.14's http.client detaches conn.sock inside getresponse()
    # ("passes the connection to the response"); the captured object
    # stays live (the response's fp holds the fd open) and still accepts
    # the timeout change.
    sock.settimeout(None)  # long-lived stream: no read timeout

    def generate():
        try:
            while True:
                # read1 (NOT read): read(n) is BufferedReader.read — it
                # blocks until exactly n bytes or EOF, so a live SSE
                # stream that sends a small burst and holds the
                # connection open yields nothing until 8 KiB accumulate
                # (found live in the P1 verify: billy's 26-byte connect
                # burst never reached the client). read1 does at most one
                # syscall and returns whatever is available immediately.
                chunk = upstream.read1(_SSE_READ_CHUNK)
                if not chunk:
                    break
                yield chunk
        except _UPSTREAM_ERRORS as exc:
            # Upstream died mid-stream: end the response cleanly (the
            # client's EventSource reconnects on its own semantics).
            logger.warning(
                "billy proxy: upstream SSE stream ended with %s",
                type(exc).__name__,
            )
        finally:
            upstream.close()
            conn.close()

    return Response(
        stream_with_context(generate()),
        status=status,
        content_type=content_type,
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
        direct_passthrough=True,
    )
