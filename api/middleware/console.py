"""Operator Console HTML pages (RFC-015 §4).

Shell routes only: every page is a Tailwind shell that authenticates
client-side and fetches JSON from the governed APIs. No server-side
session, no data access here. Two auth shapes ride the same shells
(client-platform spec §10.6):

- legacy (:8600 surface): localStorage JWT + Bearer, /login entry —
  byte-identical legacy lane (RFC-019 break-glass);
- platform (/operator aliases on the :7400 surface): the BFF cookie
  lane (mg_app_session + X-MG-CSRF), inline sign-in panel entry.

Screens (RFC-015 §4.1 + consolidation addendum):
- /console/triage      Triage review (default)
- /console/scopes      Scopes & grants
- /console/identity    Keys & agents — full management since the
                       2026-11-19 consolidation absorbed the pre-RFC-010
                       /api-keys, /api-keys/new and /agents/ pages
                       (mint agents/keys, bind/unbind, revoke)
- /console/providers   Providers, accounts, run history
- /console/occurrences Occurrence review
- /console/audit       Action audit
- /console/settings    Operator profile + change-password (absorbed
                       the read-only /settings page; the change-password
                       endpoint finally has a UI)
- /console/items       Item browse + keyword/semantic search (2026-11-22)
- /item/<uuid>         Item inspector — unique per-item URL; /console/item
                       (query-string form) redirects here. Scope edits from
                       the inspector cascade to undecided family members.

Retired legacy page URLs redirect here (§4.1 addendum): /api-keys,
/api-keys/new and /agents/ → /console/identity; /settings →
/console/settings; / → /console.

Platform re-home (client-platform spec §11.1/§10.6, §13.1): every page
route also registers an ``/operator`` alias — the reserved platform
path the /console/* migration redirect (platform.py) has targeted since
RFC-019 §11.1 landed. The aliases exist ONLY on the platform surface;
the legacy listener keeps exactly its /console superset. One deliberate
exception: the bare ``/settings`` consolidation redirect stays
legacy-only (its alias would collide with the /operator/settings page;
see the handler).
"""

from flask import Blueprint, abort, redirect, render_template, request

console_bp = Blueprint("console", __name__)


def console_page(rule: str, **options):
    """Register a console page on BOTH surfaces (client-platform spec
    §11.1: "/operator | Operator console (RFC-015 surface, re-homed)").

    The legacy rule keeps the :8600 lane byte-identical (RFC-019
    break-glass); the ``/operator`` alias serves the platform surface —
    where the platform guard already 302s every /console/* path to its
    /operator twin (platform.py), so the alias formula mirrors that
    rewrite exactly: a "/console/..." rule aliases to the same path
    under "/operator"; other rules (the consolidation redirects, the
    /item/<uuid> inspector) alias to "/operator" + rule. One endpoint,
    two URL rules — the same shape as the stacked consolidation
    redirects below.
    """

    def _alias(target: str) -> str:
        if target.startswith("/console"):
            return "/operator" + target[len("/console"):]
        return "/operator" + target

    def decorator(func):
        console_bp.add_url_rule(rule, view_func=func, **options)
        console_bp.add_url_rule(_alias(rule), view_func=func, **options)
        return func

    return decorator


def _surface_redirect(target: str):
    """Redirect to a console page, staying in the URL space that served
    the request: /console targets stay /console on the legacy lane;
    under the /operator aliases they rewrite to /operator (single hop —
    the platform guard would otherwise 302 again)."""
    if request.path.startswith("/operator"):
        if target.startswith("/console"):
            target = "/operator" + target[len("/console"):]
        else:
            target = "/operator" + target
    return redirect(target)


@console_bp.before_request
def _operator_aliases_platform_only():
    """The /operator aliases exist for the PLATFORM surface only (spec
    §11.1 path map). The legacy listener keeps its pre-alias shape:
    /operator/* there 404s like any unknown path (nothing linked it
    before the re-home, and the legacy /console superset is the
    break-glass surface)."""
    if not request.path.startswith("/operator"):
        return None
    # Lazy import: keep the module-load order unaffected (house pattern
    # — decorators.py imports the platform modules lazily for the same
    # reason).
    from .platform import is_platform_request

    if not is_platform_request():
        abort(404)
    return None


@console_page("/console", methods=["GET"])
def console_index():
    """Redirect to the console's default screen (Triage review)."""
    return _surface_redirect("/console/triage")


# ---------------------------------------------------------------------------
# Consolidation redirects (2026-11-19): the legacy auth_views pages are
# retired; old links and bookmarks get a soft landing instead of a 404.
# ---------------------------------------------------------------------------


@console_page("/api-keys", methods=["GET"])
@console_page("/api-keys/new", methods=["GET"])
@console_page("/agents/", methods=["GET"])
def redirect_legacy_identity_pages():
    """Legacy identity pages → the console screen that absorbed them."""
    return _surface_redirect("/console/identity")


@console_bp.route("/settings", methods=["GET"])
def redirect_legacy_settings_page():
    """Legacy settings page → the console settings screen.

    LEGACY LANE ONLY (no /operator alias): the alias would collide with
    the /operator/settings PAGE itself (same URL string, two handlers —
    Werkzeug resolves by registration order, and a self-redirect loop
    is the failure mode). The bare path needs no alias anyway: on the
    platform surface "settings" is defensively reserved (unserved,
    platform.py), and the page lives at /operator/settings directly."""
    return _surface_redirect("/console/settings")


@console_page("/console/triage", methods=["GET"])
def console_triage():
    """Triage review screen (RFC-015 §4.1)."""
    return render_template("console_triage.html")


@console_page("/console/scopes", methods=["GET"])
def console_scopes():
    """Scopes & grants screen (RFC-015 §4.1)."""
    return render_template("console_scopes.html")


@console_page("/item/<uuid>", methods=["GET"])
def console_item(uuid: str):
    """Canonical unique-item URL (2026-11-22): /item/<uuid> on the
    legacy surface, /operator/item/<uuid> on the platform surface.

    Shell only: the uuid is resolved client-side via the operator-
    gated GET /api/v1/items/<uuid>. Facts; entities pending.
    """
    return render_template("console_item.html", item_uuid=uuid)


@console_page("/console/item", methods=["GET"])
def console_item_legacy():
    """Legacy query-string form → canonical /item/<uuid> path."""
    return _surface_redirect(f"/item/{request.args.get('uuid', '')}")


@console_page("/console/items", methods=["GET"])
def console_items():
    """Item browse + keyword/semantic search screen (2026-11-22)."""
    return render_template("console_items.html")


@console_page("/console/documents", methods=["GET"])
def console_documents():
    """Retired standalone page: the artifact-identification review moved
    into the Triage tab (third tab, operator ruling 2026-11-30)."""
    return _surface_redirect("/console/triage")


@console_page("/console/identity", methods=["GET"])
def console_identity():
    """Keys & agents management screen (RFC-015 §4.1 + consolidation addendum)."""
    return render_template("console_identity.html")


@console_page("/console/settings", methods=["GET"])
def console_settings():
    """Operator settings screen: profile + change-password (RFC-015 §3.1)."""
    return render_template("console_settings.html")


@console_page("/console/providers", methods=["GET"])
def console_providers():
    """Providers / accounts / run-history screen (RFC-015 §4.1)."""
    return render_template("console_providers.html")


@console_page("/console/enrollments", methods=["GET"])
def console_enrollments():
    """App enrollment review screen (RFC-018 §8): pending requests,
    approve/reject. The review card sits next to Providers — provider-node
    enrollments BECOME providers; client-app enrollments become Agents
    (client-platform spec §10.5)."""
    return render_template("console_enrollments.html")


@console_page("/console/occurrences", methods=["GET"])
def console_occurrences():
    """Occurrence review screen (RFC-015 §4.1)."""
    return render_template("console_occurrences.html")


@console_page("/console/reconciliation", methods=["GET"])
def console_reconciliation():
    """Reconciliation review screen: statement artifacts + row link
    state. Reads ride GET /api/v1/reconciliation[/<uuid>]; every row
    action is a /mg reconciliation verb (reconcile / unreconcile /
    stmt.explain / stmt.unexplain). Deep link:
    /console/reconciliation?artifact=<uuid> opens the detail view."""
    return render_template("console_reconciliation.html")


@console_page("/console/audit", methods=["GET"])
def console_audit():
    """Action audit screen (RFC-015 §4.1)."""
    return render_template("console_audit.html")
