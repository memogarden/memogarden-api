"""Platform-surface enrollment endpoints (client-platform spec §10.3,
phase 2): the /auth/enrollments twin of the RFC-018 verbs.

Path note: /auth is the served-reserved identity lane (RFC-019 §11.1 —
the platform router passes it through to Flask routing). The client-
platform spec's drafted /api/v1/apps/* spellings are adjusted here per
its own P11 ("adjust freely at implementation before first bake") — they
conflict with RFC-019 §11.1's defensive reservation of /api, and the
registry wins. The legacy /api/v1/enrollments blueprint stays
byte-identical break-glass (RFC-018 §11 + the landed Android provider
app's wire compat).

Same service layer (api.enrollments), same rate limiter, same envelopes:
the module imports the route-layer response helpers from
api/v1/enrollments.py and mirrors its verb bodies one-for-one. The two
differences are the URL prefix and the review verbs' credential: the
spec's §10.3 operator credential in this mode is the password-derived
JWT *or* the BFF session cookie, so review rides the widened
_authenticate_jwt() — Bearer JWT as today, or the mg_app_session cookie
(+ CSRF on unsafe methods) when the request is on the platform surface.
"""

import logging

from flask import Blueprint, jsonify, request

from . import enrollments as enrollments_service
from .enrollments import (
    EnrollmentGone,
    EnrollmentQueueFull,
    EnrollmentRateLimited,
    enforce_rate_limit,
)
from .middleware.decorators import _authenticate_jwt
from .schemas.enrollment import ApproveRequest, ClaimRequest, EnrollRequest
from .validation import validate_request
from .v1.enrollments import (
    gone_response,
    queue_full_response,
    rate_limited_response,
)

logger = logging.getLogger(__name__)

platform_enrollments_bp = Blueprint(
    "platform_enrollments", __name__, url_prefix="/auth/enrollments"
)


# ============================================================================
# App side (public — the app has no credential yet; that is the premise)
# ============================================================================


@platform_enrollments_bp.post("")
@validate_request
def enroll(data: EnrollRequest):
    """Intake: submit a linking request (RFC-018 §6 steps 1-2; client-
    platform spec §10.2 client_app class rides target_class).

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
        return rate_limited_response(error)
    try:
        manifest = enrollments_service.create_enrollment(data, request.remote_addr)
    except EnrollmentQueueFull as error:
        return queue_full_response(error)
    return jsonify(manifest), 201


@platform_enrollments_bp.get("/<enrollment_id>")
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


@platform_enrollments_bp.post("/<enrollment_id>/claim")
@validate_request
def claim(enrollment_id: str, data: ClaimRequest):
    """Complete the flow: trade the claim token for the API key, once
    (RFC-018 §6 step 5). Single-show completion applies in both classes.

    Returns:
        200: {api_key, key_id, provider_name, capabilities, scope_grants,
              agent_id?} — agent_id only for client_app mints
        403: Invalid claim token
        404: Unknown enrollment
        409: Already claimed / rejected / not yet approved
        410: Expired (approval past its claim TTL, or the row expired)
    """
    try:
        result = enrollments_service.claim_enrollment(enrollment_id, data.claim_token)
    except EnrollmentGone as error:
        return gone_response(error)
    return jsonify(result), 200


# ============================================================================
# Operator side (spec §10.3: operator credential = password-derived JWT
# OR the BFF session cookie on this platform surface)
# ============================================================================


@platform_enrollments_bp.get("")
def list_enrollments():
    """Pending review queue, newest first, with review-card context
    (source_ip, device_fingerprint, requested set, target_class).
    Operator-gated (JWT or BFF session cookie).

    Returns:
        200: {enrollments: [...], count: n}
        401: Not an operator session
    """
    _authenticate_jwt()
    pending = enrollments_service.list_pending()
    return jsonify({"enrollments": pending, "count": len(pending)})


@platform_enrollments_bp.post("/<enrollment_id>/approve")
@validate_request
def approve(enrollment_id: str, data: ApproveRequest):
    """Approve (optionally shrinking) the request — atomically mints the
    credential set for the row's class (RFC-018 §6 steps 3-4; client-
    platform spec §10.5: provider row + key, or Agent + capability-scoped
    key). Operator-gated (JWT or BFF session cookie + CSRF).

    Omitted body fields keep the requested values (the console sends {}
    = approve as-requested); scope_grants given REPLACES the set;
    provider_name overrides the minted name. The response carries the
    updated manifest only — the app already holds its claim token from
    intake; the operator never handles credential material.

    Returns:
        200: {enrollment: {...}}
        400: Unknown scope references, or class-inconsistent approval
             (row stays pending)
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
        return gone_response(error)
    return jsonify({"enrollment": manifest}), 200


@platform_enrollments_bp.post("/<enrollment_id>/reject")
def reject(enrollment_id: str):
    """Reject the request — the row becomes a decision record (RFC-018
    §6). Operator-gated (JWT or BFF session cookie + CSRF).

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
        return gone_response(error)
    return jsonify({"enrollment": manifest}), 200
