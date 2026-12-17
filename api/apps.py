"""Installed-app manifests + /apps/<slug>/ static hosting (client-platform spec §4, §11.2).

Phase 1: static hosting only. An "installed app" is an immediate subdirectory of
settings.apps_dir containing a memogarden.app.yaml manifest (§4.1); its
entry.webapp directory is served verbatim at /apps/<slug>/ on the unified
platform origin. Manifest validation (§4) happens at load time: one bad
install is skipped with a warning, never breaking serving of the others.

Later phases land here too (enrollment = install a package + validate + write
under apps_dir; drain = flush app local stores through the Core API); the
manifest/validation half is deliberately already shaped for them — the
enroller will call load_manifest() then move the directory into apps_dir, and
drain reads manifest["store"] / grants.request to decide what may sync.

Slug rules (§4.2, validate_slug): ^[a-z][a-z0-9]*(-[a-z0-9]+)*$, 1–31 chars,
never a reserved name (SLUG_RESERVED_NAMES — platform paths + RFC-019 name
lists). Uniqueness = directory uniqueness: the manifest slug MUST equal its
directory name, so two installs cannot share a slug on one instance.

Registry (list_installed_apps): process-local cache keyed by apps_dir,
invalidated on the ROOT directory's mtime — creating/removing an app
directory moves it, per-app file edits don't (they only matter at next
rescan). Same service-global assumption as api/candidates_cache.py (one
gunicorn worker × threads). Tests reset via reset_registry_cache().

Serving (§11.2): send_from_directory over the resolved entry.webapp dir —
path-traversal safe by construction (werkzeug safe_join). App service
workers are path-scoped: this handler sends `Service-Worker-Allowed:
/apps/<slug>/` on the sw.js file so the worker can register at its own
prefix; apps MUST NOT register workers above it. HTML and sw.js are served
Cache-Control: no-cache (shells/templates must revalidate), everything else
default caching.
"""

import logging
import re
import threading
from pathlib import Path

import yaml
from flask import Blueprint, jsonify, redirect, request, send_from_directory
from werkzeug.exceptions import NotFound

from .config import settings
from .middleware.platform import SLUG_RESERVED_NAMES

logger = logging.getLogger(__name__)

MANIFEST_FILENAME = "memogarden.app.yaml"

# §4.2 slug pattern — also enforces start-with-a-letter and
# no leading/trailing/consecutive hyphens (the regex anchors reject them).
_SLUG_PATTERN = re.compile(r"^[a-z][a-z0-9]*(-[a-z0-9]+)*$")
_SLUG_MAX_LEN = 31

# §4.1 modes axis — the runtimes an app may declare.
_VALID_MODES = {"webapp", "electron"}


class AppManifestError(Exception):
    """Raised when an installed app's manifest is missing, malformed, or violates §4.

    `reasons` aggregates EVERY violation found in one pass (missing-fields
    reports are one error listing all absent keys, not fail-on-first).
    """

    def __init__(self, reasons: list[str]):
        self.reasons = list(reasons)
        super().__init__("; ".join(self.reasons))


def validate_slug(slug: str) -> list[str]:
    """Return a list of violations (empty = valid). Rules per spec §4.2.

    - regex ^[a-z][a-z0-9]*(-[a-z0-9]+)*$ (also enforces start-with-letter,
      no leading/trailing/double hyphen)
    - length 1–31
    - slug not in SLUG_RESERVED_NAMES
    """
    reasons: list[str] = []
    if not isinstance(slug, str) or not slug:
        return [f"slug must be a non-empty string (got {slug!r})"]
    if len(slug) > _SLUG_MAX_LEN:
        reasons.append(
            f"slug exceeds maximum length: {len(slug)} characters (max {_SLUG_MAX_LEN})"
        )
    if not _SLUG_PATTERN.match(slug):
        reasons.append(
            f"slug {slug!r} violates the §4.2 pattern ^[a-z][a-z0-9]*(-[a-z0-9]+)*$ "
            "(lowercase letters/digits/hyphens, must start with a letter, "
            "no leading/trailing/consecutive hyphens)"
        )
    if slug in SLUG_RESERVED_NAMES:
        reasons.append(f"slug {slug!r} is a reserved name (§4.2 platform/RFC-019 lists)")
    return reasons


def load_manifest(app_dir: Path) -> dict:
    """Load + validate memogarden.app.yaml from app_dir (spec §4.1).

    Aggregates ALL violations into one AppManifestError (`reasons`). On
    success returns the manifest dict with `store` normalized (bool,
    default True) and entry["_webapp_dir_abs"] = str set to the resolved
    entry.webapp directory (verified to exist and stay inside app_dir).
    """
    manifest_path = app_dir / MANIFEST_FILENAME
    if not manifest_path.is_file():
        raise AppManifestError([f"missing {MANIFEST_FILENAME} in {app_dir}"])
    try:
        raw = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise AppManifestError([f"invalid YAML in {manifest_path}: {exc}"]) from exc
    if not isinstance(raw, dict):
        raise AppManifestError(
            [f"manifest must be a YAML mapping (got {type(raw).__name__})"]
        )

    reasons: list[str] = []

    # --- required fields (§4.1): slug, name, version, modes ---
    slug = raw.get("slug")
    if not isinstance(slug, str) or not slug:
        reasons.append("slug is required (non-empty string)")
    name = raw.get("name")
    if not isinstance(name, str) or not name:
        reasons.append("name is required (non-empty string)")
    version = raw.get("version")
    if not isinstance(version, str) or not version:
        reasons.append("version is required (non-empty string) — app semver")
    modes = raw.get("modes")
    if not isinstance(modes, list) or not modes:
        reasons.append("modes is required (non-empty list of runtimes)")
    elif any(mode not in _VALID_MODES for mode in modes):
        invalid = [m for m in modes if m not in _VALID_MODES]
        reasons.append(
            f"modes contains unknown values {invalid}; allowed: {sorted(_VALID_MODES)}"
        )

    if isinstance(slug, str) and slug:
        reasons.extend(validate_slug(slug))
        # §4.2 uniqueness = directory uniqueness: manifest slug MUST equal
        # the directory name under apps_dir.
        if slug != app_dir.name:
            reasons.append(
                f"manifest slug {slug!r} must equal the app directory name "
                f"{app_dir.name!r}"
            )

    # --- electron mode requires an electron_major pin ---
    if isinstance(modes, list) and "electron" in modes:
        electron_major = raw.get("electron_major")
        if not isinstance(electron_major, str) or not electron_major.strip():
            reasons.append(
                'electron_major is required (non-empty string) when modes includes "electron"'
            )

    # --- grants.request (§4.1, RFC-011 axis): required; empty lists allowed ---
    grants = raw.get("grants")
    if not isinstance(grants, dict) or not isinstance(grants.get("request"), dict):
        reasons.append(
            "grants.request is required: 'grants' must be a mapping containing a "
            "'request' mapping"
        )
    else:
        request_grants = grants["request"]
        if not isinstance(request_grants.get("grants"), list):
            reasons.append("grants.request.grants must be a list (may be empty)")
        if not isinstance(request_grants.get("capabilities"), list):
            reasons.append("grants.request.capabilities must be a list (may be empty)")

    # --- store: optional bool, default True; §4.1 forbids conflating it
    # with the app version (independent counters) — extra keys like
    # schema_version are permitted (unknown fields = forward compat). ---
    store = raw.get("store", True)
    if not isinstance(store, bool):
        reasons.append("store must be a boolean")

    # --- entry ---
    entry = raw.get("entry")
    webapp_dir_abs: Path | None = None
    if not isinstance(entry, dict):
        reasons.append("entry is required (mapping of runtime → entry path)")
    else:
        webapp = entry.get("webapp")
        if not isinstance(webapp, str) or not webapp:
            reasons.append("entry.webapp is required (relative path string)")
        else:
            resolved = (app_dir / webapp).resolve()
            app_root = app_dir.resolve()
            if not resolved.is_relative_to(app_root):
                reasons.append(
                    f"entry.webapp {webapp!r} resolves outside the app directory "
                    "(absolute paths and '..' escapes are rejected)"
                )
            elif not resolved.is_dir():
                reasons.append(f"entry.webapp {webapp!r} resolves to a missing directory")
            else:
                webapp_dir_abs = resolved
        if isinstance(modes, list) and "electron" in modes:
            electron_entry = entry.get("electron")
            if not isinstance(electron_entry, str) or not electron_entry:
                reasons.append(
                    'entry.electron is required (relative path string) when modes '
                    'includes "electron"'
                )

    if reasons:
        raise AppManifestError(reasons)

    raw["store"] = store
    entry["_webapp_dir_abs"] = str(webapp_dir_abs)
    return raw


class LoadedApp:
    """An installed app: validated manifest + resolved directories.

    Attributes:
        slug: the validated slug (== app_dir.name, §4.2).
        manifest: the manifest dict (store normalized, entry["_webapp_dir_abs"] added).
        app_dir: the app package root (contains memogarden.app.yaml).
        webapp_dir: resolved entry.webapp dir served at /apps/<slug>/.
        manifest_mtime: mtime of the manifest file when loaded (registry diagnostics).
    """

    __slots__ = ("slug", "manifest", "app_dir", "webapp_dir", "manifest_mtime")

    def __init__(
        self,
        slug: str,
        manifest: dict,
        app_dir: Path,
        webapp_dir: Path,
        manifest_mtime: float,
    ):
        self.slug = slug
        self.manifest = manifest
        self.app_dir = app_dir
        self.webapp_dir = webapp_dir
        self.manifest_mtime = manifest_mtime


# ---------------------------------------------------------------------------
# Installed-app registry (process-local, mtime-invalidated; see module docstring)
# ---------------------------------------------------------------------------

_LOCK = threading.Lock()
_REGISTRY: dict[str, tuple[float, dict[str, LoadedApp]]] = {}


def list_installed_apps() -> dict[str, LoadedApp]:
    """Scan settings.apps_dir for immediate subdirectories with a manifest.

    Cache: keyed by the apps_dir string, rescan only when the ROOT directory's
    mtime moves (install/uninstall moves it; per-app edits don't). Per-app
    failures (AppManifestError, OSError) log a warning with the reasons and
    SKIP that app — one bad install must not break serving the others.
    Returns {slug: LoadedApp}.
    """
    apps_dir_str = str(settings.apps_dir)
    apps_root = Path(apps_dir_str)
    with _LOCK:
        try:
            root_mtime = apps_root.stat().st_mtime
        except OSError as exc:
            logger.warning("apps root %s unreadable (%s); serving no apps", apps_root, exc)
            return {}
        cached = _REGISTRY.get(apps_dir_str)
        if cached is not None and cached[0] == root_mtime:
            return cached[1]

        apps: dict[str, LoadedApp] = {}
        if apps_root.is_dir():
            for child in sorted(apps_root.iterdir()):
                if not child.is_dir() or not (child / MANIFEST_FILENAME).is_file():
                    continue
                try:
                    manifest = load_manifest(child)
                    mtime = (child / MANIFEST_FILENAME).stat().st_mtime
                except AppManifestError as exc:
                    logger.warning(
                        "skipping app %s: invalid manifest: %s",
                        child.name,
                        "; ".join(exc.reasons),
                    )
                    continue
                except OSError as exc:
                    logger.warning("skipping app %s: unreadable (%s)", child.name, exc)
                    continue
                apps[manifest["slug"]] = LoadedApp(
                    slug=manifest["slug"],
                    manifest=manifest,
                    app_dir=child,
                    webapp_dir=Path(manifest["entry"]["_webapp_dir_abs"]),
                    manifest_mtime=mtime,
                )
        _REGISTRY[apps_dir_str] = (root_mtime, apps)
        return apps


def reset_registry_cache() -> None:
    """Drop the cached app registry (tests; the phase-2 enrollment path calls
    this after writing a new install — the mtime check alone would miss a
    same-mtime write)."""
    with _LOCK:
        _REGISTRY.clear()


# ---------------------------------------------------------------------------
# Static hosting blueprint (spec §11.2)
# ---------------------------------------------------------------------------

apps_bp = Blueprint("apps", __name__, url_prefix="/apps")


def _not_found(message: str):
    return jsonify({"error": {"type": "NotFound", "message": message}}), 404


@apps_bp.route("/<slug>", methods=["GET"])
@apps_bp.route("/<slug>/", methods=["GET"], defaults={"filename": "index.html"})
@apps_bp.route("/<slug>/<path:filename>", methods=["GET"])
def serve_app(slug: str, filename: str = "index.html"):
    """Serve a static file from the app's entry.webapp dir (spec §11.2).

    - /apps/<slug> 308-redirects to /apps/<slug>/ (canonical prefix form)
    - unknown slug → 404 NotFound JSON
    - send_from_directory over the resolved webapp dir: path-traversal safe
      by construction (safe_join rejects '..'/absolute components → NotFound)
    - sw.js gets Service-Worker-Allowed: /apps/<slug>/ (path-scoped workers)
    - *.html and sw.js get Cache-Control: no-cache; everything else default
    - PLATFORM surface only — SPA fallback for cold navigation-shaped deep
      links: a static miss whose final segment has no extension serves
      index.html with 200; dotted (asset) misses keep real 404s. The
      legacy lane keeps its pre-fallback 404s.
    """
    # Both /apps/<slug> and /apps/<slug>/ share this endpoint; redirect the
    # bare form to the canonical trailing-slash prefix.
    if request.path == f"/apps/{slug}":
        return redirect(f"/apps/{slug}/", code=308)

    app = list_installed_apps().get(slug)
    if app is None:
        return _not_found(f"unknown app '{slug}'")

    try:
        response = send_from_directory(app.webapp_dir, filename)
    except NotFound:
        # SPA fallback (client-platform spec amendment 2026-12-17, missy
        # impl lane): cold navigation-shaped deep links (/apps/<slug>/
        # log/<uuid> — no dot in the final segment) serve the app shell
        # with 200 instead of a 404 that only a service-worker install
        # could recover. Dotted paths are assets — they keep REAL 404s.
        # Semantics of record: memogarden-missy
        # packages/server/src/serve.ts (static miss → extname check →
        # index.html). PLATFORM SURFACE ONLY: the legacy listener keeps
        # its pre-fallback 404s byte-identically.
        from .middleware.platform import is_platform_request

        if not is_platform_request():
            return _not_found(f"no such file '{filename}' in app '{slug}'")
        last_segment = filename.rsplit("/", 1)[-1]
        if "." in last_segment:
            return _not_found(f"no such file '{filename}' in app '{slug}'")
        try:
            response = send_from_directory(app.webapp_dir, "index.html")
        except NotFound:
            return _not_found(
                f"no such file '{filename}' in app '{slug}' "
                "(and the app ships no index.html)"
            )
        response.headers["Cache-Control"] = "no-cache"
        return response

    if filename.endswith("sw.js"):
        response.headers["Service-Worker-Allowed"] = f"/apps/{slug}/"
    if filename.endswith(".html") or filename.endswith("sw.js"):
        response.headers["Cache-Control"] = "no-cache"
    return response
