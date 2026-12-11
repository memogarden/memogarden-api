"""Notification lifecycle actions (withdrawal).

The one lifecycle verb on the Notification attention object: withdraw
marks that attention is no longer needed. Per the entity contract
(schemas/types/entities/notification.schema.json, operator ruling
2026-12-12) a notification is a thing with identity that persists
through state change — withdrawal is a terminal STATE, not a deletion
and not a supersession (reclassification ≠ resolution) — so the verb
stamps the three lifecycle fields (status=withdrawn, status_reason,
withdrawn_at) onto entity.data via update_data and records the change
as an EntityDelta observation in the stream, in the provider_runtime
upsert machinery's generic field-diff shape (ops.changed =
{field: {from, to}}). It NEVER calls retire_entity or superseded_by,
and it never touches data.scopes (scope edits are operator-gated
elsewhere).

Authz (the RFC-014 §6.2 review-action matrix): operator JWT or
agent-bound API key. Unbound API keys are refused (they share the
owning username's frame — not separate principals, RFC-010), keeping
the delta stream's attribution honest. Every withdrawal writes an
Action fact (actor per RFC-010 attribution) alongside the EntityDelta.
"""

import logging

from flask import Blueprint, g, jsonify

from system.core import get_core
from system.exceptions import (
    LockConflictError,
    PermissionDenied,
    ResourceNotFound,
)
from system.soil import Fact, generate_soil_uuid, get_soil
from utils import isodatetime, uid

from ..schemas.notification import WithdrawRequest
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
    plain = uid.strip_prefix(notification_uuid)
    entity = core.entity.get_by_id(plain)
    if entity["type"] != "Notification":
        raise ResourceNotFound(
            f"entity {plain} is not a Notification — only Notifications can be withdrawn",
            {"notification_uuid": plain},
        )
    return entity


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
    # Authz gate BEFORE any reads or writes (the review-action matrix).
    if getattr(g, "actor_type", None) not in ("operator", "agent"):
        raise PermissionDenied(
            "withdraw requires an operator session (JWT) or an "
            "agent-bound API key; unbound API keys cannot withdraw "
            "notifications",
            {"actor_type": getattr(g, "actor_type", None)},
        )

    plain = uid.strip_prefix(notification_uuid)
    now = isodatetime.now()

    with get_core() as core:
        entity = _load_notification(core, plain)
        entity_data = entity.get("data") or {}

        # Terminal state: withdrawal is not revisitable (the contract's
        # "withdrawn = attention ended, a TERMINAL STATE").
        if entity_data.get("status") == "withdrawn":
            raise LockConflictError(
                "Notification already withdrawn — withdrawal is a terminal state",
                {
                    "notification_uuid": uid.add_core_prefix(plain),
                    "status_reason": entity_data.get("status_reason"),
                    "withdrawn_at": entity_data.get("withdrawn_at"),
                    "code": "already_withdrawn",
                },
            )

        updates = {
            "status": "withdrawn",
            "status_reason": data.reason,
            "withdrawn_at": now,
        }
        previous_hash = entity.get("hash")

        # Core-first (RFC-008 ordering): the entity stamp commits inside
        # BEGIN IMMEDIATE before any fact lands. {**entity_data, ...}
        # passes scopes and every other field through untouched.
        with core.write_txn():
            core.entity.update_data(plain, {**entity_data, **updates})

        new_hash = core.entity.get_current_hash(plain)
        delta_uuid = generate_soil_uuid()
        action_uuid = generate_soil_uuid()
        with get_soil() as soil, soil.write_txn():
            # The withdrawal joins the observation-delta stream in the
            # upsert machinery's generic field-diff shape — a withdrawal
            # reads as {status -> withdrawn, status_reason, withdrawn_at}
            # (contract deltaOpsVocabulary), never interpretation-shaped.
            soil.create_fact(
                Fact(
                    uuid=delta_uuid,
                    _type="EntityDelta",
                    realized_at=now,
                    canonical_at=now,
                    data={
                        # entity_uuid per the entitydelta schema
                        # (core_-prefixed); entity_id mirrors it plain
                        # because the RFC-008 orphan checker reads
                        # data.entity_id.
                        "entity_uuid": uid.add_core_prefix(plain),
                        "entity_id": plain,
                        "entity_type": "Notification",
                        "commit": new_hash,
                        "parent": previous_hash,
                        "ops": {
                            "changed": {
                                field: {
                                    "from": entity_data.get(field),
                                    "to": value,
                                }
                                for field, value in updates.items()
                            }
                        },
                    },
                    metadata={"source": "notifications_api"},
                    integrity_hash=None,  # computed by create_fact
                    fidelity="full",
                )
            )
            soil.create_fact(
                Fact(
                    uuid=action_uuid,
                    _type="Action",
                    realized_at=now,
                    canonical_at=now,
                    data={
                        "actor": g.actor,
                        "actor_type": g.actor_type,
                        "operation": "withdraw_notification",
                        "params": {
                            "notification_uuid": uid.add_core_prefix(plain),
                            "reason": data.reason,
                            "withdrawn_at": now,
                        },
                        "context": "Notification withdrawal lifecycle action",
                    },
                    integrity_hash=None,
                    fidelity="full",
                )
            )
        # Soil commits on context exit — both facts land atomically.

        logger.info(
            "Notification withdrawn: %s by %s (%s)",
            plain,
            g.actor,
            g.actor_type,
        )
        return jsonify(
            {
                "uuid": uid.add_core_prefix(plain),
                "status": "withdrawn",
                "status_reason": data.reason,
                "withdrawn_at": now,
            }
        ), 200
