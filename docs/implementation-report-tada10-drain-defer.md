# tada#10 api half — drain defer for unmapped own-target amend/retire

**Status:** LANDED + DEPLOYED 2026-12-31. api main `882027a` (fix commit
`2e867fc` on `feat/drain-defer-unmapped`, pushed as a branch then merged).

## Problem

tada#10 (github.com/ngjunsiang/tada#10): a task captured and done-ed inside
one unflushed composer window drained `[pair, retire]` where the retire
addresses a minted-but-never-drained uid. The drain entity lane treated an
amend/retire without a mapping as a terminal reject on the theory that
"amend-before-create cannot happen in a correct SDK stream" — an assumption
the composer lane falsified live (2026-12-30 12:14 SGT): the create surfaced
~28s late, the retire was already a dead letter, and the conversion
half-applied (completed Event, task stuck live, re-done throwing
`effect_already_settled`).

## Change (api-only; no system/utils/client edits)

In `api/handlers/drain.py`'s entity lane, a **completely-unmapped**
own-target amend/retire — nothing live or superseded holds the address in
any form — now DEFERS with reason `"relation target not yet drained:
<address>"` (the shared `_DEFER_REASON_PREFIX`) instead of terminal
rejecting. The memogarden#35 defer-accounting ledger needs **zero code
changes**: `_defer_accounting` (called across both lanes from the response
funnel) keys on app_id + internal_uuid + payload hash, counts consecutive
defers, heals when the create lands on a later flush, and converts a
never-resolving defer to the terminal `rejected`
(`relation target never drained after repeated flushes: <target>`) at
`settings.drain_defer_reject_threshold` (config default 10).

- **Exists-but-foreign keeps the terminal reject.** The new unfiltered probe
  `_address_is_held` (error-path only; never on the mapped fast path)
  answers "does ANY entity — live or superseded, any drainable type, any
  source app — hold this address" (refs stamp first, then the importer
  natural key `source_id` iterated over `DRAINABLE_ENTITY_TYPES`). An
  address held by an entity the record can never touch (wrong type,
  another app's source, a superseded row) can never heal, so it rejects
  today rather than deferring into the ledger. Ambiguity (ValueError)
  counts as held.
- **Global-uuid misses defer too**, with the ledger threshold as the honest
  backstop: Core mints global uuids, so a client-named global uuid can
  never be minted by a later record — the defer burns the threshold and
  terminal-rejects, uniform with the ref-keyed lane.
- Creates never defer; the fact lane is untouched; the reject-site comment
  now documents the falsified assumption and the new semantics.

## Verification

| gate | result |
|---|---|
| drain tests (branch) | 165 passed |
| full suite (branch `feat/drain-defer-unmapped` @ `2e867fc`) | 1702 passed |
| full suite (merged main @ `882027a`, incl. api#117 provider-retire + api#118 cascade-sweep deltas landed concurrently — no drain.py overlap, verified) | 1715 passed |
| E2E over real HTTP (scratch instance, api worktree code) | 72/72 |

E2E scenarios (script: tada `scratch/e2e/drain-notes-carrier-e2e.py`,
report: tada `scratch/bugfix-session-2026-12-31/report-e2e.md`):

1. Happy path `[create,pair,retire]` one batch: create mapped; note half
   deferred one batch (known same-batch fact-pass behavior); retire resolved
   same batch via the in-batch overlay; re-flush heals the note via the
   retired-target fallback. No terminal rejects.
2. Legacy incident wire `[pair,retire]`: event mapped, note deferred, retire
   **deferred** (`relation target not yet drained: <uid>`) — not a terminal
   reject. 406 B response.
3. Heal: create lands → journal replay of the same pair+retire → Event
   duplicate, note mapped, retire mapped as the supersede. End state: Event
   fact + retired Task, no dead letter.
4. Ledger threshold: deferred ×9 → terminal `rejected` at flush #10 with the
   exact #35 reason → deferred again at #11 (in-memory entry deleted on
   conversion, count restarts — code-pinned reset). Ghost never minted.

## Deploy

- Merge `882027a` to main (with the concurrently-merged api#117/api#118
  lanes; only this session's commits were pushed by this session).
- `memogarden.service` restarted 02:00:12 2026-12-31 under the operator's
  pre-grant ("just go ahead and restart", 2026-12-31 night, session
  a089c971).
- Post-restart: `/-/health` 200 ×3 (instance_id `d9c30013` unchanged —
  custody no-churn), unauthenticated `POST /mg/drain` → 401 (auth gate
  alive), boot journal clean stop→start, `_address_is_held` present on the
  editable path the server venv resolves.

## Notes for the client half

The tada half (session-lane done-window prepend: the conversion prepends the
entity create when the journal holds no create for the uid in any state)
landed the same night — tada main `0fa6fb6`, webapp bundle
`index-Brv4r5zT.js` installed. Both deploy orders are safe: the old bundle
+ this api heals the incident shape; the new bundle's prepend shape resolves
on the old api too. Deploy-order rule not implicated (no journal-transition
teardown involved).

## Deviations from the slice spec

None beyond the spec's own branches; the E2E's threshold+1 reset
expectation is documented code-pinned behavior (kept, not dropped).
