"""Shared decorators for Semantic API verb handlers.

Session 6.6: ActionResult Schema Enhancement (RFC-005 v7.1)
------------------------------------------------------------
Structured error capture with error.code, error.message, error.details:
- error.code: Machine-readable error type (validation_error, not_found,
  lock_conflict, permission_denied, internal_error)
- error.message: Human-readable error description
- error.details: Optional structured error context
- error_type: Full exception class name (e.g., "system.exceptions.ResourceNotFound")
- error_traceback: Full Python traceback for debugging

Exception types map to error codes:
- ValidationError → validation_error
- ResourceNotFound → not_found
- LockConflictError → lock_conflict
- PermissionDenied → permission_denied
- All other exceptions → internal_error

Session 6.5: Context Manager Enforcement
-----------------------------------------
As of Session 6.5, Core and Soil enforce context manager usage at runtime.
Handlers MUST use `with get_core() as core:` and `with get_soil() as soil:`.
Connection lifecycle (commit/rollback/close) is managed by the context managers.

The old cleanup decorators (with_core_cleanup, with_soil_cleanup) have been removed.

Session 6: Audit Facts (RFC-005 v7 Section 7)
----------------------------------------------
The with_audit decorator adds audit logging for Semantic API operations:
- Action fact: Created immediately when operation starts
- ActionResult fact: Created when operation completes (success/failure)
- result_of relation: Links ActionResult to Action
- bypass_semantic_api flag: Prevents recursion in audit logging

Read-audit policy (operator ruling 2026-12-17)
----------------------------------------------
Only a focused item fetch constitutes a read action ("opening a task
detail ... implies looking at an item in detail beyond a displayed
summary chip"). Bulk/scan reads and search do NOT audit — they were the
~2k Action facts/hr of sync/pull noise. Classification is op-driven at
this audit layer (BULK_READ_OPS below), never per-call-site and never
caller-dependent: the op class decides, actors (agents, CLI, apps,
console) all ride the same rule.
"""

import json
import sqlite3
import time
import traceback
from collections.abc import Callable
from functools import wraps

from flask import g

from system.core import get_core
from system.soil import Fact, SystemRelation, current_day, generate_soil_uuid, get_soil
from utils import isodatetime, uid
from system.exceptions import (
    MemoGardenError,
    ValidationError,
    ResourceNotFound,
    LockConflictError,
    PermissionDenied,
    ServiceUnavailable,
)


def _current_actor_type() -> str | None:
    """RFC-010: actor_type from the auth middleware (flask.g).

    "agent" (bound API key) | "api_key" (unbound key) | "operator" (JWT).
    Defaults to None for non-request contexts (e.g. background jobs
    writing facts without an HTTP request).
    """
    return getattr(g, "actor_type", None)


# ============================================================================
# Audit Decorator (Session 6)
# ============================================================================

# Bulk/scan read ops that do NOT constitute read actions (operator ruling
# 2026-12-17, read-audit policy): a read action implies looking at an item
# in detail beyond a displayed summary chip, and these ops are scans,
# listings, or ranked-candidate searches — the shape behind the ~108k
# accumulated sync/pull audit rows (readly/billy/console syncs, console
# tab loads). They skip the Action/ActionResult trail entirely; platform
# drain pulls ride /mg/drain (never wrapped) and sync/delta traffic rides
# these query-shaped ops, so both lanes go quiet with this one set.
# Actor-agnostic: the op class decides — agents, CLI, apps, and console
# are treated identically. Focused, id-addressed fetches (get,
# get_relation, and the get_* / diff / track detail-view ops) still audit,
# as does every mutation. A uuid-filtered query is still a query here —
# the api cannot see intent inside a query, and this errs toward less
# noise (accepted edge, same ruling).
BULK_READ_OPS = frozenset({
    "query",             # entity + fact list/scan (core and soil lanes)
    "query_relation",    # relation listing/scan
    "explore",           # graph expansion from an anchor (RFC-002)
    "search",            # fuzzy/lexical/semantic search (RFC-005 v7)
    "match.candidates",  # ranked transaction candidates per statement row
})


def _write_audit_with_retry(write: Callable[[object], None],
                            phase: str | None = None) -> None:
    """One audit write with bounded retry on SQLITE_BUSY (system#15).

    Under concurrent writer bursts the single WAL write lock can stay
    contested past busy_timeout, and a lost audit write would 500 a user
    request whose actual operation was fine. 3 attempts with linear
    backoff; each attempt runs `write(soil)` inside its own soil context
    (commit on exit, so a multi-write attempt stays atomic).

    On final exhaustion the raw `sqlite3.OperationalError: database is
    locked` is NOT re-raised (it surfaced as a transient deterministic
    500 — api#109, 2026-12-09 meaning pass); it raises
    ServiceUnavailable (503 + Retry-After — the canonical
    transient-contention status; 409 would claim a conflict where
    nothing is in conflict) chained via `raise ... from`. `phase`
    selects an honest per-call-site message:
    - "action": the start-Action write failed, so the operation NEVER
      ran — the client may simply retry.
    - "action_result": the handler's own writes committed, only the
      success audit was lost — the success response is lost; retry of
      an idempotent verb is safe.
    """
    last = None
    for attempt in range(1, 4):
        try:
            with get_soil() as soil:
                write(soil)
            return
        except sqlite3.OperationalError as e:
            if "locked" not in str(e).lower():
                raise
            last = e
            time.sleep(0.4 * attempt)
    if phase == "action":
        msg = ("soil audit write contended; operation was NOT executed — "
               "retry the request")
    elif phase == "action_result":
        msg = ("soil audit write contended after the operation committed — "
               "the success response was lost; retry is safe (idempotent "
               "verbs)")
    else:
        msg = "soil audit write contended; retry the request"
    raise ServiceUnavailable(msg) from last


def with_audit(handler_func):
    """Decorator that adds audit logging for Semantic API operations.

    Creates Action and ActionResult facts in Soil to track all operations.
    Per RFC-005 v7 Section 7, this provides complete audit trail.

    Creates:
    1. Action fact at operation start (actor, operation, params)
    2. ActionResult fact at operation end (status, duration, result/error)
    3. result_of relation linking ActionResult → Action

    Bulk/scan reads (BULK_READ_OPS) do not audit at all: per the
    read-audit policy (operator ruling 2026-12-17) they are not read
    actions — the handler runs directly, as if bypass were set.

    Uses bypass_semantic_api flag to prevent recursion when creating audit facts.

    Args:
        handler_func: Verb handler function to wrap

    Returns:
        Wrapped handler function with audit logging
    """
    @wraps(handler_func)
    def wrapper(request, actor, **kwargs):
        # kwargs forwarded: bulk verbs pass an open store (handle_amend(soil=)
        # / handle_edit(core=)) so their writes ride one transaction.
        # Check if audit logging is bypassed (to prevent recursion)
        # Use getattr to safely check request model
        request_model = request if hasattr(request, 'model_dump') else None
        bypass_audit = getattr(request_model, 'bypass_semantic_api', False) if request_model else False

        if bypass_audit:
            # Audit disabled for this request - call handler directly
            return handler_func(request, actor, **kwargs)

        action_uuid = None
        operation = None
        start_time = time.time()

        # Extract operation name before creating context
        if hasattr(request_model, 'op'):
            operation = request_model.op
        elif hasattr(request, 'op'):
            operation = request.op
        else:
            # Fallback: derive from handler name
            operation = handler_func.__name__.replace('handle_', '')

        # Read-audit policy (operator ruling 2026-12-17): bulk/scan reads
        # are not read actions — run the handler without an audit trail.
        if operation in BULK_READ_OPS:
            return handler_func(request, actor, **kwargs)

        # Generate request ID for correlation
        request_id = uid.generate_uuid()



        # Create Action fact immediately (separate context for immediate commit)
        action_uuid = generate_soil_uuid()
        action_item = Fact(
            uuid=action_uuid,
            _type="Action",
            realized_at=isodatetime.now(),
            canonical_at=isodatetime.now(),
            data={
                "actor": actor,
                "actor_type": _current_actor_type(),
                "operation": operation,
                "params": _serialize_params(request_model),
                "context": getattr(request_model, 'context', None),
                "request_id": request_id,
                "parent_action": getattr(request_model, 'parent_action', None),
            }
        )

        # Separate context for Action (immediate commit so other agents see
        # "in progress"); retried on lock contention (system#15) — on final
        # exhaustion ServiceUnavailable 503s BEFORE the handler runs (api#109)
        _write_audit_with_retry(lambda soil: soil.create_fact(action_item),
                                phase="action")

        try:
            # Call the actual handler
            result = handler_func(request, actor, **kwargs)

            # Create ActionResult fact (success) - separate context
            duration_ms = int((time.time() - start_time) * 1000)
            actionresult_uuid = generate_soil_uuid()

            actionresult_item = Fact(
                uuid=actionresult_uuid,
                _type="ActionResult",
                realized_at=isodatetime.now(),
                canonical_at=isodatetime.now(),
                data={
                    "result": result if _is_json_serializable(result) else None,
                    "error": None,
                    "result_summary": _generate_result_summary(operation, result, success=True),
                    "duration_ms": duration_ms,
                    "status": "success",
                }
            )

            # ActionResult and relation in one transaction; retried on lock
            # contention (system#15) — on final exhaustion ServiceUnavailable
            # 503s AFTER the handler committed (api#109: the operation is
            # done, only the success response is lost)
            def _success_audit(soil):
                soil.create_fact(actionresult_item)

                # Create result_of relation
                relation = SystemRelation(
                    uuid=generate_soil_uuid(),
                    kind="result_of",
                    source=actionresult_uuid,
                    source_type="item",
                    target=action_uuid,
                    target_type="item",
                    created_at=current_day(),
                    evidence={
                        "source": "system_inferred",
                        "method": "audit_logging",
                    }
                )
                soil.create_relation(relation)
                # Commits on context exit

            _write_audit_with_retry(_success_audit, phase="action_result")

            return result

        except Exception as e:
            # Create ActionResult fact (error) - separate context
            duration_ms = int((time.time() - start_time) * 1000)
            actionresult_uuid = generate_soil_uuid()

            # Capture structured error information (RFC-005 v7.1)
            error_code = _get_error_code(e)
            error_message = str(e)
            error_details = _extract_error_details(e)
            error_type = f"{e.__class__.__module__}.{e.__class__.__name__}"
            error_traceback = traceback.format_exc()

            # Only create ActionResult if Action was created successfully
            if action_uuid:
                try:
                    actionresult_item = Fact(
                        uuid=actionresult_uuid,
                        _type="ActionResult",
                        realized_at=isodatetime.now(),
                        canonical_at=isodatetime.now(),
                        data={
                            "result": None,
                            "error": {
                                "code": error_code,
                                "message": error_message,
                                "details": error_details,
                            },
                            "result_summary": _generate_result_summary(operation, None, success=False, error=e),
                            "duration_ms": duration_ms,
                            "status": "error",
                            "error_type": error_type,
                            "error_traceback": error_traceback,
                        }
                    )

                    # ActionResult and relation in one transaction; retried
                    # on lock contention (system#15)
                    def _error_audit(soil):
                        soil.create_fact(actionresult_item)

                        # Create result_of relation
                        relation = SystemRelation(
                            uuid=generate_soil_uuid(),
                            kind="result_of",
                            source=actionresult_uuid,
                            source_type="item",
                            target=action_uuid,
                            target_type="item",
                            created_at=current_day(),
                            evidence={
                                "source": "system_inferred",
                                "method": "audit_logging",
                            }
                        )
                        soil.create_relation(relation)
                        # Commits on context exit

                    _write_audit_with_retry(_error_audit)
                except Exception as audit_error:
                    # If audit logging fails, don't hide the original error
                    # Log and continue with original exception
                    import logging
                    logger = logging.getLogger(__name__)
                    logger.exception(
                        "Failed to create audit ActionResult for action=%s operation=%s error=%s",
                        action_uuid,
                        operation,
                        str(audit_error)
                    )

            # Re-raise the original exception
            raise

    return wrapper


def write_verb_audit(operation: str, params: dict, result, started: float,
                     actor: str, error: Exception | None = None, *,
                     decision_actions: list | None = None) -> str | None:
    """Post-commit attribution for verbs that hold an open write txn (RFC-010).

    ``with_audit`` writes its Action facts from a SECOND connection so other
    agents see "in progress" — which contends with an open write
    transaction (WAL: single writer), so a verb that holds one transaction
    across many member writes (the RFC-017 bulk origin-scope decide) sets
    ``bypass_semantic_api`` on its member writes and attributes the whole
    call ONCE, here, after the commit. Same fact shapes as the wrapper.

    ``decision_actions``: optional compact per-target records,
    ``{"target": uuid, "scopes": [...]}`` — each becomes one Action with
    ``params.target``-shaped params (the triage_eval decision-log query
    keys on exactly that shape), so decisions land in the eval log at
    their natural granularity without per-member amend noise.

    Returns the Action uuid, or None when attribution itself failed (the
    caller's real outcome matters more — log and carry on).
    """
    try:
        action_uuid = generate_soil_uuid()
        now = isodatetime.now()
        action_item = Fact(
            uuid=action_uuid,
            _type="Action",
            realized_at=now,
            canonical_at=now,
            data={
                "actor": actor,
                "actor_type": _current_actor_type(),
                "operation": operation,
                "params": params,
                "context": None,
                "request_id": uid.generate_uuid(),
                "parent_action": None,
            },
        )
        duration_ms = int((time.time() - started) * 1000)
        actionresult_uuid = generate_soil_uuid()
        actionresult_item = Fact(
            uuid=actionresult_uuid,
            _type="ActionResult",
            realized_at=isodatetime.now(),
            canonical_at=isodatetime.now(),
            data={
                "result": result if _is_json_serializable(result) else None,
                "error": {
                    "code": _get_error_code(error),
                    "message": str(error),
                    "details": _extract_error_details(error),
                } if error else None,
                "result_summary": _generate_result_summary(
                    operation, result, success=not error, error=error),
                "duration_ms": duration_ms,
                "status": "error" if error else "success",
            },
        )

        def _write(soil):
            soil.create_fact(action_item)
            for da in decision_actions or []:
                soil.create_fact(Fact(
                    uuid=generate_soil_uuid(),
                    _type="Action",
                    realized_at=now,
                    canonical_at=now,
                    data={
                        "actor": actor,
                        "actor_type": _current_actor_type(),
                        "operation": operation,
                        "params": {
                            "target": da["target"],
                            "metadata": {"scopes": da["scopes"]},
                        },
                        "context": None,
                        "request_id": action_item.data["request_id"],
                        "parent_action": action_uuid,
                    },
                ))
            soil.create_fact(actionresult_item)
            relation = SystemRelation(
                uuid=generate_soil_uuid(),
                kind="result_of",
                source=actionresult_uuid,
                source_type="item",
                target=action_uuid,
                target_type="item",
                created_at=current_day(),
                evidence={
                    "source": "system_inferred",
                    "method": "audit_logging",
                },
            )
            soil.create_relation(relation)

        _write_audit_with_retry(_write)
        return action_uuid
    except Exception:  # noqa: BLE001 — attribution is best-effort
        import logging
        logging.getLogger(__name__).exception(
            "write_verb_audit failed for operation=%s (attribution lost)",
            operation,
        )
        return None


# ============================================================================
# Helper Functions for Audit Decorator
# ============================================================================

def _serialize_params(request_model) -> dict:
    """Serialize request parameters to dict for audit logging.

    Args:
        request_model: Pydantic request model or dict

    Returns:
        JSON-serializable dict of parameters
    """
    if request_model is None:
        return {}

    if hasattr(request_model, 'model_dump'):
        # Pydantic model - use model_dump() to get dict
        params = request_model.model_dump(exclude={'op', 'bypass_semantic_api'})
    elif isinstance(request_model, dict):
        # Regular dict - exclude certain keys
        params = {k: v for k, v in request_model.items() if k not in {'op', 'bypass_semantic_api'}}
    else:
        # Fallback - convert to dict
        params = dict(vars(request_model))

    # Recursively clean non-serializable values
    return _clean_for_json(params)


def _clean_for_json(obj):
    """Recursively clean object for JSON serialization.

    Replaces non-serializable objects with string representations.
    """
    if isinstance(obj, dict):
        return {k: _clean_for_json(v) for k, v in obj.items()}
    elif isinstance(obj, list):
        return [_clean_for_json(item) for item in obj]
    elif isinstance(obj, (str, int, float, bool, type(None))):
        return obj
    else:
        # Convert non-serializable objects to string
        return str(obj)


def _is_json_serializable(obj) -> bool:
    """Check if object is JSON-serializable."""
    try:
        json.dumps(obj)
        return True
    except (TypeError, ValueError):
        return False


def _generate_result_summary(operation: str, result, success: bool, error: Exception = None) -> str:
    """Generate human-readable summary of operation result.

    Args:
        operation: Operation name
        result: Operation result (if successful)
        success: Whether operation succeeded
        error: Exception (if failed)

    Returns:
        Human-readable summary string
    """
    if not success:
        return f"{operation} failed: {error.__class__.__name__}"

    if result is None:
        return f"{operation} completed"

    if isinstance(result, dict):
        # Extract meaningful info from result dict
        if 'uuid' in result:
            return f"{operation} completed: {result.get('uuid', '')}"
        elif 'count' in result:
            return f"{operation} returned {result['count']} items"
        elif 'results' in result:
            count = len(result.get('results', []))
            return f"{operation} returned {count} items"
        else:
            return f"{operation} completed"

    return f"{operation} completed"


def _get_error_code(exception: Exception) -> str:
    """Map exception type to error code per RFC-005 v7.1.

    Args:
        exception: Exception to classify

    Returns:
        Error code string (validation_error, not_found, lock_conflict,
        permission_denied, or internal_error)
    """
    # Map specific exception types to error codes
    if isinstance(exception, ValidationError):
        return "validation_error"
    elif isinstance(exception, ResourceNotFound):
        return "not_found"
    elif isinstance(exception, LockConflictError):
        return "lock_conflict"
    elif isinstance(exception, PermissionDenied):
        return "permission_denied"
    else:
        # Default to internal_error for unknown exceptions
        return "internal_error"


def _extract_error_details(exception: Exception) -> dict | None:
    """Extract structured error details from exception.

    Args:
        exception: Exception to extract details from

    Returns:
        Dictionary with error details, or None if no details available
    """
    # Check if exception has a details attribute (MemoGardenError)
    if hasattr(exception, 'details') and exception.details is not None:
        return exception.details

    # For validation errors, try to extract field names
    if isinstance(exception, ValidationError):
        return {"validation_error": str(exception)}

    # For resource not found, try to extract resource type
    if isinstance(exception, ResourceNotFound):
        return {"resource": str(exception)}

    # No structured details available
    return None
