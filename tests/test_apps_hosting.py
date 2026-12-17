"""Tests for installed-app manifests + /apps/<slug>/ static hosting (api/apps.py).

Covers client-platform spec §4 (manifest validation, §4.2 slug rules) and
§11.2 (static serving, service-worker header, cache headers). No mocks: apps
are real directories under a tmp_path apps_root wired in via the settings
singleton (monkeypatched) and the module registry cache is reset around
each test.

Serving tests register the apps blueprint locally (the orchestrator wires it
app-wide in api/main.py; the guard makes double registration harmless).
"""

import os

import pytest
import yaml

from api.apps import (
    MANIFEST_FILENAME,
    AppManifestError,
    apps_bp,
    list_installed_apps,
    load_manifest,
    reset_registry_cache,
    validate_slug,
)
from api.config import settings

_DELETE = object()  # sentinel: remove the key from the manifest entirely

_DEFAULT_DIST_CONTENT = {
    "index.html": (
        "<!doctype html><html><head><title>Hello MemoGarden</title></head>"
        "<body><h1>Hello MemoGarden</h1></body></html>"
    ),
    "sw.js": "// hello service worker — scope /apps/<slug>/; passthrough in phase 1.\n",
}


def _make_app_dir(tmp_path, slug="hello", manifest_overrides=None, dist_files=("index.html",)):
    """Build an installed app under tmp_path: <slug>/memogarden.app.yaml + dist files."""
    app_dir = tmp_path / slug
    dist_dir = app_dir / "dist"
    dist_dir.mkdir(parents=True, exist_ok=True)
    manifest = {
        "slug": slug,
        "name": "Hello MemoGarden",
        "version": "1.0.0",
        "modes": ["webapp"],
        "grants": {"request": {"grants": [], "capabilities": ["mg_api", "sse"]}},
        "store": False,
        "entry": {"webapp": "dist/"},
    }
    for key, value in (manifest_overrides or {}).items():
        if value is _DELETE:
            manifest.pop(key, None)
        else:
            manifest[key] = value
    (app_dir / MANIFEST_FILENAME).write_text(yaml.safe_dump(manifest), encoding="utf-8")
    for rel in dist_files:
        target = dist_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(_DEFAULT_DIST_CONTENT.get(rel, f"// asset {rel}\n"), encoding="utf-8")
    return app_dir


@pytest.fixture
def apps_registry(tmp_path, monkeypatch):
    """Point settings.apps_dir at a fresh tmp apps root; reset the registry cache."""
    monkeypatch.setattr(settings, "apps_dir", str(tmp_path))
    reset_registry_cache()
    yield tmp_path
    reset_registry_cache()


@pytest.fixture
def apps_client(flask_app):
    """Test client with the apps blueprint registered.

    The orchestrator wires apps_bp app-wide in api/main.py; until then each
    serving test registers it locally (the guard makes post-integration
    double registration a no-op).
    """
    if "apps" not in flask_app.blueprints:
        flask_app.register_blueprint(apps_bp)
    return flask_app.test_client()


# ---------------------------------------------------------------------------
# validate_slug (§4.2)
# ---------------------------------------------------------------------------

def test_validate_slug_valid():
    for slug in ("hello", "readly", "a", "billy-budget-2"):
        assert validate_slug(slug) == [], slug


def test_validate_slug_invalid():
    pattern_violations = ["Hello", "9lead", "-lead", "trail-", "dou--ble", "a" * 32]
    for slug in pattern_violations:
        reasons = validate_slug(slug)
        assert reasons, slug
    for slug in ("mg", "auth", "apps", "www", "admin", "static"):
        reasons = validate_slug(slug)
        assert reasons, slug
        assert any("reserved" in reason.lower() for reason in reasons), slug


# ---------------------------------------------------------------------------
# load_manifest (§4.1)
# ---------------------------------------------------------------------------

def test_load_manifest_valid(apps_registry):
    # explicit store: false
    app_dir = _make_app_dir(apps_registry, slug="hello")
    manifest = load_manifest(app_dir)
    assert manifest["store"] is False
    webapp_abs = manifest["entry"]["_webapp_dir_abs"]
    assert os.path.isdir(webapp_abs)
    assert os.path.samefile(webapp_abs, app_dir / "dist")

    # default store: True when the key is absent
    default_dir = _make_app_dir(
        apps_registry, slug="plain", manifest_overrides={"store": _DELETE}
    )
    assert load_manifest(default_dir)["store"] is True


def test_load_manifest_missing_fields(apps_registry):
    for required in ("slug", "name", "version", "modes"):
        app_dir = _make_app_dir(
            apps_registry, slug="hello", manifest_overrides={required: _DELETE}
        )
        with pytest.raises(AppManifestError) as excinfo:
            load_manifest(app_dir)
        assert excinfo.value.reasons, required
        assert any(required in reason for reason in excinfo.value.reasons), required


def test_load_manifest_slug_dirname_mismatch(apps_registry):
    app_dir = _make_app_dir(apps_registry, slug="hello", manifest_overrides={"slug": "other"})
    with pytest.raises(AppManifestError) as excinfo:
        load_manifest(app_dir)
    assert any("directory name" in reason for reason in excinfo.value.reasons)


def test_load_manifest_electron_requires_major(apps_registry):
    app_dir = _make_app_dir(
        apps_registry,
        slug="electro",
        manifest_overrides={
            "modes": ["electron"],
            "entry": {"webapp": "dist/", "electron": "dist-electron/main.js"},
        },
    )
    with pytest.raises(AppManifestError) as excinfo:
        load_manifest(app_dir)
    assert any("electron_major" in reason for reason in excinfo.value.reasons)

    pinned = _make_app_dir(
        apps_registry,
        slug="electro",
        manifest_overrides={
            "modes": ["electron"],
            "electron_major": ">=37 <39",
            "entry": {"webapp": "dist/", "electron": "dist-electron/main.js"},
        },
    )
    manifest = load_manifest(pinned)
    assert manifest["electron_major"] == ">=37 <39"


def test_load_manifest_traversal_entry(apps_registry):
    # The escape target EXISTS — rejected for being outside the app dir,
    # not for being missing.
    outside = apps_registry / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("TOP SECRET", encoding="utf-8")

    app_dir = _make_app_dir(
        apps_registry, slug="hello", manifest_overrides={"entry": {"webapp": "../outside"}}
    )
    with pytest.raises(AppManifestError) as excinfo:
        load_manifest(app_dir)
    assert any("outside the app directory" in reason for reason in excinfo.value.reasons)


def test_manifest_version_not_store_schema(apps_registry):
    """§4.1: app version and store schema_version are independent counters.

    Unknown manifest fields are permitted (forward compat) — an extra
    schema_version key must NOT be rejected, and store stays independent.
    """
    app_dir = _make_app_dir(
        apps_registry,
        slug="hello",
        manifest_overrides={"schema_version": "9.9"},
    )
    manifest = load_manifest(app_dir)
    assert manifest["schema_version"] == "9.9"
    assert manifest["version"] == "1.0.0"
    assert manifest["store"] is False


# ---------------------------------------------------------------------------
# list_installed_apps (registry + cache)
# ---------------------------------------------------------------------------

def test_registry_skip_invalid(apps_registry):
    _make_app_dir(apps_registry, slug="good")
    _make_app_dir(apps_registry, slug="bad", manifest_overrides={"slug": "Bad"})
    apps = list_installed_apps()
    assert set(apps) == {"good"}
    assert apps["good"].manifest["slug"] == "good"


def test_registry_cache_respects_mtime(apps_registry):
    _make_app_dir(apps_registry, slug="hello")
    assert set(list_installed_apps()) == {"hello"}

    # Install a second app; force the root mtime to move explicitly in case
    # the filesystem's timestamp granularity would swallow the change.
    _make_app_dir(apps_registry, slug="second")
    root_stat = apps_registry.stat()
    os.utime(apps_registry, (root_stat.st_atime, root_stat.st_mtime + 5))

    apps = list_installed_apps()
    assert set(apps) == {"hello", "second"}


# ---------------------------------------------------------------------------
# /apps/<slug>/ static hosting (§11.2)
# ---------------------------------------------------------------------------

def test_serve_index(apps_registry, apps_client):
    _make_app_dir(apps_registry, slug="hello")
    resp = apps_client.get("/apps/hello/")
    assert resp.status_code == 200
    assert "text/html" in resp.content_type
    assert b"Hello MemoGarden" in resp.data
    assert "no-cache" in resp.headers.get("Cache-Control", "")


def test_serve_redirects_to_slash(apps_registry, apps_client):
    _make_app_dir(apps_registry, slug="hello")
    resp = apps_client.get("/apps/hello")
    assert 300 <= resp.status_code < 400
    assert resp.headers["Location"].endswith("/apps/hello/")


def test_serve_nested_asset(apps_registry, apps_client):
    _make_app_dir(apps_registry, slug="hello", dist_files=("js/app.js",))
    resp = apps_client.get("/apps/hello/js/app.js")
    assert resp.status_code == 200


def test_serve_unknown_slug(apps_registry, apps_client):
    resp = apps_client.get("/apps/nope/")
    assert resp.status_code == 404
    body = resp.get_json()
    assert body["error"]["type"] == "NotFound"
    assert "unknown app" in body["error"]["message"]


def test_serve_missing_file(apps_registry, apps_client):
    _make_app_dir(apps_registry, slug="hello")
    resp = apps_client.get("/apps/hello/missing.txt")
    assert resp.status_code == 404
    assert resp.get_json()["error"]["type"] == "NotFound"


def test_serve_traversal_blocked(apps_registry, apps_client):
    app_dir = _make_app_dir(apps_registry, slug="hello")
    # secret sits in the app dir but OUTSIDE the served dist/
    (app_dir / "secret.txt").write_text("TOP SECRET", encoding="utf-8")
    resp = apps_client.get("/apps/hello/../secret.txt")
    assert resp.status_code == 404
    assert b"TOP SECRET" not in resp.data


def test_serve_sw_header(apps_registry, apps_client):
    _make_app_dir(apps_registry, slug="hello", dist_files=("index.html", "sw.js"))
    resp = apps_client.get("/apps/hello/sw.js")
    assert resp.status_code == 200
    assert resp.headers["Service-Worker-Allowed"] == "/apps/hello/"
    assert "no-cache" in resp.headers.get("Cache-Control", "")


# ---------------------------------------------------------------------------
# SPA fallback for cold navigation-shaped deep links (spec amendment
# 2026-12-17, missy impl lane): on the PLATFORM surface a static miss
# whose final segment carries no extension serves the app shell
# (index.html, 200); dotted (asset) misses keep real 404s. Legacy lane
# keeps its pre-fallback 404s. Semantics of record: memogarden-missy
# packages/server/src/serve.ts.
# ---------------------------------------------------------------------------


@pytest.fixture
def platform_apps_client(flask_app):
    """apps_client with the platform surface forced on (config override)."""
    if "apps" not in flask_app.blueprints:
        flask_app.register_blueprint(apps_bp)
    flask_app.config["PLATFORM_SURFACE"] = True
    return flask_app.test_client()


def test_spa_fallback_serves_shell_on_platform(
    apps_registry, platform_apps_client
):
    _make_app_dir(apps_registry, slug="hello")
    resp = platform_apps_client.get("/apps/hello/log/some-message-uuid")
    assert resp.status_code == 200
    assert "text/html" in resp.content_type
    assert b"Hello MemoGarden" in resp.data
    assert "no-cache" in resp.headers.get("Cache-Control", "")


def test_spa_fallback_multi_segment_deep_link(apps_registry, platform_apps_client):
    _make_app_dir(apps_registry, slug="hello")
    resp = platform_apps_client.get("/apps/hello/a/b/c")
    assert resp.status_code == 200
    assert b"Hello MemoGarden" in resp.data


def test_spa_dotted_missing_asset_stays_404(apps_registry, platform_apps_client):
    _make_app_dir(apps_registry, slug="hello")
    resp = platform_apps_client.get("/apps/hello/js/missing-bundle.js")
    assert resp.status_code == 404
    assert resp.get_json()["error"]["type"] == "NotFound"


def test_spa_fallback_absent_on_legacy(apps_registry, apps_client):
    """Legacy lane keeps its pre-fallback behavior: the same extension-
    less miss 404s off the platform surface (byte-identical lane)."""
    _make_app_dir(apps_registry, slug="hello")
    resp = apps_client.get("/apps/hello/log/some-message-uuid")
    assert resp.status_code == 404
    assert resp.get_json()["error"]["type"] == "NotFound"


def test_spa_dotted_miss_404_on_legacy_too(apps_registry, apps_client):
    _make_app_dir(apps_registry, slug="hello")
    resp = apps_client.get("/apps/hello/js/missing-bundle.js")
    assert resp.status_code == 404


def test_spa_fallback_no_shell_shipped_404(apps_registry, platform_apps_client):
    """An app whose dist lacks index.html cannot fallback — real 404."""
    _make_app_dir(apps_registry, slug="bare", dist_files=("only.js",))
    resp = platform_apps_client.get("/apps/bare/log/deep-link")
    assert resp.status_code == 404
    assert resp.get_json()["error"]["type"] == "NotFound"
