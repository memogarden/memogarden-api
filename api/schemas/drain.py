"""Drain protocol request schemas (client-platform spec §7.3, phase 3).

The batch report contract: per-record problems are REPORTED (status
``rejected``/``deferred`` in the results array), never batch-level 400s —
so ``records`` stays a raw ``list[dict]`` and the handler validates each
record's shape and semantics individually. Only top-level structural
problems (unknown fields, wrong types) 400 here.
"""

from pydantic import BaseModel, ConfigDict, Field


class DrainRequest(BaseModel):
    """POST /mg/drain body.

    - app_id: the draining app's id; must equal the presenting key's
      bound client-app Agent ``data.app_id`` (checked in the handler).
    - device_label: optional free text identifying the draining device.
    - batch_id: caller-chosen idempotency/echo key (the SDK's drain_log
      journal key); echoed in the response, not persisted Core-side.
    - records: the batch; each record = {internal_uuid, type, op,
      payload, client_created_at?, client_updated_at?}.
    """

    model_config = ConfigDict(extra="forbid")

    app_id: str = Field(min_length=1, max_length=64)
    device_label: str | None = Field(default=None, max_length=128)
    batch_id: str = Field(min_length=1, max_length=128)
    records: list[dict] = Field(default_factory=list)
