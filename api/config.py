"""Configuration management for MemoGarden API.

Extends system.config.Settings with API-specific configuration following RFC 004.
All configuration is loaded from TOML files (no more .env files).

Configuration sections (RFC 004):
- [runtime]: Resource profile and runtime parameters
- [paths]: Path overrides (data_dir, config_dir, log_dir)
- [network]: Bind address and port
- [security]: Encryption and authentication settings
- [api]: API-specific settings (prefix, CORS)

Environment Variables (RFC 004):
- MEMOGARDEN_VERB: Deployment verb (serve/run/deploy)
- MEMOGARDEN_CONFIG: Explicit config file path override
"""

import os
import re
import socket
from pathlib import Path
from typing import Optional

from utils.config import Settings, get_config_path


def _get_default_verb() -> str:
    """Get default verb from MEMOGARDEN_VERB environment variable.

    RFC 004: Verb-based deployment configuration.
    - Default to "run" for local development
    - Use "serve" for production system daemon
    - Use "deploy" for container environments

    Returns:
        Verb string (serve, run, or deploy)
    """
    return os.environ.get("MEMOGARDEN_VERB", "run")


def _get_config_path() -> Optional[Path]:
    """Get config path from MEMOGARDEN_CONFIG environment variable.

    RFC 004: --config flag override via environment variable.

    Returns:
        Path to config file if set, None otherwise
    """
    config_path = os.environ.get("MEMOGARDEN_CONFIG")
    return Path(config_path) if config_path else None


def get_configured_binds() -> list:
    """The server's configured gunicorn binds as "host:port" strings.

    RFC-007 §3.2 health posture (amendment A8, offline-first Phase-1):
    GET /-/health advertises these so clients know where the instance
    listens. This mirrors gunicorn.conf.py's ``bind`` parsing EXACTLY —
    same env vars, same precedence, same mechanics — so what /-/health
    reports agrees with what gunicorn actually bound in production
    (the api worker inherits the same environment):

    1. ``MEMOGARDEN_BINDS`` when set: comma-separated list, whitespace
       stripped, empty segments dropped.
    2. else ``MEMOGARDEN_BIND``: the single-address fallback.
    3. else the single default ``127.0.0.1:5000``.

    Read at CALL time (same style as _get_default_verb above), not
    baked into the settings singleton at import: the env the server
    processes share is the value, and tests can monkeypatch it. Note
    the set-but-empty edge mirrors gunicorn verbatim:
    ``MEMOGARDEN_BINDS=""`` yields ``[]`` (gunicorn would bind nothing).
    """
    raw = os.environ.get(
        "MEMOGARDEN_BINDS", os.environ.get("MEMOGARDEN_BIND", "127.0.0.1:5000")
    )
    return [a.strip() for a in raw.split(",") if a.strip()]


class APISettings(Settings):
    """Application settings loaded from TOML config (RFC 004).

    Extends the system package configuration with API-specific settings.

    Configuration Resolution:
    1. Load from TOML config file (based on verb: serve/run/deploy)
    2. Apply resource profile defaults
    3. Apply [api] section settings
    4. Fall back to built-in defaults

    Example config.toml:
        [runtime]
        resource_profile = "standard"

        [network]
        bind_address = "127.0.0.1"
        bind_port = 8080

        [api]
        cors_origins = ["http://localhost:3000"]

        [security]
        jwt_secret_key = "change-me"
        jwt_expiry_days = 30
        bypass_localhost_check = false
        bcrypt_work_factor = 12
    """

    def __init__(
        self,
        database_path: Optional[str] = None,
        default_currency: str = "SGD",
        config_path: Optional[Path] = None,
        verb: str = "run",
    ):
        """Initialize API settings.

        Args:
            database_path: Path to Core database file. Resolution happens
                HERE at settings load, in order: explicit ctor argument >
                DATABASE_PATH env > get_db_path('core') runtime context >
                None (fail-soft). The ctor argument beating env is the
                field's documented backward-compat contract ("if provided,
                it is used directly") — a deliberate exception to RFC-004's
                generic env-highest rule, because this field is not
                TOML-backed. ":memory:" (tests) keeps winning via the
                conftest DATABASE_PATH env lane.
            default_currency: Default currency code (e.g., "SGD", "USD")
            config_path: Optional explicit path to config.toml
            verb: Deployment verb (serve, run, deploy) for config resolution
        """
        if database_path is None:
            # RFC-004 env lane: the conftest test lane (DATABASE_PATH=
            # ":memory:") and the seed script both speak this variable;
            # empty string counts as unset.
            database_path = os.environ.get("DATABASE_PATH") or None
        if database_path is None:
            # Runtime context (RFC-004 INV-PKG-001): MEMOGARDEN_CORE_DB >
            # MEMOGARDEN_DATA_DIR/core.db > ./core.db. Resolving at config
            # LOAD is the durable fix for the 2026-12-29 instance_id churn:
            # the field used to stay None under the deployment config and
            # every custody consumer re-resolved ad hoc (hotfix 8eeec2e).
            # Fail-soft (hotfix parity): leave None on resolution failure —
            # custody consumers keep their ephemeral/fallback branches.
            try:
                from system.host.environment import get_db_path

                database_path = str(get_db_path("core"))
            except (OSError, ValueError):
                database_path = None
        super().__init__(database_path, default_currency, config_path, verb)

        # Apply API-specific settings from TOML config
        self._apply_api_config()

    def _apply_api_config(self):
        """Apply API-specific configuration from TOML [api] section."""
        api_config = self._config.get("api", {})

        # API configuration
        self.api_v1_prefix = api_config.get("api_v1_prefix", "/api/v1")
        self.cors_origins = api_config.get(
            "cors_origins",
            ["http://localhost:3000"]
        )

        # Upload/body caps (artifact_write lane — phone photos, Terrarium
        # Android downloads): Flask's MAX_CONTENT_LENGTH guards every
        # request body (413 over); the artifact upload endpoint enforces
        # the smaller per-file cap explicitly.
        self.max_upload_bytes = api_config.get("max_upload_bytes", 26_214_400)  # 25 MiB
        self.max_content_length = api_config.get(
            "max_content_length", 33_554_432
        )  # 32 MiB

        # App enrollment (RFC-018): the public intake's abuse posture is
        # queue hygiene — a bounded pending TTL, a bounded approved-unclaimed
        # (claim) TTL, a depth-bounded pending queue, and a per-source-IP
        # intake rate limit. Overflow fails closed (429), expired rows go
        # terminal ('expired') via the startup sweep + lazy checks.
        self.enrollment_pending_ttl_minutes = api_config.get(
            "enrollment_pending_ttl_minutes", 60
        )
        self.enrollment_claim_ttl_minutes = api_config.get(
            "enrollment_claim_ttl_minutes", 60
        )
        self.enrollment_max_pending = api_config.get(
            "enrollment_max_pending", 10
        )
        self.enrollment_rate_limit_per_hour = api_config.get(
            "enrollment_rate_limit_per_hour", 20
        )

        # Drain defer accounting (memogarden#35): the number of
        # CONSECUTIVE flushes on which the same record (same app_id +
        # internal_uuid + payload hash) may defer on a never-draining
        # relation target before drain returns a terminal `rejected`
        # ("relation target never drained after repeated flushes:
        # <target>") — which rides the client's existing dead-letter
        # chip + auto-discard machinery instead of retrying forever as
        # an invisible `sent` record. Default 10: a legit cross-batch
        # defer resolves within 1-2 ticks, so 10 consecutive flushes is
        # a >=10x margin. False-reject posture: a record is only
        # rejected when the SERVER saw the identical payload defer 10
        # consecutive flushes — an offline device never reaches the
        # server, so it never accrues counts. Env override wins over
        # TOML; a non-integer (or <1) value fails fast here at settings
        # load rather than 500ing per drain later.
        raw_threshold = os.environ.get(
            "MEMOGARDEN_DRAIN_DEFER_REJECT_THRESHOLD",
            api_config.get("drain_defer_reject_threshold", 10),
        )
        try:
            drain_defer_reject_threshold = int(raw_threshold)
        except (TypeError, ValueError):
            raise ValueError(
                "Invalid drain_defer_reject_threshold: "
                f"{raw_threshold!r} (expected an integer >= 1)"
            )
        if drain_defer_reject_threshold < 1:
            raise ValueError(
                "Invalid drain_defer_reject_threshold: "
                f"{drain_defer_reject_threshold} (expected an integer >= 1)"
            )
        self.drain_defer_reject_threshold = drain_defer_reject_threshold

        # JWT configuration (from [security] section for RFC 004 compliance)
        security_config = self._config.get("security", {})
        self.jwt_secret_key = security_config.get(
            "jwt_secret_key",
            "change-me-in-production-use-config-file"
        )
        self.jwt_expiry_days = security_config.get("jwt_expiry_days", 30)

        # Security configuration
        self.bypass_localhost_check = security_config.get("bypass_localhost_check", False)
        self.bcrypt_work_factor = security_config.get("bcrypt_work_factor", 12)

        # Client platform surface (client-platform spec §3.1/§8/§11; RFC-019
        # §11): the unified ":7400" origin that serves apps, auth, and
        # platform plumbing alongside the legacy listener. identity_mode is
        # the instance-level identity flag (spec §3.1/§3.2): "none" = local
        # password lane only (phase 1); "accounts.memogarden.net" selects the
        # self-hosted IdP lane (accepted + advertised via /-/health, IdP-
        # dependent endpoints arrive with the IdP phase). Env override wins
        # over TOML; an invalid value fails fast here at settings load rather
        # than 500ing per request later.
        platform_config = self._config.get("platform", {})
        identity_mode = os.environ.get(
            "MEMOGARDEN_IDENTITY_MODE",
            platform_config.get("identity_mode", "none"),
        )
        if identity_mode not in {"none", "accounts.memogarden.net"}:
            raise ValueError(
                f"Invalid identity_mode: {identity_mode!r} "
                "(expected 'none' or 'accounts.memogarden.net')"
            )
        self.identity_mode = identity_mode

        # IdP keystone (K1/K3, slice spec 2026-12-15): the instance's OIDC
        # client on the IdP. The client id is PUBLIC in OIDC (IdP spec §7.2:
        # public clients only, PKCE S256, no secret — the id alone
        # suffices). identity_redirect_uri is the redirect_uri the login
        # entry presents to the IdP (byte-for-byte pinned there — IdP spec
        # §9.2); when unset, the login entry derives it from the request
        # origin + /auth/callback (the client-platform §10.4 shape). The
        # IdP-token auth lane (K3) accepts tokens whose aud is in
        # identity_token_audiences — defaulting to [identity_client_id];
        # extend (TOML) when another client (e.g. the RFC 8628 device-flow
        # client) needs operator access. Everything below is REQUIRED only
        # when identity_mode selects the IdP: in "none" mode the keys are
        # simply absent, and a flip with an incomplete config fails fast
        # here at settings load (refuses to boot misconfigured rather than
        # 500ing every login later).
        self.identity_client_id = platform_config.get("identity_client_id")
        self.identity_redirect_uri = platform_config.get("identity_redirect_uri")
        identity_audiences = platform_config.get("identity_token_audiences")
        if identity_audiences is not None and not (
            isinstance(identity_audiences, list) and identity_audiences
        ):
            raise ValueError(
                "[platform] identity_token_audiences must be a non-empty "
                "list of client ids when set"
            )
        self.identity_token_audiences = list(identity_audiences or [])

        if identity_mode == "accounts.memogarden.net":
            if not self.identity_client_id:
                raise ValueError(
                    "[platform] identity_client_id is required when "
                    "identity_mode = 'accounts.memogarden.net'"
                )
            if self.identity_redirect_uri is not None and not (
                isinstance(self.identity_redirect_uri, str)
                and self.identity_redirect_uri.startswith("https://")
            ):
                raise ValueError(
                    "[platform] identity_redirect_uri must be an https URL "
                    "(IdP spec §9.2 pins redirect_uri byte-for-byte)"
                )
            if not self.identity_token_audiences:
                self.identity_token_audiences = [self.identity_client_id]

        # Platform listener port (spec §11.3: the memogarden listener binds
        # 127.0.0.1:7400 in webapp mode) and the extra public hostnames the
        # Host allowlist accepts when the instance is served over the tunnel.
        self.platform_port = int(platform_config.get("port", 7400))
        self.platform_hostnames = list(platform_config.get("hostnames", []))

        # Instance identity + TLS custody (satellite-handshake Phase 1;
        # server_identity_handshake_specification_v0_1 §3, satellite spec
        # §4): identity_dir holds the instance identity keypair (dir 0700,
        # key file 0600 — the HACM-deviation file custody), tls_dir holds
        # the internal CA (ca.key/ca.crt) whose leaves satellite approvals
        # chain to. Env override > TOML [platform] > the documented custody
        # defaults — the same precedence identity_mode uses above.
        self.identity_dir = os.environ.get(
            "MEMOGARDEN_IDENTITY_DIR",
            platform_config.get(
                "identity_dir",
                str(Path.home() / ".config" / "memogarden" / "identity"),
            ),
        )
        self.tls_dir = os.environ.get(
            "MEMOGARDEN_TLS_DIR",
            platform_config.get(
                "tls_dir",
                str(Path.home() / ".config" / "memogarden" / "tls"),
            ),
        )

        # Satellite-handshake validity windows (satellite spec §4/§5, both
        # provisional(2026-12-28) defaults): the attestation's 90-day
        # hygiene window, the capability's short 7-day lifetime (staleness
        # visible via the DEGRADED indicator), and the TLS leaf's validity
        # (the internal CA's ≈5 y leaf precedent). [api] section, plain
        # defaults.
        self.attestation_validity_days = int(
            api_config.get("attestation_validity_days", 90)
        )
        self.capability_validity_days = int(
            api_config.get("capability_validity_days", 7)
        )
        self.satellite_leaf_validity_days = int(
            api_config.get("satellite_leaf_validity_days", 1825)
        )

        # Instance display name (spec §8.2 /-/health advertisement).
        self.instance_name = platform_config.get(
            "instance_name", socket.gethostname()
        )

        # Apps hosting root (spec §4): each hosted app lives in its own
        # subdirectory under this root. Env override > TOML > <data_dir>/apps.
        # data_dir is only set when [paths] data_dir / MEMOGARDEN_DATA_DIR is
        # configured; fall back to the database's directory, and for an
        # in-memory database (tests) to a stable share dir that app hosting
        # never touches unless it actually runs.
        apps_dir = os.environ.get(
            "MEMOGARDEN_APPS_DIR", platform_config.get("apps_dir")
        )
        if apps_dir is None:
            data_dir = getattr(self, "data_dir", None)
            if data_dir is None:
                db_path = self.database_path
                if db_path and db_path != ":memory:":
                    data_dir = Path(db_path).parent
                else:
                    data_dir = Path.home() / ".local" / "share" / "memogarden"
            apps_dir = Path(data_dir) / "apps"
        self.apps_dir = str(apps_dir)

        # Per-app feature flags (slice 5.1c C4): the Core-era flip's webapp
        # half (client-platform spec §7.2, rulings 2026-12-14). The operator
        # flips an app by adding its slug under [apps.<slug>] with
        # `write_lane = true` in the platform config.toml; the flip is
        # advertised via GET /-/health (middleware/platform.instance_health)
        # and the webapp's write lane activates ONLY when advertised.
        # Absent slug / absent key / non-boolean value → write_lane = False
        # (the pre-flip viewer posture). The slug charset is the same gate
        # the drain handler enforces (handlers/drain.py ^[a-z][a-z0-9_-]{0,63}$)
        # because app_id doubles as the data.refs.<app_id> JSON-path segment —
        # an invalid slug fails fast here at settings load. One-way by
        # construction: no code path un-sets a flip; removal is a manual
        # operator action (documented, out of scope).
        apps_config = self._config.get("apps", {})
        if not isinstance(apps_config, dict):
            raise ValueError("[apps] must be a table of per-app sections")
        self.apps: dict = {}
        for slug, app_cfg in apps_config.items():
            if not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", slug):
                raise ValueError(
                    f"Invalid app slug under [apps]: {slug!r} "
                    "(must match ^[a-z][a-z0-9_-]{0,63}$)"
                )
            if app_cfg is None:
                app_cfg = {}
            if not isinstance(app_cfg, dict):
                raise ValueError(f"[apps.{slug}] must be a table")
            write_lane = app_cfg.get("write_lane", False)
            if not isinstance(write_lane, bool):
                raise ValueError(
                    f"[apps.{slug}] write_lane must be a boolean, "
                    f"got {write_lane!r}"
                )
            self.apps[slug] = {"write_lane": write_lane}


# Default settings instance
# Uses MEMOGARDEN_VERB env var if set (for RFC 004 compliance)
# Defaults to "run" for local development
# In production deployment, MEMOGARDEN_VERB should be "serve"
settings = APISettings(
    verb=_get_default_verb(),
    config_path=_get_config_path()
)
