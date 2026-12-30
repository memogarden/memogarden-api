# api#118 lane spec — cascade sibling/member sweep deltas

Lane: api worktree `memogarden-api-wt-cascade-deltas`, branch
`feat/cascade-sweep-deltas` (cut at main `ed1c324`). Issue:
memogarden/memogarden-api#118 (G3 residue after W2 / spec B).

## Problem

`handle_edit` (api/handlers/core.py:293) emits ONE EntityDelta for the
PRIMARY entity only (W2, api `4fc818b`). Its two cascade sweeps mutate
OTHER entities with no delta:

- Series sibling sweep (default-on: `cascade_series` + scopes touched +
  series key): core.py:488-505, write at :505.
- Calendar member backfill (opt-in `cascade_members`, Calendar target):
  core.py:517-530, write at :530.

`core.entity.update_data` (system/core/entity.py:281-307) updates data +
updated_at and bumps hash/version UNCONDITIONALLY — even when new data
equals old. Today every sweep call churns every swept entity's hash
chain with no delta record, so the delta stream cannot reconstruct
entity history (the same stale-chain exposure `conversation.fold()` had
before W2). The comment at core.py:513-515 ("update_data still runs,
but produces no changed-fields delta") is FALSE under W2's own finding
of record: the write produces an unrecorded hash transition.

## Ruled semantics (of record; W2-consistent)

1. TRUE no-op members: a swept entity whose scope SET already equals
   the destination is NOT written at all — no `update_data` call, no
   hash churn, no delta. Predicate: `set(old_scopes) != set(new_scopes)`
   (set semantics, matching the existing symmetric-difference grant
   gate; list order is not semantic).
2. Changed members: ONE EntityDelta per swept entity, minted INSIDE the
   existing handle_edit txn wrap (`with get_soil() as soil,
   soil.write_txn(), core.write_txn():` — core.py:331) so rollback
   covers the deltas too.
3. Delta shape mirrors the primary mint (core.py:450-474) EXACTLY:
   data `{entity_uuid: add_core_prefix(uuid), entity_id: plain uuid,
   entity_type, commit: post-write hash, parent: pre-write hash,
   ops: {changed: {scopes: {from: old list, to: new list}}}}`;
   metadata `{"source": "semantic_api", "lane": "entity_edit"}` (issue:
   "same lane stamps"); `integrity_hash=None` (create_fact computes),
   `fidelity="full"`, `uuid=generate_soil_uuid()`,
   `realized_at/canonical_at=isodatetime.now()`.
4. The PRIMARY-entity path is behavior-identical to today (its delta,
   its no-op skip, its response shape). This lane adds cascade deltas
   only.
5. api-only lane: NO system-repo change. `commit` comes from
   `core.entity.get_current_hash(uuid)` read AFTER the member write.

## Changes (api repo only)

1. api/series.py `series_members` (:43-73): add `hash` to the SELECT
   list and to the docstring's returned-columns note (raw rows gain the
   pre-write chain hash — needed for the delta `parent` field). No
   other query change.
2. api/calendars.py `calendar_members` (:50-73): same `hash` SELECT +
   docstring change.
3. api/handlers/core.py series sweep (:488-505): diff first —
   `changed_scopes = set(old_labels) != set(new_scopes)`; skip the
   sibling ENTIRELY when unchanged (no gate, no write, no delta);
   otherwise keep the existing symmetric-difference grant gate, set
   `s_data["scopes"]`, call `update_data`, then mint the delta with
   `parent=sibling["hash"]`, `commit=get_current_hash(sibling uuid)`,
   `entity_type=row["type"]` (all members share the target's type by
   the WHERE clause).
4. api/handlers/core.py calendar sweep (:517-530): same restructure;
   `entity_type="Event"` (the query filters `type='Event'`).
5. Recommended: extract a module-local helper in core.py used by all
   THREE mints (primary + two sweeps), e.g.
   `_mint_entity_delta(soil, *, entity_id, entity_type, parent, commit,
   changed)` — behavior-preserving for the primary. Inline duplication
   is acceptable if preferred; either way the three Fact shapes must be
   identical modulo values.
6. Comment updates: correct the D8 comments (:507-516 and the series
   sweep's) to describe the true no-op skip + per-member deltas.

## Tests (api repo; baseline 1700/0 @ ed1c324, captured 2026-12-31 x2)

Extend tests/test_series_scope.py:
- Sweep with N changed siblings emits N deltas: the delta entity_id set
  matches the sibling uuids; ops.changed ==
  {"scopes": {"from": …, "to": …}}; source/lane stamps correct;
  parent == each sibling's pre-write hash; commit == post-write hash.
- An already-converged sibling (scopes already equal): NOT written
  (hash AND version unchanged) and no delta for it.
- Chain reconstruction over a swept series (mirror the
  test_delta_stream_reconstructs_hash_chain pattern,
  test_w2_delta_integrity.py:270): for each sibling the delta's
  (parent, commit) pair matches that entity's hash transition.
- cascade_series=false: no sibling deltas.
- Rollback (extend test_cascade_is_transactional): a mid-sweep failure
  leaves NO EntityDelta rows.

Extend tests/test_calendar_scoping.py: the same five behaviors for
member sweeps.

Existing cascade tests may assert member churn (updated_at/hash bumps
on converged members) — if so, UPDATE those assertions to the ruled
no-churn behavior and say so in the report. W2's
test_w2_delta_integrity.py must pass UNCHANGED.

Run: `./run_tests.sh` from the worktree root (api-only change; `system`
resolves from the primary checkout — correct here, do NOT prepend any
PYTHONPATH). Gate: 0 failures, no NEW failures vs baseline.

## Environment pins (implementation subagent)

- Worktree: /home/kureshii/memogarden/memogarden-api-wt-cascade-deltas
  (branch feat/cascade-sweep-deltas). Use `git -C <worktree>` or
  absolute paths for every repo command.
- Tests: `<worktree>/run_tests.sh`. NO pip installs; NO new
  dependencies (none are needed).
- NO deletions of any file, directory, or worktree. NO service
  restarts. NO pushes — the parent lands. Commits: explicit paths only
  (`git -C <wt> add <files>`), never `add -A`.
- Raw SQL only (no ORM); timestamps via `utils.isodatetime`; uuids via
  `utils.uid` (`generate_soil_uuid` for Fact uuids; `add_core_prefix`
  for delta entity_uuid).
- House style: match surrounding comment density; docstrings on
  changed functions.

## Acceptance

- Suite green (0 failures) with the new tests present.
- Files touched are ONLY: api/series.py, api/calendars.py,
  api/handlers/core.py, tests/test_series_scope.py,
  tests/test_calendar_scoping.py (+ this spec file).
- Report to parent: files changed with line counts; names of added
  tests; suite counts before/after; any existing test updated and why;
  file:line anchors of the new delta mints. The parent verifies claims
  by diff before landing.
