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

    # The union vocabulary (client-platform spec §10.2): provider-node
    # classes AND the client-app class share one Literal pin here; which
    # subset is legal for WHICH target_class is the service layer's job
    # (class-consistency at intake + mint — see api/enrollments.py).
    capabilities: list[
        Literal["provider_push", "artifact_write", "mg_api", "sse", "app_drain"]
    ] = Field(default_factory=list)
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
    # Enrollment class (client-platform spec §10.2/§10.5): what the mint
    # produces. Default "provider_node" keeps the landed Android provider
    # app's intakes (no target_class field) wire-compatible — they keep
    # minting provider rows exactly as before.
    target_class: Literal["client_app", "provider_node"] = "provider_node"
    # Manifest type (RFC-004 §12.2 as amended by the satellite handshake
    # spec v0.3 §4 — the same vocabulary as RegisterProviderRequest.type;
    # which type is legal for WHICH target_class is the service layer's
    # job, like the capability sets). type: satellite gates the mint:
    # approval attests the app key and issues the TLS leaf.
    type: Literal["server", "satellite", "app"] = "server"
    # Satellite registration payload (satellite spec §4, review O2): the
    # identity key's possession proof + the TLS key's CSR. Present ONLY
    # on type: satellite intakes; the service verifies everything BEFORE
    # storing anything as mintable (D4 — verify-before-sign fails
    # closed). Grammar details are the service's wire rules; these bounds
    # are transport hygiene only.
    app_pubkey: str | None = Field(default=None, max_length=64)
    mint_sig: str | None = Field(default=None, max_length=128)
    ext: str | None = Field(default=None, max_length=1000)
    tls_spki_hash: str | None = Field(default=None, max_length=64)
    csr_pem: str | None = Field(default=None, max_length=20000)


class ApproveRequest(BaseModel):
    """Payload for POST /api/v1/enrollments/<id>/approve (JWT, RFC-018 §6 step 3).

    Every field is optional — omitted = keep the requested value. scope_grants
    REPLACES the requested grant set when given (empty list = approve with no
    grants); provider_name overrides the minted provider row's name
    (operator naming authority, RFC-018 §7).
    """

    model_config = ConfigDict(extra="forbid")

    # Same union as EnrollWants: the operator may shrink a client_app
    # approval to a subset of the client-app vocabulary. Class-consistency
    # (which subset is legal for this row) is enforced by the service at
    # mint time.
    capabilities: list[
        Literal["provider_push", "artifact_write", "mg_api", "sse", "app_drain"]
    ] | None = None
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
