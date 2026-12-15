"""Trigger lifecycle verbs (Slice A N2 — the unified notification
layer's participation surface, memo §8/§11 ruling 1+3).

Triggers are Core entities (condition + action + data/metadata; memo
§4). Apps create/update/cancel them; memogarden-control evaluates them
and executes their actions — apps NEVER execute. The verbs:

- POST /api/v1/triggers                  — natural-key upsert
  ({creator, source_key}; identical converged re-creates no-op
  silently; a changed payload merges + re-arms).
- PATCH /api/v1/triggers/<uuid>          — upsert-merge, writer-
  partitioned: intent fields (target_uuid/mode/condition/action/refs)
  are creator-lane writes; evaluation fields (status/status_reason) are
  the CONTROL lane's writes (memo §4; Control's auto-cancels ride here
  with reason resolved, idempotent — crash/restart never double-stamps).
  Mixing field classes in one body is a 400.
- POST /api/v1/triggers/<uuid>/cancel    — the creator's terminal
  status write (reason pinned app_cancelled; re-cancel 409).

Every change lands an EntityDelta in the provider_runtime diff shape
(ops.changed = {field: {from, to}}) plus an Action fact; creates carry
no delta (provider_runtime precedent — the change feed's entity_created
row covers existence). metadata.source stamps the lane for the
recursion guards ("notifications_api" creator lanes,
"memogarden-control" the evaluation lane).

Validation is fail-closed against the syntax of record
(notes/notification-trigger-syntax-v0_1.md, v0.2): unknown condition/
action vocabulary is refused with distinct codes; the three event
kinds (on_fact / on_entity / on_relation) are SHAPE-VALIDATED then
create-REJECTED with their reserved codes until the on_event evaluator
slice lands; actions are verb-generic ({verb, args} — unknown_verb vs
the /mg verb registry, verb_not_executable vs the v1 notify-family
allowlist); mode ∈ {once, every} (default once).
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
from ..schemas.trigger import (
    CancelTriggerRequest,
    CreateTriggerRequest,
    UpdateTriggerRequest,
)
from ..trigger_syntax import (
    args_target_override,
    check_target_datetime_field,
    condition_needs_target,
    validate_action,
    validate_condition,
    validate_mode,
    validate_source_key,
)
from ..validation import validate_request

logger = logging.getLogger(__name__)

triggers_bp = Blueprint("triggers", __name__, url_prefix="/triggers")

# Intent fields a creator owns (memo §4 writer partition); evaluation
# state (status/status_reason) belongs to the control lane.
_INTENT_FIELDS = ("target_uuid", "mode", "condition", "action", "refs")
_EVALUATION_FIELDS = ("status", "status_reason")

# Core-prefix shape for target references (schema contract pattern).
_CORE_UUID_PREFIX = "core_"


def _load_trigger(core, trigger_uuid: str) -> dict:
    """Load the Trigger entity for a lifecycle action. Unknown uuids
    404; a uuid that exists but is not a Trigger also 404s — never a
    per-type existence oracle (the notifications verb's posture)."""
    plain = uid.strip_prefix(trigger_uuid)
    entity = core.entity.get_by_id(plain)
    if entity["type"] != "Trigger":
        raise ResourceNotFound(
            f"entity {plain} is not a Trigger — only Triggers participate in the trigger verbs",
            {"trigger_uuid": plain},
        )
    return entity


def _validate_target_reference(core, target_uuid) -> str | None:
    """Normalize + existence-check the target reference. Returns the
    PLAIN uuid; None when absent (legal only for absolute conditions —
    the caller cross-checks against the condition)."""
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


def _validate_condition_against_target(core, condition, target_plain) -> None:
    """Create-time cross-checks between the condition and the live
    target (payload-shape checks live in trigger_syntax): a recurrence
    condition's rrule_ref must resolve NOW — a typo'd ref would
    otherwise silently never fire (fail-closed). target_field /
    recurrence_slot conditions REQUIRE a target (syntax doc §6);
    datetime-bearing fields must parse when present (absence IS the
    state — floating targets are legal).

    Recurrence-typed targets ARE their own series rule (the Recurrence
    schema: "a rule + anchor" — tada series templates are the first
    conformers): the rrule_ref indirection is meaningless there and the
    resolution step is skipped (the anchor check still applies). Slice B
    survey-gap decision; the control evaluator mirrors this."""
    if condition_needs_target(condition) and target_plain is None:
        raise ValidationError(
            "this condition reads live target state and requires target_uuid",
            {"field": "target_uuid", "code": "target_required"},
        )
    if target_plain is None:
        return
    target = core.entity.get_by_id(target_plain)
    target_data = target.get("data") or {}

    at_time = condition.get("at_time") or {}
    if at_time.get("kind") == "target_field":
        check_target_datetime_field(
            target_data, at_time.get("field"), f"target.{at_time.get('field')}"
        )
    elif at_time.get("kind") == "recurrence_slot":
        check_target_datetime_field(
            target_data,
            at_time.get("anchor_field"),
            f"target.{at_time.get('anchor_field')}",
        )
        if target.get("type") == "Recurrence":
            # The target IS the rule — slots derive from its own
            # rrule + anchor; no indirection field is consulted.
            return
        rrule_field = at_time.get("rrule_ref")
        rule_uid = target_data.get(rrule_field)
        if not rule_uid:
            raise ValidationError(
                f"target.{rrule_field} is absent — a recurrence_slot "
                "condition needs the target's series rule to resolve at "
                "create (a trigger that can never derive slots is "
                "refused, fail-closed)",
                {"field": f"target.{rrule_field}", "code": "rrule_unresolvable"},
            )
        try:
            rule_entity = core.entity.get_by_id(uid.strip_prefix(str(rule_uid)))
        except ResourceNotFound:
            raise ValidationError(
                f"target.{rrule_field} does not resolve to a live entity: {rule_uid}",
                {"field": f"target.{rrule_field}", "code": "rrule_unresolvable"},
            ) from None
        if rule_entity.get("type") != "Recurrence" or rule_entity.get("superseded_by"):
            raise ValidationError(
                f"target.{rrule_field} must name a live Recurrence "
                f"entity (got type {rule_entity.get('type')!r})",
                {"field": f"target.{rrule_field}", "code": "rrule_unresolvable"},
            )


def _intent_view(data: dict) -> dict:
    """The intent subset the etag synthesizes over."""
    return {
        "target_uuid": data.get("target_uuid"),
        "mode": data.get("mode"),
        "condition": data.get("condition"),
        "action": data.get("action"),
        "refs": data.get("refs"),
    }


def _effective_target(action: dict, trigger_target) -> str | None:
    """The action's effective referent: the args.target_uuid override
    when present, else the trigger's own target_uuid (v0.2 §3)."""
    override = args_target_override(action)
    return override if override is not None else trigger_target


@triggers_bp.post("")
@validate_request
def create_trigger(data: CreateTriggerRequest):
    """Create/upsert a Trigger (natural key {creator, source_key}).

    Converged re-creates (same synthesized intent etag) no-op silently
    whatever the row's status — idempotency is the point (a re-sync
    must never re-fire a fired one-shot). A CHANGED payload merges over
    the stored intent and re-arms the trigger (status armed,
    status_reason cleared — fresh evaluation), including on a cancelled
    row (the creator re-asserting existence with different intent).
    Creates carry no EntityDelta; the merge path writes one.

    Returns:
        201: Fresh create — the armed trigger.
        200: Converged no-op ({"idempotent": true}) or merged update.

    Raises:
        ValidationError: syntax/target-reference failures (400)
        PermissionDenied: unbound key / lane binding violations (403)
    """
    source_key = validate_source_key(data.source_key)
    with get_core() as core:
        creator, lane, source = resolve_creator(core, data.creator)
        condition = validate_condition(data.condition)
        action = validate_action(data.action)
        target_plain = _validate_target_reference(core, data.target_uuid)
        override_plain = _validate_target_reference(core, args_target_override(action))
        # The condition's target cross-check runs against the EFFECTIVE
        # referent: the args.target_uuid override when present, else the
        # trigger's (v0.2 §3).
        _validate_condition_against_target(
            core,
            condition,
            override_plain if override_plain is not None else target_plain,
        )
        mode = validate_mode(data.mode)

        incoming = {
            "target_uuid": target_plain,
            "mode": mode,
            "condition": condition,
            "action": action,
            "refs": data.refs,
        }
        incoming_etag = synthesize_etag(incoming)

        stored = core.entity.find_by_data("Trigger", {"creator": creator, "source_key": source_key})
        if stored is None:
            entity_data = {
                "creator": creator,
                "source_key": source_key,
                **incoming,
                "status": "armed",
                "status_reason": None,
                "etag": incoming_etag,
            }
            # Core-first (RFC-008 ordering): the entity commits inside
            # BEGIN IMMEDIATE before the audit fact lands.
            with core.write_txn():
                plain = core.entity.create(entity_type="Trigger", data=entity_data)
            _write_action_fact(source, lane, "create_trigger", plain, creator)
            logger.info("Trigger created: %s (creator %s, lane %s)", plain, creator, lane)
            return jsonify(
                {
                    "uuid": uid.add_core_prefix(plain),
                    "creator": creator,
                    "source_key": source_key,
                    "status": "armed",
                    "idempotent": False,
                    "created": True,
                }
            ), 201

        plain = stored["uuid"]
        stored_data = stored["data"]
        if stored_data.get("etag") == incoming_etag:
            # Converged re-create: silent no-op (the duplicate rule) —
            # regardless of status (a re-sync must never re-fire a fired
            # one-shot or resurrect a cancelled row).
            return jsonify(
                {
                    "uuid": uid.add_core_prefix(plain),
                    "creator": creator,
                    "source_key": source_key,
                    "status": stored_data.get("status", "armed"),
                    "idempotent": True,
                }
            ), 200

        # Changed payload: merge intent + re-arm (fresh evaluation).
        merged = {**stored_data, **incoming, "etag": incoming_etag}
        merged["status"] = "armed"
        merged["status_reason"] = None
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
                entity_type="Trigger",
                previous_hash=previous_hash,
                new_hash=new_hash,
                changed=changed,
                source=source,
                lane=lane,
                operation="upsert_trigger",
                params={
                    "trigger_uuid": uid.add_core_prefix(plain),
                    "creator": creator,
                    "source_key": source_key,
                },
                actor=g.actor,
                actor_type=g.actor_type,
            )
        return jsonify(
            {
                "uuid": uid.add_core_prefix(plain),
                "creator": creator,
                "source_key": source_key,
                "status": "armed",
                "idempotent": False,
            }
        ), 200


@triggers_bp.patch("/<trigger_uuid>")
@validate_request
def update_trigger(trigger_uuid: str, data: UpdateTriggerRequest):
    """Update a Trigger — upsert-merge, writer-partitioned.

    Intent body (target_uuid/condition/action/refs): the row's creator
    (or operator); explicit null clears a nullable field (refs always;
    target_uuid only where the resulting condition does not need a
    target); condition/action are replace-only (null → 400 — a trigger
    without them is outside the contract). A cancelled trigger is
    terminal (409 already_cancelled) — re-arm via create-with-change.

    Evaluation body (status/status_reason): the control lane only
    (operator sovereign); idempotent stamps no-op without a delta;
    the creator's terminal cancel verb is separate.

    Mixing intent and evaluation fields in one body is a 400 —
    field-level single-writer (memo §4).
    """
    provided = data.model_fields_set
    intent_keys = set(provided) & set(_INTENT_FIELDS)
    evaluation_keys = set(provided) & set(_EVALUATION_FIELDS)
    if intent_keys and evaluation_keys:
        raise ValidationError(
            "mix intent and evaluation fields is refused — field-level "
            "single-writer (memo §4): creators write intent through "
            "this verb's intent body; the control lane writes "
            "status/status_reason",
            {"field": "body", "code": "writer_partition_mixed"},
        )
    if not intent_keys and not evaluation_keys:
        raise ValidationError(
            "empty update — name intent fields (target_uuid, condition, "
            "action, refs) or evaluation fields (status, status_reason)",
            {"field": "body", "code": "empty_update"},
        )

    with get_core() as core:
        entity = _load_trigger(core, trigger_uuid)
        plain = entity["uuid"]
        entity_data = entity.get("data") or {}
        previous_hash = entity.get("hash")

        if intent_keys:
            return _update_intent(core, plain, entity_data, previous_hash, data, intent_keys)
        return _update_evaluation(core, plain, entity_data, previous_hash, data, evaluation_keys)


def _update_intent(
    core, plain, entity_data, previous_hash, data: UpdateTriggerRequest, intent_keys
):
    creator, lane, source = resolve_creator(core, None)
    authorize_row_writer(lane, creator, entity_data.get("creator"), "intent")

    if entity_data.get("status") == "cancelled":
        raise LockConflictError(
            "Trigger already cancelled — a cancelled trigger is "
            "terminal; re-create with a changed payload to re-arm",
            {
                "trigger_uuid": uid.add_core_prefix(plain),
                "status_reason": entity_data.get("status_reason"),
                "code": "already_cancelled",
            },
        )

    for key in ("condition", "action"):
        if key in intent_keys and getattr(data, key) is None:
            raise ValidationError(
                f"{key} is replace-only — an explicit null would strip "
                "the trigger outside its contract (supply a new valid "
                "object)",
                {"field": key, "code": "null_not_permitted"},
            )

    incoming = {}
    for key in intent_keys:
        value = getattr(data, key)
        if key == "target_uuid" and value is not None:
            incoming[key] = _validate_target_reference(core, value)
        elif key == "mode":
            # mode is enum-or-default: an explicit null resets to once.
            incoming[key] = validate_mode(value)
        else:
            incoming[key] = value

    if "condition" in incoming and incoming["condition"] is not None:
        validate_condition(incoming["condition"])
    if "action" in incoming and incoming["action"] is not None:
        validate_action(incoming["action"])

    merged = {**entity_data, **incoming}
    # Cross-checks AFTER the merge (an update may supply target and
    # condition together; each alone must still satisfy the other). The
    # condition's target cross-check runs against the EFFECTIVE
    # referent (the merged action's args override when present).
    _validate_condition_against_target(
        core,
        merged.get("condition") or {},
        _effective_target(merged.get("action") or {}, merged.get("target_uuid")),
    )

    new_etag = synthesize_etag(_intent_view(merged))
    merged["etag"] = new_etag
    changed = {
        field: {"from": entity_data.get(field), "to": value}
        for field, value in merged.items()
        if entity_data.get(field) != value
    }
    if not changed:
        return jsonify(
            {
                "uuid": uid.add_core_prefix(plain),
                "status": entity_data.get("status"),
                "idempotent": True,
            }
        ), 200

    with core.write_txn():
        core.entity.update_data(plain, merged)
    new_hash = core.entity.get_current_hash(plain)
    with get_soil() as soil, soil.write_txn():
        record_verb_write(
            soil,
            entity_id=plain,
            entity_type="Trigger",
            previous_hash=previous_hash,
            new_hash=new_hash,
            changed=changed,
            source=source,
            lane=lane,
            operation="update_trigger",
            params={
                "trigger_uuid": uid.add_core_prefix(plain),
                "fields": sorted(intent_keys),
            },
            actor=g.actor,
            actor_type=g.actor_type,
        )
    logger.info("Trigger updated: %s by %s (%s / %s)", plain, g.actor, creator, lane)
    return jsonify(
        {
            "uuid": uid.add_core_prefix(plain),
            "status": merged.get("status"),
            "idempotent": False,
        }
    ), 200


def _update_evaluation(
    core, plain, entity_data, previous_hash, data: UpdateTriggerRequest, evaluation_keys
):
    creator, lane, source = resolve_creator(core, None)
    authorize_row_writer(lane, creator, entity_data.get("creator"), "evaluation")

    merged = {**entity_data}
    for key in evaluation_keys:
        merged[key] = getattr(data, key)
    # A reason without a status rides the existing status (an
    # annotation-style stamp); a status without a reason clears the
    # reason unless one was supplied.
    if "status" in evaluation_keys and "status_reason" not in evaluation_keys:
        merged["status_reason"] = None

    changed = {
        field: {"from": entity_data.get(field), "to": value}
        for field, value in merged.items()
        if entity_data.get(field) != value
    }
    if not changed:
        # Idempotent stamp (memo §7: crash/restart never double-fires —
        # the re-stamp converges without a delta).
        return jsonify(
            {
                "uuid": uid.add_core_prefix(plain),
                "status": merged.get("status"),
                "status_reason": merged.get("status_reason"),
                "idempotent": True,
            }
        ), 200

    with core.write_txn():
        core.entity.update_data(plain, merged)
    new_hash = core.entity.get_current_hash(plain)
    with get_soil() as soil, soil.write_txn():
        record_verb_write(
            soil,
            entity_id=plain,
            entity_type="Trigger",
            previous_hash=previous_hash,
            new_hash=new_hash,
            changed=changed,
            source=source,
            lane=lane,
            operation="stamp_trigger",
            params={
                "trigger_uuid": uid.add_core_prefix(plain),
                "status": merged.get("status"),
                "status_reason": merged.get("status_reason"),
            },
            actor=g.actor,
            actor_type=g.actor_type,
        )
    logger.info(
        "Trigger evaluation stamp: %s -> %s/%s by %s (%s)",
        plain,
        merged.get("status"),
        merged.get("status_reason"),
        g.actor,
        lane,
    )
    return jsonify(
        {
            "uuid": uid.add_core_prefix(plain),
            "status": merged.get("status"),
            "status_reason": merged.get("status_reason"),
            "idempotent": False,
        }
    ), 200


@triggers_bp.post("/<trigger_uuid>/cancel")
@validate_request
def cancel_trigger(trigger_uuid: str, data: CancelTriggerRequest):
    """Cancel a Trigger — the creator's terminal status write per the
    writer partition (memo §4): status=cancelled, status_reason pinned
    app_cancelled. Re-cancel is 409 already_cancelled. The control
    lane's auto-cancels ride the update verb's evaluation body (reason
    resolved), not this verb."""
    with get_core() as core:
        entity = _load_trigger(core, trigger_uuid)
        plain = entity["uuid"]
        entity_data = entity.get("data") or {}

        creator, lane, source = resolve_creator(core, None)
        if lane == "control":
            raise PermissionDenied(
                "the control lane writes evaluation state through the "
                "update verb (its auto-cancels stamp reason resolved) — "
                "the cancel verb is the creator's",
                {"code": "writer_partition_cancel", "lane": lane},
            )
        authorize_row_writer(lane, creator, entity_data.get("creator"), "intent")

        if entity_data.get("status") == "cancelled":
            raise LockConflictError(
                "Trigger already cancelled — cancellation is terminal",
                {
                    "trigger_uuid": uid.add_core_prefix(plain),
                    "status_reason": entity_data.get("status_reason"),
                    "code": "already_cancelled",
                },
            )

        updates = {"status": "cancelled", "status_reason": "app_cancelled"}
        merged = {**entity_data, **updates}
        changed = {
            field: {"from": entity_data.get(field), "to": value} for field, value in updates.items()
        }
        previous_hash = entity.get("hash")
        with core.write_txn():
            core.entity.update_data(plain, merged)
        new_hash = core.entity.get_current_hash(plain)
        with get_soil() as soil, soil.write_txn():
            record_verb_write(
                soil,
                entity_id=plain,
                entity_type="Trigger",
                previous_hash=previous_hash,
                new_hash=new_hash,
                changed=changed,
                source=source,
                lane=lane,
                operation="cancel_trigger",
                params={
                    "trigger_uuid": uid.add_core_prefix(plain),
                    "creator": entity_data.get("creator"),
                    "status_reason": "app_cancelled",
                },
                actor=g.actor,
                actor_type=g.actor_type,
            )
        logger.info("Trigger cancelled: %s by %s (%s / %s)", plain, g.actor, creator, lane)
        return jsonify(
            {
                "uuid": uid.add_core_prefix(plain),
                "status": "cancelled",
                "status_reason": "app_cancelled",
            }
        ), 200


def _write_action_fact(source, lane, operation, plain, creator) -> None:
    """The create-path audit fact (creates carry no EntityDelta — the
    change feed's entity_created row covers existence — but the Action
    attribution still lands)."""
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
                        "trigger_uuid": uid.add_core_prefix(plain),
                        "creator": creator,
                    },
                    "context": (f"Trigger verb-family write ({operation}) via the {lane} lane"),
                },
                integrity_hash=None,
                fidelity="full",
            )
        )
