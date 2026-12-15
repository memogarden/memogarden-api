"""/mg notify-family ops (v0.2 — the trigger action grammar's execution
surface; syntax doc §3).

notify.create / notify.update / notify.retire ride the /mg dispatcher
(dotted verb names in the HANDLERS registry) — Control executes trigger
actions through these ops with its lane key; the notify family also
stays dispatchable through its /api/v1 app lanes (api/v1/
notifications.py). BOTH surfaces share the implementations in
api/notify_ops.py — these adapters only re-shape the /mg bodies
({op, target, ...} → the shared request models) and return the body the
dispatcher wraps in the {ok, result} envelope.

Auth/lanes: the /mg blueprint's before_request authenticates exactly
like /api/v1 (JWT or API key → the same flask.g fields), so the
creator-binding lanes resolve identically — Control's agent-bound key
binds creator to the reserved `control` principal.
"""

import logging

from api.notify_ops import (
    create_notification_impl,
    update_notification_impl,
    withdraw_impl,
)
from api.schemas.notification import (
    CreateNotificationRequest,
    NotifyRetireRequest,
    NotifyUpdateRequest,
)

logger = logging.getLogger(__name__)


def handle_notify_create(request: CreateNotificationRequest, actor: str) -> dict:
    """op=notify.create — direct mint (the trigger notify.create
    execution; body = the notification content fields)."""
    body, _status = create_notification_impl(request)
    return body


def handle_notify_update(request: NotifyUpdateRequest, actor: str) -> dict:
    """op=notify.update — upsert-merge content fields onto one
    notification ({target: <core_ uuid>, ...fields})."""
    body, _status = update_notification_impl(request.target, request)
    return body


def handle_notify_retire(request: NotifyRetireRequest, actor: str) -> dict:
    """op=notify.retire — the withdraw semantics under the retire
    operation stamp ({target, reason})."""
    body, _status = withdraw_impl(request.target, request.reason, "retire_notification")
    return body
