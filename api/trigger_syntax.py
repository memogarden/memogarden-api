"""Trigger condition/action syntax validation (Slice A N2, v0.2).

Fail-closed validation of the condition/action grammar pinned by
notes/notification-trigger-syntax-v0_1.md (v0.2, provisional
2026-12-15) — the memo §4 vocabulary: at_time forms (absolute |
target_field | recurrence_slot), the `while` liveness clause, on_miss
(drop|catch_up; digest reserved), VERB-GENERIC actions ({verb, args}
on the /mg namespace — v0.1's kind shape retired pre-deploy), and the
`mode` record field (once|every).

The caps-without-routes lesson is normative here: RESERVED vocabulary
is rejected with DISTINCT codes — the three event-condition kinds
(on_fact / on_entity / on_relation) are SHAPE-VALIDATED but
create-REJECTED (`reserved_on_fact` / `reserved_on_entity` /
`reserved_on_relation`) until the on_event evaluator slice lands; the
action verb is checked against the /mg verb registry
(`unknown_verb`) and the v1 execution allowlist
(`verb_not_executable`). Everything unknown is rejected outright.

Validation is payload-shape level (names, enums, datetime parseability,
field-name charset). Existence checks that need a Core connection (the
target entity, the referenced Recurrence rule) live in the verb
handlers — this module stays connection-free so tests can pin the
grammar in isolation.
"""

import re
from datetime import UTC, datetime

from system.exceptions import ValidationError

# The reserved evaluation principal (memo §4 writer partition): only
# memogarden-control's lane writes evaluation state under this name.
RESERVED_CREATOR = "control"

# Data-field names ride JSON paths (find_by_data dotted-path rule) — a
# conservative identifier charset keeps every consumer safe.
_FIELD_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,63}$")

_MAX_TEMPLATE_LEN = 2000

_MAX_SOURCE_KEY_LEN = 256

_CONDITION_KINDS = frozenset({"at_time", "on_fact", "on_entity", "on_relation"})
_AT_TIME_KINDS = frozenset({"absolute", "target_field", "recurrence_slot"})
_ON_MISS_VALUES = frozenset({"drop", "catch_up"})

# Event-kind vocabularies (shape-pinned; evaluation unimplemented).
_ON_FACT_EVENTS = frozenset({"created", "superseded"})
_ON_ENTITY_EVENTS = frozenset({"created", "modified", "retired"})
_ON_RELATION_EVENTS = frozenset({"created", "modified"})

# The v1 execution allowlist (v0.2 §3): the grammar is verb-generic;
# this set is a rollout guardrail — widens by operator ruling only.
EXECUTABLE_VERBS = frozenset({"notify.create", "notify.update", "notify.retire"})

# The notify-family argument fields (the /mg notify.create body).
_NOTIFY_ARG_FIELDS = frozenset(
    {
        "title",
        "body",
        "open_path",
        "priority",
        "category",
        "audience",
        "target_uuid",
    }
)

_MODE_VALUES = frozenset({"once", "every"})

# Datetime fields that must parse when present on the target at create
# time — checked by the verb via check_target_datetime_field.
_DATETIME_FIELD_MESSAGE = (
    "must be a timezone-aware ISO 8601 datetime — ground truth is "
    "absolute (naive datetimes are refused)"
)


def parse_tz_aware_datetime(value, field: str) -> datetime:
    """Parse a timezone-aware ISO 8601 datetime; refuse naive values.

    The events.py ground-truth rule: a condition or slot naming a time
    without an offset is ambiguous under DST and timezone edits — the
    grammar refuses it at validation, not at evaluation.
    """
    if not isinstance(value, str) or not value:
        raise ValidationError(
            f"{field} must be a non-empty ISO 8601 datetime string",
            {"field": field},
        )
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise ValidationError(
            f"{field} is not a parseable ISO datetime: {value!r}",
            {"field": field},
        ) from None
    if parsed.tzinfo is None:
        raise ValidationError(
            f"{field} {_DATETIME_FIELD_MESSAGE}",
            {"field": field, "value": value},
        )
    return parsed.astimezone(UTC)


def _check_field_name(value, field: str) -> None:
    if not isinstance(value, str) or not _FIELD_NAME.fullmatch(value):
        raise ValidationError(
            f"{field} must match ^[A-Za-z][A-Za-z0-9_]{{0,63}}$ "
            f"(a plain data-field name), got {value!r}",
            {"field": field, "value": value},
        )


def _check_template(value, field: str) -> None:
    if not isinstance(value, str):
        raise ValidationError(
            f"{field} must be a string, got {type(value).__name__}",
            {"field": field},
        )
    if len(value) > _MAX_TEMPLATE_LEN:
        raise ValidationError(
            f"{field} exceeds the {_MAX_TEMPLATE_LEN}-character cap",
            {"field": field},
        )
    # Substitution slots must be well-formed: {target.<field>} or the
    # reserved scalar {slot}. An unterminated brace would mint garbage.
    for token in re.findall(r"\{([^}]*)\}", value):
        if token == "slot":
            continue
        if not token.startswith("target."):
            raise ValidationError(
                f"{field} carries an unknown substitution slot "
                f"{{{token}}} (allowed: {{target.<field>}} and {{slot}})",
                {"field": field, "slot": token},
            )
        _check_field_name(token[len("target.") :], f"{field} slot target field {token!r}")


def validate_condition(condition) -> dict:
    """Fail-closed validation of one condition object (syntax doc §2).

    Returns the condition unchanged on success; raises ValidationError
    with a distinct details code per refusal class. The three event
    kinds (on_fact / on_entity / on_relation) are SHAPE-VALIDATED first
    (their grammar is pinned) and then create-REJECTED with their
    distinct reserved codes — the flip to accept-at-create lands with
    the on_event evaluator slice.
    """
    if not isinstance(condition, dict):
        raise ValidationError(
            "condition must be an object",
            {"field": "condition", "code": "invalid_condition"},
        )
    kind = condition.get("kind")
    if kind not in _CONDITION_KINDS:
        raise ValidationError(
            f"unknown condition.kind: {kind!r} (allowed: {sorted(_CONDITION_KINDS)})",
            {"field": "condition.kind", "code": "unknown_condition_kind"},
        )

    if kind in ("on_fact", "on_entity", "on_relation"):
        _validate_event_condition(kind, condition)
        # Shape-valid but not executable yet — the reserved gate.
        raise ValidationError(
            f"condition.kind {kind!r} is shape-pinned but evaluation is "
            "unimplemented — it is accepted at create when the on_event "
            "evaluator slice lands (memo §10)",
            {"field": "condition.kind", "code": f"reserved_{kind}"},
        )

    # kind == "at_time"
    at_time = condition.get("at_time")
    if not isinstance(at_time, dict):
        raise ValidationError(
            "condition.at_time is required for at_time conditions and must be an object",
            {"field": "condition.at_time", "code": "invalid_at_time"},
        )
    at_kind = at_time.get("kind")
    if at_kind not in _AT_TIME_KINDS:
        raise ValidationError(
            f"unknown condition.at_time.kind: {at_kind!r} (allowed: {sorted(_AT_TIME_KINDS)})",
            {"field": "condition.at_time.kind", "code": "unknown_at_time_kind"},
        )
    if at_kind == "absolute":
        parse_tz_aware_datetime(at_time.get("at"), "condition.at_time.at")
    elif at_kind == "target_field":
        _check_field_name(at_time.get("field"), "condition.at_time.field")
    else:  # recurrence_slot
        _check_field_name(at_time.get("anchor_field"), "condition.at_time.anchor_field")
        _check_field_name(at_time.get("rrule_ref"), "condition.at_time.rrule_ref")

    unknown = sorted(set(condition) - {"kind", "at_time", "while", "on_miss"})
    if unknown:
        raise ValidationError(
            f"unknown condition field(s): {unknown} (allowed: kind, at_time, while, on_miss)",
            {"field": "condition", "code": "unknown_condition_field"},
        )

    while_clause = condition.get("while")
    if while_clause is not None:
        if not isinstance(while_clause, dict) or set(while_clause) != {"field", "equals"}:
            raise ValidationError(
                "condition.while must be an object with exactly {field, equals}",
                {"field": "condition.while", "code": "invalid_while"},
            )
        _check_field_name(while_clause.get("field"), "condition.while.field")
        # equals may be any JSON scalar; objects/arrays are not scalar
        # comparisons — refuse (a dict would never compare true).
        if isinstance(while_clause.get("equals"), (dict, list)):
            raise ValidationError(
                "condition.while.equals must be a JSON scalar",
                {"field": "condition.while.equals", "code": "invalid_while"},
            )

    on_miss = condition.get("on_miss")
    if on_miss is not None and on_miss != "drop":
        # Absent and explicit "drop" are the same default; anything else
        # goes through the vocabulary gate (catch_up admitted, digest
        # RESERVED with its own code, unknown refused).
        if on_miss == "digest":
            raise ValidationError(
                "on_miss 'digest' is reserved future vocabulary (syntax doc §2.1)",
                {"field": "condition.on_miss", "code": "reserved_on_miss"},
            )
        if on_miss not in _ON_MISS_VALUES:
            raise ValidationError(
                f"unknown condition.on_miss: {on_miss!r} (allowed: {sorted(_ON_MISS_VALUES)})",
                {"field": "condition.on_miss", "code": "unknown_on_miss"},
            )

    return condition


def _validate_event_condition(kind: str, condition: dict) -> None:
    """Shape validation for the pinned event kinds (syntax doc §2.2–§2.4).
    Raises ValidationError on shape problems; returns None when the shape
    is well-formed (the caller then applies the reserved gate)."""
    event = condition.get("event")
    allowed_events = {
        "on_fact": _ON_FACT_EVENTS,
        "on_entity": _ON_ENTITY_EVENTS,
        "on_relation": _ON_RELATION_EVENTS,
    }[kind]
    if event not in allowed_events:
        raise ValidationError(
            f"{kind}.event must be one of {sorted(allowed_events)}, got {event!r}",
            {"field": f"{kind}.event", "code": "invalid_event_condition"},
        )

    if kind == "on_relation":
        relation_type = condition.get("relation_type")
        if not isinstance(relation_type, str) or not relation_type.strip():
            raise ValidationError(
                "on_relation.relation_type is required (a relations-registry name)",
                {"field": "on_relation.relation_type", "code": "invalid_event_condition"},
            )
        selector_constraints = 1 if relation_type else 0
        for endpoint in ("subject", "object"):
            selector = condition.get(endpoint)
            if selector is None:
                continue
            if not isinstance(selector, dict):
                raise ValidationError(
                    f"on_relation.{endpoint} must be a selector object {{{{id?, type?, match?}}}}",
                    {"field": f"on_relation.{endpoint}", "code": "invalid_event_condition"},
                )
            unknown = sorted(set(selector) - {"id", "type", "match"})
            if unknown:
                raise ValidationError(
                    f"on_relation.{endpoint} carries unknown selector field(s): {unknown}",
                    {"field": f"on_relation.{endpoint}", "code": "invalid_event_condition"},
                )
            if any(v is not None for v in selector.values()):
                selector_constraints += 1
        if selector_constraints == 0:
            raise ValidationError(
                "on_relation requires at least one selector constraint "
                "(relation_type counts; subject/object selectors optional)",
                {"field": "on_relation", "code": "invalid_event_condition"},
            )
        unknown = sorted(set(condition) - {"kind", "event", "relation_type", "subject", "object"})
    else:
        selector_constraints = sum(
            1 for key in ("id", "type", "match") if condition.get(key) is not None
        )
        if selector_constraints == 0:
            raise ValidationError(
                f"{kind} requires at least one of id / type / match "
                "(pin the condition to one record or constrain a class)",
                {"field": kind, "code": "invalid_event_condition"},
            )
        watch_id = condition.get("id")
        if watch_id is not None:
            expected_prefix = "soil_" if kind == "on_fact" else "core_"
            if not isinstance(watch_id, str) or not watch_id.startswith(expected_prefix):
                raise ValidationError(
                    f"{kind}.id must be a {expected_prefix}-prefixed uuid",
                    {"field": f"{kind}.id", "code": "invalid_event_condition"},
                )
        watch_type = condition.get("type")
        if watch_type is not None and (
            not isinstance(watch_type, str) or not _FIELD_NAME.fullmatch(watch_type)
        ):
            raise ValidationError(
                f"{kind}.type must be a plain record type name",
                {"field": f"{kind}.type", "code": "invalid_event_condition"},
            )
        match = condition.get("match")
        if match is not None:
            if not isinstance(match, dict):
                raise ValidationError(
                    f"{kind}.match must be an object of exact scalar "
                    "equalities on top-level data fields",
                    {"field": f"{kind}.match", "code": "invalid_event_condition"},
                )
            for field_name in match:
                _check_field_name(field_name, f"{kind}.match field")
            if any(isinstance(v, (dict, list)) for v in match.values()):
                raise ValidationError(
                    f"{kind}.match values must be JSON scalars "
                    "(exact scalar equality — syntax doc §2)",
                    {"field": f"{kind}.match", "code": "invalid_event_condition"},
                )
        unknown = sorted(set(condition) - {"kind", "event", "id", "type", "match"})

    if unknown:
        raise ValidationError(
            f"unknown {kind} field(s): {unknown}",
            {"field": kind, "code": "invalid_event_condition"},
        )


def validate_action(action) -> dict:
    """Fail-closed validation of one action object (syntax doc §3,
    v0.2 verb-generic shape).

    verb: required dotted /mg verb name — unknown → 400 unknown_verb
    (checked against the LIVE /mg verb registry); known-but-not on the
    v1 execution allowlist → 400 verb_not_executable. args: required
    object; notify-family payloads carry the notification content
    fields plus an optional target_uuid override. v0.1's kind shape is
    RETIRED (an action carrying kind lands in the unknown-field refusal).
    """
    if not isinstance(action, dict):
        raise ValidationError(
            "action must be an object",
            {"field": "action", "code": "invalid_action"},
        )
    verb = action.get("verb")
    if not isinstance(verb, str) or not verb.strip():
        raise ValidationError(
            "action.verb is required (a dotted /mg verb name)",
            {"field": "action.verb", "code": "unknown_verb"},
        )
    registry = _mg_verb_registry()
    if verb not in registry:
        raise ValidationError(
            f"unknown action.verb: {verb!r} — verbs live in the /mg "
            "namespace (checked against the /mg verb registry)",
            {"field": "action.verb", "code": "unknown_verb"},
        )
    if verb not in EXECUTABLE_VERBS:
        raise ValidationError(
            f"action.verb {verb!r} is a known /mg verb but is not on the "
            "v1 execution allowlist (notify.create / notify.update / "
            "notify.retire — widens by operator ruling only)",
            {"field": "action.verb", "code": "verb_not_executable"},
        )

    args = action.get("args")
    if not isinstance(args, dict):
        raise ValidationError(
            "action.args is required and must be an object",
            {"field": "action.args", "code": "invalid_action"},
        )
    title = args.get("title")
    if not isinstance(title, str) or not title.strip():
        raise ValidationError(
            "action.args.title is required and must be a non-empty string",
            {"field": "action.args.title", "code": "invalid_action"},
        )
    _check_template(title, "action.args.title")
    for field in ("body", "open_path"):
        value = args.get(field)
        if value is not None:
            _check_template(value, f"action.args.{field}")
    for field in ("priority", "category"):
        value = args.get(field)
        if value is not None and not isinstance(value, str):
            raise ValidationError(
                f"action.args.{field} must be a string or null",
                {"field": f"action.args.{field}"},
            )
    audience = args.get("audience")
    if audience is not None and audience not in ("operator", "agent"):
        raise ValidationError(
            "action.args.audience must be 'operator', 'agent', or null (contract enum)",
            {"field": "action.args.audience"},
        )
    override = args.get("target_uuid")
    if override is not None and (not isinstance(override, str) or not override.startswith("core_")):
        raise ValidationError(
            "action.args.target_uuid override must be a core_-prefixed "
            "entity uuid or null (null = the trigger's target)",
            {"field": "action.args.target_uuid", "code": "invalid_target"},
        )
    unknown = sorted(set(args) - _NOTIFY_ARG_FIELDS)
    if unknown:
        raise ValidationError(
            f"unknown action.args field(s): {unknown}",
            {"field": "action.args", "code": "unknown_action_field"},
        )
    unknown = sorted(set(action) - {"verb", "args"})
    if unknown:
        raise ValidationError(
            f"unknown action field(s): {unknown} (allowed: verb, args — "
            "the v0.1 kind shape is retired)",
            {"field": "action", "code": "unknown_action_field"},
        )
    return action


def args_target_override(action: dict):
    """The action's target_uuid override (None = inherit the trigger's)."""
    args = action.get("args") or {}
    return args.get("target_uuid")


def validate_mode(value) -> str:
    """mode ∈ {once, every} when present (default once) — syntax doc §6."""
    if value is None:
        return "once"
    if value not in _MODE_VALUES:
        raise ValidationError(
            f"mode must be one of {sorted(_MODE_VALUES)}, got {value!r}",
            {"field": "mode", "code": "invalid_mode"},
        )
    return value


def condition_ignores_mode(condition: dict) -> bool:
    """recurrence_slot conditions ignore mode (per-slot re-arm)."""
    at_time = condition.get("at_time") or {}
    return at_time.get("kind") == "recurrence_slot"


def _mg_verb_registry() -> frozenset:
    """The LIVE /mg verb registry (lazy import — api.semantic owns the
    dispatcher; the registry is the create-time unknown_verb oracle)."""
    from api.semantic import MG_VERB_REGISTRY

    return MG_VERB_REGISTRY


def condition_needs_target(condition: dict) -> bool:
    """True when the condition reads live target state (syntax doc:
    target_field / recurrence_slot require a target_uuid)."""
    at_time = condition.get("at_time") or {}
    return at_time.get("kind") in ("target_field", "recurrence_slot")


def check_target_datetime_field(target_data: dict, field: str, label: str) -> None:
    """When a datetime-bearing field is present on the target, it must
    parse tz-aware (syntax doc validation contract). Absent/null is
    legal — absence IS the state (floating task)."""
    value = target_data.get(field)
    if value is None:
        return
    parse_tz_aware_datetime(value, label)


def validate_source_key(value) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(
            "source_key is required and must be a non-empty string "
            "(natural-key half; must be non-null at create — upsert "
            "contract)",
            {"field": "source_key", "code": "invalid_source_key"},
        )
    if len(value) > _MAX_SOURCE_KEY_LEN:
        raise ValidationError(
            f"source_key exceeds the {_MAX_SOURCE_KEY_LEN}-character cap",
            {"field": "source_key", "code": "invalid_source_key"},
        )
    return value
