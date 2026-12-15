"""Request schemas for Notification lifecycle actions.

The vocabulary is pinned by the entity contract
(schemas/types/entities/notification.schema.json, data.status_reason):
withdrawal is a terminal STATE of an attention object, never a
correction — so it rides the lifecycle fields (status/status_reason/
withdrawn_at) via upsert-merge, never retire_entity or superseded_by
(reclassification ≠ resolution).

Slice A N2 (unified notification layer, memo §5/§8, provisional
2026-12-15): the derived profile's natural key is {origin, creator,
source_key} (v2 — creator renamed from emitter), direct mints ride
POST /api/v1/notifications (origin pinned "derived"), updates are
upsert-merge (explicit null clears), and the status_reason vocabulary
grows "superseded" (a reschedule retraction — distinct from
app_cancelled).
"""

from typing import Literal

from pydantic import BaseModel, Field


class WithdrawRequest(BaseModel):
    """Body for POST /notifications/<uuid>/withdraw (and /retire).

    reason is REQUIRED (unlike the Event dismiss's optional free-form
    reason): the contract pins status_reason to a closed vocabulary —
    why attention ended is the load-bearing part of a withdrawal
    record, and an enum keeps the delta stream legible.
    """

    reason: Literal[
        "dismissed", "app_cancelled", "resolved", "superseded", "expired", "handled"
    ] = Field(
        description="Why attention ended (contract data.status_reason "
        "vocabulary): dismissed (user dismissed the shelf item), "
        "app_cancelled (source app retracted it), resolved/expired/"
        "handled (the condition passed, aged out, or was acted on), "
        "superseded (replaced by a successor slot — reschedule "
        "retraction).",
    )


class CreateNotificationRequest(BaseModel):
    """Body for POST /api/v1/notifications — a DIRECT mint (origin
    pinned "derived"): immediate attention, no scheduling (scheduling
    is the Trigger's job, memo §5). Trigger executions mint through the
    same verb as the control lane. Natural key {origin, creator,
    source_key}; identical re-mints no-op via the synthesized etag."""

    source_key: str = Field(
        description="Creator-chosen stable key making re-mints "
        "idempotent (natural-key half; non-null required — upsert "
        "contract). Control's slot-keyed form: '<trigger.source_key>"
        "|<slot>'.",
    )
    creator: str | None = Field(
        default=None,
        description="Explicit creator — operator lane only (defaults "
        "to the operator principal); key/session lanes are bound and "
        "refuse a differing value.",
    )
    title: str = Field(description="Generated title (non-empty).")
    text: str | None = Field(
        default=None, description="Generated main text (may be a summary line)."
    )
    open_path: str | None = Field(
        default=None,
        description="Click-routing hint under /apps/<creator-or-app>/ "
        "(v2 field; substitution already resolved — store the final "
        "rendering).",
    )
    priority: str | None = Field(default=None, description="Urgency judgment.")
    category: str | None = Field(default=None, description="Source category hint.")
    audience: Literal["operator", "agent"] | None = Field(
        default=None, description="Attention principal (absent reads operator)."
    )
    target_uuid: str | None = Field(
        default=None,
        description="The thing needing attention (core_-prefixed) when it exists in MemoGarden.",
    )


class UpdateNotificationRequest(BaseModel):
    """Body for PATCH /api/v1/notifications/<uuid> — upsert-merge on
    content fields (explicit null clears; absent keys survive). The
    lifecycle fields (status/status_reason/withdrawn_at) are NOT
    writable here: withdrawal is its own terminal verb; attention
    transitions for trigger-minted notifications ride the control lane
    through it."""

    title: str | None = None
    text: str | None = None
    open_path: str | None = None
    priority: str | None = None
    category: str | None = None
    audience: Literal["operator", "agent", None] | None = None
    target_uuid: str | None = None


class NotifyUpdateRequest(UpdateNotificationRequest):
    """Body for the /mg op=notify.update — the content-field merge plus
    the TARGET the verb addresses ({op, target, ...fields}; /mg verbs
    address records through target, the /mg get convention)."""

    target: str = Field(
        description="The notification to update (core_-prefixed uuid).",
    )


class NotifyRetireRequest(BaseModel):
    """Body for the /mg op=notify.retire — the withdraw semantics under
    the retire operation stamp ({op, target, reason})."""

    target: str = Field(
        description="The notification to retire (core_-prefixed uuid).",
    )
    reason: Literal[
        "dismissed", "app_cancelled", "resolved", "superseded", "expired", "handled"
    ] = Field(
        description="Why attention ended (contract data.status_reason "
        "vocabulary — Control's reconciliations retire with resolved / "
        "superseded).",
    )
