# Recon — durable settings.database_path wiring (2026-12-29)

Problem of record: under the RFC-004 deployment config, `settings.database_path`
resolves to None in every environment (api singleton AND system singleton), so
durable-custody consumers keyed off it misbehaved until the hotfix `8eeec2e`
(instance_id churned per restart; identity key took its ephemeral branch).
The hotfix is live and STAYS; this lane wires the real path at CONFIG LOAD.

## The two settings singletons (both carry database_path=None always, today)

1. `utils.config.default_settings` — `memogarden-utils/utils/config/__init__.py:16`
   constructs `Settings()` bare. `base.Settings.__init__` stores the ctor arg
   as-is; `_apply_env_vars` has NO `DATABASE_PATH` lane; `_apply_toml_config`
   never touches `database_path`. Consumers: `system/core/__init__.py`
   (`from utils.config import default_settings as settings`).
2. `api.config.settings` — `api/config.py:387` constructs
   `APISettings(verb=…, config_path=…)`; ctor arg `database_path` defaults None
   and is never populated from env/TOML. Consumers: all api modules.

## Consumer map (settings.database_path / database_path)

| Location | Use | Status after fix |
|---|---|---|
| `api/config.py:119` (docstring), `:125` (super call), `:337-344` (apps_dir fallback) | contract comment; apps_dir falls back db.parent → share dir | resolution lands in this ctor |
| `api/main.py:146` | `app.config["DATABASE_PATH"] = settings.database_path` | NO readers anywhere (vestigial key); value becomes the resolved path — harmless |
| `api/instance_identity.py:312-332` | hotfix `effective_db_path()`: field if set else `get_db_path('core')` (except OSError/ValueError → None) | stays the consumer-facing seam; body unchanged; first branch wins post-fix |
| `api/middleware/platform.py:407-442` | `get_instance_id` marker custody via `effective_db_path`; `:memory:` → ephemeral | no code change (docstring touch) |
| `api/instance_identity.py:370-377` | `_load_or_mint_key`: `:memory:`/falsy → ephemeral key; else PEM 0600 under `settings.identity_dir` | no code change |
| `system/core/__init__.py:408-412, 608-612, 928-931` | ad-hoc `if settings.database_path is None: get_db_path('core')` in `_create_connection` / `init_db` / `init_system` | UNCHANGED — documented, tested contract (system repo untouched) |
| `system/core/seed.py:13` | `get_env("DATABASE_PATH", "data/core.db")` | the ONLY real DATABASE_PATH env reader; unaffected |
| `utils/config/base.py:131` | stores ctor arg | UNCHANGED (utils repo untouched) |

## Why the conftest `:memory:` lane is currently VESTIGIAL

`tests/conftest.py:27` sets `os.environ["DATABASE_PATH"] = ":memory:"` before
app imports, but NOTHING in the api/system singletons reads that env var.
Today's suite behavior is accidental:

- `effective_db_path()` → field None → `get_db_path('core')` → env unset →
  `Path("./core.db")` (CWD fallback, INV-PKG-002).
- `get_instance_id` marker branch additionally gates on `db_file.is_file()`
  (platform.py:426) — fresh worktrees have no ./core.db → ephemeral id by luck;
  the primary checkout has `core.db` (Nov 28) + `soil.db` (Nov 19) in its root
  from old runs → an in-repo suite run WOULD write `./instance_id` there.
- `_load_or_mint_key` has NO is_file gate → in-repo suite runs resolve
  `./core.db` ≠ ":memory:" → read (and, if absent, MINT) the REAL operator key
  at `~/.config/memogarden/identity/identity_key.pem`.

The fix makes the conftest lane REAL: the env var feeds `APISettings.__init__`,
so in the api suite the singleton carries ":memory:" and BOTH custody
consumers take their ephemeral branches deterministically.

## Prod facts (verified live 2026-12-29)

- `memogarden.service` (user unit): gunicorn from the PRIMARY checkout
  (`%h/memogarden/memogarden-api/.venv/bin/gunicorn --chdir %h/memogarden/memogarden-api api.main:app`);
  env `MEMOGARDEN_VERB=run`, `MEMOGARDEN_DATA_DIR=%h/.local/share/memogarden`,
  `MEMOGARDEN_BINDS=127.0.0.1:8600,127.0.0.1:7400`. NO `DATABASE_PATH`,
  NO `MEMOGARDEN_IDENTITY_DIR`/`TLS_DIR` (defaults apply). Drop-ins:
  only `memory-cap.conf` (no env).
- Marker `~/.local/share/memogarden/instance_id` = `d9c30013-7cf7-4697-9d8a-7467b5e6f9bd`
  (minted 12-29 00:46 by the hotfix deploy). PRESERVE.
- Key `~/.config/memogarden/identity/identity_key.pem` 0600 (minted 12-29 00:45). PRESERVE.
- Post-fix prod resolution: ctor → `get_db_path('core')` → `$DATA_DIR/core.db`
  → marker/key land exactly where the hotfix put them. Zero custody migration.

## Decision of record — resolve in `APISettings.__init__` (api/config.py)

Precedence chain: **explicit ctor arg > `DATABASE_PATH` env > runtime context
`get_db_path('core')` > None (fail-soft)**.

- NOT in `utils/config/base.py`: (a) cycle hazard — `default_settings` is
  constructed at utils module import (line 16); a lazy `system.host.environment`
  import inside that ctor breaks when utils.config is entered FROM the system
  package import chain (`system.core` imports `utils.config` mid-construction);
  (b) a `DATABASE_PATH` lane in `_apply_env_vars` breaks
  `tests/test_path_resolution.py::TestCorePathResolution` under the api conftest
  (`Settings(database_path=None)` would take ":memory:" from conftest env
  instead of the env-chain tmp pin — `test_core_uses_env_var_path` /
  `test_core_uses_data_dir_path` go red).
- NOT an explicit step in `create_app`: `_apply_api_config` (called from the
  ctor) already reads `self.database_path` for the apps_dir fallback — ctor
  resolution makes that fallback do what its comment says ("fall back to the
  database's directory").
- Cycle-safety of the chosen point: api.config imports utils.config at module
  top (fully loaded before the ctor runs) and system NEVER imports api; the
  `system.host.environment` import inside the ctor is lazy (house style,
  mirrors `effective_db_path`).
- ctor-arg-beats-env is the field's documented backward-compat contract
  ("if provided, it is used directly") — a deliberate exception to RFC-004's
  generic env-highest rule, because `database_path` is not a TOML-backed field
  and explicit constructions are test-driven.

## Side effects audited

- `apps_dir` (config.py:337-344): prod `None → ~/.local/share/memogarden` vs
  post-fix `$DATA_DIR/core.db` parent — IDENTICAL in prod ($DATA_DIR IS
  ~/.local/share/memogarden, unit-verified). Suite: ":memory:" → same share-dir
  branch. Only bare dev without env changes (./apps instead of share dir) —
  matches the documented intent.
- Subprocess regressions (`test_platform_surface.py:117-178`): strip
  DATABASE_PATH, pin `MEMOGARDEN_DATA_DIR=tmp` → ctor resolves tmp/core.db →
  green unchanged.
- `test_greenfield_boot.py:44` patches `default_settings` (stays None
  regardless) — unaffected.
- `test_platform_health_apps.py` constructs `APISettings(database_path=":memory:", config_path=…)` —
  ctor arg wins over conftest env (also ":memory:") — unaffected.
