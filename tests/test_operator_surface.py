"""Operator console platform surface — the /operator re-home (spec
§10.6/§11.1, §13.1 "console routes gain /operator aliases").

Covers, on the platform surface (BFF cookie lane) and against the
legacy invariance:

- /operator page aliases: every console page route (incl. the unique
  /operator/item/<uuid> URL and the consolidation redirects) renders or
  redirects on the platform surface, and /operator/* is platform-ONLY
  (404 on the legacy lane — the legacy superset keeps exactly its
  /console shape).
- /console/* migration redirects now RESOLVE: the guard's 302 target
  is a served page (before the aliases they landed on a Flask 404).
- The console's JSON families ride the cookie lane: triage (incl.
  provenance), items + search (GET /api/v1/items/<uuid> is also missy's
  ride-along inspector lane, by design), scopes overview, calendars
  member-stats, reconciliation, events (pending-review /
  mark-occurred), the providers console family (list / detail /
  accounts / runs / run / scope-policy — /files stays fail-closed),
  the ROOT-level identity families (/agents /api-keys /grants), and
  /auth/me + /auth/change-password.
- CSRF double-submit gates every cookie-authenticated unsafe call.
- /static/console.css serves (the console shells' stylesheet — the
  RESERVED_TOP_LEVEL "static" registry extension).
- Fail-closed posture kept: /api/v1/runs, notifications, triggers,
  providers /files still router-404 WITH a session cookie.

House rules: no mocks — real Flask test client, real database, real
JWTs. Surface detection is REAL (PLATFORM_SURFACE=None): the legacy
client rides base_url 127.0.0.1:8600, the platform client the
mg.ngjunsiang.me public hostname (same as the k2_clients pattern).
"""

import pytest

from api.config import settings

TEST_USERNAME = "testuser"
TEST_PASSWORD = "TestPass123"

_MG_HOST = "mg.ngjunsiang.me"
_PLATFORM_URL = f"http://{_MG_HOST}"
_LEGACY_URL = "http://127.0.0.1:8600"

# Same-origin Origin header for the test client's default base URL.
SAME_ORIGIN = "http://localhost"


@pytest.fixture
def console_clients(flask_app, monkeypatch):
    """(legacy_client, platform_client) via hostname/port surface
    detection — same mechanism as k2_clients (a forced PLATFORM_SURFACE
    is app-global and cannot host both lanes in one test)."""
    flask_app.config["PLATFORM_SURFACE"] = None
    monkeypatch.setattr(settings, "platform_hostnames", [_MG_HOST])
    return flask_app.test_client(), flask_app.test_client()


def _login(platform_client):
    """Password login over the BFF lane; returns (response, csrf)."""
    resp = platform_client.post(
        "/auth/session",
        base_url=_PLATFORM_URL,
        json={"username": TEST_USERNAME, "password": TEST_PASSWORD},
        headers={"Origin": _PLATFORM_URL},
    )
    assert resp.status_code == 200, resp.get_json()
    csrf = resp.get_json()["csrf_token"]
    return resp, csrf


# ============================================================================
# /operator page aliases (platform surface)
# ============================================================================

# Every console PAGE route (recon §2): the ten render_template screens,
# the bare default redirect, the retired documents page, the unique
# /item/<uuid> inspector + its query-string legacy form, and the four
# consolidation redirects.
PAGE_ROUTES = (
    "/operator/triage",
    "/operator/items",
    "/operator/scopes",
    "/operator/identity",
    "/operator/providers",
    "/operator/enrollments",
    "/operator/occurrences",
    "/operator/reconciliation",
    "/operator/audit",
    "/operator/settings",
)


def test_operator_pages_render(console_clients):
    """Every console screen renders 200 under its /operator alias on the
    platform surface."""
    _, platform = console_clients
    for path in PAGE_ROUTES:
        resp = platform.get(path, base_url=_PLATFORM_URL)
        assert resp.status_code == 200, path
        assert resp.mimetype == "text/html", path


def test_operator_default_and_legacy_forms(console_clients):
    """/operator redirects to its default screen; the retired documents
    page and the query-string item form redirect surface-aware (single
    hop into the /operator space — no bounce through /console)."""
    _, platform = console_clients

    resp = platform.get("/operator", base_url=_PLATFORM_URL)
    assert resp.status_code == 302
    assert resp.headers["Location"] == "/operator/triage"

    resp = platform.get("/operator/documents", base_url=_PLATFORM_URL)
    assert resp.status_code == 302
    assert resp.headers["Location"] == "/operator/triage"

    resp = platform.get(
        "/operator/item", base_url=_PLATFORM_URL,
        query_string={"uuid": "soil_abc"},
    )
    assert resp.status_code == 302
    assert resp.headers["Location"] == "/operator/item/soil_abc"


def test_operator_slashed_entry_forms(console_clients):
    """Trailing-slash tolerance on the platform surface (operator-entry
    fix 2026-12-17): the guard's slash normalizer 302s the slashed entry
    form to its slashless rule (/operator/ → /operator), which lands on
    triage exactly like the bare form; slashed page rules get the same
    single strip hop, query strings survive it. Slash-served shapes are
    never stripped: /operator/agents/ keeps its slash (the slashful rule
    IS the served shape — a blind strip would 302-loop against
    Werkzeug's bare→slashed redirect)."""
    _, platform = console_clients

    # The entry form: strip hop, then the console's own default
    # redirect — the same landing as bare /operator.
    resp = platform.get("/operator/", base_url=_PLATFORM_URL)
    assert resp.status_code == 302
    assert resp.headers["Location"] == "/operator"
    resp = platform.get(resp.headers["Location"], base_url=_PLATFORM_URL)
    assert resp.status_code == 302
    assert resp.headers["Location"] == "/operator/triage"
    assert platform.get(
        "/operator/triage", base_url=_PLATFORM_URL
    ).status_code == 200

    # Slashed page rules: one strip hop onto the served rule.
    for slashed, bare in (
        ("/operator/triage/", "/operator/triage"),
        ("/operator/items/", "/operator/items"),
        ("/operator/identity/", "/operator/identity"),
    ):
        resp = platform.get(slashed, base_url=_PLATFORM_URL)
        assert resp.status_code == 302, slashed
        assert resp.headers["Location"] == bare, slashed
        assert platform.get(
            bare, base_url=_PLATFORM_URL
        ).status_code == 200, bare

    # The query string survives the strip hop.
    resp = platform.get(
        "/operator/reconciliation/", base_url=_PLATFORM_URL,
        query_string={"artifact": "core_art1"},
    )
    assert resp.status_code == 302
    assert resp.headers["Location"] == (
        "/operator/reconciliation?artifact=core_art1"
    )

    # A slash-served alias is NOT stripped: /operator/agents/ routes to
    # its consolidation redirect untouched (no normalizer hop in front).
    resp = platform.get("/operator/agents/", base_url=_PLATFORM_URL)
    assert resp.status_code == 302
    assert resp.headers["Location"] == "/operator/identity"


def test_console_slashed_chain_lands_on_triage(console_clients):
    """The /console/ chain end-to-end: /console/ → the guard's RFC-019
    migration rewrite (302 /operator/) → the slash normalizer (302
    /operator) → the console default (302 /operator/triage). Before the
    entry fix the second hop landed on a Werkzeug HTML 404."""
    _, platform = console_clients

    resp = platform.get("/console/", base_url=_PLATFORM_URL)
    assert resp.status_code == 302
    assert resp.headers["Location"] == "/operator/"

    resp = platform.get(resp.headers["Location"], base_url=_PLATFORM_URL)
    assert resp.status_code == 302
    assert resp.headers["Location"] == "/operator"

    resp = platform.get(resp.headers["Location"], base_url=_PLATFORM_URL)
    assert resp.status_code == 302
    assert resp.headers["Location"] == "/operator/triage"

    assert platform.get(
        "/operator/triage", base_url=_PLATFORM_URL
    ).status_code == 200


def test_operator_consolidation_redirects(console_clients):
    """The consolidation redirects exist under /operator: /operator/
    (api-keys|api-keys/new|agents/) → /operator/identity."""
    _, platform = console_clients
    for path in ("/operator/api-keys", "/operator/api-keys/new",
                 "/operator/agents/"):
        resp = platform.get(path, base_url=_PLATFORM_URL)
        assert resp.status_code == 302, path
        assert resp.headers["Location"] == "/operator/identity", path


def test_operator_item_url(console_clients):
    """The unique per-item URL exists under /operator: /operator/item/
    <uuid> renders the inspector shell (the platform twin of
    /item/<uuid>)."""
    _, platform = console_clients
    resp = platform.get(
        "/operator/item/soil_1234-5678", base_url=_PLATFORM_URL,
    )
    assert resp.status_code == 200
    assert resp.mimetype == "text/html"
    # The shell receives the uuid (Jinja-rendered into its bootstrap).
    assert "soil_1234-5678" in resp.get_data(as_text=True)


def test_console_redirects_resolve_on_platform(console_clients):
    """/console/* MUST 302 to /operator/* (RFC-019 §11.1) — and since
    the aliases landed, the redirect TARGET resolves to a served page
    (previously a Flask 404). Walks the guard chain for a page route,
    the unique item URL, and the query-string item form."""
    _, platform = console_clients

    for legacy, alias in (
        ("/console/triage", "/operator/triage"),
        ("/console/enrollments", "/operator/enrollments"),
        ("/console/reconciliation", "/operator/reconciliation"),
    ):
        resp = platform.get(legacy, base_url=_PLATFORM_URL)
        assert resp.status_code == 302, legacy
        assert resp.headers["Location"] == alias, legacy
        followed = platform.get(alias, base_url=_PLATFORM_URL)
        assert followed.status_code == 200, alias

    # /console/item?uuid=X → /operator/item?uuid=X (guard rewrite) →
    # the legacy-form handler → /operator/item/X (single hop).
    resp = platform.get(
        "/console/item", base_url=_PLATFORM_URL,
        query_string={"uuid": "core_xyz"},
    )
    assert resp.status_code == 302
    assert resp.headers["Location"] == "/operator/item?uuid=core_xyz"
    resp = platform.get(
        "/operator/item", base_url=_PLATFORM_URL,
        query_string={"uuid": "core_xyz"},
    )
    assert resp.status_code == 302
    assert resp.headers["Location"] == "/operator/item/core_xyz"
    assert platform.get(
        "/operator/item/core_xyz", base_url=_PLATFORM_URL,
    ).status_code == 200


def test_operator_aliases_absent_on_legacy(console_clients):
    """/operator/* is platform-only (console_bp before_request): the
    legacy listener keeps exactly its /console superset — /operator
    there is an ordinary unknown path (Flask 404, NOT the platform
    router's JSON shape)."""
    legacy, _ = console_clients
    for path in (
        "/operator", "/operator/", "/operator/triage", "/operator/items",
    ):
        resp = legacy.get(path, base_url=_LEGACY_URL)
        assert resp.status_code == 404, path
        assert "unreserved top-level path" not in resp.get_data(as_text=True)


# ============================================================================
# Console JSON families over the BFF cookie lane
# ============================================================================


def _assert_not_router_404(resp, path):
    """A served-but-handler-404 response never carries the router's
    'unreserved top-level path' shape (that would mean the path never
    reached Flask routing). The handler error envelopes vary (structured
    {"error": {message}} vs plain {"error": "<msg>"}) — check both."""
    body = resp.get_json(silent=True) or {}
    err = body.get("error")
    if isinstance(err, dict):
        assert err.get("message") != "unreserved top-level path", path
    else:
        assert err != "unreserved top-level path", path


def test_console_read_families_cookie_lane(console_clients, test_user_app):
    """Every read family a console template fetches returns over the
    BFF cookie lane on the platform surface — the router admits it and
    the session authenticates it. GET /api/v1/items/<uuid> is also
    missy's inspector ride-along (intended side effect, by design).

    The triage queue reads validate their scope argument against the
    store (a fresh test DB has no 'triage' scope), so those accept the
    handler's 400 ValidationError as lane proof: the request reached
    the handler, never 401 (auth) and never the router's 404."""
    _, platform = console_clients
    _login(platform)

    strict_reads = (
        "/api/v1/triage/eval?n=1",
        "/api/v1/scopes/overview",
        "/api/v1/events/pending-review?limit=1",
        "/api/v1/reconciliation?limit=1",
        "/api/v1/artifacts?limit=1",
    )
    for path in strict_reads:
        resp = platform.get(path, base_url=_PLATFORM_URL)
        assert resp.status_code == 200, (path, resp.get_json())

    # Handler-validates-its-args reads: 200 or 400 ValidationError —
    # never 401, never the router shape.
    validating_reads = (
        "/api/v1/triage?limit=1",
        "/api/v1/triage/provenance?limit=1",
        "/api/v1/items/search?limit=1",
    )
    for path in validating_reads:
        resp = platform.get(path, base_url=_PLATFORM_URL)
        assert resp.status_code in (200, 400), (path, resp.get_json())
        if resp.status_code == 400:
            assert resp.get_json()["error"]["type"] == "ValidationError", path
        _assert_not_router_404(resp, path)

    # The items detail lane with an unknown uuid: cookie + router both
    # passed (handler 404, not 401, not the router shape) — the exact
    # call shape missy's inspector makes.
    resp = platform.get(
        "/api/v1/items/soil_00000000-0000-0000-0000-000000000000",
        base_url=_PLATFORM_URL,
    )
    assert resp.status_code == 404
    _assert_not_router_404(resp, "/api/v1/items/<uuid>")

    # Member-stats with an unknown calendar: same lane proof.
    resp = platform.get(
        "/api/v1/calendars/core_00000000-0000-0000-0000-000000000000/member-stats",
        base_url=_PLATFORM_URL,
    )
    assert resp.status_code in (200, 404)
    _assert_not_router_404(resp, "/api/v1/calendars/<uuid>/member-stats")

    # Reconciliation detail: same lane proof.
    resp = platform.get(
        "/api/v1/reconciliation/soil_00000000-0000-0000-0000-000000000000",
        base_url=_PLATFORM_URL,
    )
    assert resp.status_code == 404
    _assert_not_router_404(resp, "/api/v1/reconciliation/<uuid>")

    # /auth/me (Settings profile card) rides /auth, served-reserved.
    resp = platform.get("/auth/me", base_url=_PLATFORM_URL)
    assert resp.status_code == 200
    assert resp.get_json()["username"] == TEST_USERNAME


def test_root_identity_families_cookie_lane(console_clients, test_user_app):
    """The Key&agents + Scopes pages fetch the ROOT-level auth_bp
    families directly (/agents /api-keys /grants — not under /api/v1):
    reads return 200 over the cookie lane; writes gate on CSRF."""
    _, platform = console_clients
    _, csrf = _login(platform)

    for path in ("/agents", "/api-keys/"):
        resp = platform.get(path, base_url=_PLATFORM_URL)
        assert resp.status_code == 200, (path, resp.get_json())

    # GET /grants validates its query params (exactly one of key_id /
    # agent_id); an unknown key_id is a handler 404 — lane proof.
    resp = platform.get(
        "/grants", base_url=_PLATFORM_URL,
        query_string={"key_id": "nonexistent-key"},
    )
    assert resp.status_code in (200, 404), resp.get_json()
    _assert_not_router_404(resp, "/grants?key_id=…")

    # POST /api-keys/ without the double-submit header → CSRF 403.
    resp = platform.post(
        "/api-keys/", base_url=_PLATFORM_URL,
        json={"name": "csrf-probe"},
        headers={"Origin": _PLATFORM_URL},
    )
    assert resp.status_code == 403
    assert resp.get_json()["error"]["details"]["code"] == "csrf_failed"

    # With the header the write passes the lane (mint + revoke, real).
    resp = platform.post(
        "/api-keys/", base_url=_PLATFORM_URL,
        json={"name": "operator-surface-key"},
        headers={"X-MG-CSRF": csrf, "Origin": _PLATFORM_URL},
    )
    assert resp.status_code == 201, resp.get_json()
    key_id = resp.get_json()["id"]

    resp = platform.delete(
        f"/api-keys/{key_id}", base_url=_PLATFORM_URL,
        headers={"X-MG-CSRF": csrf, "Origin": _PLATFORM_URL},
    )
    assert resp.status_code == 200, resp.get_json()

    # Agent mint (the console's "add agent" card) over the same lane.
    resp = platform.post(
        "/agents", base_url=_PLATFORM_URL,
        json={"label": "operator-surface-agent"},
        headers={"X-MG-CSRF": csrf, "Origin": _PLATFORM_URL},
    )
    assert resp.status_code in (200, 201), resp.get_json()

    # DELETE an unknown grant: CSRF passes, the handler 404s — lane
    # proof without baking GrantCreate semantics into this test.
    resp = platform.delete(
        "/grants/nonexistent-grant", base_url=_PLATFORM_URL,
        headers={"X-MG-CSRF": csrf, "Origin": _PLATFORM_URL},
    )
    assert resp.status_code == 404
    _assert_not_router_404(resp, "/grants/<grant_id>")


def test_console_write_families_csrf_gated(console_clients, test_user_app):
    """Cookie-authenticated unsafe calls on the console families gate on
    the double-submit token (spec §11.4): provenance decide and the
    occurrence mark-occurred 403 csrf_failed without X-MG-CSRF and
    reach the HANDLER (404 unknown target, not 403) with it."""
    _, platform = console_clients
    _, csrf = _login(platform)

    for path, body in (
        ("/api/v1/triage/provenance/decide", {"uuid": "soil_x", "verdict": "clear"}),
        ("/api/v1/events/nonexistent-event/mark-occurred", {}),
    ):
        resp = platform.post(
            path, base_url=_PLATFORM_URL, json=body,
            headers={"Origin": _PLATFORM_URL},
        )
        assert resp.status_code == 403, path
        assert resp.get_json()["error"]["details"]["code"] == "csrf_failed", path

        resp = platform.post(
            path, base_url=_PLATFORM_URL, json=body,
            headers={"X-MG-CSRF": csrf, "Origin": _PLATFORM_URL},
        )
        assert resp.status_code != 403, path
        _assert_not_router_404(resp, path)

    # Change-password (Settings card): CSRF-gated the same way; with the
    # header a wrong current password reaches the handler (401), not
    # the CSRF gate.
    resp = platform.post(
        "/auth/change-password", base_url=_PLATFORM_URL,
        json={"current_password": "wrong", "new_password": "NewPass123a"},
        headers={"Origin": _PLATFORM_URL},
    )
    assert resp.status_code == 403
    resp = platform.post(
        "/auth/change-password", base_url=_PLATFORM_URL,
        json={"current_password": "wrong", "new_password": "NewPass123a"},
        headers={"X-MG-CSRF": csrf, "Origin": _PLATFORM_URL},
    )
    assert resp.status_code == 401
    _assert_not_router_404(resp, "/auth/change-password")


def test_providers_console_family_cookie_lane(
    console_clients, test_user_app, auth_headers
):
    """The Providers page's fetch sites over the cookie lane: list +
    detail + run history read 200; a PATCH write gates on CSRF; /files
    (the artifact_write lane) stays router-404."""
    legacy, platform = console_clients

    # Register a provider on the LEGACY lane (the shared app DB makes
    # it visible on the platform surface).
    resp = legacy.post(
        "/api/v1/providers", base_url=_LEGACY_URL,
        json={"name": "console-fam", "transport": "push",
              "description": "operator-surface family test"},
        headers=auth_headers,
    )
    assert resp.status_code == 201, resp.get_json()

    _, csrf = _login(platform)

    resp = platform.get("/api/v1/providers", base_url=_PLATFORM_URL)
    assert resp.status_code == 200
    providers = resp.get_json()["providers"]
    assert any(p["name"] == "console-fam" for p in providers)

    resp = platform.get(
        "/api/v1/providers/console-fam", base_url=_PLATFORM_URL,
    )
    assert resp.status_code == 200

    resp = platform.get(
        "/api/v1/providers/console-fam/runs?limit=10", base_url=_PLATFORM_URL,
    )
    assert resp.status_code == 200

    resp = platform.get(
        "/api/v1/providers/console-fam/accounts", base_url=_PLATFORM_URL,
    )
    assert resp.status_code == 200

    # PATCH (enable/disable toggle) without CSRF → 403; with → handler.
    resp = platform.patch(
        "/api/v1/providers/console-fam", base_url=_PLATFORM_URL,
        json={"enabled": False}, headers={"Origin": _PLATFORM_URL},
    )
    assert resp.status_code == 403
    assert resp.get_json()["error"]["details"]["code"] == "csrf_failed"

    resp = platform.patch(
        "/api/v1/providers/console-fam", base_url=_PLATFORM_URL,
        json={"enabled": False},
        headers={"X-MG-CSRF": csrf, "Origin": _PLATFORM_URL},
    )
    assert resp.status_code == 200, resp.get_json()

    # /files stays fail-closed even with a valid session cookie.
    resp = platform.post(
        "/api/v1/providers/console-fam/files", base_url=_PLATFORM_URL,
        json={}, headers={"X-MG-CSRF": csrf, "Origin": _PLATFORM_URL},
    )
    assert resp.status_code == 404
    assert resp.get_json()["error"]["message"] == "unreserved top-level path"


def test_console_fail_closed_families_stay_404(console_clients, test_user_app):
    """Families with NO console fetch site stay fail-closed even with a
    valid session cookie: /api/v1/runs (the console reads run history
    via /api/v1/providers/<name>/runs), notifications, triggers."""
    _, platform = console_clients
    _login(platform)
    for path in ("/api/v1/runs/some-run", "/api/v1/notifications",
                 "/api/v1/triggers"):
        resp = platform.get(path, base_url=_PLATFORM_URL)
        assert resp.status_code == 404, path
        assert resp.get_json()["error"]["message"] == "unreserved top-level path", path


def test_static_css_served_on_platform(console_clients):
    """/static/console.css (the console shells' stylesheet, base.html)
    serves on the platform surface — the RESERVED_TOP_LEVEL "static"
    registry extension — and unchanged on the legacy lane."""
    legacy, platform = console_clients
    resp = platform.get("/static/console.css", base_url=_PLATFORM_URL)
    assert resp.status_code == 200
    assert resp.mimetype == "text/css"
    assert legacy.get("/static/console.css", base_url=_LEGACY_URL).status_code == 200


def test_legacy_lane_bearer_superset_untouched(console_clients, auth_headers):
    """Legacy-lane invariance: the console JSON families keep their
    pre-existing Bearer JWT access on :8600 (the lanes are additive on
    the platform surface only)."""
    legacy, _ = console_clients
    for path in ("/api/v1/scopes/overview", "/agents", "/api-keys/"):
        resp = legacy.get(path, base_url=_LEGACY_URL, headers=auth_headers)
        assert resp.status_code == 200, (path, resp.get_json())
    # The triage queue validates its scope argument against the store
    # (fresh test DB: no 'triage' scope) — reaching the handler (400)
    # IS the pre-existing superset behavior; 401 would be the regression.
    resp = legacy.get("/api/v1/triage?limit=1", base_url=_LEGACY_URL,
                      headers=auth_headers)
    assert resp.status_code in (200, 400), (resp.status_code, resp.get_json())
    # Legacy console page + its consolidation redirects untouched.
    assert legacy.get("/console/triage", base_url=_LEGACY_URL).status_code == 200
    resp = legacy.get("/api-keys", base_url=_LEGACY_URL)
    assert resp.status_code == 302
    assert resp.headers["Location"] == "/console/identity"
