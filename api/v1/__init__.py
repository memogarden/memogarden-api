"""API v1 endpoints for MemoGarden.

This module provides the ApiV1 blueprint that aggregates all v1 resources:
- Core: Transactions, Recurrences (mutable entities)
- Soil: Documents, Artifacts (immutable items, future)

The ApiV1 blueprint is registered in main.py and provides a central point
for applying security decorators and middleware to all v1 endpoints.

All API v1 endpoints require authentication via JWT token or API key.
"""

from flask import Blueprint

from ..middleware.decorators import _authenticate_request
from .core import recurrences, transactions
from .providers import providers_bp

# Create the ApiV1 blueprint
api_v1_bp = Blueprint("api_v1", __name__, url_prefix="/api/v1")


# ============================================================================
# Authentication Middleware (ApiV1-level)
# ============================================================================


@api_v1_bp.before_request
def authenticate():
    """
    Require authentication for all API v1 endpoints.

    This before_request handler runs before every endpoint in the ApiV1 blueprint,
    ensuring all API requests are authenticated via JWT token or API key.

    Delegates to the shared _authenticate_request() function to avoid
    code duplication with the @auth_required decorator.

    Raises:
        AuthenticationError: If no valid authentication provided
    """
    # Call shared authentication logic
    _authenticate_request()


# Register Core blueprints under ApiV1
# Note: each blueprint has url_prefix, so full paths will be /api/v1/transactions, /api/v1/recurrences
api_v1_bp.register_blueprint(transactions.transactions_bp)
api_v1_bp.register_blueprint(recurrences.recurrences_bp)

# Register the providers registry blueprint (RFC-004 §12.2)
api_v1_bp.register_blueprint(providers_bp)

# Register provider run reads (RFC-015 §3.2)
from .runs import runs_bp  # noqa: E402 (blueprint wiring)

api_v1_bp.register_blueprint(runs_bp)

# Register operator-only console reads (RFC-015 §3.3: triage, scopes overview)
from .operator import operator_bp  # noqa: E402 (blueprint wiring)

api_v1_bp.register_blueprint(operator_bp)

# Register artifact reads (statement-pipeline register v2 D9: listing,
# search, detail, source access — the document trial's exit interface)
from .artifacts import artifacts_bp  # noqa: E402 (blueprint wiring)

api_v1_bp.register_blueprint(artifacts_bp)

# Register document reads (the remediation loop's read half: the
# engine-generated Document facts behind artifacts — list/detail/payload)
from .documents import documents_bp  # noqa: E402 (blueprint wiring)

api_v1_bp.register_blueprint(documents_bp)

# Register derived-chain reads (statement register D8: the File →
# Document(s) → Artifact(s) lineage behind one member uuid)
from .chains import chains_bp  # noqa: E402 (blueprint wiring)

api_v1_bp.register_blueprint(chains_bp)

# Register calendar Event review actions (RFC-014 §6: mark-occurred)
from .events import calendar_events_bp  # noqa: E402 (blueprint wiring)

api_v1_bp.register_blueprint(calendar_events_bp)

# Register notification lifecycle actions (withdrawal: the attention
# object's terminal state — schemas/types/entities/notification.schema.json)
from .notifications import notifications_bp  # noqa: E402 (blueprint wiring)

api_v1_bp.register_blueprint(notifications_bp)

# Register trigger lifecycle verbs (Slice A N2 — the unified notification
# layer's participation surface: apps create/update/cancel triggers,
# memogarden-control evaluates them; memo §8/§11)
from .triggers import triggers_bp  # noqa: E402 (blueprint wiring)

api_v1_bp.register_blueprint(triggers_bp)

# Register reconciliation console reads (statement coverage + row link
# state; the writes stay on the /mg reconciliation verbs)
from .reconciliation import reconciliation_bp  # noqa: E402 (blueprint wiring)

api_v1_bp.register_blueprint(reconciliation_bp)

__all__ = ["api_v1_bp"]
