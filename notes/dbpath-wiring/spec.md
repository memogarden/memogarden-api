# Spec — durable settings.database_path wiring (api) · branch `fix/dbpath-wiring`

You are implementing a small, fully-specified change in the memogarden-api
repo. Work ONLY inside the registered worktree
`/home/kureshii/.wt/api-dbpath-wiring` (branch `fix/dbpath-wiring`, base =
live hotfix `8eeec2e`). Design rationale: read
`notes/dbpath-wiring/recon.md` in the worktree — it is the decision of
record; do not re-litigate it.

## Shell discipline (HARD RULES — no hooks cover your shell)

- NO deletions of anything: no `rm`, no `git worktree remove`, no `git
  checkout -- <file>`, no `git restore`, no `git clean`. If a file needs
  correcting, EDIT it.
- NO kill/pkill at all.
- Use absolute paths; never `cd` outside the worktree; leave the shell in
  the worktree (all commands `cd /home/kureshii/.wt/api-dbpath-wiring && …`
  or use absolute paths).
- Commit ONLY inside this worktree. memogarden-api / memogarden-system /
  memogarden-utils are SEPARATE repos; you touch only memogarden-api.

## Environment pins (verified by the parent — trust these)

- Suite: `cd /home/kureshii/.wt/api-dbpath-wiring && ./run_tests.sh` — uses
  the PRIMARY checkout's venv with the worktree on sys.path (deliberate
  heal 2026-11-30). Agent-friendly summary: `./run_tests.sh --format=md
  --tb=no -q 2>&1 | tail -n 20`. Baseline: suite ≈1624 green at `8eeec2e`.
- The venv resolves `system`/`utils` via `.pth` files to the sibling source
  repos (untouched by this change); the `api` package resolves from the
  worktree.
- `tests/conftest.py` sets `os.environ["DATABASE_PATH"] = ":memory:"` before
  app imports — after this change that env var is READ by
  `APISettings.__init__` (the lane becomes real). Do not modify conftest.
- The two subprocess regressions
  (`tests/test_platform_surface.py::test_instance_id_persists_across_processes`,
  `::test_identity_key_persists_across_processes`) must stay green UNCHANGED.

## Change 1 — `api/config.py`, `APISettings.__init__`

Before the `super().__init__(database_path, …)` call, populate the arg when
not explicitly provided (ctor arg = None means "not provided"):

```python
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
```

Keep the lazy function-level import (house style, mirrors
`api/instance_identity.effective_db_path`).

Update the docstrings/comments of record:

- Ctor docstring `Args:` for `database_path`: resolution order is now
  **explicit ctor argument > DATABASE_PATH env > get_db_path('core') runtime
  context > None (fail-soft)**; note that the ctor argument beating env is
  the field's documented backward-compat contract ("if provided, it is used
  directly"), a deliberate exception to RFC-004's generic env-highest rule
  because this field is not TOML-backed.
- The `database_path` contract comment in the docstring ("If None, resolved
  via get_db_path('core') using environment variables") — reword to say the
  resolution happens HERE at settings load, with the chain above, and that
  ":memory:" (tests) keeps winning via the conftest env lane.

## Change 2 — `api/instance_identity.py`, `effective_db_path` docstring only

Body UNCHANGED. Amend the docstring: settings now carries the resolved path
from config load (api/config.py), so the first branch wins in every
deployed shape; the `get_db_path('core')` fallback remains as a defensive
seam for consumers and for resolution-failure parity with the hotfix.

## Change 3 — `api/middleware/platform.py`, `get_instance_id` docstring only

The docstring sentence "under the RFC-004 deployment config the db resolves
via system.host.environment, not settings.database_path" is stale post-fix.
Reword: the db path is resolved into `settings.database_path` at config
load (api/config.py); the marker stays next to the runtime db; ":memory:"
(tests) keeps the ephemeral branch.

## Change 4 — `tests/test_path_resolution.py`, new test class

Append `class TestAPISettingsDatabasePath:` with four tests (use
`monkeypatch` for ALL env changes; construct `APISettings` directly; import
`from api.config import APISettings, settings` and
`from api.instance_identity import effective_db_path`):

1. `test_resolves_via_runtime_context` — `monkeypatch.delenv("DATABASE_PATH",
   raising=False)` + `monkeypatch.setenv("MEMOGARDEN_DATA_DIR", str(tmp_path))`;
   `APISettings().database_path == str(tmp_path / "core.db")`.
2. `test_env_lane_wins_over_resolution` — `monkeypatch.setenv("DATABASE_PATH",
   "/custom/test-db.sqlite")` (and delenv MEMOGARDEN_DATA_DIR +
   MEMOGARDEN_CORE_DB); `APISettings().database_path ==
   "/custom/test-db.sqlite"`.
3. `test_explicit_arg_beats_env` — `monkeypatch.setenv("DATABASE_PATH",
   ":memory:")`; `APISettings(database_path="/explicit/db.sqlite").database_path
   == "/explicit/db.sqlite"`.
4. `test_conftest_lane_is_real` — no env mutation (the conftest already set
   DATABASE_PATH=":memory:"): the module singleton
   `settings.database_path == ":memory:"` AND `effective_db_path() ==
   ":memory:"` — this pins hermetic custody for the whole suite (the
   identity key / instance_id marker never touch real custody in tests).

Style notes: match the file's existing docstring style; no new imports
beyond what the class needs (`os` is already imported there; use
`monkeypatch`, `tmp_path` fixtures). Do NOT touch `TestGetDbPath` /
`TestCorePathResolution` / `TestSoilPathResolution`.

## Scope ban

Touch ONLY: `api/config.py`, `api/instance_identity.py` (docstring),
`api/middleware/platform.py` (docstring), `tests/test_path_resolution.py`
(new class). `notes/dbpath-wiring/recon.md` already exists — do not edit it.
NO deletions anywhere. No other files, no schema, no deps.

## Workflow

1. Read `notes/dbpath-wiring/recon.md` + the three source files and the test
   file at the current branch state.
2. Make the four changes.
3. Targeted first: `./run_tests.sh tests/test_path_resolution.py
   tests/test_platform_surface.py --format=md --tb=short -q` — all green.
4. Full gate: `./run_tests.sh --format=md --tb=no -q 2>&1 | tail -n 20` —
   expect ≈1628 passed, 0 failed.
5. `awt heartbeat --path /home/kureshii/.wt/api-dbpath-wiring`
6. Commit ON THE BRANCH (git add the four files; message: what + why,
   mentioning the 2026-12-29 churn find, the resolution chain, and that the
   conftest :memory: lane becomes real). Do NOT push (parent pushes after
   review). Do NOT merge.
7. Report back: diff summary (files + hunks), the targeted output, the full
   suite summary lines, and any deviation from this spec with its reason.
