"""Pydantic schemas for Semantic API requests and responses.

Per RFC-005 v7, the Semantic API uses a message-passing interface with
a consistent request/response envelope format.

Request envelope:
    {"op": "create", "type": "Contact", "data": {...}}

Response envelope (success):
    {"ok": true, "actor": "<username or core_<agent uuid>>", "timestamp": "...", "result": {...}}

Response envelope (error):
    {"ok": false, "actor": "<username or core_<agent uuid>>", "timestamp": "...", "error": {...}}
"""

import re
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

# ============================================================================
# Request Envelope
# ============================================================================

class SemanticRequest(BaseModel):
    """Base Semantic API request envelope.

    All requests use the "op" field to specify the verb.
    Additional fields vary by operation.

    Session 6: Added bypass_semantic_api field to prevent audit recursion.
    """

    op: Literal[
        "create", "edit", "forget", "get", "query",
        "add", "amend",
        "link", "unlink", "edit_relation", "get_relation", "query_relation", "explore",
        "enter", "leave", "focus",
        # "rejoin",  # TODO: Not yet implemented (RFC-003 v4)
        "track", "search",
        # "register",  # TODO: Not yet implemented (RFC-005 v7)
        "commit_artifact", "get_artifact_at_commit", "diff_commits",
        "fold", "get_conversation",
        # Reconciliation bundle (statement rows ↔ transactions)
        "reconcile", "unreconcile", "match.candidates", "stmt.completeness",
        "stmt.meaning", "stmt.explain", "stmt.unexplain"
    ] = Field(..., description="Operation verb")
    bypass_semantic_api: bool = Field(default=False, description="If True, skip audit logging (internal use)")


# ============================================================================
# Common Request Types
# ============================================================================

class CreateRequest(SemanticRequest):
    """Request to create an entity.

    Per RFC-005:
    - create: to bring into being. Reifies a belief into existence in MemoGarden
    """
    op: Literal["create"] = "create"  # type: ignore[var-annotated]
    type: str = Field(..., description="Entity type (e.g., 'Transaction', 'Recurrence')")
    data: dict[str, Any] = Field(default_factory=dict, description="Entity data (type-specific fields)")
    metadata: dict[str, Any] | None = Field(default=None, description="Optional app-defined metadata")


class GetRequest(SemanticRequest):
    """Request to get an entity, fact, or relation by UUID.

    Per RFC-005:
    - get: to obtain. Retrieve by identifier
    UUID prefix indicates target type (soil_, core_) — `rel_` does not
    exist: relations carry their storage plane's prefix (Core
    `user_relation` rows come back `core_`-prefixed, Soil
    `system_relation` rows `soil_`-prefixed). A `rel_*` target 404s.
    """
    op: Literal["get", "get_relation"] = "get"  # type: ignore[var-annotated]
    target: str = Field(..., description="UUID of the target (with or without prefix)")


class EditRequest(SemanticRequest):
    """Request to edit an entity or relation.

    Per RFC-005 v7:
    - edit: to revise and publish. Makes changes to entity state
    Uses set/unset semantics for field modifications

    set: handles both add-new and update-existing
    unset: removes fields entirely
    """
    op: Literal["edit", "edit_relation"] = "edit"  # type: ignore[var-annotated]
    target: str = Field(..., description="Entity or relation UUID")
    set: dict[str, Any] | None = Field(default=None, description="Fields to add or update")
    unset: list[str] | None = Field(default=None, description="Field names to remove")
    # api#94: scope edits on a recurring-series member cascade to the whole
    # series by default (a birthday is 70–90 identical occurrences); false
    # scopes the single instance only. Consumed by handle_edit — never
    # stored on the entity.
    cascade_series: bool = Field(
        default=True,
        description="Scope edits cascade to all instances of the target's recurring series (default true)",
    )
    # Calendar slice (2026-12-04): scope edits on a Calendar entity may
    # backfill its member events — OPT-IN (default false), because a
    # calendar's blast radius is a whole calendar (O&K: 18.5k events) and
    # blanket relabels of that size must never be an accident; the
    # console's backfill dialog is the gate. Consumed by handle_edit —
    # never stored on the entity.
    cascade_members: bool = Field(
        default=False,
        description="Scope edits on a Calendar entity backfill its member events (opt-in; default false)",
    )

    @field_validator('unset')
    @classmethod
    def validate_unset_not_empty(cls, v: list[str] | None) -> list[str] | None:
        """Ensure unset list is not empty if provided."""
        if v is not None and len(v) == 0:
            raise ValueError("unset list must not be empty")
        return v


class ForgetRequest(SemanticRequest):
    """Request to soft delete an entity.

    Per RFC-005:
    - forget: to lose the power of recall. Entity becomes inactive but traces remain in Soil
    """
    op: Literal["forget"] = "forget"  # type: ignore[var-annotated]
    target: str = Field(..., description="Entity UUID to forget")


class QueryRequest(SemanticRequest):
    """Request to query entities with filters.

    Per RFC-005:
    - query: to ask, to seek by asking. Find entities matching criteria

    Session 1: Basic equality filters only
    Future: Full DSL with operators (any, not, etc.)

    Pagination (agent-surface lane #2, slice 7): the canonical window keys
    are `count` (page size, 1-500) and `start_index` (0-based offset). The
    aliases `limit` and `offset` are accepted for callers that speak the
    common REST vocabulary — previously they were SILENTLY DROPPED by
    pydantic (unknown keys), so "limit ignored / offset no-op" misbehaved
    without any error. Canonical wins when both forms are provided
    (count over limit, start_index over offset); the alias alone promotes
    to the canonical key before validation, so handlers and the response
    envelope only ever see start_index/count.
    """
    op: Literal["query", "query_relation"] = "query"  # type: ignore[var-annotated]
    target_type: Literal["entity", "fact", "relation"] = Field(
        default="entity",
        description="Target type to query"
    )
    type: str | None = Field(default=None, description="Filter by exact type name")
    filters: dict[str, Any] | None = Field(
        default=None,
        description="Field-value filters (basic equality in Session 1)"
    )
    start_index: int = Field(default=0, description="Pagination start index", ge=0)
    count: int = Field(default=20, description="Max results to return", ge=1, le=500)
    # Aliases (slice 7): accepted and resolved to the canonical keys by the
    # model validator below — canonical wins when both are provided.
    limit: int | None = Field(
        default=None,
        description="Alias for count (accepted; count wins when both given)",
        ge=1,
        le=500,
    )
    offset: int | None = Field(
        default=None,
        description="Alias for start_index (accepted; start_index wins when both given)",
        ge=0,
    )

    @model_validator(mode="before")
    @classmethod
    def _resolve_pagination_aliases(cls, data: Any) -> Any:
        """Promote limit/offset aliases to count/start_index.

        Canonical wins when both are provided; the alias fills in only
        when the canonical key is absent. None-checks (not falsiness) so
        explicit values of 0 on start_index/offset stay authoritative.
        """
        if isinstance(data, dict):
            if data.get("count") is None and data.get("limit") is not None:
                data["count"] = data["limit"]
            if data.get("start_index") is None and data.get("offset") is not None:
                data["start_index"] = data["offset"]
        return data

    # P4 delta walks (slice C, 2026-12-17): optional change-feed sync cursor.
    # When present, the query is restricted to rows whose uuid appears in the
    # TARGET PLANE's change_log with seq > since_seq (soil.change_log for
    # facts, core.change_log for entities), composing with every existing
    # filter / visibility rule / pagination parameter. The response then
    # carries next_seq (the plane's change_log MAX(seq) at query time — the
    # next pull's cursor) and vanished (uuids in the change range whose
    # current row is NOT live — superseded or hard-deleted — the explicit
    # drop list). When since_seq is ABSENT the handlers omit both fields
    # entirely: legacy callers see a byte-identical response shape.
    since_seq: int | None = Field(
        default=None,
        description=(
            "Delta-cursor: restrict to rows changed in the plane's change_log "
            "after this seq (response gains next_seq + vanished). None = full "
            "query (legacy shape)."
        ),
        ge=0,
    )


class AddRequest(SemanticRequest):
    """Request to add a fact (Item) to Soil.

    Per RFC-005 v7:
    - add: to bring external data into MemoGarden as a Fact

    Facts are immutable once created. Use `amend` to create superseding facts.

    Session 2: Supports baseline item types only
    """
    op: Literal["add"] = "add"  # type: ignore[var-annotated]
    type: str = Field(
        ...,
        description="Item type (e.g., 'Note', 'Message', 'Email', 'ToolCall')"
    )
    data: dict[str, Any] = Field(
        default_factory=dict,
        description="Item data (type-specific fields)"
    )
    canonical_at: str | None = Field(
        default=None,
        description="User-controllable subjective time as ISO 8601 string (defaults to realized_at)"
    )
    metadata: dict[str, Any] | None = Field(
        default=None,
        description="Optional app-defined metadata"
    )


class AmendRequest(SemanticRequest):
    """Request to amend a fact (Item) in Soil.

    Per RFC-005 v7:
    - amend: to correct or rectify. Creates a superseding Fact

    Creates a new Fact with a `supersedes` relation to the original.
    The original Fact remains immutable but is marked as superseded.

    Session 2: Basic amendment with new data
    """
    op: Literal["amend"] = "amend"  # type: ignore[var-annotated]
    target: str = Field(
        ...,
        description="UUID of the Item to amend (with or without soil_ prefix)"
    )
    data: dict[str, Any] = Field(
        ...,
        description="New/corrected data for the Item"
    )
    canonical_at: str | None = Field(
        default=None,
        description="Updated canonical time as ISO 8601 string (defaults to original)"
    )
    metadata: dict[str, Any] | None = Field(
        default=None,
        description="Optional metadata for the amendment"
    )


class LinkRequest(SemanticRequest):
    """Request to create a user relation (RFC-002).

    Per RFC-002 v5:
    - link: Create explicit user relation with time horizon

    User relations track engagement signals and decay over time
    based on access patterns. The time horizon determines when
    the relation should fossilize.
    """
    op: Literal["link"] = "link"  # type: ignore[var-annotated]
    kind: Literal["explicit_link"] = Field(
        default="explicit_link",
        description="Relation kind (currently only explicit_link supported)"
    )
    source: str = Field(
        ...,
        description="UUID of source entity/fact (with or without prefix)"
    )
    source_type: Literal["item", "entity", "artifact"] = Field(
        ...,
        description="Type of source"
    )
    target: str = Field(
        ...,
        description="UUID of target entity/fact (with or without prefix)"
    )
    target_type: Literal["item", "entity", "artifact", "fragment"] = Field(
        ...,
        description="Type of target"
    )
    initial_horizon_days: int = Field(
        default=7,
        description="Initial time horizon in days (default: 7)",
        ge=1
    )
    evidence: dict[str, Any] | None = Field(
        default=None,
        description="Optional evidence for the relation"
    )
    metadata: dict[str, Any] | None = Field(
        default=None,
        description="Optional metadata for the relation"
    )


class EnterRequest(SemanticRequest):
    """Request to enter a scope — adopt it as the exclusive active scope
    (RFC-003 v5 INV-11a/11b; RFC-011 §4.4).

    Grant-gated: the presenting key must hold a grant on the scope
    (operator JWT bypasses, SG-11). Entering while inside another scope
    is an atomic switch; re-entering the active scope is a no-op.
    """
    op: Literal["enter"] = "enter"  # type: ignore[var-annotated]
    scope: str = Field(
        ...,
        description="UUID of the scope to enter (with or without prefix)"
    )


class LeaveRequest(SemanticRequest):
    """Request to leave a scope — release the active scope (RFC-003 v5
    INV-11; RFC-011 §4.4).

    INV-8: Stream Suspension on Leave - scope view-stream suspends.
    The named scope must be the one currently active (SG-3).
    """
    op: Literal["leave"] = "leave"  # type: ignore[var-annotated]
    scope: str = Field(
        ...,
        description="UUID of the scope to leave (with or without prefix)"
    )


class FocusRequest(SemanticRequest):
    """RETIRED verb — deprecated no-op alias (RFC-003 v5 INV-11a / RFC-011).

    With exclusive activation there is no primary-vs-active distinction.
    Responds with the current active scope; changes no state. Migrate
    to `enter`.
    """
    op: Literal["focus"] = "focus"  # type: ignore[var-annotated]
    scope: str = Field(
        ...,
        description="Ignored; kept for wire compatibility during the migration window"
    )


class UnlinkRequest(SemanticRequest):
    """Request to unlink/remove a user relation (RFC-002).

    Per RFC-002 v5:
    - unlink: Remove a user relation

    User relations can be removed by the operator who created them.
    System relations are immutable and cannot be unlinked.
    """
    op: Literal["unlink"] = "unlink"  # type: ignore[var-annotated]
    target: str = Field(
        ...,
        description="UUID of the relation to remove (with or without core_ prefix)"
    )


class QueryRelationRequest(SemanticRequest):
    """Request to query user relations with filters (RFC-002).

    Allows filtering relations by source, target, kind, and type.
    """
    op: Literal["query_relation"] = "query_relation"  # type: ignore[var-annotated]
    source: str | None = Field(
        default=None,
        description="Filter by source UUID (with or without prefix)"
    )
    target: str | None = Field(
        default=None,
        description="Filter by target UUID (with or without prefix)"
    )
    kind: str | None = Field(
        default=None,
        description="Filter by relation kind (e.g., 'explicit_link')"
    )
    source_type: str | None = Field(
        default=None,
        description="Filter by source type (item, entity, artifact)"
    )
    target_type: str | None = Field(
        default=None,
        description="Filter by target type (item, entity, artifact, fragment)"
    )
    alive_only: bool = Field(
        default=True,
        description="If True, only return alive relations (time_horizon >= today)"
    )
    limit: int = Field(
        default=100,
        description="Maximum number of results",
        ge=1,
        le=1000
    )


class ExploreRequest(SemanticRequest):
    """Request to explore/graph expand from an anchor (RFC-002).

    Traverses the relation graph to find connected entities/facts.
    """
    op: Literal["explore"] = "explore"  # type: ignore[var-annotated]
    anchor: str = Field(
        ...,
        description="UUID of the starting entity/fact (with or without prefix)"
    )
    direction: Literal["outgoing", "incoming", "both"] = Field(
        default="both",
        description="Direction of traversal"
    )
    radius: int | None = Field(
        default=None,
        description="Maximum hop distance (None = unlimited)",
        ge=1
    )
    kind: str | None = Field(
        default=None,
        description="Filter by relation kind"
    )
    limit: int = Field(
        default=100,
        description="Maximum number of results",
        ge=1,
        le=1000
    )


class TrackRequest(SemanticRequest):
    """Request to track causal chain from entity back to originating facts (RFC-005 v7.1).

    Traces entity lineage through EntityDelta records to source facts.
    Enables audit/reconstruction workflows.

    Response format is a tree structure with 'kind' markers:
    - kind: 'entity' | 'fact' | 'relation'
    - sources: Array of source nodes (recursive)

    Handles diamond ancestry naturally (same fact referenced multiple times).
    """
    op: Literal["track"] = "track"  # type: ignore[var-annotated]
    target: str = Field(
        ...,
        description="Entity UUID to track (with or without core_ prefix)"
    )
    depth: int | None = Field(
        default=None,
        description="Hop limit for traversal (None = unlimited)",
        ge=1
    )


class SearchRequest(SemanticRequest):
    """Request to search entities and facts (RFC-005 v7).

    Per RFC-005 v7:
    - search: Semantic search and discovery

    Session 9: Fuzzy text search with configurable coverage and effort.

    Coverage levels:
    - names: Title/name fields only (fast)
    - content: Names + body text
    - full: All indexed fields including metadata

    Effort modes:
    - quick: Cached results, shallow search
    - standard: Full search (default)
    - deep: Exhaustive search

    Strategy:
    - fuzzy: Text matching with typo tolerance (SQLite LIKE)
    - auto: System chooses based on query characteristics
    - lexical: FTS5 full-text over fact data, BM25-ranked (api#95 Phase 1);
      entity matches still use LIKE. `semantic`/`hybrid` are live (search
      subsystem, api#95/#91/#96) — see the `strategy` field.

    Continuation tokens enable pagination for large result sets.
    """
    op: Literal["search"] = "search"  # type: ignore[var-annotated]
    query: str = Field(
        ...,
        description="Search query text",
        min_length=1
    )
    target_type: Literal["entity", "fact", "all"] = Field(
        default="all",
        description="Target type to search"
    )
    scope: str | None = Field(
        default=None,
        description=(
            "Convenience refinement ONLY (RFC-005 v8): restrict results to "
            "one scope (uuid or core_-prefixed). Access enforcement is "
            "automatic and independent of this field (RFC-011 §4.9(3))."
        ),
    )
    coverage: Literal["names", "content", "full"] = Field(
        default="content",
        description="Search coverage level"
    )
    effort: Literal["quick", "standard", "deep"] = Field(
        default="standard",
        description="Search effort mode"
    )
    strategy: Literal["fuzzy", "auto", "lexical", "semantic", "hybrid"] = Field(
        default="auto",
        description=(
            "Search strategy. 'fuzzy'/'auto': SQLite LIKE matching. "
            "'lexical': FTS5 full-text with BM25 ranking over fact data "
            "(api#95 Phase 1); entities still match by LIKE. 'semantic': "
            "embed-daemon cosine, re-checked under current-time scope "
            "visibility; degrades to fuzzy when the daemon is unreachable. "
            "'hybrid': Reciprocal Rank Fusion of lexical + semantic fact "
            "results; degrades to whichever plane is available — the "
            "response 'strategy' echoes what actually ran."
        ),
    )
    rerank: bool = Field(
        default=False,
        description=(
            "Cross-encoder rerank of the top candidates (api#95 final "
            "slice): the daemon scores (query, best-chunk) pairs with an "
            "int8 bge-reranker and the final order comes from those "
            "logits. Applies to 'semantic' and 'hybrid' fact results "
            "only; the scope boundary re-check runs BEFORE rerank, so "
            "reranking never resurfaces invisible rows. Silently skipped "
            "when the daemon can't score (response 'reranked' reports "
            "whether it happened). Default flips to true for 'hybrid' "
            "once the golden-set replay proves the gain."
        ),
    )
    continuation_token: str | None = Field(
        default=None,
        description="Pagination continuation token from previous search"
    )
    limit: int = Field(
        default=20,
        description="Maximum results per page",
        ge=1,
        le=100
    )
    threshold: float | None = Field(
        default=None,
        description="Minimum similarity score (0.0-1.0, for semantic search)",
        ge=0.0,
        le=1.0
    )


# ============================================================================
# Reconciliation Bundle Requests (statement rows ↔ transactions)
# ============================================================================

_BASE36_RE = re.compile(r"^[0-9a-z]{3}$")


def _validate_base36_id(v: str | None) -> str | None:
    """Statement-row ids (table_fp / row_key) are exactly 3 lowercase
    base36 chars, never carrying the fragment '^' salt marker."""
    if v is None:
        return v
    if not _BASE36_RE.fullmatch(v):
        raise ValueError(
            f"must be exactly 3 lowercase base36 chars (no '^'), got {v!r}"
        )
    return v


class ReconcileRequest(SemanticRequest):
    """Request to link one extracted statement row to a Transaction.

    The edge lives in Soil as a `reconciled_by` system relation:
    source = plain tx uuid (entity), target =
    `stmt_row:<artifact uuid>#^<table_fp>:<row_key>` (stmt_row).
    Idempotent — re-reconciling the same (tx, row) pair returns the
    existing relation with created: False.

    Row↔row (operator ruling 2026-12-11): transfer rails have no
    Transaction entities — `tx` also accepts a statement-row source
    address in the grammar above; the row then reconciles to its
    COUNTERPART row (the sibling account statement's extracted row).
    """
    op: Literal["reconcile"] = "reconcile"  # type: ignore[var-annotated]
    tx: str = Field(
        ...,
        description="Transaction entity uuid (with or without core_ "
                    "prefix), or a statement-row source address "
                    "stmt_row:<artifact uuid>#^<table_fp>:<row_key> "
                    "for row↔row reconciliation"
    )
    artifact: str = Field(
        ...,
        description="Artifact entity uuid holding the extracted tables "
                    "(with or without core_ prefix)"
    )
    table_fp: str = Field(
        ...,
        description="Fingerprint of the extracted table (3 base36 chars, no '^')"
    )
    row_key: str = Field(
        ...,
        description="Key of the extracted row inside that table (3 base36 chars)"
    )
    match_method: Literal["manual", "candidate"] = Field(
        default="manual",
        description="How the pair was chosen: direct instruction or accepted "
                    "match.candidates proposal"
    )
    note: str | None = Field(
        default=None,
        description="Optional free-text note recorded on the edge metadata"
    )

    @field_validator("table_fp", "row_key")
    @classmethod
    def validate_row_ids(cls, v: str) -> str:
        return _validate_base36_id(v) or v


class UnreconcileRequest(SemanticRequest):
    """Request to remove the reconciled_by edge for one statement row.

    `tx` mirrors ReconcileRequest: a Transaction uuid — or, for row↔row
    edges (operator ruling 2026-12-11), the stmt_row source address the
    edge rides from (used verbatim).
    """
    op: Literal["unreconcile"] = "unreconcile"  # type: ignore[var-annotated]
    tx: str = Field(
        ...,
        description="Transaction entity uuid the edge points from, or "
                    "the statement-row source address "
                    "stmt_row:<artifact uuid>#^<table_fp>:<row_key>"
    )
    artifact: str = Field(
        ...,
        description="Artifact entity uuid holding the extracted tables"
    )
    table_fp: str = Field(
        ...,
        description="Fingerprint of the extracted table (3 base36 chars, no '^')"
    )
    row_key: str = Field(
        ...,
        description="Key of the extracted row inside that table (3 base36 chars)"
    )

    @field_validator("table_fp", "row_key")
    @classmethod
    def validate_row_ids(cls, v: str) -> str:
        return _validate_base36_id(v) or v


class MatchCandidatesRequest(SemanticRequest):
    """Request to propose transaction candidates for statement row(s).

    Read-only: never links anything. Candidates are live Transaction
    entities within the artifact period ± 1 month whose |amount| matches
    the row's magnitude (± 0.011 tolerance). Description token overlap
    only ranks candidates (and low-confidence-flags weak ones) — it
    never excludes. `min_score` optionally drops weak-score candidates
    from the final list when the caller wants tightening.
    """
    op: Literal["match.candidates"] = "match.candidates"  # type: ignore[var-annotated]
    artifact: str = Field(
        ...,
        description="Artifact entity uuid holding the extracted tables"
    )
    table_fp: str | None = Field(
        default=None,
        description="Restrict to one extracted table (3 base36 chars, no '^')"
    )
    row_key: str | None = Field(
        default=None,
        description="Restrict to a single row (3 base36 chars)"
    )
    limit: int = Field(
        default=20,
        description="Maximum candidates returned per row",
        ge=1,
        le=100
    )
    min_score: float = Field(
        default=0.0,
        description="Optional floor on candidate score (0.0-1.0); the "
                    "final candidate list keeps only candidates scoring "
                    ">= this (does not affect what was scanned)",
        ge=0.0,
        le=1.0,
    )

    @field_validator("table_fp", "row_key")
    @classmethod
    def validate_row_ids(cls, v: str | None) -> str | None:
        return _validate_base36_id(v)


class StmtCompletenessRequest(SemanticRequest):
    """Request for the row-centric completeness state of one statement.

    Every extracted row is linked or not; the artifact is complete when
    zero rows are unlinked. Pure read over existing reconciled_by edges.
    """
    op: Literal["stmt.completeness"] = "stmt.completeness"  # type: ignore[var-annotated]
    artifact: str = Field(
        ...,
        description="Artifact entity uuid holding the extracted tables"
    )


class StmtMeaningRequest(SemanticRequest):
    """Request to set or clear one extracted row's curated meaning.

    Writes the agent-curated canonical interpretation (in the transaction
    source's label vocabulary) into the row inside the artifact's
    extracted tables; `meaning` None or empty clears the field (absent
    means uninterpreted). Provenance lives in the audit Action this op
    writes — the row itself carries only the interpretation.
    """
    op: Literal["stmt.meaning"] = "stmt.meaning"  # type: ignore[var-annotated]
    artifact: str = Field(
        ...,
        description="Artifact entity uuid holding the extracted tables "
                    "(with or without core_ prefix)"
    )
    table_fp: str = Field(
        ...,
        description="Fingerprint of the extracted table (3 base36 chars, no '^')"
    )
    row_key: str = Field(
        ...,
        description="Key of the extracted row inside that table (3 base36 chars)"
    )
    meaning: str | None = Field(
        default=None,
        description="Canonical interpretation of the row in the source's "
                    "label vocabulary; None or empty clears it"
    )

    @field_validator("table_fp", "row_key")
    @classmethod
    def validate_row_ids(cls, v: str) -> str:
        return _validate_base36_id(v) or v


class StmtExplainRequest(SemanticRequest):
    """Request to explain one extracted statement row with a free-text note.

    Mints (or updates — idempotent per row) a core Note entity and links
    it to the row with an `explained_by` system relation whose target is
    the same stmt_row pointer grammar reconcile uses. An explained row is
    NOT a reconciled row (operator ruling 2026-12-09): explanation is a
    kind of link, not a transaction match.
    """
    op: Literal["stmt.explain"] = "stmt.explain"  # type: ignore[var-annotated]
    artifact: str = Field(
        ...,
        description="Artifact entity uuid holding the extracted tables "
                    "(with or without core_ prefix)"
    )
    table_fp: str = Field(
        ...,
        description="Fingerprint of the extracted table (3 base36 chars, no '^')"
    )
    row_key: str = Field(
        ...,
        description="Key of the extracted row inside that table (3 base36 chars)"
    )
    note: str = Field(
        ...,
        min_length=1,
        description="Free-text explanation for the row (why no transaction "
                    "exists, e.g. a bank fee); re-explaining a row updates "
                    "the existing note instead of minting a second one"
    )

    @field_validator("table_fp", "row_key")
    @classmethod
    def validate_row_ids(cls, v: str) -> str:
        return _validate_base36_id(v) or v


class StmtUnexplainRequest(SemanticRequest):
    """Request to remove the explained_by edge for one statement row.

    The Note entity itself is kept — it is delta-tracked history.
    Idempotent: removing an edge that is already absent succeeds.
    """
    op: Literal["stmt.unexplain"] = "stmt.unexplain"  # type: ignore[var-annotated]
    artifact: str = Field(
        ...,
        description="Artifact entity uuid holding the extracted tables"
    )
    table_fp: str = Field(
        ...,
        description="Fingerprint of the extracted table (3 base36 chars, no '^')"
    )
    row_key: str = Field(
        ...,
        description="Key of the extracted row inside that table (3 base36 chars)"
    )

    @field_validator("table_fp", "row_key")
    @classmethod
    def validate_row_ids(cls, v: str) -> str:
        return _validate_base36_id(v) or v


# ============================================================================
# Response Envelope
# ============================================================================

class SemanticResponse(BaseModel):
    """Base Semantic API response envelope.

    Per RFC-005 v7, all responses include:
    - ok: boolean indicating success/failure
    - actor: the authenticated user/agent performing the operation
    - timestamp: ISO 8601 timestamp
    - result: operation-specific payload (on success)
    - error: error details (on failure)
    """

    ok: bool = Field(..., description="True if operation succeeded, false otherwise")
    actor: str = Field(..., description="Actor: username or core_<agent uuid> (RFC-010)")
    timestamp: str = Field(..., description="ISO 8601 timestamp string")
    result: dict[str, Any] | None = Field(default=None, description="Operation result (on success)")
    error: dict[str, Any] | None = Field(default=None, description="Error details (on failure)")


class QueryResult(BaseModel):
    """Response envelope for query operations.

    Delta pulls (request carried since_seq) additionally return `vanished`
    and `next_seq`; legacy pulls (no since_seq) omit both fields entirely
    (byte-compat — a null field would still change the response shape).
    """

    results: list[dict[str, Any]] = Field(default_factory=list, description="Query results")
    total: int = Field(..., description="Total matching results")
    start_index: int = Field(..., description="Pagination start index")
    count: int = Field(..., description="Number of results returned")
    vanished: list[str] | None = Field(
        default=None,
        description=(
            "Delta pulls only: prefixed uuids in the since_seq change range "
            "whose current row is NOT live (superseded or hard-deleted), "
            "scoped to the query's filters — the client's drop list"
        ),
    )
    next_seq: int | None = Field(
        default=None,
        description=(
            "Delta pulls only: the plane's change_log MAX(seq) at query time "
            "(0 for an empty feed) — the cursor for the next delta pull"
        ),
    )


# ============================================================================
# Artifact Delta Request Types (Session 17)
# ============================================================================

class CommitArtifactRequest(SemanticRequest):
    """Request to commit artifact delta with optimistic locking.

    Per Project Studio spec (§6.2):
    - commit_artifact: Apply delta operations to artifact
    - Uses optimistic locking via hash-based conflict detection
    - Creates ArtifactDelta Item in Soil with triggers relation

    Delta operations syntax:
    - +15:^abc     Add fragment abc at line 15
    - -23           Remove line 23
    - ~18:^b2e→^c3d   Replace line 18
    - >12@30        Move line 12 to position 30
    """
    op: Literal["commit_artifact"] = "commit_artifact"  # type: ignore[var-annotated]
    artifact: str = Field(
        ...,
        description="UUID of artifact to modify (with or without core_ prefix)"
    )
    ops: str = Field(
        ...,
        description="Delta operations string (multi-line, one op per line)",
        min_length=1
    )
    references: list[str] = Field(
        default_factory=list,
        description="List of fragment/artifact UUIDs referenced in operations"
    )
    based_on_hash: str = Field(
        ...,
        description="Current artifact hash for optimistic locking (8-char SHA prefix)",
        min_length=8,
        max_length=8
    )
    source_message: str | None = Field(
        default=None,
        description="Optional UUID of source Message (for triggers relation)"
    )


class GetArtifactAtCommitRequest(SemanticRequest):
    """Request to retrieve artifact state at specific commit.

    Per Project Studio spec (§6.2):
    - get_artifact_at_commit: Retrieve artifact content as of commit hash
    - Enables historical reconstruction and rollback
    """
    op: Literal["get_artifact_at_commit"] = "get_artifact_at_commit"  # type: ignore[var-annotated]
    artifact: str = Field(
        ...,
        description="UUID of artifact (with or without core_ prefix)"
    )
    commit_hash: str = Field(
        ...,
        description="Target commit hash (8-character SHA prefix)",
        min_length=8,
        max_length=8
    )


class DiffCommitsRequest(SemanticRequest):
    """Request to compare two artifact commits.

    Per Project Studio spec (§6.2):
    - diff_commits: Compare two commits with line-by-line diff
    - Returns structured diff for UI rendering
    - Supports merge conflict visualization
    """
    op: Literal["diff_commits"] = "diff_commits"  # type: ignore[var-annotated]
    artifact: str = Field(
        ...,
        description="UUID of artifact (with or without core_ prefix)"
    )
    commit_a: str = Field(
        ...,
        description="First commit hash (8-character SHA prefix)",
        min_length=8,
        max_length=8
    )
    commit_b: str = Field(
        ...,
        description="Second commit hash (8-character SHA prefix)",
        min_length=8,
        max_length=8
    )


class FoldRequest(SemanticRequest):
    """Request to fold a conversation branch.

    Per Project Studio spec (§6.3):
    - fold: Collapse conversation branch with summary
    - Adds summary object to ConversationLog
    - Sets collapsed=true on the log
    - Branch remains visible and can continue (messages can be appended after fold)

    Per RFC-005: fold is a single-word verb applicable to any entity/fact.
    """
    op: Literal["fold"] = "fold"  # type: ignore[var-annotated]
    target: str = Field(
        ...,
        description="UUID of ConversationLog to fold (with or without core_ prefix)"
    )
    summary_content: str = Field(
        ...,
        description="Summary text for collapsed branch",
        min_length=1
    )
    author: Literal["operator", "agent", "system"] = Field(
        ...,
        description="Who created the summary"
    )
    fragment_ids: list[str] = Field(
        default_factory=list,
        description="Fragment IDs referenced in the summary"
    )


# ============================================================================
# Type aliases for request validation
# ============================================================================

SemanticRequestType = (
    CreateRequest |
    GetRequest |
    EditRequest |
    ForgetRequest |
    QueryRequest |
    AddRequest |
    AmendRequest |
    LinkRequest |
    UnlinkRequest |
    QueryRelationRequest |
    ExploreRequest |
    TrackRequest |
    SearchRequest |
    EnterRequest |
    LeaveRequest |
    FocusRequest |
    CommitArtifactRequest |
    GetArtifactAtCommitRequest |
    DiffCommitsRequest |
    FoldRequest
)
