"""Notification verb implementations shared by BOTH surfaces (v0.2):
the /api/v1 REST routes (api/v1/notifications.py — the app lanes, memo
§8) and the /mg dispatcher ops (api/handlers/notify.py — notify.create
/ notify.update / notify.retire, the v0.2 verb-generic action surface;
semantic dispatch precedent: POST /mg/drain = semantic.drain).

Pure-logic layer: every impl returns a plain (body_dict, status_code)
pair — the CALLER renders it (Flask jsonify on the REST surface; the
/mg {ok, result} envelope on the dispatcher). Auth lanes ride flask.g
in both surfaces (the /mg blueprint's before_request authenticates
identically: JWT or API key, same g fields).

The notify family IS the v1 execution allowlist of the trigger action
grammar (syntax doc §3 v0.2) — Control executes trigger actions
through these /mg ops with its lane key (creator binds to the reserved
`control` principal via the agent-label lane).
"""

import logging

from flask import g

from system.core import get_core
from system.exceptions import (
    LockConflictError,
    ValidationError,
)
from system.soil import get_soil
from utils import isodatetime, uid

from .entity_delta import record_verb_write, synthesize_etag
from .notification_lanes import authorize_row_writer, resolve_creator
from .schemas.notification import (
    CreateNotificationRequest,
    UpdateNotificationRequest,
)

logger = logging.getLogger(__name__)

# Content fields a create/update may carry (the v2 derived profile's
# rendering + routing vocabulary; lifecycle fields are NOT writable
# here — withdrawal is its own terminal verb).
CONTENT_FIELDS = (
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


def check_content_lengths(data) -> None:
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


def load_notification(core, notification_uuid: str) -> dict:
    """Load the Notification entity for a lifecycle action. Unknown
    uuids 404; a uuid that exists but is not a Notification also 404s —
    never a per-type existence oracle."""
    plain = uid.strip_prefix(notification_uuid)
    entity = core.entity.get_by_id(plain)
    if entity["type"] != "Notification":
        from system.exceptions import ResourceNotFound

        raise ResourceNotFound(
            f"entity {plain} is not a Notification — only Notifications "
            "participate in the notification verbs",
            {"notification_uuid": plain},
        )
    return entity


def validate_target_exists(core, target_uuid) -> str | None:
    """A provided target_uuid must resolve to a live core entity
    (fail-closed: an attention object pointing at nothing is a typo)."""
    if target_uuid is None:
        return None
    if not isinstance(target_uuid, str) or not target_uuid.startswith("core_"):
        raise ValidationError(
            "target_uuid must be a core_-prefixed entity uuid",
            {"field": "target_uuid", "code": "invalid_target"},
        )
    from system.exceptions import ResourceNotFound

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


def create_notification_impl(data: CreateNotificationRequest) -> tuple[dict, int]:
    """Direct-mint a Notification (origin pinned "derived").

    See the REST route's docstring (api/v1/notifications.py) for the
    contract: natural-key upsert {origin, creator, source_key}, the
    etag no-op rule, terminal rows never resurrected, no EntityDelta on
    creates, audit Action fact on every path.
    """
    if not isinstance(data.source_key, str) or not data.source_key.strip():
        raise ValidationError(
            "source_key is required and must be a non-empty string "
            "(natural-key half; must be non-null at create — upsert "
            "contract)",
            {"field": "source_key", "code": "invalid_source_key"},
        )
    check_content_lengths(data)

    with get_core() as core:
        creator, lane, source = resolve_creator(core, data.creator)
        target_plain = validate_target_exists(core, data.target_uuid)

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
            write_verb_action(source, lane, "create_notification", plain, creator)
            logger.info("Notification minted: %s (creator %s, lane %s)", plain, creator, lane)
            return {
                "uuid": uid.add_core_prefix(plain),
                "creator": creator,
                "source_key": data.source_key,
                "status": "active",
                "idempotent": False,
                "created": True,
            }, 201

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
            return {
                "uuid": uid.add_core_prefix(plain),
                "creator": creator,
                "source_key": data.source_key,
                "status": stored_data.get("status", "active"),
                "idempotent": True,
            }, 200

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
        return {
            "uuid": uid.add_core_prefix(plain),
            "creator": creator,
            "source_key": data.source_key,
            "status": merged.get("status", "active"),
            "idempotent": False,
        }, 200


def update_notification_impl(
    notification_uuid: str, data: UpdateNotificationRequest
) -> tuple[dict, int]:
    """Upsert-merge a Notification's content fields — see the REST
    route's docstring for the contract (creator-scoped writer partition,
    mirrored rows read-only, converged updates no-op without touching
    the observation stamps)."""
    check_content_lengths(data)

    with get_core() as core:
        entity = load_notification(core, notification_uuid)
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
        for field in CONTENT_FIELDS:
            if field in provided:
                value = getattr(data, field)
                if field == "target_uuid" and value is not None:
                    value = validate_target_exists(core, value)
                incoming[field] = value

        merged = {**entity_data, **incoming}
        new_etag = synthesize_etag({field: merged.get(field) for field in CONTENT_FIELDS})
        if entity_data.get("etag") == new_etag:
            # Converged update: no delta, no observation-stamp churn.
            return {
                "uuid": uid.add_core_prefix(plain),
                "status": entity_data.get("status", "active"),
                "idempotent": True,
            }, 200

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
                    "fields": sorted(provided & set(CONTENT_FIELDS)),
                },
                actor=g.actor,
                actor_type=g.actor_type,
            )
        logger.info("Notification updated: %s by %s (%s / %s)", plain, g.actor, creator, lane)
        return {
            "uuid": uid.add_core_prefix(plain),
            "status": merged.get("status", "active"),
            "idempotent": False,
        }, 200


def withdraw_impl(notification_uuid: str, reason: str, operation: str) -> tuple[dict, int]:
    """The terminal verbs' shared implementation — see the REST route's
    docstring (api/v1/notifications.py). operation is
    "withdraw_notification" (the landed route; delta metadata kept
    byte-identical) or "retire_notification" (the /mg + REST retire
    twin; lane stamped additively)."""
    # Authz gate BEFORE any reads or writes (the review-action matrix).
    from system.exceptions import PermissionDenied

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
        entity = load_notification(core, plain)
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
        # BEGIN IMMEDIATE before any fact lands.
        with core.write_txn():
            core.entity.update_data(plain, {**entity_data, **updates})

        new_hash = core.entity.get_current_hash(plain)
        from system.soil import Fact, generate_soil_uuid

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
        return {
            "uuid": uid.add_core_prefix(plain),
            "status": "withdrawn",
            "status_reason": reason,
            "withdrawn_at": now,
        }, 200


def write_verb_action(source, lane, operation, plain, creator) -> None:
    """The create-path audit fact (creates carry no EntityDelta — the
    change feed's entity_created row covers existence — but the Action
    attribution still lands)."""
    from system.soil import Fact, generate_soil_uuid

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
