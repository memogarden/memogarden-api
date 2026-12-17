"""Semantic API endpoint - /mg

Per RFC-005 v7, the Semantic API is a message-passing interface that uses
a single /mg endpoint with operation-based dispatch.

Request format:
    {"op": "create", "type": "Contact", "data": {...}}

Response envelope (success):
    {"ok": true, "actor": "usr_xxx", "timestamp": "...", "result": {...}}

Response envelope (error):
    {"ok": false, "actor": "usr_xxx", "timestamp": "...", "error": {...}}

Session 1 implements Core bundle verbs:
- create: Create entity (baseline types)
- get: Get entity by UUID
- edit: Edit entity (set/unset semantics)
- forget: Soft delete entity
- query: Query entities with filters

Session 2 implements Soil bundle verbs:
- add: Add fact (bring external data into MemoGarden)
- amend: Amend fact (create superseding fact)
- get: Get fact by UUID (routes based on UUID prefix)
- query: Query facts with filters (routes based on target_type)
"""

import json
import logging

from flask import Blueprint, g, jsonify, request
from pydantic import ValidationError

from api import change_events
from api.handlers import artifact as artifact_handlers
from api.handlers import conversation as conversation_handlers
from api.handlers import core as core_handlers
from api.handlers import drain as drain_handlers
from api.handlers import notify as notify_handlers
from api.handlers import reconcile as reconcile_handlers
from api.handlers import soil as soil_handlers
from api.schemas.drain import DrainRequest
from api.schemas.notification import (
    CreateNotificationRequest,
    NotifyRetireRequest,
    NotifyUpdateRequest,
)
from api.schemas.semantic import (
    AddRequest,
    AmendRequest,
    CommitArtifactRequest,
    CreateRequest,
    DiffCommitsRequest,
    EditRequest,
    EnterRequest,
    ExploreRequest,
    FocusRequest,
    FoldRequest,
    ForgetRequest,
    GetArtifactAtCommitRequest,
    GetRequest,
    LeaveRequest,
    LinkRequest,
    MatchCandidatesRequest,
    QueryRelationRequest,
    QueryRequest,
    ReconcileRequest,
    SearchRequest,
    SemanticRequest,
    SemanticResponse,
    StmtCompletenessRequest,
    StmtExplainRequest,
    StmtMeaningRequest,
    StmtUnexplainRequest,
    TrackRequest,
    UnlinkRequest,
    UnreconcileRequest,
)
from api.validation import validate_request
from system.exceptions import (
    AuthenticationError,
    MemoGardenError,
    PermissionDenied,
    ResourceNotFound,
)
from system.exceptions import (
    ValidationError as MGValidationError,
)
from utils import isodatetime

logger = logging.getLogger(__name__)

# Create Blueprint
semantic_bp = Blueprint("semantic", __name__, url_prefix="/mg")

# Map operation names to handler functions
HANDLERS = {
    # Core bundle
    "create": core_handlers.handle_create,
    "edit": core_handlers.handle_edit,
    "forget": core_handlers.handle_forget,
    "track": core_handlers.handle_track,
    "search": core_handlers.handle_search,
    # Relations bundle
    "link": core_handlers.handle_link,
    "unlink": core_handlers.handle_unlink,
    "edit_relation": core_handlers.handle_edit_relation,
    "get_relation": core_handlers.handle_get_relation,
    "query_relation": core_handlers.handle_query_relation,
    "explore": core_handlers.handle_explore,
    # Soil bundle
    "add": soil_handlers.handle_add,
    "amend": soil_handlers.handle_amend,
    # Context bundle (RFC-003 v4)
    "enter": core_handlers.handle_enter,
    "leave": core_handlers.handle_leave,
    "focus": core_handlers.handle_focus,
    # Artifact delta bundle (Session 17)
    "commit_artifact": artifact_handlers.handle_commit_artifact,
    "get_artifact_at_commit": artifact_handlers.handle_get_artifact_at_commit,
    "diff_commits": artifact_handlers.handle_diff_commits,
    # Conversation bundle (Session 18)
    "fold": conversation_handlers.handle_fold,
    "get_conversation": conversation_handlers.handle_get_conversation,
    # Reconciliation bundle (statement rows ↔ transactions)
    "reconcile": reconcile_handlers.handle_reconcile,
    "unreconcile": reconcile_handlers.handle_unreconcile,
    "match.candidates": reconcile_handlers.handle_match_candidates,
    "stmt.completeness": reconcile_handlers.handle_stmt_completeness,
    "stmt.meaning": reconcile_handlers.handle_stmt_meaning,
    "stmt.explain": reconcile_handlers.handle_stmt_explain,
    "stmt.unexplain": reconcile_handlers.handle_stmt_unexplain,
    # Notification verb family (unified notification layer Slice A,
    # v0.2 verb-generic action surface): the notify family lands
    # DISPATCHABLE ON /MG alongside its /api/v1 app lanes (semantic
    # dispatch precedent: POST /mg/drain = semantic.drain) — Control
    # executes trigger actions through these ops with its lane key
    # (syntax doc §3; both surfaces share api/notify_ops.py).
    "notify.create": notify_handlers.handle_notify_create,
    "notify.update": notify_handlers.handle_notify_update,
    "notify.retire": notify_handlers.handle_notify_retire,
}

# The /mg verb registry — every op dispatchable through POST /mg
# (HANDLERS plus the special-cased reads). The trigger action
# validator's unknown_verb check (api/trigger_syntax.py) reads this at
# create time — the single source of what counts as a "known" verb.
MG_VERB_REGISTRY = frozenset(HANDLERS) | {"get", "query"}

# P6 entity-change SSE: ops that never mutate content. Their only feed
# movement is the audit trail's own rows (with_audit's Action facts), which
# must not urgency-tick subscribers — so they take no watermark and emit
# nothing. Anything NOT listed here is treated as a write (new write verbs
# emit automatically; the failure mode of a mis-listed write is one missed
# push, and the subscriber's 60s interval tick converges it). Sources:
# handlers' docstrings — match.candidates is explicitly read-only ("pure
# proposal, zero state change"); stmt.completeness audits but only analyzes;
# explore/track/search/get_/query_/diff_commits/get_artifact_at_commit/
# get_conversation traverse or fetch. stmt.explain/unexplain/meaning WRITE
# (Note entities, relation edges, curated meaning) and stay out.
READ_ONLY_OPS = frozenset({
    "get",
    "query",
    "get_relation",
    "query_relation",
    "explore",
    "track",
    "search",
    "get_conversation",
    "get_artifact_at_commit",
    "diff_commits",
    "match.candidates",
    "stmt.completeness",
})


def _get_handler(op: str, request_json: dict):
    """Get handler function for operation.

    Some operations route to different handlers based on request parameters:
    - get: Routes based on target UUID prefix (soil_ → fact, core_ → entity)
    - get_relation: Routes to handle_get_relation
    - query: Routes based on target_type field (fact → soil, entity/relation → core)
    - edit_relation: Routes to handle_edit_relation
    """
    if op == "get":
        # Route based on target UUID prefix
        target = request_json.get("target", "")
        if target.startswith("soil_"):
            return soil_handlers.handle_get_fact
        else:
            return core_handlers.handle_get

    if op == "query":
        # Route based on target_type field
        target_type = request_json.get("target_type", "entity")
        if target_type == "fact":
            return soil_handlers.handle_query_facts
        else:
            return core_handlers.handle_query

    # Default handler lookup
    return HANDLERS.get(op)


# ============================================================================
# Authentication Middleware
# ============================================================================


@semantic_bp.before_request
def authenticate():
    """
    Require authentication for all Semantic API requests.

    Sets g.username, g.user_id, and the RFC-010 attribution fields
    g.actor / g.actor_type for use in handlers and the response envelope.
    The actor field in the response is the Agent entity uuid for
    bound-key requests, the username otherwise.
    """
    from api.middleware.decorators import _authenticate_request

    _authenticate_request()


# ============================================================================
# Main Dispatcher
# ============================================================================


@semantic_bp.route("/drain", methods=["POST"])
@validate_request
def drain(data: DrainRequest):
    """
    Drain protocol batch ingest (client-platform spec §7.3, phase 3).

    One-way transfer of a client app's local records into Core. Two
    auth lanes (§7.3 session-drain block, provisional 2026-12-14):

    - app-key lane (byte-identical): X-API-Key with the ``app_drain``
      capability, bound to a client-app Agent whose ``data.app_id``
      matches the request's ``app_id`` (the handler enforces the
      binding).
    - session lane (PLATFORM SURFACE ONLY): a cookie+CSRF BFF session
      (operator identity; the capability check does not apply) with
      ``app_id`` bound to the Referer's ``/apps/<slug>/`` path on the
      request's own host. JWT Bearer sessions and sessions off the
      platform surface stay rejected (``drain_app_key_only``).

    Response is the spec §7.3 report shape (NOT the /mg verb envelope):
    ``{"batch_id": ..., "results": [{internal_uuid, status,
    global_uuid?, reason?}]}`` — per-record statuses
    mapped/duplicate/deferred/rejected, in request order.
    """
    # P6 entity-change SSE: drain WRITES content — bracket it like the
    # write verbs above so other devices' tabs learn of the ingested
    # records without waiting for their interval tick.
    change_watermarks = change_events.read_watermarks()
    result = drain_handlers.handle_drain(data)
    if change_watermarks is not None:
        change_events.publish_changes_since(change_watermarks)
    return jsonify(result), 200


@semantic_bp.route("", methods=["POST"])
def semantic_api():
    """
    Main Semantic API dispatcher.

    Accepts JSON request with "op" field specifying the verb.
    Dispatches to appropriate handler and wraps response in envelope.

    Request body:
        {
            "op": "create|get|edit|forget|query|...",
            ... (operation-specific fields)
        }

    Response:
        {
            "ok": true,
            "actor": "usr_xxx",
            "timestamp": "2026-02-07T12:34:56Z",
            "result": {...}
        }
    """
    # Get authenticated principal (RFC-010): Agent entity uuid for
    # bound-key requests, username otherwise
    actor = getattr(g, "actor", g.username)

    # Parse request JSON
    if request.json is None:
        response = SemanticResponse(
            ok=False,
            actor=actor,
            timestamp=isodatetime.now(),
            error={
                "type": "ValidationError",
                "message": "Request body is required",
            },
        )
        return jsonify(response.model_dump()), 400

    try:
        # Validate operation is present
        if "op" not in request.json:
            response = SemanticResponse(
                ok=False,
                actor=actor,
                timestamp=isodatetime.now(),
                error={
                    "type": "ValidationError",
                    "message": "Missing required field: op",
                },
            )
            return jsonify(response.model_dump()), 400

        op = request.json["op"]

        # Check if operation is supported
        handler = _get_handler(op, request.json)
        if handler is None:
            response = SemanticResponse(
                ok=False,
                actor=actor,
                timestamp=isodatetime.now(),
                error={
                    "type": "ValidationError",
                    "message": f"Unsupported operation: {op}",
                    "details": {
                        "supported_operations": sorted(set(HANDLERS.keys()) | {"get", "query"}),
                    },
                },
            )
            return jsonify(response.model_dump()), 400

        # Validate request against appropriate schema
        validated_request = _validate_request(request.json, op)

        # P6 entity-change SSE: bracket WRITE dispatches with the change
        # feed's watermark (the same MAX(seq) the delta next_seq reads), so
        # a successful verb publishes entity_changed / fact_changed
        # notifications naming what moved. Read verbs are excluded — their
        # only feed movement is the audit trail's own facts, which must not
        # urgency-tick every subscriber. Emission is best-effort (never
        # raises into the response; api/change_events.py).
        change_watermarks = (
            None if op in READ_ONLY_OPS else change_events.read_watermarks()
        )

        # Dispatch to handler
        result = handler(validated_request, actor)

        # Artifact span sync (Project Studio §15.6 edit flow): after a
        # successful create(Arifact) / commit_artifact, the bridge chunks the
        # new content via the Artifact Handler and persists the span set.
        # Never breaks the commit — any failure leaves spans_pending for the
        # sweep, and the envelope carries no span errors.
        try:
            from api.artifact_spans import maybe_sync

            maybe_sync(op, request.json, result)
        except Exception:
            logger.exception("artifact span sync failed (spans stay pending)")

        # P6: the verb committed — announce the feed rows it added. Skipped
        # for read verbs (watermarks never taken) and when the watermark
        # read failed (None); publish_changes_since never raises.
        if change_watermarks is not None:
            change_events.publish_changes_since(change_watermarks)

        # Build success response
        response = SemanticResponse(
            ok=True,
            actor=actor,
            timestamp=isodatetime.now(),
            result=result,
        )
        return jsonify(response.model_dump()), 200

    except ValidationError as e:
        # Pydantic validation error
        logger.warning(
            f"Semantic API validation failed: op={request.json.get('op')}, "
            f"errors={e.errors()}, received={request.json}"
        )
        # Convert errors to JSON-serializable format
        error_list = []
        for error in e.errors():
            error_dict = {
                "type": error["type"],
                "loc": error["loc"],
                "msg": error["msg"],
            }
            # Add input if it's JSON-serializable
            if "input" in error:
                try:
                    json.dumps({"input": error["input"]})  # Test if serializable
                    error_dict["input"] = error["input"]
                except (TypeError, ValueError):
                    pass  # Skip non-serializable input
            error_list.append(error_dict)

        response = SemanticResponse(
            ok=False,
            actor=actor,
            timestamp=isodatetime.now(),
            error={
                "type": "ValidationError",
                "message": "Request validation failed",
                "details": {
                    "model": e.title,
                    "errors": error_list,
                },
            },
        )
        return jsonify(response.model_dump()), 400

    except (MemoGardenError, MGValidationError) as e:
        # MemoGarden exception - determine status code based on exception type
        if isinstance(e, ResourceNotFound):
            status_code = 404
        elif isinstance(e, ValidationError | MGValidationError):
            status_code = 400
        elif isinstance(e, AuthenticationError):
            status_code = 401
        elif isinstance(e, PermissionDenied):
            # RFC-010 identity protection surfaces as 403 here
            status_code = 403
        else:
            status_code = 500

        response = SemanticResponse(
            ok=False,
            actor=actor,
            timestamp=isodatetime.now(),
            error={
                "type": e.__class__.__name__,
                "message": e.message,
            },
        )
        if e.details:
            response.error["details"] = e.details  # type: ignore
        return jsonify(response.model_dump()), status_code

    except ValueError as e:
        # Generic ValueError (e.g., unsupported entity type)
        response = SemanticResponse(
            ok=False,
            actor=actor,
            timestamp=isodatetime.now(),
            error={
                "type": "ValueError",
                "message": str(e),
            },
        )
        return jsonify(response.model_dump()), 400

    except Exception:
        # Unexpected error
        logger.exception(f"Unexpected error in Semantic API: op={request.json.get('op')}")
        response = SemanticResponse(
            ok=False,
            actor=actor,
            timestamp=isodatetime.now(),
            error={
                "type": "InternalServerError",
                "message": "An unexpected error occurred",
            },
        )
        return jsonify(response.model_dump()), 500


# ============================================================================
# Request Validation
# ============================================================================


def _validate_request(request_json: dict, op: str) -> SemanticRequest:
    """Validate request against appropriate Pydantic schema.

    Args:
        request_json: Raw request JSON dict
        op: Operation name

    Returns:
        Validated Pydantic model instance

    Raises:
        ValidationError: If validation fails
    """
    # Map operations to request schemas
    request_schemas = {
        "create": CreateRequest,
        "get": GetRequest,
        "edit": EditRequest,
        "forget": ForgetRequest,
        "query": QueryRequest,
        "add": AddRequest,
        "amend": AmendRequest,
        "link": LinkRequest,
        "unlink": UnlinkRequest,
        "edit_relation": EditRequest,
        "get_relation": GetRequest,
        "query_relation": QueryRelationRequest,
        "explore": ExploreRequest,
        "track": TrackRequest,
        "search": SearchRequest,
        "enter": EnterRequest,
        "leave": LeaveRequest,
        "focus": FocusRequest,
        "commit_artifact": CommitArtifactRequest,
        "get_artifact_at_commit": GetArtifactAtCommitRequest,
        "diff_commits": DiffCommitsRequest,
        "fold": FoldRequest,
        "get_conversation": GetRequest,
        "reconcile": ReconcileRequest,
        "unreconcile": UnreconcileRequest,
        "match.candidates": MatchCandidatesRequest,
        "stmt.completeness": StmtCompletenessRequest,
        "stmt.meaning": StmtMeaningRequest,
        "stmt.explain": StmtExplainRequest,
        "stmt.unexplain": StmtUnexplainRequest,
        # Notification verb family (v0.2): the shared notify schemas —
        # notify.create reuses the REST CreateNotificationRequest body
        # shape; update/retire address the record via /mg's `target`.
        "notify.create": CreateNotificationRequest,
        "notify.update": NotifyUpdateRequest,
        "notify.retire": NotifyRetireRequest,
    }

    schema = request_schemas.get(op)
    if schema is None:
        # Fallback to base schema (shouldn't happen given HANDLERS check)
        raise ValueError(f"No request schema defined for operation: {op}")

    return schema(**request_json)
