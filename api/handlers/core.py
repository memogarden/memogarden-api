"""Core bundle verb handlers.

Implements the Core bundle verbs from RFC-005 v7:
- create: Create entity (any type)
- edit: Edit entity (set/unset semantics)
- forget: Soft delete entity
- get: Get entity by UUID
- query: Query entities with filters

Session 1: Baseline entity types only (Transaction, Recurrence, etc.)

Session 20B: Event Integration
Publishes SSE events for context and scope operations:
- context_updated: Published when ContextFrame containers change
- frame_updated: Published when participant's head_item_uuid changes
- scope_created: Published when new Scope entity is created
- scope_modified: Published when Scope entity data changes
"""

import base64
import json
import logging
import re
import sqlite3
from contextlib import nullcontext

from system.core import get_core
from system.exceptions import PermissionDenied, ResourceNotFound, ValidationError
from system.soil import Fact, generate_soil_uuid, get_soil
from utils import isodatetime, uid

from ..events import (
    publish_context_updated,
    publish_event,
    publish_frame_updated,
)
from ..middleware.scope_access import (
    active_scope_for,
    current_labels,
    enforcement_enabled,
    filter_visible,
    item_visible,
    live_labels,
    normalize_scopes,
    public_scope_uuids,
    requester_has_all_scopes,
    require_scope_grant,
    row_labels,
)
from ..schemas.semantic import (
    CreateRequest,
    EditRequest,
    EnterRequest,
    ExploreRequest,
    FocusRequest,
    ForgetRequest,
    GetRequest,
    LeaveRequest,
    LinkRequest,
    QueryRelationRequest,
    QueryRequest,
    SearchRequest,
    TrackRequest,
    UnlinkRequest,
)
from ..search_daemon import index_lag, index_watermark
from ..search_daemon import rerank_scores as daemon_rerank
from ..search_daemon import search as daemon_search
from ..calendars import calendar_key, calendar_members
from ..series import series_key, series_members
from .decorators import with_audit

logger = logging.getLogger(__name__)

# Baseline entity types that can be created via Semantic API
# Session 1: These are the types defined in memogarden/schemas/types/entities/
# Session 18: Added ConversationLog for Project Studio
# Session 24: Added Scope for Project Studio scope management
# RFC-010: Agent/Operator are NOT creatable here — identity issuance is
# explicit and operator-gated via the management endpoints (POST /agents,
# JWT-only). Agents were never functional through this path; they are
# now explicitly blocked so no key can mint or mutate identity.
BASELINE_ENTITY_TYPES = {
    "Transaction",
    "Recurrence",
    # The request entity (tada ontology; schemas/task.yaml) — agents file
    # requests via /mg create; providers bypass this whitelist.
    "Task",
    "Artifact",
    "Label",
    "Entity",  # Generic entity type
    "ConversationLog",  # Session 18: Project Studio conversation
    "Scope",  # Session 24: Project Studio scope management
    # Calendar slice (2026-12-04): container entity for an event stream
    # (ConversationLog precedent); providers upsert it via upsert_entities.
    "Calendar",
}

# RFC-010 INV-1: identity entity types cannot be created, edited, or
# forgotten through the Semantic API — only through JWT-gated management
# endpoints. The auth hot path stays read-only over identity state.
IDENTITY_ENTITY_TYPES = {"Agent", "Operator"}


# ============================================================================
# Helper Functions
# ============================================================================

def _add_core_prefix(entity: dict) -> dict:
    """Add core_ prefix to entity UUID fields.

    Args:
        entity: Entity dict from Core API (has parsed JSON data)

    Returns:
        Entity dict with prefixed UUIDs
    """
    result = entity.copy()

    # Add core_ prefix to UUID fields
    result["uuid"] = uid.add_core_prefix(entity["uuid"])

    if entity.get("superseded_by"):
        result["superseded_by"] = uid.add_core_prefix(entity["superseded_by"])

    if entity.get("group_id"):
        result["group_id"] = uid.add_core_prefix(entity["group_id"])

    if entity.get("derived_from"):
        result["derived_from"] = uid.add_core_prefix(entity["derived_from"])

    return result


def _row_to_entity_response(row, entity_type: str = "Entity") -> dict:
    """Convert a database row to entity response dict.

    Adds core_ prefix to UUIDs and includes all entity fields.

    Note: This is kept for backward compatibility but _add_core_prefix
    should be used for dicts returned by Core API.
    """
    entity_uuid = row["uuid"]

    # Parse JSON data if present
    # sqlite3.Row doesn't have .get(), use direct access with exception handling
    try:
        data_value = row["data"]
        data = json.loads(data_value) if data_value else {}
    except (json.JSONDecodeError, TypeError, KeyError):
        data = {}

    # Helper to safely get optional values from sqlite3.Row
    def safe_get(key: str, default: str | None = None) -> str | None:
        try:
            val = row[key]
            return val if val is not None else default
        except (KeyError, IndexError):
            return default

    # Get optional UUID fields and add prefix if present
    superseded_by = safe_get("superseded_by")
    group_id = safe_get("group_id")
    derived_from = safe_get("derived_from")

    return {
        "uuid": uid.add_core_prefix(entity_uuid),
        "type": row["type"],
        "data": data,
        # Hash chain fields
        "hash": row["hash"],
        "previous_hash": safe_get("previous_hash"),
        "version": row["version"],
        # Entity metadata
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "superseded_by": uid.add_core_prefix(superseded_by) if superseded_by else None,
        "superseded_at": safe_get("superseded_at"),
        "group_id": uid.add_core_prefix(group_id) if group_id else None,
        "derived_from": uid.add_core_prefix(derived_from) if derived_from else None,
    }


# ============================================================================
# Verb Handlers
# ============================================================================

@with_audit
def handle_create(request: CreateRequest, actor: str) -> dict:
    """Handle create verb - create a new entity.

    Session 1: Supports baseline entity types only.
    Future: Will support registered custom schemas.

    Session 20B: Publishes scope_created SSE event for Scope entities.

    Args:
        request: Validated CreateRequest
        actor: Authenticated user/agent UUID

    Returns:
        dict with created entity data
    """
    # Validate entity type is in baseline
    if request.type not in BASELINE_ENTITY_TYPES:
        if request.type in IDENTITY_ENTITY_TYPES:
            # RFC-010 INV-1: identity issuance is operator-gated
            raise PermissionDenied(
                f"Entity type '{request.type}' cannot be created via the "
                f"Semantic API. Identity issuance is operator-gated: "
                f"mint agents via POST /agents (JWT only). (RFC-010)"
            )
        raise ValueError(
            f"Entity type '{request.type}' not supported. "
            f"Baseline types: {', '.join(sorted(BASELINE_ENTITY_TYPES))}. "
            f"Custom schema registration not yet implemented."
        )

    # RFC-011 v1.2 (D1): scopes are security boundaries — creation is
    # operator-gated (RFC-010's issuance invariant applied to boundaries).
    # Operator JWT sessions mint via the same verb under sovereignty.
    # Not flag-gated: issuance governance is unconditional, like identity.
    if request.type == "Scope" and not requester_has_all_scopes():
        raise PermissionDenied(
            "Scope creation is operator-gated: scopes are security "
            "boundaries. Ask the operator to mint the scope. (RFC-011 v1.2 D1)",
            {"type": "Scope", "code": "scope_mint_denied"},
        )

    # Use BEGIN IMMEDIATE transaction for entity creation and fetch
    with get_core() as core:
        with core.write_txn():
            entity_uuid = core.entity.create(
                entity_type=request.type,
                data=request.data if request.data else {},
            )

            # Fetch created entity (now returns dict with parsed JSON)
            entity = core.entity.get_by_id(entity_uuid)

        # Session 20B: Publish SSE event for Scope creation (post-commit)
        if request.type == "Scope":
            publish_event(
                "scope_created",
                {
                    "scope_uuid": uid.add_core_prefix(entity_uuid),
                    "label": request.data.get("label", ""),
                    "actor": actor,
                },
                scope_uuid=uid.add_core_prefix(entity_uuid),
                item_labels={
                    uid.add_core_prefix(entity_uuid): row_labels(entity.get("data"))},
            )

        return _add_core_prefix(entity)


@with_audit
def handle_get(request: GetRequest, actor: str) -> dict:
    """Handle get verb - get entity by UUID.

    Supports prefixed and non-prefixed UUIDs.
    Determines target type from UUID prefix.

    Args:
        request: Validated GetRequest
        actor: Authenticated user/agent UUID

    Returns:
        dict with entity data
    """
    with get_core() as core:
        entity = core.entity.get_by_id(request.target)

        # RFC-011 §4.9(2): entity reads enforce §4.5 like fact reads.
        # READ semantics — public-visibility labels relax this gate
        # (most permissive wins); writes elsewhere stay frame-gated.
        if enforcement_enabled() and not requester_has_all_scopes():
            entity_scopes = (entity.get("data") or {}).get("scopes") or []
            if not item_visible(
                entity_scopes, active_scope_for(actor), public_scope_uuids()
            ):
                raise PermissionDenied(
                    "Entity is in a scope you are not inside",
                    {"target": request.target, "item_scopes": entity_scopes,
                     "code": "scope_read_denied"},
                )

        return _add_core_prefix(entity)


def _mint_entity_delta(soil, *, entity_id: str, entity_type: str,
                       parent: str, commit: str, changed: dict) -> None:
    """Mint ONE EntityDelta for a state-changing entity write (W2, api#118).

    Shared by the handle_edit primary mint and the two cascade sweeps
    (series siblings, calendar members): identical Fact shape modulo
    values, identical source/lane stamps. Callers MUST run inside the
    handle_edit soil.write_txn wrap so a mid-edit failure rolls the
    delta back with the state it audits.

    Args:
        soil: open soil store with the write_txn active.
        entity_id: plain (unprefixed) entity uuid.
        entity_type: type of the edited entity row.
        parent: the entity's hash BEFORE the write (chain parent).
        commit: the entity's hash AFTER the write (get_current_hash).
        changed: {field: {"from": old, "to": new}} diff of the write.
    """
    soil.create_fact(
        Fact(
            uuid=generate_soil_uuid(),
            _type="EntityDelta",
            realized_at=isodatetime.now(),
            canonical_at=isodatetime.now(),
            data={
                # entity_uuid per the entitydelta schema (core_-prefixed);
                # entity_id mirrors it plain because the RFC-008 orphan
                # checker reads data.entity_id.
                "entity_uuid": uid.add_core_prefix(entity_id),
                "entity_id": entity_id,
                "entity_type": entity_type,
                "commit": commit,
                "parent": parent,
                "ops": {"changed": changed},
            },
            metadata={"source": "semantic_api", "lane": "entity_edit"},
            integrity_hash=None,  # computed by create_fact
            fidelity="full",
        )
    )


@with_audit
def handle_edit(request: EditRequest, actor: str, *, core=None) -> dict:
    """Handle edit verb - edit entity with set/unset semantics.

    Session 1: For baseline types, edits update the entity.data JSON field.
    Domain-specific tables (e.g., transaction) are NOT updated yet.

    set: handles both add-new and update-existing
    unset: removes fields from entity.data

    Session 20B: Publishes scope_modified SSE event for Scope entities.

    Args:
        request: Validated EditRequest
        actor: Authenticated user/agent UUID
        core: open Core store. Bulk verbs (e.g. the RFC-017 origin-scope
            decide) pass the session they hold so every edit commits
            together — one session, one commit. Omitted (the default), a
            fresh session is opened and committed here.

    Returns:
        dict with updated entity data
    """
    entity_id = uid.strip_prefix(request.target)

    # Attribution (with_audit) writes its Action facts in a separate
    # immediate-commit context regardless — the audit trail is best-effort
    # and never rides the caller's state transaction.
    core_ctx = nullcontext(core) if core is not None else get_core()
    with core_ctx as core:
        # W2 delta-integrity (spec B §1): the EntityDelta is STATE AUDIT,
        # not attribution — it rides a soil write_txn wrapped AROUND the
        # core state transaction, so any edit that fails mid-flight
        # (including a bulk caller's failing txn) rolls the delta back
        # with the state. Soil and Core are separate databases; soil
        # committing immediately AFTER the core commit keeps the
        # provider_runtime guarantee ("commits can lose an EntityDelta
        # (recovered on the next upsert) but must never orphan one") —
        # the API lane has no replay, so the wrap is the discipline.
        with get_soil() as soil, soil.write_txn(), core.write_txn():
            # RFC-010 INV-1: identity guard BEFORE lookup — Agent uuids are
            # stored core_-prefixed, so the stripped lookup below would 404
            # on them and the guard would never run
            canonical = uid.add_core_prefix(request.target)
            identity_row = core._conn.execute(
                "SELECT type FROM entity WHERE uuid = ?", (canonical,)
            ).fetchone()
            if identity_row and identity_row["type"] in IDENTITY_ENTITY_TYPES:
                raise PermissionDenied(
                    f"Entity type '{identity_row['type']}' cannot be edited via the "
                    f"Semantic API (RFC-010 identity protection)"
                )

            # RFC-011 D1 extended (RFC-015 review finding): a Scope's label IS
            # the boundary vocabulary — editing it is shape-governing, the same
            # authority minting requires. Unconditional, like the minting gate.
            # Lookup BOTH stored forms: management-endpoint rows (agents/keys)
            # carry prefixed uuids, core.entity.create rows (scopes) are plain.
            identity_row = core._conn.execute(
                "SELECT type FROM entity WHERE uuid IN (?, ?)",
                (canonical, entity_id),
            ).fetchone()
            if identity_row and identity_row["type"] == "Scope" and not requester_has_all_scopes():
                raise PermissionDenied(
                    "Scope entities are operator-governed — mint, edit, and forget "
                    "all require an operator session (RFC-011 D1)",
                    {"scope": canonical, "code": "scope_governance_denied"},
                )

            # Get current entity state (Core API returns dict with parsed JSON data)
            current = core.entity.get_by_id(entity_id)

            # Data is already a dict (parsed by Core API)
            current_data = current.get("data") or {}

            # RFC-011 §4.9(2): entity WRITES enforce like fact writes (the
            # amend precedent) — strict frame gate, no public-visibility
            # short-circuit: visibility relaxes reads only.
            old_labels = set(current_data.get("scopes") or [])
            if enforcement_enabled() and not requester_has_all_scopes():
                if not item_visible(sorted(old_labels), active_scope_for(actor)):
                    raise PermissionDenied(
                        "Entity is in a scope you are not inside",
                        {"target": request.target, "item_scopes": sorted(old_labels),
                         "code": "scope_write_denied"},
                    )

            # W2 (spec B §1): pre-edit snapshot for the delta diff — taken
            # BEFORE the set/unset mutations below mutate current_data in
            # place (current_data is the parsed dict object itself).
            pre_data = dict(current_data)

            # Apply set operations
            if request.set:
                # RFC-011: entity scope labels live in data.scopes as plain
                # uuids (DB convention) — normalize at the boundary exactly
                # like handle_amend does for metadata.scopes, so prefixed
                # labels from callers never wedge the scope predicates
                # (a prefixed label silently matches nothing).
                if "scopes" in request.set:
                    request.set["scopes"] = normalize_scopes(request.set["scopes"] or [])
                current_data.update(request.set)

            # RFC-011 v1.2 (D2) for entities: symmetric label grants on the
            # edit's relabel channel — a label added OR removed requires the
            # grant on that scope, removal being the exposure-widening
            # direction. Ungated previously (the decorated-not-protected gap).
            if enforcement_enabled() and not requester_has_all_scopes():
                if request.unset and "scopes" in request.unset:
                    new_labels: set = set()
                else:
                    new_labels = set(current_data.get("scopes") or [])
                for changed in old_labels.symmetric_difference(new_labels):
                    require_scope_grant(changed)

            # Apply unset operations
            if request.unset:
                for field in request.unset:
                    current_data.pop(field, None)

            # W2 (spec B §1): diff the affected field set against the
            # pre-edit snapshot. set → {from: old|None, to: new}; unset →
            # {from: old, to: None}; unset of a missing field diffs to
            # nothing (old None, new None). Empty diff = no-op edit → the
            # primary write is SKIPPED below: update_data would still
            # refresh hash/updated_at, leaving a chain transition the
            # delta stream cannot reconstruct (the provider lane returns
            # "noop" before its write for the same reason — "an empty
            # delta would be noise in the stream").
            changed = {}
            for field in list((request.set or {}).keys()) + list(request.unset or []):
                old = pre_data.get(field)
                new = current_data.get(field)
                if old != new:
                    changed[field] = {"from": old, "to": new}

            if changed:
                # Update entity data and hash via Core API. A no-op edit
                # skips this entirely: writing anyway would refresh
                # hash/updated_at and leave a chain transition the delta
                # stream cannot reconstruct (the provider lane returns
                # "noop" before its write for the same reason). Cascades
                # below still run — they are explicit opt-in intent and
                # idempotent (D8), so a re-backfill with unchanged scopes
                # is a legitimate operation.
                core.entity.update_data(entity_id, current_data)

            # Fetch updated entity
            row = core.entity.get_by_id(entity_id)

            # W2 delta-integrity (spec B §1): ONE EntityDelta per
            # state-changing edit, emitted in the SAME transaction as the
            # state write (the soil.write_txn wrapping this core.write_txn
            # — see the with-statement above). Attribution stays with
            # with_audit (Action facts, separate best-effort context);
            # this is the state-audit half the KEY LOOP requires. The two
            # cascade sweeps below mint through the same helper (api#118),
            # so all three Fact shapes stay identical.
            if changed:
                _mint_entity_delta(
                    soil,
                    entity_id=entity_id,
                    entity_type=current.get("type"),
                    parent=current.get("hash"),
                    commit=core.entity.get_current_hash(entity_id),
                    changed=changed,
                )

            # api#94: recurring-series scope cascade — a scope decision on one
            # instance of a series is a decision about the series (contact
            # birthdays ingest as 70–90 identical occurrences; per-instance
            # triage is untenable). Applies when the edit touched scopes and the
            # target carries a series key (recurring_event_id / ical_uid);
            # cascade_series: false opts out for an instance-only override.
            # Same transaction as the primary edit — write_txn rolls back on
            # exception, so a mid-sweep failure leaves nothing changed.
            # api#118: siblings already carrying the destination are TRUE
            # no-ops — skipped entirely (no write, no hash churn, no delta);
            # each CHANGED sibling gets ONE EntityDelta minted in this
            # transaction, so the delta stream can reconstruct the sweep's
            # hash transitions.
            scopes_touched = (
                (request.set is not None and "scopes" in request.set)
                or (request.unset is not None and "scopes" in request.unset)
            )
            if request.cascade_series and scopes_touched:
                key = series_key(row.get("data") or {})
                if key is not None:
                    new_scopes = list((row.get("data") or {}).get("scopes") or [])
                    for sibling in series_members(core, row["type"], key,
                                                  exclude_uuid=row["uuid"]):
                        s_data = sibling["data"]
                        if isinstance(s_data, str):
                            s_data = json.loads(s_data)
                        old_scopes = list(s_data.get("scopes") or [])
                        # set semantics — list order is not semantic, same
                        # predicate as the symmetric-difference gate below
                        if set(old_scopes) == set(new_scopes):
                            continue  # converged: not written, no delta
                        if enforcement_enabled() and not requester_has_all_scopes():
                            # Same symmetric label gate as the primary edit
                            # (RFC-011 D2): the sweep relabels instances too, so
                            # each changed label needs the caller's grant.
                            for label in set(old_scopes).symmetric_difference(set(new_scopes)):
                                require_scope_grant(label)
                        s_data["scopes"] = new_scopes
                        core.entity.update_data(sibling["uuid"], s_data)
                        _mint_entity_delta(
                            soil,
                            entity_id=sibling["uuid"],
                            entity_type=row["type"],
                            parent=sibling["hash"],
                            commit=core.entity.get_current_hash(sibling["uuid"]),
                            changed={"scopes": {"from": old_scopes, "to": new_scopes}},
                        )

            # Calendar slice (2026-12-04): a scope decision on a Calendar
            # entity may backfill its member events — OPT-IN via
            # cascade_members (contrast the series sweep's default-on: a
            # calendar's blast radius is a whole calendar — O&K holds 18.5k
            # events — and blanket relabels of that size must never be an
            # accident). The console's backfill dialog is the gate. Same
            # transaction as the primary edit; members already carrying the
            # destination are TRUE no-ops — skipped entirely (no write, no
            # hash churn, no delta; api#118 corrects the old D8 note —
            # update_data used to run anyway and churn the hash chain with
            # no delta record). Changed members each get ONE EntityDelta;
            # per-member symmetric label gate exactly as in the series
            # sweep.
            if request.cascade_members and scopes_touched and row.get("type") == "Calendar":
                c_key = calendar_key(row.get("data") or {})
                if c_key is not None:
                    new_scopes = list((row.get("data") or {}).get("scopes") or [])
                    for member in calendar_members(core, c_key):
                        m_data = member["data"]
                        if isinstance(m_data, str):
                            m_data = json.loads(m_data)
                        old_scopes = list(m_data.get("scopes") or [])
                        if set(old_scopes) == set(new_scopes):
                            continue  # converged: not written, no delta
                        if enforcement_enabled() and not requester_has_all_scopes():
                            for label in set(old_scopes).symmetric_difference(set(new_scopes)):
                                require_scope_grant(label)
                        m_data["scopes"] = new_scopes
                        core.entity.update_data(member["uuid"], m_data)
                        _mint_entity_delta(
                            soil,
                            entity_id=member["uuid"],
                            entity_type="Event",
                            parent=member["hash"],
                            commit=core.entity.get_current_hash(member["uuid"]),
                            changed={"scopes": {"from": old_scopes, "to": new_scopes}},
                        )

        # Session 20B: Publish SSE event for Scope modification (post-commit)
        if row.get("type") == "Scope":
            publish_event(
                "scope_modified",
                {
                    "scope_uuid": uid.add_core_prefix(entity_id),
                    "actor": actor,
                },
                scope_uuid=uid.add_core_prefix(entity_id),
                item_labels={
                    uid.add_core_prefix(entity_id): row_labels(row.get("data"))},
            )

        return _add_core_prefix(row)


@with_audit
def handle_forget(request: ForgetRequest, actor: str) -> dict:
    """Handle forget verb - soft delete entity via supersession.

    Creates a tombstone entity and marks the original as superseded.

    Args:
        request: Validated ForgetRequest
        actor: Authenticated user/agent UUID

    Returns:
        dict with forgotten entity data
    """
    entity_id = uid.strip_prefix(request.target)

    with get_core() as core, core.write_txn():
        # RFC-010: identity guard before lookup (see handle_edit) — Agent
        # entities are stored core_-prefixed and are never deleted (§4.3;
        # retirement is key revocation today, supersession via management later)
        canonical = uid.add_core_prefix(request.target)
        identity_row = core._conn.execute(
            "SELECT type FROM entity WHERE uuid = ?", (canonical,)
        ).fetchone()
        if identity_row and identity_row["type"] in IDENTITY_ENTITY_TYPES:
            raise PermissionDenied(
                f"Entity type '{identity_row['type']}' cannot be forgotten "
                f"(RFC-010 identity protection)"
            )

        # RFC-011 D1 extended (RFC-015 review finding): deleting a scope is
        # boundary-shaping — same operator-gated authority as minting.
        # Both stored forms, as in handle_edit (scopes are stored plain).
        identity_row = core._conn.execute(
            "SELECT type FROM entity WHERE uuid IN (?, ?)",
            (canonical, entity_id),
        ).fetchone()
        if identity_row and identity_row["type"] == "Scope" and not requester_has_all_scopes():
            raise PermissionDenied(
                "Scope entities are operator-governed — mint, edit, and forget "
                "all require an operator session (RFC-011 D1)",
                {"scope": canonical, "code": "scope_governance_denied"},
            )

        # Verify entity exists (+ RFC-011 §4.9(2) write gate: forgetting a
        # scoped entity is a write on it — strict frame gate, edit/amend
        # precedent; no public-visibility short-circuit on writes)
        current = core.entity.get_by_id(entity_id)
        if enforcement_enabled() and not requester_has_all_scopes():
            forget_scopes = (current.get("data") or {}).get("scopes") or []
            if not item_visible(forget_scopes, active_scope_for(actor)):
                raise PermissionDenied(
                    "Entity is in a scope you are not inside",
                    {"target": request.target, "item_scopes": forget_scopes,
                     "code": "scope_write_denied"},
                )

        # Create tombstone entity
        tombstone_id = core.entity.create(entity_type="Tombstone")

        # Mark original as superseded
        core.entity.supersede(entity_id, tombstone_id)

        # Return the original entity (now superseded)
        row = core.entity.get_by_id(entity_id)

        return _add_core_prefix(row)


def _entity_delta_filter_clause(
    entity_type: str | None, data_filters: dict
) -> tuple[str, list]:
    """The plain filter conjuncts (type + data-field equality) shared by
    the P4 delta results query and its vanished sibling, so both scope
    identically. Path rule matches Core.entity.query_with_filters'
    ([A-Za-z0-9_.]+ — find_by_data's rule); the ValueError there maps to
    ValidationError on the non-delta path, so this predicate raises it
    directly for the same 400 outcome.

    Returns (clause_sql, params); no liveness conjunct here — each caller
    adds its own (results require live, vanished requires NOT live).
    """
    parts: list = []
    params: list = []
    if entity_type:
        parts.append("type = ?")
        params.append(entity_type)
    for field, value in (data_filters or {}).items():
        if not re.fullmatch(r"[A-Za-z0-9_.]+", field):
            raise ValidationError(
                f"invalid data field path: {field!r}", {"filters": data_filters}
            )
        path = "$." + ".".join('"%s"' % seg for seg in field.split("."))
        parts.append("json_extract(data, ?) = ?")
        params.extend([path, value])
    return (" AND ".join(parts) if parts else "1=1"), params


def _query_entities_delta(
    core, request: QueryRequest, entity_type: str | None, data_filters: dict
) -> tuple[list[dict], int]:
    """P4 slice C: delta-restricted entity query — query_with_filters'
    WHERE semantics (same type filter, same data-field path rule and
    json_extract shape, same ORDER BY created_at DESC + uuid DESC
    tiebreak — slice 7 made the tiebreak part of the deployed contract so
    equal-created_at rows walk deterministically — and same
    include_superseded=False liveness) plus the core.change_log
    restriction the system method has no parameter for. Built handler-side
    because this slice changes no system code; the filter clause helper
    above must track query_with_filters if the system predicate evolves.

    Returns (entity dicts with parsed data, total over the fetched set).
    """
    clause, clause_params = _entity_delta_filter_clause(entity_type, data_filters)
    predicate = (
        f"({clause}) AND superseded_by IS NULL AND "
        "uuid IN (SELECT uuid FROM change_log WHERE seq > ? AND tbl = 'entity')"
    )
    predicate_params = [*clause_params, request.since_seq]

    rows = core._conn.execute(
        f"SELECT * FROM entity WHERE {predicate} "
        "ORDER BY created_at DESC, uuid DESC LIMIT ? OFFSET ?",
        [*predicate_params, request.count, request.start_index],
    ).fetchall()

    entities = []
    for row in rows:
        entity = dict(row)
        if entity.get("data"):
            entity["data"] = json.loads(entity["data"])
        entities.append(entity)

    total_row = core._conn.execute(
        f"SELECT COUNT(*) AS total FROM entity WHERE {predicate}",
        predicate_params,
    ).fetchone()
    return entities, total_row["total"]


@with_audit
def handle_query(request: QueryRequest, actor: str) -> dict:
    """Handle query verb - query entities with filters.

    Session 1: Basic equality filters only.
    Filters are applied to entity.type and JSON data fields (#27): the
    documented `{"_type": T}` filter resolves as the type filter; every
    other key is a data-field equality match (find_by_data's path rule —
    [A-Za-z0-9_.]+, dotted segments = nested json paths). All filters are
    WHERE-level, so filtering happens BEFORE pagination. Fact queries
    (target_type="fact", handle_query_facts) mirror this contract —
    `type` and `filters._type` resolve as the item._type filter there
    too (#111) — but with their own data-field path rule
    ([A-Za-z_][A-Za-z0-9_.-]*, plus the reserved `metadata.` prefix).

    P4 delta walks (slice C): when the request carries since_seq, results
    are restricted to uuids the core.change_log touched after that seq
    (tbl='entity'), composing with every filter / visibility rule /
    pagination parameter; the response then also carries `vanished` (the
    filter-scoped drop list — change-range uuids whose entity row is not
    live) and `next_seq` (the feed's MAX(seq) at query time). Without
    since_seq both fields are omitted (legacy byte-compat).

    Args:
        request: Validated QueryRequest
        actor: Authenticated user/agent UUID

    Returns:
        dict with query results (results, total, start_index, count;
        delta pulls add vanished + next_seq)
    """
    with get_core() as core:
        entity_type = request.type
        data_filters: dict = {}
        for field, value in (request.filters or {}).items():
            if field == "_type":
                if entity_type and entity_type != value:
                    raise ValidationError(
                        "conflicting type filters: 'type' and filters._type disagree",
                        {"type": entity_type, "filters._type": value},
                    )
                entity_type = entity_type or value
                continue
            if isinstance(value, (dict, list)):
                raise ValidationError(
                    f"filter '{field}' must be a scalar (equality matching only)",
                    {"field": field},
                )
            data_filters[field] = value

        # P4 delta: read the feed watermark FIRST, at query time — any
        # write committing after this point has seq > next_seq, so the
        # next pull re-examines it (a late watermark could stamp past
        # rows the scan never saw). §6(a) empty-range fast path: no feed
        # rows beyond the cursor → trivially empty answer, returned
        # WITHOUT touching `entity` (one MAX query, done).
        next_seq = None
        if request.since_seq is not None:
            next_seq = core.max_change_seq()
            if next_seq <= request.since_seq:
                return {
                    "results": [],
                    "total": 0,
                    "start_index": request.start_index,
                    "count": 0,
                    "vanished": [],
                    "next_seq": next_seq,
                }

        if request.since_seq is not None:
            rows, total = _query_entities_delta(core, request, entity_type, data_filters)
        else:
            # Use public API method to query entities
            try:
                rows, total = core.entity.query_with_filters(
                    entity_type=entity_type,
                    include_superseded=False,
                    limit=request.count,
                    offset=request.start_index,
                    data_filters=data_filters or None,
                )
            except ValueError as e:
                # Bad data-field path (house rule shared with find_by_data)
                raise ValidationError(str(e), {"filters": request.filters}) from e

        # Convert rows to response format (already dicts with parsed JSON)
        results = [_add_core_prefix(entity) for entity in rows]

        # RFC-011 §4.9(2): query results are visibility-filtered (SG-10),
        # mirroring the fact query handler: WHERE-level data filters run
        # before pagination; the visible-set exclusion runs after fetch —
        # `total` reflects the fetched set, `count` reflects what is
        # actually returned (accepted cardinality posture).
        results = filter_visible(
            results, actor, lambda r: (r.get("data") or {}).get("scopes")
        )

        result = {
            "results": results,
            "total": total,
            "start_index": request.start_index,
            "count": len(results),
        }

        # P4 delta: the vanished drop list (spec §6(c) — filter-scoped).
        # One query over the same change_log range: uuids whose current
        # entity row is NOT live. A row still present (superseded — forget
        # or supersede) is scoped by the SAME filter clause as results; a
        # hard-deleted row is gone, so its former filter membership is
        # unknowable without a tombstone table (ratified non-goal) — it
        # rides the list unconditionally, which is safe: dropping a uuid
        # the client never held is a no-op. No cap (deletes ride whole;
        # the page limit applies to `results` only).
        if request.since_seq is not None:
            clause, clause_params = _entity_delta_filter_clause(
                entity_type, data_filters
            )
            vanished_rows = core._conn.execute(
                f"""
                SELECT DISTINCT cl.uuid AS uuid, e.data AS data
                FROM change_log cl
                LEFT JOIN entity e ON e.uuid = cl.uuid
                WHERE cl.seq > ? AND cl.tbl = 'entity'
                  AND (
                    e.uuid IS NULL
                    OR (e.superseded_by IS NOT NULL AND ({clause}))
                  )
                """,
                [request.since_seq, *clause_params],
            ).fetchall()

            # Same visibility posture as results (§4.9(2)): a scoped
            # candidate outside the requester's frame must not surface —
            # judged by the row's own data.scopes, exactly like the results
            # lambda. Absent rows carry no labels and pass.
            def _vanished_scopes(row):
                data = json.loads(row["data"]) if row["data"] else {}
                return (data or {}).get("scopes")

            result["vanished"] = [
                uid.add_core_prefix(row["uuid"])
                for row in filter_visible(vanished_rows, actor, _vanished_scopes)
            ]
            result["next_seq"] = next_seq

        return result


@with_audit
def handle_link(request: LinkRequest, actor: str) -> dict:
    """Handle link verb - create user relation with time horizon (RFC-002).

    Creates a user relation (engagement signal) with an initial time horizon.
    The relation will decay over time based on access patterns.

    Session 20B: Publishes relation_created SSE event.

    Args:
        request: Validated LinkRequest
        actor: Authenticated user/agent UUID

    Returns:
        dict with created relation details

    Raises:
        ValueError: If relation kind is invalid
    """
    with get_core() as core:
        with core.write_txn():
            # Create the user relation
            relation_uuid = core.relation.create(
                kind=request.kind,
                source=request.source,
                source_type=request.source_type,
                target=request.target,
                target_type=request.target_type,
                initial_horizon_days=request.initial_horizon_days,
                evidence=request.evidence,
                metadata=request.metadata,
            )

            # Get the created relation
            row = core.relation.get_by_id(relation_uuid)

        # Session 20B: Publish SSE event for relation creation (post-commit)
        publish_event(
            "relation_created",
            {
                "relation_uuid": uid.add_core_prefix(relation_uuid),
                "kind": request.kind,
                "source": uid.add_core_prefix(request.source),
                "target": uid.add_core_prefix(request.target),
                "actor": actor,
            },
            scope_uuid=None,  # Relations are cross-scope, global event
            # §4.9(5): the payload names both endpoints — judge by them.
            item_labels=live_labels([request.source, request.target]),
        )

        return {
            "uuid": uid.add_core_prefix(row["uuid"]),
            "kind": row["kind"],
            "source": uid.add_core_prefix(row["source"]),
            "source_type": row["source_type"],
            "target": uid.add_core_prefix(row["target"]),
            "target_type": row["target_type"],
            "time_horizon": row["time_horizon"],
            "last_access_at": row["last_access_at"],
            "created_at": row["created_at"],
        }


# ============================================================================
# Relations Bundle Verb Handlers (RFC-002 v5)
# ============================================================================

@with_audit
def handle_unlink(request: UnlinkRequest, actor: str) -> dict:
    """Handle unlink verb - remove user relation.

    Per RFC-002 v5:
    - unlink: Remove a user relation

    User relations can be removed by the operator who created them.
    System relations are immutable and cannot be unlinked.

    Session 20B: Publishes relation_modified SSE event on unlink.

    Args:
        request: Validated UnlinkRequest
        actor: Authenticated user/agent UUID

    Returns:
        dict with deleted relation UUID

    Raises:
        ResourceNotFound: If relation doesn't exist

    SECURITY NOTE: Currently does NOT verify that actor created the relation.
    TODO: Add created_by field to user_relation schema and implement authorization check.
    """
    with get_core() as core:
        # TODO: Add authorization check
        # Verify that actor created this relation before allowing deletion
        # This requires adding created_by field to user_relation table
        with core.write_txn():
            # RFC-011 §4.9(5): the event is judged by the relation's endpoints,
            # which are gone once the row is deleted — read them first (a
            # missing relation raises the same 404 the delete itself would).
            existing = core.relation.get_by_id(request.target)
            endpoints = live_labels([existing["source"], existing["target"]])

            # Delete the relation
            core.relation.delete(request.target)

        # Session 20B: Publish SSE event for relation deletion (post-commit)
        publish_event(
            "relation_modified",
            {
                "relation_uuid": uid.add_core_prefix(request.target),
                "action": "deleted",
                "actor": actor,
            },
            scope_uuid=None,  # Relations are cross-scope, global event
            item_labels=endpoints,
        )

        return {
            "uuid": uid.add_core_prefix(request.target),
            "deleted": True
        }


@with_audit
def handle_edit_relation(request: EditRequest, actor: str) -> dict:
    """Handle edit_relation verb - edit relation attributes.

    Per RFC-002 v5:
    - edit_relation: Edit relation attributes (time_horizon, metadata, evidence)

    Session 20B: Publishes relation_modified SSE event on edit.

    Args:
        request: Validated EditRequest
        actor: Authenticated user/agent UUID

    Returns:
        dict with updated relation details

    Raises:
        ResourceNotFound: If relation doesn't exist
    """
    with get_core() as core:
        with core.write_txn():
            # RFC-011 §4.5 write semantics (api#100): the endpoints are what a
            # relation write touches — both must be writable by the requester
            # (active-frame membership, strict; visibility never relaxes a
            # write, so no public-visibility short-circuit here even though
            # the read paths relax on it). Flag-off and sovereign callers
            # skip the gate (§8 / §4.10).
            if enforcement_enabled() and not requester_has_all_scopes():
                current = core.relation.get_by_id(request.target)
                endpoint_labels = live_labels([current["source"], current["target"]])
                for side in ("source", "target"):
                    if not item_visible(
                        endpoint_labels.get(current[side]) or [],
                        active_scope_for(actor),
                    ):
                        raise PermissionDenied(
                            "Relation endpoint is in a scope you are not inside",
                            {"target": request.target, "endpoint": side,
                             "endpoint_uuid": current[side],
                             "code": "scope_write_denied"},
                        )

            # Edit the relation
            core.relation.edit(
                relation_id=request.target,
                time_horizon=request.set.get("time_horizon") if request.set else None,
                metadata=request.set.get("metadata") if request.set else None,
                evidence=request.set.get("evidence") if request.set else None,
            )

            # Get the updated relation
            row = core.relation.get_by_id(request.target)

        # Session 20B: Publish SSE event for relation edit (post-commit)
        publish_event(
            "relation_modified",
            {
                "relation_uuid": uid.add_core_prefix(request.target),
                "action": "edited",
                "actor": actor,
            },
            scope_uuid=None,  # Relations are cross-scope, global event
            item_labels=live_labels([row["source"], row["target"]]),
        )

        return _relation_row(row)


def _relation_row(row) -> dict:
    """The full (ungated) relation response shape — shared by the relation
    handlers so the gate and the advisory path can't drift."""
    return {
        "uuid": uid.add_core_prefix(row["uuid"]),
        "kind": row["kind"],
        "source": uid.add_core_prefix(row["source"]),
        "source_type": row["source_type"],
        "target": uid.add_core_prefix(row["target"]),
        "target_type": row["target_type"],
        "time_horizon": row["time_horizon"],
        "last_access_at": row["last_access_at"],
        "created_at": row["created_at"],
        "metadata": json.loads(row["metadata"]) if row["metadata"] else None,
        "evidence": json.loads(row["evidence"]) if row["evidence"] else None,
    }


def _gated_relation_row(row, labels: dict, active_scope: str | None,
                        public_scopes: frozenset) -> dict:
    """§4.9(4) / visibility addendum §6 item 5 (api#100): relation edges
    stay fully listed — uuid/kind/endpoint-type only, no item data — and
    endpoints the reader cannot access are presented as unresolved
    references, not omitted (the count stays truthful).

    An edge with an invisible endpoint also drops its content-bearing
    attributes (time_horizon/metadata/evidence): a quote or note attached
    to the relation is data about the endpoints, so under enforcement the
    edge reduces to the stub shape. Reads honor the public-visibility
    short-circuit; flag-off and sovereign callers get the full row
    (callers check enforcement_enabled()/requester_has_all_scopes() first).

    Args:
        row: The relation row.
        labels: live_labels() result covering both endpoints. Callers
            batch (query_relation resolves every row's endpoints in one
            call) so the request costs two store opens, not two per row.
        active_scope: The requester's active scope.
        public_scopes: Plain uuids of public-visibility scopes.
    """
    unresolved = [
        side
        for side in ("source", "target")
        if not item_visible(labels.get(row[side]) or [], active_scope, public_scopes)
    ]
    edge = {
        "uuid": uid.add_core_prefix(row["uuid"]),
        "kind": row["kind"],
        "source": uid.add_core_prefix(row["source"]),
        "source_type": row["source_type"],
        "target": uid.add_core_prefix(row["target"]),
        "target_type": row["target_type"],
    }
    if unresolved:
        edge["unresolved"] = unresolved
        return edge
    edge.update({
        "time_horizon": row["time_horizon"],
        "last_access_at": row["last_access_at"],
        "created_at": row["created_at"],
        "metadata": json.loads(row["metadata"]) if row["metadata"] else None,
        "evidence": json.loads(row["evidence"]) if row["evidence"] else None,
    })
    return edge


@with_audit
def handle_get_relation(request: GetRequest, actor: str) -> dict:
    """Handle get_relation verb - get relation by UUID.

    Args:
        request: Validated GetRequest
        actor: Authenticated user/agent UUID

    Returns:
        dict with relation details

    Raises:
        ResourceNotFound: If relation doesn't exist
    """
    with get_core() as core:
        row = core.relation.get_by_id(request.target)

        if enforcement_enabled() and not requester_has_all_scopes():
            return _gated_relation_row(
                row,
                live_labels([row["source"], row["target"]]),
                active_scope_for(actor),
                public_scope_uuids(),
            )
        return _relation_row(row)


@with_audit
def handle_query_relation(request: QueryRelationRequest, actor: str) -> dict:
    """Handle query_relation verb - query relations with filters.

    Per RFC-002 v5:
    - query_relation: Query relations with filters

    Args:
        request: Validated QueryRelationRequest
        actor: Authenticated user/agent UUID

    Returns:
        dict with results list and count
    """
    with get_core() as core:
        rows = core.relation.query(
            source=request.source,
            target=request.target,
            kind=request.kind,
            source_type=request.source_type,
            target_type=request.target_type,
            alive_only=request.alive_only,
            limit=request.limit,
        )

        if enforcement_enabled() and not requester_has_all_scopes():
            active_scope = active_scope_for(actor)
            public_scopes = public_scope_uuids()
            endpoint_refs = list({
                ref for row in rows for ref in (row["source"], row["target"])
            })
            labels = live_labels(endpoint_refs)
            results = [
                _gated_relation_row(row, labels, active_scope, public_scopes)
                for row in rows
            ]
        else:
            results = [_relation_row(row) for row in rows]

        return {
            "results": results,
            "count": len(results),
        }


@with_audit
def handle_explore(request: ExploreRequest, actor: str) -> dict:
    """Handle explore verb - graph expansion from anchor.

    Per RFC-002 v5:
    - explore: Graph expansion from anchor entity/fact

    Traverses the relation graph to find connected entities/facts.
    Supports direction control (outgoing, incoming, both) and radius limits.

    Args:
        request: Validated ExploreRequest
        actor: Authenticated user/agent UUID

    Returns:
        dict with nodes (entities/facts) and edges (relations)

    Example:
        # Find all entities connected to this one (1-2 hops)
        explore(anchor="entity_xxx", radius=2)
    """
    from system.soil import get_soil

    with get_core() as core:
        # Track visited nodes and edges to avoid duplicates
        visited_nodes = set()
        visited_edges = set()
        nodes = []
        edges = []

        # BFS traversal
        from collections import deque

        # RFC-011 §4.9(2)/(4): graph reads enforce §4.5. The anchor is a
        # direct read and gates like one; edges stay fully listed
        # (containerizing-not-hiding: structure is not concealed), while
        # nodes the requester cannot read are presented as UNRESOLVED
        # REFERENCES — stub shape, truthful count — not omitted silently.
        # Reads honor public-visibility labels; writes elsewhere do not.
        # Flag-off and sovereign callers resolve every node fully —
        # advisory byte-identity and SG-11 both depend on that.
        enforce = enforcement_enabled() and not requester_has_all_scopes()
        if enforce:
            active_scope = active_scope_for(actor)
            public_scopes = public_scope_uuids()
            anchor_plain = uid.strip_prefix(request.anchor)
            anchor_labels = []
            try:
                anchor_row = core.entity.get_by_id(anchor_plain)
                anchor_labels = (anchor_row.get("data") or {}).get("scopes") or []
            except ResourceNotFound:
                with get_soil() as soil:
                    anchor_item = soil.get_fact(anchor_plain)
                if anchor_item is not None:
                    anchor_labels = (anchor_item.metadata or {}).get("scopes") or []
            if not item_visible(anchor_labels, active_scope, public_scopes):
                raise PermissionDenied(
                    "Anchor is in a scope you are not inside",
                    {"anchor": request.anchor, "code": "scope_read_denied"},
                )

        # Queue: (current_uuid, distance)
        queue = deque([(uid.strip_prefix(request.anchor), 0)])

        while queue and len(visited_nodes) < request.limit:
            current_uuid, distance = queue.popleft()

            # Check radius limit
            if request.radius is not None and distance > request.radius:
                break

            # Skip if already visited
            if current_uuid in visited_nodes:
                continue

            visited_nodes.add(current_uuid)

            # Get incoming relations (target = current_uuid)
            if request.direction in ("incoming", "both"):
                incoming_rels = core.relation.list_inbound(
                    current_uuid,
                    alive_only=True
                )
                for rel_row in incoming_rels:
                    if request.kind and rel_row["kind"] != request.kind:
                        continue

                    edge_id = f"{rel_row['uuid']}"
                    if edge_id not in visited_edges:
                        visited_edges.add(edge_id)
                        edges.append({
                            "uuid": uid.add_core_prefix(rel_row["uuid"]),
                            "kind": rel_row["kind"],
                            "source": uid.add_core_prefix(rel_row["source"]),
                            "source_type": rel_row["source_type"],
                            "target": uid.add_core_prefix(rel_row["target"]),
                            "target_type": rel_row["target_type"],
                            "direction": "incoming",
                        })

                        # Add source to queue for next hop
                        source_uuid = rel_row["source"]
                        if source_uuid not in visited_nodes:
                            queue.append((source_uuid, distance + 1))

            # Get outgoing relations (source = current_uuid)
            if request.direction in ("outgoing", "both"):
                outgoing_rels = core.relation.list_outbound(
                    current_uuid,
                    alive_only=True
                )
                for rel_row in outgoing_rels:
                    if request.kind and rel_row["kind"] != request.kind:
                        continue

                    edge_id = f"{rel_row['uuid']}"
                    if edge_id not in visited_edges:
                        visited_edges.add(edge_id)
                        edges.append({
                            "uuid": uid.add_core_prefix(rel_row["uuid"]),
                            "kind": rel_row["kind"],
                            "source": uid.add_core_prefix(rel_row["source"]),
                            "source_type": rel_row["source_type"],
                            "target": uid.add_core_prefix(rel_row["target"]),
                            "target_type": rel_row["target_type"],
                            "direction": "outgoing",
                        })

                        # Add target to queue for next hop
                        target_uuid = rel_row["target"]
                        if target_uuid not in visited_nodes:
                            queue.append((target_uuid, distance + 1))

        # Get node details for all visited nodes
        # Note: This combines both Core entities and Soil items
        for node_uuid in visited_nodes:
            # Try to get from Core first
            try:
                entity_row = core.entity.get_by_id(node_uuid)
                entity_scopes = (entity_row.get("data") or {}).get("scopes") or []
                if enforce and not item_visible(
                    entity_scopes, active_scope, public_scopes
                ):
                    # §4.9(4): unresolved reference, not silent omission
                    nodes.append({
                        "uuid": uid.add_core_prefix(entity_row["uuid"]),
                        "layer": "core",
                        "unresolved": True,
                    })
                    continue
                nodes.append({
                    "uuid": uid.add_core_prefix(entity_row["uuid"]),
                    "layer": "core",
                    "type": entity_row["type"],
                })
                continue
            except ResourceNotFound:
                # Not a Core entity, try Soil
                pass
            except Exception as e:
                # Log unexpected errors
                logger.warning(f"Error looking up Core entity {node_uuid}: {e}")
                pass

            # Try to get from Soil
            try:
                with get_soil() as soil:
                    item = soil.get_fact(node_uuid)
                    if item:
                        item_scopes = (item.metadata or {}).get("scopes") or []
                        if enforce and not item_visible(
                            item_scopes, active_scope, public_scopes
                        ):
                            # §4.9(4): unresolved reference, not silent omission
                            nodes.append({
                                "uuid": uid.add_soil_prefix(item.uuid),
                                "layer": "soil",
                                "unresolved": True,
                            })
                        else:
                            nodes.append({
                                "uuid": uid.add_soil_prefix(item.uuid),
                                "layer": "soil",
                                "type": item._type,
                            })
            except ResourceNotFound:
                # Fact not found in Soil either - skip
                pass
            except Exception as e:
                # Log unexpected errors
                logger.warning(f"Error looking up Soil item {node_uuid}: {e}")
                pass

        return {
            "nodes": nodes,
            "edges": edges,
            "count": len(nodes),
        }


@with_audit
def handle_track(request: TrackRequest, actor: str) -> dict:
    """Handle track verb - trace causal chain from entity back to originating facts.

    Per RFC-005 v7.1:
    - track: Trace entity lineage through derived_from links

    Traces the causal chain showing how an entity was created and what sources
    it was derived from. Handles diamond ancestry naturally (same source referenced
    multiple times).

    Args:
        request: Validated TrackRequest
        actor: Authenticated user/agent UUID

    Returns:
        dict with target and chain (tree structure with kind markers)

    Example:
        # Trace all sources for this entity
        track(target="ent_xxx", depth=3)
    """
    from system.soil import get_soil

    # Strip prefix from target UUID
    target_uuid = uid.strip_prefix(request.target)

    # RFC-011 §4.5 (api#101): track is the one traversal read that crosses
    # item boundaries by following derived_from links the caller did not
    # name. The target is a direct read — it gates like get/explore's
    # anchor (403, not a stub). Ancestor nodes the walk reveals gate per
    # node through current_labels — which follows superseded chains to the
    # live version's labels (SG-9 / api#97 semantics) — and item_visible
    # with the public short-circuit (a read path); an invisible node
    # becomes an UNRESOLVED REFERENCE with its subtree pruned (§4.9(4),
    # visibility addendum §6 item 5): structure stays listed, content does
    # not. Flag-off and sovereign callers resolve every node fully —
    # advisory byte-identity and SG-11 both depend on that.
    enforce = enforcement_enabled() and not requester_has_all_scopes()
    active_scope = None
    public_scopes = frozenset()
    if enforce:
        active_scope = active_scope_for(actor)
        public_scopes = public_scope_uuids()

    with get_core() as core:
        # Target direct-read gate — a missing target 404s first,
        # unchanged. current_labels follows superseded chains to the live
        # labels; None there means a cyclic chain (corrupt data): fail
        # CLOSED on the named row's own labels, symmetric with the
        # ancestor gate below — otherwise the tree builder would render
        # a cyclic-chain target fully (review finding).
        entity_row = core.entity.get_by_id(target_uuid)
        if enforce:
            with get_soil() as soil:
                target_labels = current_labels(soil, core, target_uuid)
            if target_labels is None:
                target_labels = row_labels(entity_row.get("data"))
            if not item_visible(target_labels, active_scope, public_scopes):
                raise PermissionDenied(
                    "Target is in a scope you are not inside",
                    {"target": request.target, "code": "scope_read_denied"},
                )

        # Build the derivation tree
        # For now, track derived_from links (entity-to-entity derivation)
        # Future: Track through EntityDelta items for fact-level lineage

        visited = set()  # Track visited entities to avoid cycles
        depth_limit = request.depth

        def build_tree(entity_uuid: str, current_depth: int) -> dict:
            """Recursively build derivation tree for an entity."""
            # Get entity details
            try:
                entity = core.entity.get_by_id(entity_uuid)
            except ResourceNotFound:
                return {
                    "kind": "entity",
                    "id": uid.add_core_prefix(entity_uuid),
                    "sources": [],  # Entity not found
                }

            # api#101 node gate: the walk revealed this ancestor, the
            # caller did not name it (the root passed the direct-read
            # gate above). Invisible → unresolved reference, subtree
            # pruned — recursing would only enumerate more hidden ids.
            # Sits above the depth/cycle early-returns so an invisible
            # ancestor renders the same unresolved shape wherever the
            # walk meets it (review finding).
            if enforce and current_depth > 0:
                with get_soil() as soil:
                    node_labels = current_labels(soil, core, entity_uuid)
                if node_labels is None or not item_visible(
                    node_labels, active_scope, public_scopes
                ):
                    return {
                        "kind": "entity",
                        "id": uid.add_core_prefix(entity_uuid),
                        "unresolved": True,
                        "sources": [],
                    }

            # Check depth limit
            if depth_limit is not None and current_depth >= depth_limit:
                return {
                    "kind": "entity",
                    "id": uid.add_core_prefix(entity_uuid),
                    "sources": [],
                }

            # Avoid cycles
            if entity_uuid in visited:
                return {
                    "kind": "entity",
                    "id": uid.add_core_prefix(entity_uuid),
                    "sources": [],  # Already visited, no sources
                }

            visited.add(entity_uuid)

            sources = []

            # Check for derived_from link (entity-to-entity derivation)
            # sqlite3.Row doesn't have .get(), use direct key access
            try:
                derived_from = entity["derived_from"]
            except (KeyError, IndexError):
                derived_from = None

            if derived_from:
                derived_uuid = uid.strip_prefix(derived_from)
                # Recursively trace the parent entity
                parent_tree = build_tree(derived_uuid, current_depth + 1)
                sources.append(parent_tree)

            # Future: Query EntityDelta items for fact-level sources
            # For now, only track derived_from chain

            return {
                "kind": "entity",
                "id": uid.add_core_prefix(entity_uuid),
                "type": entity["type"],  # Direct access, type is always present
                "sources": sources,
            }

        # Build the tree starting from target
        tree = build_tree(target_uuid, 0)

        return {
            "target": uid.add_core_prefix(target_uuid),
            "chain": [tree],  # Wrap in array for consistent format
        }


# ============================================================================
# Context Verb Handlers (RFC-003 v4)
# ============================================================================

@with_audit
def handle_enter(request: EnterRequest, actor: str) -> dict:
    """Handle enter verb - adopt a scope as the exclusive active scope.

    RFC-003 v5 INV-11a/11b; RFC-011 §4.4. Grant-gated at this layer
    (RFC-011 §4.9 — enforcement reads the presenting key; operator JWT
    sessions bypass per SG-11). Entering while inside another scope is
    an ATOMIC SWITCH (previous_scope in the response); re-entering the
    already-active scope is an idempotent no-op. The @with_audit wrapper
    records the transition as an Action fact.

    Session 20B: publishes context_updated SSE event on enter.

    Args:
        request: Validated EnterRequest
        actor: Authenticated user/agent UUID

    Returns:
        dict with scope, previous_scope (on switch), active_scope

    Raises:
        PermissionDenied: Key holds no grant on the scope (RFC-011 SG-4)
    """
    with get_core() as core, core.write_txn():
        # Get user's ContextFrame
        context_frame = core.context.get_context_frame(
            owner=actor,
            owner_type="operator",
            create_if_missing=True
        )

        # Strip prefix from scope UUID
        scope_uuid = uid.strip_prefix(request.scope)

        # RFC-011 SG-4: grant-gated entry (denial is audited via with_audit).
        # §8 advisory mode: with enforcement off, entry is advisory —
        # grants gate entry only when the flag is on.
        if enforcement_enabled():
            require_scope_grant(scope_uuid)

        # Snapshot prior scope for the switch record before entering
        previous_scope = context_frame.active_scope

        # Enter the scope (exclusive; atomic switch per INV-11a)
        context_frame = core.context.enter_scope(context_frame, scope_uuid)

        # Session 20B: the context update is published once the `with`
        # block has committed — see the publish below.
        containers = context_frame.containers if hasattr(context_frame, "containers") else []
        entered = {
            "scope": uid.add_core_prefix(scope_uuid),
            "previous_scope": uid.add_core_prefix(previous_scope) if previous_scope else None,
            "active_scope": uid.add_core_prefix(context_frame.active_scope) if context_frame.active_scope else None,
        }

    # Publish SSE event for context update AFTER the transaction commits:
    # RFC-011 §4.9(5) judges each subscriber by its committed frame, and
    # this principal's own frame is the one that just changed. Publishing
    # inside the block judged the principal against its pre-transition
    # frame (its own stream missed `enter`, and still heard `leave`).
    # It also keeps a rolled-back transition from ever being announced.
    publish_context_updated(
        participant_uuid=actor,
        containers=containers,
        scope_uuid=uid.add_core_prefix(scope_uuid),
    )
    return entered


@with_audit
def handle_leave(request: LeaveRequest, actor: str) -> dict:
    """Handle leave verb - release the active scope.

    RFC-003 v5 INV-11; RFC-011 §4.4. The named scope must be the one
    currently active (SG-3 exclusivity); afterwards the principal
    operates unscoped (global space only, SG-1/SG-5). INV-8 stream
    suspension follows. The @with_audit wrapper records the transition.

    Session 20B: publishes frame_updated and context_updated SSE events.

    Args:
        request: Validated LeaveRequest
        actor: Authenticated user/agent UUID

    Returns:
        dict with scope and active_scope (always None on success)

    Raises:
        ValueError: If no ContextFrame exists or the scope is not active
    """
    with get_core() as core, core.write_txn():
        try:
            # Get user's ContextFrame (don't create if missing)
            context_frame = core.context.get_context_frame(
                owner=actor,
                owner_type="operator",
                create_if_missing=False
            )
        except Exception as e:
            # Convert to ValueError for consistent 400 response
            if "not found" in str(e).lower():
                raise ValueError("No active context frame. You must enter a scope first.") from None
            raise

        # Strip prefix from scope UUID
        scope_uuid = uid.strip_prefix(request.scope)

        # Leave the scope (must be the active one — ValidationError on
        # mismatch maps to 400 in the dispatcher)
        context_frame = core.context.leave_scope(context_frame, scope_uuid)

        # Session 20B: event inputs are collected here and published once
        # the `with` block has committed — see below.
        containers = context_frame.containers if hasattr(context_frame, "containers") else []
        head_item_uuid = context_frame.head_item_uuid if hasattr(context_frame, "head_item_uuid") else None
        left = {
            "scope": uid.add_core_prefix(scope_uuid),
            "active_scope": None,
        }

    # Publish the SSE events AFTER the transaction commits: RFC-011
    # §4.9(5) judges each subscriber by its committed frame, and this
    # principal's own frame is the one that just changed (see handle_enter).
    publish_context_updated(
        participant_uuid=actor,
        containers=containers,
        scope_uuid=uid.add_core_prefix(scope_uuid),
    )
    publish_frame_updated(
        participant_uuid=actor,
        head_item_uuid=head_item_uuid,
        scope_uuid=uid.add_core_prefix(scope_uuid),
    )
    return left


@with_audit
def handle_focus(request: FocusRequest, actor: str) -> dict:
    """RETIRED verb — deprecated no-op alias (RFC-003 v5 INV-11a / RFC-011).

    With exclusive activation there is no primary-vs-active distinction:
    the active scope IS the only scope. Kept for the migration window
    only — responds with the current active scope, changes no state,
    publishes no events. Migrate to `enter`.
    """
    with get_core() as core:
        try:
            context_frame = core.context.get_context_frame(
                owner=actor,
                owner_type="operator",
                create_if_missing=False
            )
            active_scope = context_frame.active_scope
        except Exception:
            active_scope = None

        return {
            "scope": uid.add_core_prefix(uid.strip_prefix(request.scope)),
            "active_scope": uid.add_core_prefix(active_scope) if active_scope else None,
        }


# ============================================================================
# Search Verb Handler (RFC-005 v7)
# ============================================================================

# api#95 Phase 2: hybrid fusion constants. RRF k=60 is the standard
# constant (Cormack et al.); over-fetch floor keeps both channels large
# enough that fusion is meaningful even at small request limits.
_RRF_K = 60
_SEM_FETCH_FLOOR = 50
_RERANK_CANDIDATES = 30   # cross-encoder pair budget (~1s CPU int8)


def _encode_continuation_token(offset: int) -> str:
    """Opaque paging cursor for the search verb (api#91, the Session-9
    TODO): urlsafe base64 of the integer offset into the ranked fact
    candidates. The client echoes it back unchanged; its only content
    is the offset."""
    return base64.urlsafe_b64encode(str(offset).encode()).decode()


def _decode_continuation_token(token: str) -> int:
    try:
        offset = int(base64.urlsafe_b64decode(token.encode()).decode())
    except Exception as e:
        raise ValidationError(
            "Invalid continuation token",
            {"continuation_token": token, "code": "invalid_continuation_token"},
        ) from e
    if offset < 0:
        raise ValidationError(
            "Invalid continuation token",
            {"continuation_token": token, "code": "invalid_continuation_token"},
        )
    return offset


def _page_candidates(rows, offset: int, limit: int):
    """One page of ranked candidates plus whether more remain (api#91)."""
    return rows[offset:offset + limit], len(rows) > offset + limit


def _rerank_order(query, rows, scores, limit):
    """Cross-encoder reorder of the top candidates (api#95 final slice).

    Runs AFTER the boundary visibility check — only already-visible rows
    reach the daemon. Returns (rows, scores, reranked): the top
    _RERANK_CANDIDATES get daemon rerank logits as their scores and the
    new order; candidates the daemon couldn't score keep their incoming
    order right behind the reranked ones, then the untouched tail. Any
    daemon trouble degrades silently to (input, input, False) — rerank
    must never turn a working search into a failed one.
    """
    top = rows[:_RERANK_CANDIDATES]
    ordered = daemon_rerank(query, [r["uuid"] for r in top])
    if not ordered:
        return rows[:limit], scores, False
    by_uuid = {r["uuid"]: r for r in top}
    ranked = [u for u, _ in sorted(ordered.items(), key=lambda kv: -kv[1])
              if u in by_uuid]
    unscored = [r["uuid"] for r in top if r["uuid"] not in ordered]
    new_scores = {**scores, **{u: round(s, 4) for u, s in ordered.items()}}
    new_rows = ([by_uuid[u] for u in ranked]
                + [by_uuid[u] for u in unscored]
                + rows[_RERANK_CANDIDATES:])
    return new_rows[:limit], new_scores, True


def _visible_rows(conn, uuids, allowed_scopes, scope_uuid):
    """Fetch item rows by uuid under RFC-011 §4.9(3) visibility.

    Current-time boundary enforcement for daemon-sourced hits — the
    daemon's capture-time scope mask is defense-in-depth only (api#95:
    enforcement happens at the API boundary, never in the model layer).
    Mirrors the soil search contract: unlabeled items always pass
    (SG-1); labeled items pass when any label is in allowed_scopes
    (None = unrestricted, [] = only unlabeled). scope_uuid is the
    convenience refinement (must carry that label). Rows return in
    uuids order; uuids without a live visible row are dropped.
    """
    if not uuids:
        return []
    rows = conn.execute(
        f"""SELECT uuid, _type, data, metadata, integrity_hash,
                   realized_at, canonical_at, fidelity
            FROM item WHERE superseded_by IS NULL
              AND uuid IN ({','.join('?' * len(uuids))})""",
        list(uuids),
    ).fetchall()
    by_uuid = {}
    for r in rows:
        try:
            meta = json.loads(r["metadata"]) if r["metadata"] else {}
        except (json.JSONDecodeError, TypeError):
            meta = {}
        labels = set(meta.get("scopes", []) or [])
        if allowed_scopes is not None and labels:
            if not labels.intersection(allowed_scopes):
                continue
        if scope_uuid and scope_uuid not in labels:
            continue
        by_uuid[r["uuid"]] = r
    return [by_uuid[u] for u in uuids if u in by_uuid]


def _semantic_hits(soil, query, allowed_scopes, scope_uuid, fetch_n):
    """Semantic plane: daemon hits re-checked at the boundary.

    Returns (rows_best_first, scores_by_uuid) or None when the daemon
    is unreachable. The daemon's capture-time mask stays on as
    defense-in-depth; over-fetching compensates for hits dropped by
    the current-time visibility re-check.
    """
    hits = daemon_search(query, scopes=allowed_scopes, k=fetch_n)
    if hits is None:
        return None
    uuids = [u for u, _ in hits]
    scores = {u: s for u, s in hits}
    rows = _visible_rows(soil._get_connection(), uuids, allowed_scopes,
                         scope_uuid)
    return rows, scores


@with_audit
def handle_search(request: SearchRequest, actor: str) -> dict:
    """Handle search verb - semantic search and discovery.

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
    - lexical: FTS5 full-text with BM25 ranking over fact data
      (api#95 Phase 1); entity matches still use LIKE.
    - semantic: embed-daemon cosine over the chunked vector index
      (api#95 Phase 2), re-checked at this boundary under current-time
      visibility; entity matches still use LIKE; degrades to fuzzy
      when the daemon is unreachable.
    - hybrid: Reciprocal Rank Fusion of lexical + semantic fact
      results (api#95 Phase 2); entities still use LIKE; degrades to
      whichever plane is available (strategy echoes the degrade).

    Continuation tokens enable pagination for large result sets.

    Args:
        request: Validated SearchRequest
        actor: Authenticated user/agent UUID

    Returns:
        dict with search results and continuation token
    """
    from system.soil import get_soil

    # RFC-011 §4.9(3): scope enforcement is PRE-MATCH (RFC-005 v8) — the
    # system searches exclude scoped items outside the allowed set before
    # LIKE evaluation, ORDER, and LIMIT, so a scoped hit can never
    # displace a real match and result counts stay truthful. Allowed set
    # = the requester's active frame + public-visibility scopes (read
    # semantics; most permissive wins). The convenience `scope` request
    # field narrows results further; enforcement is independent of it.
    if enforcement_enabled() and not requester_has_all_scopes():
        active = active_scope_for(actor)
        allowed_scopes = sorted(
            ({active} if active else set()) | set(public_scope_uuids())
        )
    else:
        allowed_scopes = None
    scope_uuid = uid.strip_prefix(request.scope) if request.scope else None

    # api#91: the Session-9 continuation token is an offset into the
    # ranked FACT candidates. Entities page only on the first call
    # (core.entity.search is limit-only — there is no offset to resume),
    # so a continuation call serves facts alone and the first page's
    # entity results do not repeat.
    fact_offset = 0
    if request.continuation_token:
        fact_offset = _decode_continuation_token(request.continuation_token)

    # Strategy echo (api#95 Phase 2): may be downgraded by the facts
    # branch below when a plane is unavailable — the response always
    # reports what actually ran, never what was requested.
    strategy_used = request.strategy
    reranked = False
    # api#91: results the semantic plane shaped come from an index that
    # only catches up when the embed daemon wakes — the response says how
    # far behind it is.
    index_freshness: dict = {}
    fact_has_more = False

    # Collect results based on target_type
    results = []
    entity_results = []
    fact_results = []

    # Search entities (Core) - using public API
    if request.target_type in ("entity", "all") and fact_offset == 0:
        with get_core() as core:
            # Use public search API instead of direct _conn access
            entity_rows = core.entity.search(
                query=request.query,
                coverage=request.coverage,
                limit=request.limit,
                allowed_scopes=allowed_scopes,
                scope_uuid=scope_uuid,
            )

            # Convert to response format (already dicts with parsed JSON)
            for entity in entity_rows:
                entity_results.append(_add_core_prefix(entity))

    # Search facts (Soil/Facts) - using public API
    if request.target_type in ("fact", "all"):
        with get_soil() as soil:
            scores = None
            if request.strategy in ("semantic", "hybrid"):
                # api#95 Phase 2: the model-layer planes. Scope
                # enforcement stays at THIS boundary under current-time
                # visibility (§4.9(3)) — daemon hits are re-checked in
                # _semantic_hits; the lexical channel keeps the pre-match
                # contract. Honest degrade: whichever plane is
                # unavailable is reported in `strategy`.
                # +1 probe row (api#91 review): the daemon returns at most
                # k rows, so has_more can only be honest when fetch_n
                # exceeds offset+limit. Past the 200 ceiling the walk ends
                # — that budget is the daemon fetch design, pre-existing.
                fetch_n = min(
                    max(fact_offset + request.limit + 1,
                        max(request.limit * 2, _SEM_FETCH_FLOOR)),
                    200,
                )
                lex_rows = None
                sem = None
                if request.strategy == "hybrid":
                    try:
                        lex_rows = soil.search_items_fts(
                            query=request.query,
                            limit=fetch_n,
                            allowed_scopes=allowed_scopes,
                            scope_uuid=scope_uuid,
                        )
                    except (AttributeError, sqlite3.OperationalError):
                        lex_rows = None
                sem = _semantic_hits(soil, request.query, allowed_scopes,
                                     scope_uuid, fetch_n)
                if sem is not None:
                    watermark = index_watermark()
                    index_freshness = (
                        {"index_lag": index_lag(soil, watermark)}
                        if watermark is not None else {})

                if request.strategy == "semantic":
                    if sem is None:
                        strategy_used = "fuzzy"
                        rows = soil.search_items(
                            query=request.query,
                            coverage=request.coverage,
                            limit=fact_offset + request.limit + 1,
                            allowed_scopes=allowed_scopes,
                            scope_uuid=scope_uuid,
                        )
                        item_rows, fact_has_more = _page_candidates(
                            rows, fact_offset, request.limit)
                    else:
                        page, fact_has_more = _page_candidates(
                            sem[0], fact_offset, request.limit)
                        if request.rerank:
                            item_rows, scores, reranked = _rerank_order(
                                request.query, page, sem[1], request.limit)
                        else:
                            item_rows = page
                            scores = sem[1]
                else:  # hybrid — fuse whichever planes answered
                    if lex_rows is not None and sem is not None:
                        strategy_used = "hybrid"
                        rrf: dict = {}
                        for rank, r in enumerate(lex_rows):
                            rrf[r["uuid"]] = rrf.get(r["uuid"], 0.0) \
                                + 1.0 / (_RRF_K + rank + 1)
                        for rank, r in enumerate(sem[0]):
                            rrf[r["uuid"]] = rrf.get(r["uuid"], 0.0) \
                                + 1.0 / (_RRF_K + rank + 1)
                        rows_by = {r["uuid"]: r
                                   for r in list(lex_rows) + list(sem[0])}
                        order = [u for u, _ in
                                 sorted(rrf.items(), key=lambda kv: -kv[1])]
                        rows_ordered = [rows_by[u] for u in order
                                        if u in rows_by]
                        item_rows, fact_has_more = _page_candidates(
                            rows_ordered, fact_offset, request.limit)
                        scores = {u: round(rrf[u], 4) for u in order}
                        if request.rerank:
                            item_rows, scores, reranked = _rerank_order(
                                request.query, item_rows, scores,
                                request.limit)
                    elif lex_rows is not None:
                        strategy_used = "lexical"
                        item_rows, fact_has_more = _page_candidates(
                            lex_rows, fact_offset, request.limit)
                    elif sem is not None:
                        strategy_used = "semantic"
                        page, fact_has_more = _page_candidates(
                            sem[0], fact_offset, request.limit)
                        if request.rerank:
                            item_rows, scores, reranked = _rerank_order(
                                request.query, page, sem[1], request.limit)
                        else:
                            item_rows = page
                            scores = sem[1]
                    else:
                        strategy_used = "fuzzy"
                        rows = soil.search_items(
                            query=request.query,
                            coverage=request.coverage,
                            limit=fact_offset + request.limit + 1,
                            allowed_scopes=allowed_scopes,
                            scope_uuid=scope_uuid,
                        )
                        item_rows, fact_has_more = _page_candidates(
                            rows, fact_offset, request.limit)
            elif request.strategy == "lexical":
                # api#95 Phase 1: ranked FTS5 plane — BM25 over the
                # trigger-maintained item_fts index. Same pre-match scope
                # enforcement contract as the LIKE path. One extra row
                # answers "is there a next page" (api#91).
                rows = soil.search_items_fts(
                    query=request.query,
                    limit=request.limit + 1,
                    offset=fact_offset,
                    allowed_scopes=allowed_scopes,
                    scope_uuid=scope_uuid,
                )
                item_rows = rows[:request.limit]
                fact_has_more = len(rows) > request.limit
            else:
                # Use public search API instead of direct _conn access
                rows = soil.search_items(
                    query=request.query,
                    coverage=request.coverage,
                    limit=fact_offset + request.limit + 1,
                    allowed_scopes=allowed_scopes,
                    scope_uuid=scope_uuid,
                )
                item_rows, fact_has_more = _page_candidates(
                    rows, fact_offset, request.limit)

            # Convert to response format
            for row in item_rows:
                # Parse JSON fields
                try:
                    data = json.loads(row["data"]) if row["data"] else {}
                except (json.JSONDecodeError, TypeError, KeyError):
                    data = {}
                try:
                    metadata = json.loads(row["metadata"]) if row["metadata"] else {}
                except (json.JSONDecodeError, TypeError, KeyError):
                    metadata = {}

                fact = {
                    "uuid": uid.add_soil_prefix(row["uuid"]),
                    "type": row["_type"],
                    "data": data,
                    "integrity_hash": row["integrity_hash"],
                    "realized_at": row["realized_at"],
                    "canonical_at": row["canonical_at"],
                    "metadata": metadata,
                    "fidelity": row["fidelity"],
                    "kind": "fact",  # Add kind marker for disambiguation
                }
                if scores is not None:
                    fact["score"] = scores.get(uid.add_soil_prefix(row["uuid"]),
                                               scores.get(row["uuid"]))
                fact_results.append(fact)

    # Merge and deduplicate results
    # Session 9: Simple concatenation (entities first, then facts)
    results = entity_results + fact_results

    # RFC-011 §4.9(3): pre-match filtering happened at the SQL level in
    # the system searches (above) — scoped items outside the requester's
    # allowed set never became matches, so no post-fetch exclusion here.

    # api#91: the continuation token is real — an opaque offset into the
    # ranked fact candidates, emitted only when the fact plane has more.
    # Echo it back as `continuation_token` to fetch the next page.
    continuation_token = (
        _encode_continuation_token(fact_offset + request.limit)
        if fact_has_more and request.target_type != "entity" else None
    )

    # TODO: Strategy "auto" implementation
    # Session 9: Always ran fuzzy (LIKE with wildcards)
    # api#95 Phase 2: semantic/hybrid/lexical now run their planes; the
    # strategy_used echo was initialized before the target branches so
    # honest degradation survives to the response.

    # TODO: Effort mode implementation
    # Session 9: Framework in place but not implemented
    # Future: "quick" - use cached results
    # Future: "deep" - exhaustive search with higher limits
    effort_used = request.effort  # Placeholder - currently ignored

    # TODO: Threshold parameter implementation
    # Session 9: Not implemented (only relevant for semantic search with scores)
    # Future: Filter results by similarity score when semantic search is implemented
    threshold_used = request.threshold  # Placeholder - currently ignored

    return {
        "query": request.query,
        "results": results,
        "count": len(results),
        "continuation_token": continuation_token,
        "strategy": strategy_used,
        "coverage": request.coverage,
        "effort": effort_used,
        "reranked": reranked,
        **index_freshness,
    }
