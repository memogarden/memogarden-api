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
provisional(2026-12-15)) adds the participation surface:

- POST   /api/v1/notifications           — direct mint (origin pinned
  "derived"; natural key {origin, creator, source_key}; identical
  re-mints no-op via the synthesized etag; create carries NO delta —
  provider_runtime precedent; re-create onto a WITHDRAWN row 409s —
  terminal attention is never resurrected).
- PATCH  /api/v1/notifications/<uuid>    — upsert-merge on content
  fields (explicit null clears), creator-scoped (memo §8 lanes + the
  writer partition: Control owns trigger-minted rows' transitions,
  creator principals own direct-minted ones; operator sovereign);
  converged updates no-op without touching the observation stamps.
- POST   /api/v1/notifications/<uuid>/retire — the withdraw semantics
  under its own audit operation stamp (spec N2 verb list names retire;
  the landed withdraw route is untouched).

Authz: terminal verbs keep the landed matrix (operator JWT or
agent-bound API key; unbound keys 403). The create/update verbs ride
the creator-binding lanes (api/notification_lanes.py). Every write
lands an Action fact (actor per RFC-010 attribution) alongside its
EntityDelta.
"""

import logging

from flask import Blueprint, g, jsonify

from system.core import get_core
from system.exceptions import (
    LockConflictError,
    PermissionDenied,
    ResourceNotFound,
    ValidationError,
)
from system.soil import Fact, generate_soil_uuid, get_soil
from utils import isodatetime, uid

from ..entity_delta import record_verb_write, synthesize_etag
from ..notification_lanes import authorize_row_writer, resolve_creator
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
    return _withdraw_impl(notification_uuid, data.reason, "withdraw_notification")


@notifications_bp.post("/<notification_uuid>/retire")
@validate_request
def retire_notification(notification_uuid: str, data: WithdrawRequest):
    """Retire a Notification — the withdraw semantics under its own
    audit operation (spec N2 verb list: create/update/retire).

    Identical stamps, delta shape, terminal 409, and authz matrix as
    the withdraw verb; the Action fact carries operation
    retire_notification and the delta metadata additionally names the
    calling lane — the retirement REASON is the same closed vocabulary
    (superseded included, v2).
    """
    return _withdraw_impl(notification_uuid, data.reason, "retire_notification")


def _withdraw_impl(notification_uuid: str, reason: str, operation: str):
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
            "status_reason": reason,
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
            delta_metadata = {"source": "notifications_api"}
            if operation != "withdraw_notification":
                # The landed withdraw metadata stays byte-identical; the
                # retire twin (and any future lifecycle verb) names its
                # lane additively (recursion-guard + audit stamping).
                _, lane, _ = resolve_creator(core, None)
                delta_metadata["lane"] = lane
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
                    metadata=delta_metadata,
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
                        "operation": operation,
                        "params": {
                            "notification_uuid": uid.add_core_prefix(plain),
                            "reason": reason,
                            "withdrawn_at": now,
                        },
                        "context": (
                            "Notification withdrawal lifecycle action"
                            if operation == "withdraw_notification"
                            else "Notification retirement (withdraw "
                            "semantics, retire operation stamp)"
                        ),
                    },
                    integrity_hash=None,
                    fidelity="full",
                )
            )
        # Soil commits on context exit — both facts land atomically.

        logger.info(
            "Notification %s: %s by %s (%s)",
            operation,
            plain,
            g.actor,
            g.actor_type,
        )
        return jsonify(
            {
                "uuid": uid.add_core_prefix(plain),
                "status": "withdrawn",
                "status_reason": reason,
                "withdrawn_at": now,
            }
        ), 200


# ============================================================================
# Participation surface (Slice A N2): direct mints + content updates
# ============================================================================

# Content fields a create/update may carry (the v2 derived profile's
# rendering + routing vocabulary; lifecycle fields are NOT writable
# here — withdrawal is its own terminal verb).
_CONTENT_FIELDS = (
    "title",
    "text",
    "open_path",
    "priority",
    "category",
    "audience",
    "target_uuid",
)

_MAX_TITLE_LEN = 2000
_MAX_TEXT_LEN = 4000
_MAX_OPEN_PATH_LEN = 500
_MAX_SOURCE_KEY_LEN = 256


def _check_content_lengths(data) -> None:
    title = getattr(data, "title", None)
    if title is not None and len(title) > _MAX_TITLE_LEN:
        raise ValidationError(
            f"title exceeds the {_MAX_TITLE_LEN}-character cap",
            {"field": "title"},
        )
    for field, cap in (
        ("text", _MAX_TEXT_LEN),
        ("open_path", _MAX_OPEN_PATH_LEN),
    ):
        value = getattr(data, field, None)
        if value is not None and len(value) > cap:
            raise ValidationError(
                f"{field} exceeds the {cap}-character cap",
                {"field": field},
            )
    source_key = getattr(data, "source_key", None)
    if source_key is not None and len(source_key) > _MAX_SOURCE_KEY_LEN:
        raise ValidationError(
            f"source_key exceeds the {_MAX_SOURCE_KEY_LEN}-character cap",
            {"field": "source_key"},
        )


def _validate_target_exists(core, target_uuid) -> str | None:
    """A provided target_uuid must resolve to a live core entity
    (fail-closed: an attention object pointing at nothing is a typo)."""
    if target_uuid is None:
        return None
    if not isinstance(target_uuid, str) or not target_uuid.startswith("core_"):
        raise ValidationError(
            "target_uuid must be a core_-prefixed entity uuid",
            {"field": "target_uuid", "code": "invalid_target"},
        )
    plain = uid.strip_prefix(target_uuid)
    try:
        target = core.entity.get_by_id(plain)
    except ResourceNotFound:
        raise ValidationError(
            f"target_uuid does not resolve to a live entity: {target_uuid}",
            {"field": "target_uuid", "code": "unknown_target"},
        ) from None
    if target.get("superseded_by"):
        raise ValidationError(
            f"target_uuid names a superseded entity: {target_uuid}",
            {"field": "target_uuid", "code": "target_not_live"},
        )
    return plain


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
    is self-contained by contract).

    Returns:
        201: Fresh mint.
        200: Converged no-op ({"idempotent": true}) or merged update.

    Raises:
        ValidationError: content validation / unknown target (400)
        PermissionDenied: lane violations (403)
        LockConflictError: mint onto a withdrawn row (409)
    """
    if not isinstance(data.source_key, str) or not data.source_key.strip():
        raise ValidationError(
            "source_key is required and must be a non-empty string "
            "(natural-key half; must be non-null at create — upsert "
            "contract)",
            {"field": "source_key", "code": "invalid_source_key"},
        )
    _check_content_lengths(data)

    with get_core() as core:
        creator, lane, source = resolve_creator(core, data.creator)
        target_plain = _validate_target_exists(core, data.target_uuid)

        now = isodatetime.now()
        incoming = {
            "title": data.title,
            "text": data.text,
            "open_path": data.open_path,
            "priority": data.priority,
            "category": data.category,
            "audience": data.audience,
            "target_uuid": target_plain,
        }
        incoming_etag = synthesize_etag(incoming)

        stored = core.entity.find_by_data(
            "Notification",
            {"origin": "derived", "creator": creator, "source_key": data.source_key},
        )
        if stored is None:
            entity_data = {
                "origin": "derived",
                "creator": creator,
                "source_key": data.source_key,
                **incoming,
                # The key-fields-non-null rule is satisfied: origin,
                # creator, source_key are all non-null strings.
                "stable_key": None,
                "content_state": "full",
                "etag": incoming_etag,
                "status": "active",
                "status_reason": None,
                "posted_at": now,
                "source_when": None,
                "last_observed_at": now,
                "last_observation_kind": "mint",
                "withdrawn_at": None,
            }
            # Core-first (RFC-008 ordering): the entity commits before
            # the audit fact.
            with core.write_txn():
                plain = core.entity.create(entity_type="Notification", data=entity_data)
            _write_verb_action(source, lane, "create_notification", plain, creator)
            logger.info("Notification minted: %s (creator %s, lane %s)", plain, creator, lane)
            return jsonify(
                {
                    "uuid": uid.add_core_prefix(plain),
                    "creator": creator,
                    "source_key": data.source_key,
                    "status": "active",
                    "idempotent": False,
                    "created": True,
                }
            ), 201

        plain = stored["uuid"]
        stored_data = stored["data"]

        # Terminal attention is never resurrected — whatever the
        # payload, a mint onto a withdrawn row is a conflict (Control
        # pre-checks active rows before firing; direct creators get a
        # loud 409 rather than a silent zombie).
        if stored_data.get("status") == "withdrawn":
            raise LockConflictError(
                "Notification already withdrawn — terminal attention is "
                "never resurrected by a re-mint (mint under a fresh "
                "source_key instead)",
                {
                    "notification_uuid": uid.add_core_prefix(plain),
                    "status_reason": stored_data.get("status_reason"),
                    "withdrawn_at": stored_data.get("withdrawn_at"),
                    "code": "already_withdrawn",
                },
            )

        if stored_data.get("etag") == incoming_etag:
            # Converged re-mint: the runtime etag rule (no delta, no
            # observation-stamp churn).
            return jsonify(
                {
                    "uuid": uid.add_core_prefix(plain),
                    "creator": creator,
                    "source_key": data.source_key,
                    "status": stored_data.get("status", "active"),
                    "idempotent": True,
                }
            ), 200

        merged = {**stored_data, **incoming, "etag": incoming_etag}
        merged["last_observed_at"] = now
        merged["last_observation_kind"] = "mint"
        changed = {
            field: {"from": stored_data.get(field), "to": value}
            for field, value in merged.items()
            if stored_data.get(field) != value
        }
        previous_hash = stored.get("hash")
        with core.write_txn():
            core.entity.update_data(plain, merged)
        new_hash = core.entity.get_current_hash(plain)
        with get_soil() as soil, soil.write_txn():
            record_verb_write(
                soil,
                entity_id=plain,
                entity_type="Notification",
                previous_hash=previous_hash,
                new_hash=new_hash,
                changed=changed,
                source=source,
                lane=lane,
                operation="update_notification",
                params={
                    "notification_uuid": uid.add_core_prefix(plain),
                    "creator": creator,
                    "source_key": data.source_key,
                },
                actor=g.actor,
                actor_type=g.actor_type,
            )
        return jsonify(
            {
                "uuid": uid.add_core_prefix(plain),
                "creator": creator,
                "source_key": data.source_key,
                "status": merged.get("status", "active"),
                "idempotent": False,
            }
        ), 200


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
    _check_content_lengths(data)

    with get_core() as core:
        entity = _load_notification(core, notification_uuid)
        plain = entity["uuid"]
        entity_data = entity.get("data") or {}

        if entity_data.get("status") == "withdrawn":
            raise LockConflictError(
                "Notification already withdrawn — terminal state",
                {
                    "notification_uuid": uid.add_core_prefix(plain),
                    "status_reason": entity_data.get("status_reason"),
                    "withdrawn_at": entity_data.get("withdrawn_at"),
                    "code": "already_withdrawn",
                },
            )
        if entity_data.get("origin") == "mirrored":
            raise LockConflictError(
                "Mirrored notifications are the provider lane's "
                "observation state — the verb family writes derived "
                "notifications only",
                {
                    "notification_uuid": uid.add_core_prefix(plain),
                    "code": "mirrored_read_only",
                },
            )

        creator, lane, source = resolve_creator(core, None)
        authorize_row_writer(lane, creator, entity_data.get("creator"), "intent")

        provided = data.model_fields_set
        incoming = {}
        for field in _CONTENT_FIELDS:
            if field in provided:
                value = getattr(data, field)
                if field == "target_uuid" and value is not None:
                    value = _validate_target_exists(core, value)
                incoming[field] = value

        merged = {**entity_data, **incoming}
        new_etag = synthesize_etag({field: merged.get(field) for field in _CONTENT_FIELDS})
        if entity_data.get("etag") == new_etag:
            # Converged update: no delta, no observation-stamp churn.
            return jsonify(
                {
                    "uuid": uid.add_core_prefix(plain),
                    "status": entity_data.get("status", "active"),
                    "idempotent": True,
                }
            ), 200

        merged["etag"] = new_etag
        now = isodatetime.now()
        merged["last_observed_at"] = now
        merged["last_observation_kind"] = "mint"
        changed = {
            field: {"from": entity_data.get(field), "to": value}
            for field, value in merged.items()
            if entity_data.get(field) != value
        }
        previous_hash = entity.get("hash")
        with core.write_txn():
            core.entity.update_data(plain, merged)
        new_hash = core.entity.get_current_hash(plain)
        with get_soil() as soil, soil.write_txn():
            record_verb_write(
                soil,
                entity_id=plain,
                entity_type="Notification",
                previous_hash=previous_hash,
                new_hash=new_hash,
                changed=changed,
                source=source,
                lane=lane,
                operation="update_notification",
                params={
                    "notification_uuid": uid.add_core_prefix(plain),
                    "fields": sorted(provided & set(_CONTENT_FIELDS)),
                },
                actor=g.actor,
                actor_type=g.actor_type,
            )
        logger.info("Notification updated: %s by %s (%s / %s)", plain, g.actor, creator, lane)
        return jsonify(
            {
                "uuid": uid.add_core_prefix(plain),
                "status": merged.get("status", "active"),
                "idempotent": False,
            }
        ), 200


def _write_verb_action(source, lane, operation, plain, creator) -> None:
    """The create-path audit fact (creates carry no EntityDelta — the
    change feed's entity_created row covers existence — but the Action
    attribution still lands; triggers.py carries the twin)."""
    now = isodatetime.now()
    with get_soil() as soil, soil.write_txn():
        soil.create_fact(
            Fact(
                uuid=generate_soil_uuid(),
                _type="Action",
                realized_at=now,
                canonical_at=now,
                data={
                    "actor": g.actor,
                    "actor_type": g.actor_type,
                    "operation": operation,
                    "params": {
                        "notification_uuid": uid.add_core_prefix(plain),
                        "creator": creator,
                    },
                    "context": (
                        f"Notification verb-family write ({operation}) via the {lane} lane"
                    ),
                },
                integrity_hash=None,
                fidelity="full",
            )
        )
