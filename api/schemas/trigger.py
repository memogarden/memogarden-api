"""Request schemas for the Trigger verb family (Slice A N2, v0.2).

Shapes pinned by notes/notification-trigger-syntax-v0_1.md (v0.2,
provisional 2026-12-15). The condition/action objects ride through as
loose dicts here — the fail-closed grammar validation lives in
api/trigger_syntax.py (distinct refusal codes per class), so the
pydantic layer pins envelope shape and the syntax layer pins
vocabulary. v0.2: actions are verb-generic ({verb, args}); the record
gains `mode` (once | every, default once).
"""

from typing import Literal

from pydantic import BaseModel, Field


class CreateTriggerRequest(BaseModel):
    """Body for POST /api/v1/triggers (natural-key upsert).

    creator is lane-bound (memo §8); only the operator lane may name it
    explicitly. Duplicate creates under the same {creator, source_key}
    converge on the stored row (identical payload → silent no-op).
    """

    source_key: str = Field(
        description="Creator-chosen stable id (natural-key half; "
        "non-null required — upsert contract).",
    )
    creator: str | None = Field(
        default=None,
        description="Explicit creator — operator lane only (defaults "
        "to the operator principal); key/session lanes are bound and "
        "refuse a differing value.",
    )
    target_uuid: str | None = Field(
        default=None,
        description="The attention referent (core_-prefixed) — "
        "required for target_field / recurrence_slot conditions "
        "(overridable per-action via args.target_uuid).",
    )
    mode: Literal["once", "every"] | None = Field(
        default=None,
        description="Execution cadence (v0.2): once (default) = one "
        "execution → fired; every = re-arms after each execution. "
        "recurrence_slot conditions ignore it.",
    )
    condition: dict = Field(description="Condition object (fail-closed syntax validation).")
    action: dict = Field(description="Action object (v0.2 verb-generic {verb, args}).")
    refs: dict | None = Field(
        default=None,
        description="Creator-local cross-references (refs.<system> house pattern).",
    )


class UpdateTriggerRequest(BaseModel):
    """Body for PATCH /api/v1/triggers/<uuid> (upsert-merge).

    Field classes drive the writer partition (memo §4): intent fields
    (target_uuid/mode/condition/action/refs) are creator-lane writes;
    evaluation fields (status/status_reason) are control-lane writes;
    mixing classes in one body is a 400 (field-level single-writer).
    An explicit null clears a nullable intent field (refs, and
    target_uuid where the condition does not need a target; mode
    resets to the default once); condition and action are replace-only
    (a trigger without them is outside the contract).
    """

    target_uuid: str | None = None
    mode: Literal["once", "every"] | None = None
    condition: dict | None = None
    action: dict | None = None
    refs: dict | None = None
    status: Literal["armed", "fired", "cancelled"] | None = None
    status_reason: Literal["app_cancelled", "resolved", "superseded"] | None = None


class CancelTriggerRequest(BaseModel):
    """Body for POST /api/v1/triggers/<uuid>/cancel — the creator's
    status write per the writer partition; the reason is PINNED to
    app_cancelled (the creator cancelling its own intent). Control's
    auto-cancels ride the update verb's evaluation lane (reason
    resolved), not this verb."""

    pass
