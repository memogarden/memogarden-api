"""Request schemas for Notification lifecycle actions.

The vocabulary is pinned by the entity contract
(schemas/types/entities/notification.schema.json, data.status_reason):
withdrawal is a terminal STATE of an attention object, never a
correction — so it rides the lifecycle fields (status/status_reason/
withdrawn_at) via upsert-merge, never retire_entity or superseded_by
(reclassification ≠ resolution).
"""

from typing import Literal

from pydantic import BaseModel, Field


class WithdrawRequest(BaseModel):
    """Body for POST /notifications/<uuid>/withdraw.

    reason is REQUIRED (unlike the Event dismiss's optional free-form
    reason): the contract pins status_reason to a closed five-value
    vocabulary — why attention ended is the load-bearing part of a
    withdrawal record, and an enum keeps the delta stream legible.
    """

    reason: Literal["dismissed", "app_cancelled", "resolved", "expired", "handled"] = Field(
        description="Why attention ended (contract data.status_reason "
        "vocabulary): dismissed (user dismissed the shelf item), "
        "app_cancelled (source app retracted it), resolved/expired/"
        "handled (the condition passed, aged out, or was acted on).",
    )
