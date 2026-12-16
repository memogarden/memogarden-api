"""Flask application entry point."""

import logging
import os
from logging.handlers import RotatingFileHandler
from pathlib import Path

from flask import Flask, jsonify
from flask_cors import CORS

from system import (
    SystemStatus,
    TransactionCoordinator,
    init_system,
)
from system.exceptions import (
    AuthenticationError,
    ConflictError,
    LockConflictError,
    MemoGardenError,
    PermissionDenied,
    ResourceNotFound,
    ServiceUnavailable,
    ValidationError,
)
from .config import _get_default_verb


def _setup_logging():
    """Configure logging with file and console handlers.

    Log file location (checked in order):
    1. MEMOGARDEN_LOG_FILE environment variable
    2. memogarden-api/logs/memogarden.log (default)

    Uses rotating file handler:
    - Max 10MB per file
    - Keeps 5 backup files (memogarden.log.1, .2, etc.)
    """
    # Get log file path from env var or use default
    log_file = os.environ.get("MEMOGARDEN_LOG_FILE")
    if not log_file:
        # Default: logs directory next to this file
        log_dir = Path(__file__).parent.parent / "logs"
        log_dir.mkdir(exist_ok=True)
        log_file = log_dir / "memogarden.log"

    log_format = "%(asctime)s - %(name)s - %(levelname)s - %(message)s"

    # Configure root logger
    root_logger = logging.getLogger()
    root_logger.setLevel(logging.INFO)

    # Clear any existing handlers
    root_logger.handlers.clear()

    # Console handler (stderr) - for terminal visibility
    console = logging.StreamHandler()
    console.setLevel(logging.INFO)
    console.setFormatter(logging.Formatter(log_format))
    root_logger.addHandler(console)

    # File handler with rotation - for persistent logs
    file_handler = RotatingFileHandler(
        log_file,
        maxBytes=10 * 1024 * 1024,  # 10MB
        backupCount=5,
    )
    file_handler.setLevel(logging.INFO)
    file_handler.setFormatter(logging.Formatter(log_format))
    root_logger.addHandler(file_handler)

    return logging.getLogger(__name__)


logger = _setup_logging()


# Database initialization (runs once on app startup)
def initialize_database():
    """Initialize database on app startup.

    This function performs greenfield database initialization:
    1. Creates databases if they don't exist (RFC-004 path resolution)
    2. Initializes schemas (applies migrations)
    3. Runs consistency checks (RFC-008)
    4. Checks for admin user existence

    The system is always-available - startup succeeds even if databases
    are missing (they will be created automatically).

    Raises:
        Exception: If database initialization fails (prevents app startup)
    """
    try:
        # Initialize both databases via System public API
        system_info = init_system(verb=_get_default_verb())

        if not system_info['databases_existed']:
            logger.info("New databases created successfully")
            logger.info(f"Soil database: {system_info['soil_db_path']}")
            logger.info(f"Core database: {system_info['core_db_path']}")
        else:
            logger.info("Existing databases loaded")

        logger.info("Core database initialized")
        logger.info("Soil database initialized")

        # Log consistency check results
        system_status = system_info['status']
        if system_status.value == "normal":
            logger.info("Consistency checks passed")
        else:
            logger.warning(f"System status: {system_status.value}")
            logger.warning("   Consistency issues detected. Check /status endpoint for details.")

        # Check if admin user exists
        if not system_info['has_admin_user']:
            logger.warning(
                "No admin user exists. Visit http://localhost:5000/admin/register to setup"
            )

    except Exception as e:
        logger.error(f"Database initialization failed: {e}")
        raise


def create_app(test_config=None):
    """Create and configure Flask app.

    Args:
        test_config: Optional test configuration dict

    Returns:
        Configured Flask application
    """
    from .config import settings

    app = Flask(__name__)

    # Load config
    if test_config:
        app.config.update(test_config)
    else:
        app.config["JWT_SECRET_KEY"] = settings.jwt_secret_key
        app.config["DATABASE_PATH"] = settings.database_path

    # Request-body cap (Werkzeug 413 over): the artifact_write upload lane
    # is the first endpoint to carry big bodies; every route is guarded.
    app.config["MAX_CONTENT_LENGTH"] = settings.max_content_length

    # CORS configuration
    CORS(app, origins=settings.cors_origins, supports_credentials=True)

    # Initialize database with app context
    # Skip database initialization in test mode (tests handle their own schema setup)
    if not app.config.get("TESTING"):
        with app.app_context():
            initialize_database()

            # Provider runtime bookkeeping (RFC-004 §12.2): a server restart
            # interrupts any in-flight provider run; release the single-flight
            # lock so the next heartbeat can run the provider again.
            from .provider_registry import cleanup_orphaned_runs

            cleanup_orphaned_runs()

            # App enrollment hygiene (RFC-018 §10): pending requests past
            # their TTL and approved-unclaimed past the claim TTL expire
            # at startup — decision records, never orphaned live keys
            # (unclaimed approvals revoke their minted key here).
            from .enrollments import expire_stale_enrollments

            expire_stale_enrollments()

    # Register error handlers
    _register_error_handlers(app)

    # Register routes
    _register_routes(app)

    # Platform surface guards (client-platform spec §11): Host allowlist,
    # legacy /console redirect, reserved-path router, plus the session
    # renewal after_request hook. Platform requests only — the legacy
    # listener is untouched. Registered before the blueprints so the
    # guards run ahead of any blueprint-level before_request.
    from .middleware.platform import register_platform_middleware

    register_platform_middleware(app)

    # Register blueprints
    _register_blueprints(app)

    return app


def _register_error_handlers(app):
    """Register error handlers for the app."""

    @app.errorhandler(ResourceNotFound)
    def handle_not_found(error):
        """Handle ResourceNotFound exceptions."""
        response = {
            "error": {
                "type": "ResourceNotFound",
                "message": error.message
            }
        }
        if error.details:
            response["error"]["details"] = error.details
        return jsonify(response), 404

    @app.errorhandler(ValidationError)
    def handle_validation_error(error):
        """Handle ValidationError exceptions."""
        response = {
            "error": {
                "type": "ValidationError",
                "message": error.message
            }
        }
        if error.details:
            response["error"]["details"] = error.details
        return jsonify(response), 400

    @app.errorhandler(AuthenticationError)
    def handle_authentication_error(error):
        """Handle AuthenticationError exceptions."""
        response = {
            "error": {
                "type": "AuthenticationError",
                "message": error.message
            }
        }
        if error.details:
            response["error"]["details"] = error.details
        return jsonify(response), 401

    @app.errorhandler(LockConflictError)
    def handle_lock_conflict_error(error):
        """Handle lock conflicts (e.g. duplicate provider, run in flight) as 409.

        The envelope type is "ConflictError" so REST clients (mg_client) map
        it to their 409-conflict exception class.
        """
        response = {
            "error": {
                "type": "ConflictError",
                "message": error.message
            }
        }
        if error.details:
            response["error"]["details"] = error.details
        return jsonify(response), 409

    @app.errorhandler(ConflictError)
    def handle_conflict_error(error):
        """Handle ConflictError as 409 (same envelope as LockConflictError's).

        First raise sites: the review-terminal guards on
        mark-occurred/dismiss (api#57 — review stamps are terminal,
        RFC-014 amendment). Previously ConflictError fell through to the
        generic MemoGardenError 500 despite the artifact handler's
        comment claiming a 409; this gives the class its real mapping.
        """
        response = {
            "error": {
                "type": "ConflictError",
                "message": error.message
            }
        }
        if error.details:
            response["error"]["details"] = error.details
        return jsonify(response), 409

    @app.errorhandler(PermissionDenied)
    def handle_permission_denied(error):
        """Handle PermissionDenied exceptions (e.g. RFC-010 identity
        protection on the Semantic API) as 403."""
        response = {
            "error": {
                "type": "PermissionDenied",
                "message": error.message
            }
        }
        if error.details:
            response["error"]["details"] = error.details
        return jsonify(response), 403

    @app.errorhandler(ServiceUnavailable)
    def handle_service_unavailable(error):
        """Handle ServiceUnavailable as 503 + Retry-After (api#109).

        Transient soil write-lock contention (e.g. the @with_audit
        audit-fact write exhausting its bounded retry on
        `database is locked` during concurrent importer/drain bundles)
        is NOT a conflict — 409 would claim something is in conflict
        when nothing is — so it maps to 503, the canonical
        transient-contention status, with Retry-After telling
        idempotent-verb clients to retry after a short backoff.
        """
        response = {
            "error": {
                "type": "ServiceUnavailable",
                "message": error.message
            }
        }
        if error.details:
            response["error"]["details"] = error.details
        return jsonify(response), 503, {"Retry-After": "2"}

    @app.errorhandler(MemoGardenError)
    def handle_memo_garden_error(error):
        """Handle generic MemoGardenError exceptions."""
        response = {
            "error": {
                "type": error.__class__.__name__,
                "message": error.message
            }
        }
        if error.details:
            response["error"]["details"] = error.details
        return jsonify(response), 500

    @app.errorhandler(500)
    def handle_internal_error(error):
        """Handle internal server errors."""
        logger.error(f"Internal error: {error}")
        return jsonify({
            "error": {
                "type": "InternalServerError",
                "message": "An internal error occurred"
            }
        }), 500

    @app.errorhandler(413)
    def handle_payload_too_large(error):
        """Request body over MAX_CONTENT_LENGTH (artifact_write lane)."""
        return jsonify({
            "error": {
                "type": "PayloadTooLarge",
                "message": "request body exceeds the server limit",
            }
        }), 413


def _register_routes(app):
    """Register routes for the app."""

    @app.route("/health")
    def health():
        """Simple health check endpoint.

        Returns 200 if the server is running. For detailed status, use /status.
        """
        return jsonify({"status": "ok"})

    @app.route("/status")
    def status():
        """System status endpoint with database consistency checks.

        Returns:
            - status: System status (normal, inconsistent, read_only, safe_mode)
            - databases: Database connection status
            - consistency: Consistency check results (if issues found)

        See: RFC-008 v1.2 Transaction Semantics
        """
        # Skip init_system in test mode (tests use in-memory databases)
        if app.config.get("TESTING"):
            # Return simplified status for tests (databases are in-memory)
            return jsonify({
                "status": "ok",
                "databases": {
                    "soil": "connected",
                    "core": "connected",
                    "paths": {
                        "soil": ":memory:",
                        "core": ":memory:",
                    }
                },
                "consistency": {
                    "status": "normal"
                }
            })

        # Get database paths from system info
        system_info = init_system(verb=_get_default_verb())
        soil_db = system_info['soil_db_path']
        core_db = system_info['core_db_path']

        # Check if database files exist
        soil_exists = os.path.exists(soil_db)
        core_exists = os.path.exists(core_db)

        result = {
            "status": "ok",
            "databases": {
                "soil": "connected" if soil_exists else "missing",
                "core": "connected" if core_exists else "missing",
                "paths": {
                    "soil": soil_db,
                    "core": core_db,
                }
            }
        }

        # Get system status from consistency check
        system_status = system_info['status']
        result["consistency"] = {
            "status": system_status.value,
        }

        # Update overall status based on consistency check
        if system_status.value != "normal":
            result["status"] = system_status.value
            result["warning"] = "Consistency issues detected"

        return jsonify(result)


def _register_blueprints(app):
    """Register blueprints for the app."""
    from . import semantic
    from . import events
    from .middleware import api as auth_api
    from .middleware import console as console_ui
    from .middleware import ui as auth_ui
    from .v1 import api_v1_bp

    # Register API blueprints
    app.register_blueprint(api_v1_bp)

    # App enrollment endpoints (RFC-018): registered DIRECTLY, not nested
    # under api_v1_bp — its blueprint-level before_request authenticates
    # all of /api/v1/*, and the flow's intake/status/claim must be
    # reachable by an app with no credential yet. Review verbs
    # self-gate with _authenticate_jwt() at handler top.
    from .v1.enrollments import enrollments_bp

    app.register_blueprint(enrollments_bp)

    # Platform-surface enrollment twin (client-platform spec §10.3, phase
    # 2): the same service layer at /auth/enrollments — the served-
    # reserved identity lane (RFC-019 §11.1) — where the review verbs
    # accept the operator credential in any format (Bearer JWT or BFF
    # session cookie via the widened _authenticate_jwt). The legacy
    # /api/v1/enrollments blueprint above stays byte-identical
    # break-glass.
    from .platform_enrollments import platform_enrollments_bp

    app.register_blueprint(platform_enrollments_bp)

    # Auth API endpoints (JSON responses, top-level routes)
    app.register_blueprint(auth_api.auth_bp)

    # Auth UI pages (HTML responses, top-level routes)
    app.register_blueprint(auth_ui.auth_views_bp)

    # Operator Console pages (HTML shells, RFC-015 §4)
    app.register_blueprint(console_ui.console_bp)

    # Platform surface (client-platform spec §3.1): instance advertisement
    # (/-/health), robots/favicon routes. Guards (host allowlist,
    # reserved-path router) are registered in create_app via
    # register_platform_middleware.
    from .middleware.platform import platform_bp

    app.register_blueprint(platform_bp)

    # BFF web session (spec §11.4): password login → mg_app_session cookie.
    from .middleware.web_session import web_session_bp

    app.register_blueprint(web_session_bp)

    # IdP keystone (K1/K3, slice spec 2026-12-15): the IdP-mode login
    # entry (GET /auth/login → 302 to /authorize) and the OIDC callback
    # (GET /auth/callback → validate → mint the SAME session cookie).
    # Inert while identity_mode = "none" — the handlers gate on the mode
    # (routes 404/405 exactly as before this blueprint existed).
    from .middleware.idp import idp_bp

    app.register_blueprint(idp_bp)

    # Installed-app hosting (spec §4, §11.2): /apps/<slug>/ static surfaces.
    from .apps import apps_bp

    app.register_blueprint(apps_bp)

    # Billy reverse proxy (billy 5.2 webapp migration P1b, impl spec
    # notes/billy-impl-spec.md §WORK P1b): the platform-hosted billy
    # webapp reaches billy's backend (:7430) through this pass-through —
    # the artilab option-A served-prefix mechanism (commit ac67add)
    # adapted to a separate backend process. BFF cookie lane only;
    # exactly three routes (cmd/events/health), fail-closed otherwise.
    # Retires at the P4 cutover with /cmd itself.
    from .billy_proxy import billy_proxy_bp

    app.register_blueprint(billy_proxy_bp)

    # Semantic API (/mg endpoint)
    app.register_blueprint(semantic.semantic_bp)

    # Server-Sent Events (/mg/events endpoint)
    # Session 20A: SSE Infrastructure
    app.register_blueprint(events.events_bp)


# Legacy global app for backward compatibility (will be removed)
# This allows old `from api.main import app` pattern to work during transition
# DEPRECATED: Use create_app() instead
_app = None


def __getattr__(name):
    """Provide legacy global app for backward compatibility."""
    if name == "app":
        global _app
        if _app is None:
            _app = create_app()
        return _app
    raise AttributeError(f"module '{__name__}' has no attribute '{name}'")


if __name__ == "__main__":
    app = create_app()
    app.run(debug=True)
