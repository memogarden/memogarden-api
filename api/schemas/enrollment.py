"""Pydantic schemas for the app enrollment API (RFC-018).

The intake is the system's one UNAUTHENTICATED write surface — the flow's
premise is that the app has no credential yet — so the request envelope is
strict: extra="forbid" on both models (the push lane's extra="allow" exists
for entity-op extras; enrollment is operator-reviewed, a strict envelope
keeps garbage out of the review card). Capability vocabularies are pinned
with Literal so unknown values fail validation at the door (422 → 400).
"""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class EnrollWants(BaseModel):
    """What the app is asking for (RFC-018 §6 step 1).

    - capabilities: restricted-key classes for the minted API key
      (E3 vocabulary minus provider_run — an enrolled app ingests, it
      does not trigger runs). Empty = unrestricted key (legacy behavior).
    - provider_capabilities: the push provider row's declared entity-lane
      vocabulary (same as RegisterProviderRequest.capabilities).
    - scope_grants: RFC-011 scope references (uuid / builtin alias /
      Scope label) the app wants read visibility into. Raw refs ride
      inert through intake; they resolve at approval, where unknown refs
      fail the approval (the row stays pending).
    """

    model_config = ConfigDict(extra="forbid")

    capabilities: list[Literal["provider_push", "artifact_write"]] = Field(
        default_factory=list
    )
    provider_capabilities: list[Literal["upsert_entities", "retire_entities"]] = (
        Field(default_factory=list)
    )
    scope_grants: list[str] = Field(default_factory=list, max_length=10)


class EnrollRequest(BaseModel):
    """Payload for POST /api/v1/enrollments (public intake, RFC-018 §6).

    provider_name uses the same slug grammar as RegisterProviderRequest —
    approval mints a providers row with this name (or the approved
    override), so the registry's constraints apply at the door.
    """

    model_config = ConfigDict(extra="forbid")

    provider_name: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,63}$")
    display_name: str = Field(max_length=120)
    device_fingerprint: str = Field(default="", max_length=200)
    wants: EnrollWants = Field(default_factory=EnrollWants)


class ApproveRequest(BaseModel):
    """Payload for POST /api/v1/enrollments/<id>/approve (JWT, RFC-018 §6 step 3).

    Every field is optional — omitted = keep the requested value. scope_grants
    REPLACES the requested grant set when given (empty list = approve with no
    grants); provider_name overrides the minted provider row's name
    (operator naming authority, RFC-018 §7).
    """

    model_config = ConfigDict(extra="forbid")

    capabilities: list[Literal["provider_push", "artifact_write"]] | None = None
    provider_capabilities: list[Literal["upsert_entities", "retire_entities"]] | None = (
        None
    )
    scope_grants: list[str] | None = Field(default=None, max_length=10)
    provider_name: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_-]{0,63}$")


class ClaimRequest(BaseModel):
    """Payload for POST /api/v1/enrollments/<id>/claim (public completion step).

    The claim token was minted server-side at intake and returned to the
    app exactly once; it is the app's redemption credential (the OAuth
    device-flow shape: the app holds its own completion token from the
    start and polls for approval).
    """

    model_config = ConfigDict(extra="forbid")

    claim_token: str = Field(min_length=1, max_length=200)
