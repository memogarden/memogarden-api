"""Notification lifecycle verbs (withdraw / retire / create / update).

The lifecycle verbs on the Notification attention object. Per the
entity contract (schemas/types/entities/notification.schema.json,
operator ruling 2026-12-12) a notification is a thing with identity
that persists through state change — withdrawal is a terminal STATE,
not a deletion and not a supersession (reclassification ≠ resolution)
— so the terminal verbs stamp the three lifecycle fields
(status=withdrawn, status_reason, withdrawn_at) onto entity.data via
update_data and record the change as an EntityDelta observation in the
stream, in the provider_runtime upsert machinery's generic field-diff
shape (ops.changed = {field: {from, to}}). They NEVER call
retire_entity or superseded_by, and they never touch data.scopes
(scope edits are operator-gated elsewhere).

Slice A N2 (unified notification layer, memo §5/§8,
provisional(2026-12-15)) adds the participation surface; v0.2
(operator syntax direction) additionally lands the notify family
DISPATCHABLE ON /mg (notify.create / notify.update / notify.retire —
api/handlers/notify.py; the trigger action grammar's v1 execution
allowlist, semantic dispatch precedent POST /mg/drain =
semantic.drain). BOTH surfaces share the implementations in
api/notify_ops.py — the REST routes here are thin renderers (the app
lanes of memo §8; the /mg ops are Control's execution lane).

Authz: terminal verbs keep the landed matrix (operator JWT or
agent-bound API key; unbound keys 403). The create/update verbs ride
the creator-binding lanes (api/notification_lanes.py). Every write
lands an Action fact (actor per RFC-010 attribution) alongside its
EntityDelta.
"""

import logging

from flask import Blueprint, jsonify

from system.exceptions import (  # noqa: F401 (re-exported contract)
    LockConflictError,
    PermissionDenied,
    ValidationError,  # noqa: F401
)

from ..notify_ops import (
    create_notification_impl,
    update_notification_impl,
    withdraw_impl,
)
from ..schemas.notification import (
    CreateNotificationRequest,
    UpdateNotificationRequest,
    WithdrawRequest,
)
from ..validation import validate_request

logger = logging.getLogger(__name__)

notifications_bp = Blueprint("notifications", __name__, url_prefix="/notifications")


def _load_notification(core, notification_uuid: str) -> dict:
    """Load the Notification entity for a lifecycle action.

    Unknown uuids 404 (house ResourceNotFound). A uuid that exists but
    is not a Notification also 404s — deliberately not the events
    verbs' 400 ValidationError: the house shape carries no type in the
    envelope beyond the message, and stating what the entity IS would
    turn the verb into a per-type existence oracle.
    """
    from ..notify_ops import load_notification

    return load_notification(core, notification_uuid)


@notifications_bp.post("/<notification_uuid>/withdraw")
@validate_request
def withdraw_notification(notification_uuid: str, data: WithdrawRequest):
    """Withdraw a Notification — attention ended, terminal state.

    Stamps data.status="withdrawn" + data.status_reason=<reason> +
    data.withdrawn_at=<now> on the entity (core-first, the review-action
    ordering), lands the EntityDelta observation (ops.changed over
    exactly those three lifecycle fields, provider_runtime diff shape)
    plus the audit Action fact. Everything else on the entity — scopes
    included — passes through untouched.

    Authz: operator JWT or agent-bound API key (RFC-010 attribution);
    unbound API keys are refused with 403.

    Terminal: a notification whose data.status is already "withdrawn"
    409s (already_withdrawn) — no un-withdrawing, no reason rewrite.

    Returns:
        200: The withdrawn lifecycle stamps (the entity's new state).

    Raises:
        ResourceNotFound: Unknown uuid, or uuid belongs to a
            non-Notification entity (404)
        ValidationError: Missing/unknown reason (400, via the request
            schema's Literal vocabulary)
        PermissionDenied: Unbound API key (403)
        LockConflictError: Already withdrawn (409; the error envelope
            type is ConflictError, matching mg_client's mapping)
    """
    body, status = withdraw_impl(notification_uuid, data.reason, "withdraw_notification")
    return jsonify(body), status


@notifications_bp.post("/<notification_uuid>/retire")
@validate_request
def retire_notification(notification_uuid: str, data: WithdrawRequest):
    """Retire a Notification — the withdraw semantics under its own
    audit operation (spec N2 verb list: create/update/retire; v0.2: the
    /mg notify.retire twin shares this implementation).

    Identical stamps, delta shape, terminal 409, and authz matrix as
    the withdraw verb; the Action fact carries operation
    retire_notification and the delta metadata additionally names the
    calling lane — the retirement REASON is the same closed vocabulary
    (superseded included, v2).
    """
    body, status = withdraw_impl(notification_uuid, data.reason, "retire_notification")
    return jsonify(body), status


@notifications_bp.post("")
@validate_request
def create_notification(data: CreateNotificationRequest):
    """Direct-mint a Notification (origin pinned "derived").

    Natural key {origin, creator, source_key} (v2): identical re-mints
    (same synthesized content etag) no-op silently — the runtime etag
    rule; a changed payload merges over the stored content (upsert).
    Re-creating onto a WITHDRAWN row is 409 already_withdrawn —
    terminal attention is never resurrected (Control pre-checks and
    skips; the syntax doc §3.1 rule). Creates carry NO EntityDelta
    (provider_runtime precedent — the change feed's entity_created row
    covers existence); the merge path writes one. The audit Action fact
    lands on both paths.

    Creator lanes per memo §8 (api/notification_lanes.py); the status
    vocabulary on mint is active/content_state full (MG-authored text
    is self-contained by contract). v0.2: the SAME implementation is
    the /mg notify.create op (Control's execution lane).

    Returns:
        201: Fresh mint.
        200: Converged no-op ({"idempotent": true}) or merged update.

    Raises:
        ValidationError: content validation / unknown target (400)
        PermissionDenied: lane violations (403)
        LockConflictError: mint onto a withdrawn row (409)
    """
    body, status = create_notification_impl(data)
    return jsonify(body), status


@notifications_bp.patch("/<notification_uuid>")
@validate_request
def update_notification(notification_uuid: str, data: UpdateNotificationRequest):
    """Upsert-merge a Notification's content fields (explicit null
    clears; absent keys survive).

    Creator-scoped per the writer partition (memo §5 ownership):
    direct-minted rows belong to their creator principal; trigger-minted
    rows (creator 'control') belong to the control lane — Control
    executes the attention transitions of trigger-minted notifications,
    creator principals own direct-minted ones; the operator lane is
    sovereign. Mirrored rows are the Android provider's observation
    lane — refused here (mirrored_read_only).

    Lifecycle fields are NOT writable through this verb: withdrawal is
    its own terminal verb (already_withdrawn 409 here too).

    Converged updates (same content etag) no-op WITHOUT touching the
    observation stamps — etag churn with converged content also no-ops
    (the deltaOpsVocabulary rule). A real change stamps
    last_observed_at/last_observation_kind=mint and writes one delta.
    """
    body, status = update_notification_impl(notification_uuid, data)
    return jsonify(body), status
