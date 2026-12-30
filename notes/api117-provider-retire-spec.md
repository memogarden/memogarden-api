# api#117 — provider retire lane (implementation spec)

Decision of record for memogarden/memogarden-api#117. Implementation rides
branch `feat/provider-retire` in worktree
`/home/kureshii/memogarden/memogarden-api-wt-provider-retire`.

## Task

The provider registry has no delete path — a name blocks re-registration
forever (enrollment intake 409s on `get_provider(name)` succeeding,
`api/enrollments.py` ~line 389; disabled rows block too). Implement the
unregister/retire lane: api route + console button. Retiring revokes the
provider's enrollment-minted API keys (no orphan no-expiry keys) and frees
the name.

## Ruled semantics (decision of record — do not re-litigate)

1. **Hard delete, not tombstone.** No DDL change anywhere. Precedent: the
   2026-12-30 satellite retirement was performed by hand exactly this way
   (providers row DELETE + enrolled key revoked; finding F5 in
   `notes/offline-first-review/phase2/phase2-smoke-20261230.md` on root-repo
   branch `feat/satellite-phase2-docs`).
2. **Cascade:** DELETE the providers row + DELETE its provider_accounts rows
   (subordinate registry rows; HACM credentials accounts reference are
   operator-managed and stay untouched — `remove_account` precedent in
   `api/provider_registry.py`). Revoke (set `revoked_at`, never delete) every
   api_keys row minted by the provider's enrollments, found via
   `SELECT DISTINCT api_key_id FROM enrollments WHERE provider_name = ? AND
   api_key_id IS NOT NULL`. Only touch rows where `revoked_at IS NULL`.
3. **Refuse while a run is in flight:** a provider_runs row with
   status='running' exists for the name → LockConflictError (409). Do the
   running-row check + all writes in ONE txn under `_RUNS_LOCK` +
   `core.write_txn()` (the serialization `claim_run` uses).
4. **Auth:** operator-only — `_authenticate_jwt()` called first in the route
   handler (API keys never accepted; same gate as POST "" registration).
5. **Response** 200 JSON: `{"retired": <name>, "accounts_removed": <n>,
   "keys_revoked": [{"id", "name"}, ...]}`.
6. **Audit trail = preserved rows + one logger.warning line** (name, accounts
   removed, keys revoked). Do NOT mint Action facts — registry-plane verbs
   log only; write_verb_audit is a semantic-plane convention.
7. Pending enrollments for the name are left alone (inert; TTL expiry;
   operator can reject from the console).
8. Client SDK (mg_client) and CLI parity are OUT of scope (follow-up).

## Deliverables

1. **Registry function** `retire_provider(name: str) -> dict` in
   `api/provider_registry.py` — module conventions: parameterized raw SQL,
   `with get_core() as core, core.write_txn():`, ResourceNotFound for unknown
   name, LockConflictError for the running-row case, `utils.isodatetime` for
   the revoked_at stamp. One txn: running-row check, key revocation, account
   deletes, provider-row delete. Docstring in module style carrying the ruled
   semantics above.
2. **Route** `DELETE /api/v1/providers/<name>` in `api/v1/providers.py` —
   `@providers_bp.delete("/<name>")`, `_authenticate_jwt()` called first,
   returns the registry dict. Docstring mirroring register_provider's
   (retiring ingestion code + its keys is a trust act, RFC-015 §2.1 #6 /
   RFC-010 D1).
3. **Console button** in `api/templates/console_providers.html` — a "retire"
   button in the registry table's Actions cell (the run/disable cell,
   ~line 66-69). `onclick="retireProvider('${esc(p.name)}')"`; styled like
   the existing buttons with a red accent (template's Tailwind idiom). JS:
   `confirm()` dialog FIRST (house precedent: console_identity.html ~line 207
   "Revoke key … This cannot be undone.") — wording must say the registry row
   + account bindings are removed, enrollment-minted keys revoked, run
   history + enrollment records kept, cannot be undone. On success reload
   `loadProviders()` + `loadAccounts()`; on failure `showError(...)` (mirror
   `toggleProvider`). Use the shared `api()` helper with `{ method:
   'DELETE' }`.
4. **Tests** in `tests/test_providers.py` (new class mirroring the file's
   fixtures: `auth_headers`, `auth_headers_apikey`, `dummy_module`):
   - retire requires JWT: no auth → 401; API-key auth → rejected (mirror
     `test_register_requires_jwt` ~line 102).
   - retire removes the providers row + its provider_accounts rows, sets
     revoked_at on enrollment-minted keys, response shape correct;
     `get_provider` then 404s (this IS enrollment intake's free-name oracle,
     `api/enrollments.py` ~line 389); re-registering the same name succeeds.
   - unknown name → 404.
   - status='running' provider_runs row → 409; once not running → succeeds.
   - Mint key/enrollment fixtures as direct infra-row inserts (house style —
     run-tagging tests ~line 683 insert rows directly; api_keys insert shape
     from the mint block in `api/enrollments.py` ~lines 910-950).
5. **Intake test** in `tests/test_enrollment_flow.py`: after retiring a
   registered provider, enrollment intake for the same name succeeds (no
   409) — mirror that file's existing intake setup.

## Constraints

- NO new dependencies, NO pip/poetry install, NO schema/DDL changes, NO ORM,
  NO direct datetime/uuid4 imports (module idioms: utils.isodatetime; the
  registry's existing uuid use).
- Tests via the worktree's own `run_tests.sh` (worktree mode uses the primary
  checkout's venv automatically — do NOT poetry install): first the pre-change
  baseline (full suite, `--tb=no -q`), then touched-file runs, then full suite.
  Success = no NEW failures vs baseline.
- Do not modify anything outside this worktree. No git push. No service
  restarts. No network calls.

## Shell discipline (MANDATORY — config hooks do not run in subagents)

- Run kill/pkill only as their OWN invocation — nothing after them in the
  same command. Kill by explicit pid captured in a prior command. Verify
  kills in a separate follow-up.
- `git add` with EXPLICIT paths only — never `add -A` / `add .`.
- NO deletions of any file or directory (no rm, no rm -rf, no git clean) —
  cleanup is the parent's job.
- Never read a piped command's success off the pipe; check PIPESTATUS when a
  pipeline's exit code matters.
- Absolute literal paths everywhere.

## Commits & report

- The parent has committed this spec file; leave it untouched.
- Commit the implementation in focused commits with EXPLICIT paths:
  registry+route+template, then tests. Messages reference api#117.
- Report back: files touched, commit hashes, test results (touched files +
  full suite vs baseline), any deviations from this spec (deviations beyond
  the spec get reviewed by diff, never silent).