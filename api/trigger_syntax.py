"""Trigger condition/action syntax validation (Slice A N2).

Fail-closed validation of the condition/action grammar pinned by
notes/notification-trigger-syntax-v0_1.md (S0, provisional 2026-12-15)
— the memo §4 vocabulary: at_time forms (absolute | target_field |
recurrence_slot), the `while` liveness clause, on_miss (drop|catch_up;
digest reserved), and the v1 notify action with {target.<field>}
template slots.

The caps-without-routes lesson is normative here: RESERVED vocabulary
(on_event conditions, digest on_miss, non-notify actions) is rejected
with DISTINCT codes — never a silent accept of syntax no route can
execute. Everything unknown is rejected outright.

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

_CONDITION_KINDS = frozenset({"at_time", "on_event"})
_AT_TIME_KINDS = frozenset({"absolute", "target_field", "recurrence_slot"})
_ON_MISS_VALUES = frozenset({"drop", "catch_up"})
_ACTION_KINDS = frozenset({"notify"})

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
    with a distinct details code per refusal class.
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
    if kind == "on_event":
        # RESERVED (memo §10: lands after at_time). The match vocabulary
        # is unpinned by design — nothing may create one yet.
        raise ValidationError(
            "condition.kind 'on_event' is reserved and unimplemented — "
            "it lands after at_time (memo §10)",
            {"field": "condition.kind", "code": "reserved_condition"},
        )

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


def validate_action(action) -> dict:
    """Fail-closed validation of one action object (syntax doc §3)."""
    if not isinstance(action, dict):
        raise ValidationError(
            "action must be an object",
            {"field": "action", "code": "invalid_action"},
        )
    kind = action.get("kind")
    if kind not in _ACTION_KINDS:
        raise ValidationError(
            f"unknown action.kind: {kind!r} (v1 allows: {sorted(_ACTION_KINDS)})",
            {"field": "action.kind", "code": "unknown_action_kind"},
        )
    title = action.get("title")
    if not isinstance(title, str) or not title.strip():
        raise ValidationError(
            "action.title is required and must be a non-empty string",
            {"field": "action.title", "code": "invalid_action"},
        )
    _check_template(title, "action.title")
    for field in ("body", "open_path"):
        value = action.get(field)
        if value is not None:
            _check_template(value, f"action.{field}")
    for field in ("priority", "category"):
        value = action.get(field)
        if value is not None and not isinstance(value, str):
            raise ValidationError(
                f"action.{field} must be a string or null",
                {"field": f"action.{field}"},
            )
    audience = action.get("audience")
    if audience is not None and audience not in ("operator", "agent"):
        raise ValidationError(
            "action.audience must be 'operator', 'agent', or null (contract enum)",
            {"field": "action.audience"},
        )
    unknown = sorted(
        set(action) - {"kind", "title", "body", "open_path", "priority", "category", "audience"}
    )
    if unknown:
        raise ValidationError(
            f"unknown action field(s): {unknown}",
            {"field": "action", "code": "unknown_action_field"},
        )
    return action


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
