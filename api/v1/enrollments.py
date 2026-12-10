"""App enrollment endpoints (RFC-018): the protocol's public interface.

Blueprint wiring note: this blueprint is registered DIRECTLY on the app
(main._register_blueprints), NOT nested under api_v1_bp — the v1
blueprint-level before_request authenticates everything under /api/v1/*,
and the flow's premise is that intake/status/claim are reachable by an
app that has no credential yet. The review verbs (list/approve/reject)
call _authenticate_jwt() at handler top (artifacts.py precedent) so they
stay operator-sovereign (R2).

Route-layer envelope conversions: EnrollmentGone → 410 Expired and the
intake limit exceptions → 429 are converted HERE (the service raises
module-local exceptions; exception→status mapping stays at the route
layer). ConflictError / PermissionDenied / ResourceNotFound ride the
existing global handlers (409 / 403 / 404).
"""

import logging

from flask import Blueprint, jsonify, request

from .. import enrollments as enrollments_service
from ..enrollments import (
    EnrollmentGone,
    EnrollmentQueueFull,
    EnrollmentRateLimited,
    enforce_rate_limit,
)
from ..middleware.decorators import _authenticate_jwt
from ..schemas.enrollment import ApproveRequest, ClaimRequest, EnrollRequest
from ..validation import validate_request

logger = logging.getLogger(__name__)

enrollments_bp = Blueprint(
    "enrollments", __name__, url_prefix="/api/v1/enrollments"
)


def _gone_response(error: EnrollmentGone):
    """410 Expired envelope (terminal-ish states: pending TTL out,
    approved-unclaimed past claim TTL)."""
    return jsonify({
        "error": {
            "type": "Expired",
            "message": error.message,
            "details": {"code": "expired", **error.details},
        }
    }), 410


def _rate_limited_response(error: EnrollmentRateLimited):
    return jsonify({
        "error": {
            "type": "RateLimited",
            "message": error.message,
            "details": {"code": "rate_limited"},
        }
    }), 429


def _queue_full_response(error: EnrollmentQueueFull):
    return jsonify({
        "error": {
            "type": "QueueFull",
            "message": error.message,
            "details": {"code": "queue_full"},
        }
    }), 429


# ============================================================================
# App side (public — the app has no credential yet; that is the premise)
# ============================================================================


@enrollments_bp.post("")
@validate_request
def enroll(data: EnrollRequest):
    """Intake: submit a linking request (RFC-018 §6 steps 1-2).

    Unauthenticated by design. The response carries the enrollment
    manifest plus the claim token IN PLAINTEXT, shown once — the app
    holds it and polls GET /<id> until 'approved', then claims.

    Returns:
        201: {id, status, provider_name, display_name, created_at,
              expires_at, claim_token}
        400: Validation error (bad slug, unknown capability, unknown field)
        409: Name already a registered provider
        429: Rate limited (rate_limited) or queue full (queue_full)
    """
    try:
        enforce_rate_limit(request.remote_addr)
    except EnrollmentRateLimited as error:
        return _rate_limited_response(error)
    try:
        manifest = enrollments_service.create_enrollment(data, request.remote_addr)
    except EnrollmentQueueFull as error:
        return _queue_full_response(error)
    return jsonify(manifest), 201


@enrollments_bp.get("/<enrollment_id>")
def enrollment_status(enrollment_id: str):
    """Status poll: the app waits for 'approved', then claims.

    Public; the manifest never exposes requested/approved detail, token
    hashes, key ids, or source forensics.

    Returns:
        200: {id, status, provider_name, display_name, created_at,
              expires_at, decided_at?}
        404: Unknown enrollment
    """
    return jsonify(enrollments_service.get_enrollment(enrollment_id))


@enrollments_bp.post("/<enrollment_id>/claim")
@validate_request
def claim(enrollment_id: str, data: ClaimRequest):
    """Complete the flow: trade the claim token for the API key, once
    (RFC-018 §6 step 5).

    Returns:
        200: {api_key, key_id, provider_name, capabilities, scope_grants}
             — single-show; the row locks to 'claimed'
        403: Invalid claim token
        404: Unknown enrollment
        409: Already claimed / rejected / not yet approved
        410: Expired (approval past its claim TTL, or the row expired)
    """
    try:
        result = enrollments_service.claim_enrollment(enrollment_id, data.claim_token)
    except EnrollmentGone as error:
        return _gone_response(error)
    return jsonify(result), 200


# ============================================================================
# Operator side (JWT — review is the trust act, R2)
# ============================================================================


@enrollments_bp.get("")
def list_enrollments():
    """Pending review queue, newest first, with review-card context
    (source_ip, device_fingerprint, requested set). JWT-gated.

    Returns:
        200: {enrollments: [...], count: n}
        401: Not an operator session
    """
    _authenticate_jwt()
    pending = enrollments_service.list_pending()
    return jsonify({"enrollments": pending, "count": len(pending)})


@enrollments_bp.post("/<enrollment_id>/approve")
@validate_request
def approve(enrollment_id: str, data: ApproveRequest):
    """Approve (optionally shrinking) the request — atomically mints the
    provider row and the API key (RFC-018 §6 steps 3-4). JWT-gated.

    Omitted body fields keep the requested values (v1 console sends {}
    = approve as-requested); scope_grants given REPLACES the set;
    provider_name overrides the minted name. The response carries the
    updated manifest only — the app already holds its claim token from
    intake; the operator never handles credential material.

    Returns:
        200: {enrollment: {...}}
        400: Unknown scope references (row stays pending)
        401: Not an operator session
        409: Already decided, or minted name already registered (row
             stays pending)
        410: Pending request expired
    """
    payload = _authenticate_jwt()
    try:
        manifest = enrollments_service.approve_enrollment(
            enrollment_id, payload.sub, data
        )
    except EnrollmentGone as error:
        return _gone_response(error)
    return jsonify({"enrollment": manifest}), 200


@enrollments_bp.post("/<enrollment_id>/reject")
def reject(enrollment_id: str):
    """Reject the request — the row becomes a decision record (RFC-018
    §6). JWT-gated.

    Returns:
        200: {enrollment: {...}}
        401: Not an operator session
        409: Already decided
        410: Pending request expired
    """
    payload = _authenticate_jwt()
    try:
        manifest = enrollments_service.reject_enrollment(enrollment_id, payload.sub)
    except EnrollmentGone as error:
        return _gone_response(error)
    return jsonify({"enrollment": manifest}), 200
