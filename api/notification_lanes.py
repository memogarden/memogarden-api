"""Creator-binding lanes for the notification/trigger verb family
(Slice A N2 — memo §8, binding).

Every verb write carries a CREATOR — the natural-key half on both
entity types and the writer-partition subject. The four lanes (memo
§8):

- **Operator JWT** (g.auth_method == "jwt"): explicit creator — the
  payload MAY name any creator (console/CLI minting on behalf of an
  app); absent, it defaults to the authenticated operator's own
  principal (g.actor — the username). provisional(2026-12-15): the
  default-to-self reading of "explicit creator" (the operator chooses;
  the common case stays ergonomic).
- **Agent-bound API key** (actor_type == "agent"): creator bound to the
  Agent entity's label — the notifications-auth pattern (events.py).
  When the bound Agent is a client-app Agent (data.app_id present — the
  RFC-018 enrollment mint), the creator is the ENROLLMENT NAME (memo
  §8: "enrolled client_app key → creator bound to the enrollment
  name").
- **Unbound API key**: refused 403 (shares the owning username's
  frame — not a separate principal, RFC-010; the events.py posture).
- **BFF session** (g.auth_method == "web_session", PLATFORM SURFACE
  only): creator bound to the /apps/<slug>/ Referer origin — absent
  Referer fails closed; the Referer host must match the request host
  (the drain session-lane binding, api/handlers/drain.py
  _authorize_session — the CSRF layer proves scheme/port same-origin
  earlier in the chain; this pins host + path).

The RESERVED principal "control" (memo §4 writer partition) names
memogarden-control's evaluation lane. Non-operator lanes can never
bind it: a creator named "control" arrives only through an Agent
labeled "control" (Control's own lane key) or an explicit operator
payload — an app session or enrollment cannot mint as the evaluator.

Writer partition (memo §4, binding): a creator cannot write another
creator's rows. The operator lane is sovereign (SG-11). The "control"
lane is the evaluation-state writer. Enforced by
`authorize_row_writer` in the update/cancel verbs.

Deltas carry the lane stamps the recursion guard reads (memo §7 step
5): metadata.source = "notifications_api" for creator lanes,
"memogarden-control" for the control lane; metadata.lane names the
lane ("operator" | "agent_key" | "enrolled_key" | "session" |
"control").
"""

import json
import logging
import re
from urllib.parse import urlparse

from flask import g, request

from system.exceptions import PermissionDenied

logger = logging.getLogger(__name__)

# Delta stamps (memo §7): the recursion guard reads metadata.source.
SOURCE_API = "notifications_api"
SOURCE_CONTROL = "memogarden-control"

_SESSION_LANE_APP_PATTERN = re.compile(r"^/apps/([^/]+)/")


def _load_agent_row(core) -> dict | None:
    """The bound Agent entity's data for an api-key caller (agent-bound
    keys attribute to the Agent entity uuid, stored core_-prefixed by
    mint convention — match both forms, drain.py precedent)."""
    from utils import uid

    actor = getattr(g, "actor", None)
    if not actor:
        return None
    row = core._conn.execute(
        "SELECT data FROM entity WHERE (uuid = ? OR uuid = ?) AND type = 'Agent'",
        (actor, uid.strip_prefix(actor)),
    ).fetchone()
    if row is None:
        return None
    return json.loads(row["data"]) if row["data"] else {}


def _bind_session_creator() -> str:
    """Session lane: the creator is the /apps/<slug>/ Referer slug
    (drain _authorize_session binding — origin IS the binding)."""
    referer = request.headers.get("Referer")
    if not referer:
        raise PermissionDenied(
            "session-lane notification verbs require a Referer origin "
            "binding (creator = the /apps/<slug>/ page the request came "
            "from); absent Referer fails closed",
            {
                "code": "lane_session_origin_binding",
                "reason": "referer missing",
            },
        )
    parsed = urlparse(referer)
    match = _SESSION_LANE_APP_PATTERN.match(parsed.path or "")
    slug = match.group(1) if match else None
    if not slug:
        raise PermissionDenied(
            "session-lane creator must bind to the Referer's "
            "/apps/<slug>/ path (the origin IS the binding)",
            {
                "code": "lane_session_origin_binding",
                "reason": "referer path does not name an /apps/<slug>/ page",
            },
        )
    referer_host = (parsed.hostname or "").lower()
    request_host = (urlparse(f"//{request.host}").hostname or "").lower()
    if not referer_host or referer_host != request_host:
        raise PermissionDenied(
            "session-lane Referer host must match the request host (same-origin app binding)",
            {
                "code": "lane_session_origin_binding",
                "reason": "referer host does not match the request host",
            },
        )
    return slug


def resolve_creator(core, explicit_creator: str | None) -> tuple[str, str, str]:
    """Resolve (creator, lane, delta_source) for the calling principal.

    Raises PermissionDenied for lanes that cannot participate (unbound
    keys; a session off the platform surface; a non-operator lane
    attempting the reserved control principal).
    """
    auth_method = getattr(g, "auth_method", None)

    if auth_method == "jwt":
        creator = explicit_creator or getattr(g, "actor", None)
        if not creator:
            raise PermissionDenied(
                "operator lane requires an explicit creator when the session carries no principal",
                {"code": "lane_creator_missing"},
            )
        return creator, "operator", SOURCE_API

    if auth_method == "api_key":
        if getattr(g, "actor_type", None) != "agent":
            raise PermissionDenied(
                "notification/trigger verbs require an agent-bound API "
                "key; unbound keys are not separate principals (RFC-010)",
                {"code": "lane_unbound_key"},
            )
        agent_data = _load_agent_row(core)
        if agent_data is None:
            raise PermissionDenied(
                "the presenting key's bound Agent no longer exists",
                {"code": "lane_agent_missing"},
            )
        app_id = agent_data.get("app_id")
        if app_id:
            # Enrolled client_app key → the enrollment name (memo §8).
            creator, lane = app_id, "enrolled_key"
        else:
            label = agent_data.get("label")
            if not label:
                raise PermissionDenied(
                    "the key's bound Agent carries no label to bind a creator from",
                    {"code": "lane_agent_unlabeled"},
                )
            creator, lane = label, "agent_key"
        if creator == "control":
            # An Agent labeled "control" IS the evaluator's lane — that
            # is the one legitimate non-operator path to the reserved
            # principal.
            return creator, "control", SOURCE_CONTROL
        if explicit_creator and explicit_creator != creator:
            raise PermissionDenied(
                "key lanes cannot choose a creator — the credential "
                "binds it (memo §8); mint as the bound principal or use "
                "an operator session",
                {
                    "code": "lane_creator_binding",
                    "bound_creator": creator,
                },
            )
        return creator, lane, SOURCE_API

    if auth_method == "web_session":
        from .middleware.platform import is_platform_request

        if not is_platform_request():
            raise PermissionDenied(
                "the session lane is platform-surface only",
                {"code": "lane_session_off_platform"},
            )
        creator = _bind_session_creator()
        if creator == "control":
            raise PermissionDenied(
                "'control' is the reserved evaluation principal — "
                "app sessions cannot mint as the evaluator",
                {"code": "lane_reserved_creator"},
            )
        if explicit_creator and explicit_creator != creator:
            raise PermissionDenied(
                "the session lane binds the creator to the Referer origin (memo §8)",
                {
                    "code": "lane_creator_binding",
                    "bound_creator": creator,
                },
            )
        return creator, "session", SOURCE_API

    raise PermissionDenied(
        "no participating lane for this credential",
        {"code": "lane_missing", "auth_method": auth_method},
    )


def authorize_row_writer(lane: str, lane_creator: str, row_creator, field_class: str) -> None:
    """Writer partition (memo §4): a creator cannot write another
    creator's rows; the control lane writes evaluation state; creator
    lanes write intent; the operator lane is sovereign.

    field_class is "intent" or "evaluation" — the update verbs dispatch
    per body-field class and call this per class present.
    """
    if lane == "operator":
        return
    row_creator = row_creator or ""
    if field_class == "evaluation":
        if lane != "control":
            raise PermissionDenied(
                "evaluation state (status/status_reason) is the "
                "control lane's write — creator lanes own intent only "
                "(writer partition, memo §4)",
                {"code": "writer_partition_evaluation", "lane": lane},
            )
        return
    # intent
    if lane_creator != row_creator:
        raise PermissionDenied(
            "a creator cannot write another creator's rows (writer partition, memo §4)",
            {
                "code": "writer_partition_creator",
                "lane_creator": lane_creator,
                "row_creator": row_creator,
            },
        )
