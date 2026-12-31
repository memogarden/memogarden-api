# Spec: drain fact-lane Relation remove op (api#119, feat/drain-relation-remove)

Governing: api#119 (filed this session), tada#11 Blocker A evidence
(ngjunsiang/tada scratch/bugfix-session-2026-12-31/report-tada8.md
appendix), RATIFIED amended P2 (tada contract 82a4838,
scratch/specs/notes-carrier-contract.md header). Base: api main `2ea5079`.
Worktree: /home/kureshii/.wt/api-relation-remove.

## Grammar

Relation records gain op `"remove"` beside `"retarget"`:
- payload = CLOSED 3-field set `{relation_type, source, from_target}`,
  each a non-empty string; `to_target` absent (a remove has no
  destination edge).
- `_validate_relation_record` (api/handlers/drain.py:1090-1124) accepts
  op ∈ {retarget, remove} and picks the payload field-set per op:
  retarget keeps the current closed 4-field set, remove the 3-field set.
  The only-op-retarget error message is reworded to name both ops.
- Remove = delete the (relation_type, source, from_target) edge;
  `to_target`-less = the from-edge dies and nothing replaces it.

## Processing (semantics)

One remove record, inside the soil write txn (the retarget shape,
`_process_relation_record` drain.py:1127-1232 — reuse the same
resolution order and raw-SQL precedents):

1. `source` via `_resolve_fact_relation_target` (the fact resolver):
   unresolvable → defer/reject EXACTLY per the resolver/ledger (tada#10
   defer machinery composes unchanged).
2. `from_target` via `_resolve_relation_target` (the entity resolver):
   unresolvable → **rejected** (retarget's strictness verbatim: the edge
   cannot have existed against a never-drained target; a defer would
   retry forever, a silent mapped would hide client bugs).
3. Probe `SELECT uuid FROM system_relation WHERE kind = ? AND source = ?
   AND target = ?` with `uid.strip_prefix(from_uuid)` (the stored
   item→entity form, retarget :1204-1208 precedent).
   - Edge PRESENT → `DELETE` → verdict **mapped**, `global_uuid = source`
     (the settle path expects a global uuid on fact-lane records).
   - Edge ABSENT → verdict **duplicate**, NO write of any kind
     (api#118's true no-op spirit: no delta, no hash churn), still
     `global_uuid = source` (the client settles against the note fact's
     identity).
4. NO delta emission — the relation lane is delta-silent today
   (retarget emits none); documented divergence candidate for a future
   lane, not this one.

Replay of an already-applied remove = duplicate + no write:
existence-based idempotency, the retarget P6 pattern.

## Tests (tests/test_drain.py — the retarget family is the shape guide)

T1. Validation: op remove with to_target → unknown-field reject; missing
    any of the 3 fields → reject; non-string/empty → reject; unknown op
    still rejected; op retarget unchanged (closed 4-field set).
T2. mapped: edge present → deleted (assert gone), verdict mapped,
    global_uuid = source.
T3. duplicate/no-write: edge absent → verdict duplicate, no write (row
    count unchanged), global_uuid = source.
T4. rejected: unresolvable from_target → rejected (verbatim retarget
    strictness).
T5. defer: unresolvable source via the ledger machinery (compose with
    the tada#10 defer shapes already in the suite).
T6. Replay idempotency: same remove twice → mapped then duplicate;
    second carries no write (any api#118 no-op assertions the retarget
    family uses apply here too).
T7. Coexistence: a retarget and a remove for the SAME edge in one batch
    order deterministically (the topological order pins which verdicts
    are legal — pin the observed correct behavior).

## Out of scope

Fact retirement, metadata mutation, delta/SSE emission for relations,
capability changes, tada client changes (sibling tada lane), the §6 read
refinement (client-side), api#118's entity-lane code.

## Gates

G1. Full suite via ./run_tests.sh green (expected 1715 + new tests;
    report the exact counts).
G2. No changes outside api/handlers/drain.py + tests/test_drain.py
    without a spec-traceable reason (docstring/comment updates fine).
G3. Report per the tada-strip pattern: commits, gate evidence, suite
    counts, deviations.

## Discipline (subagent shell rules — hooks ABSENT in subagents)

D1. NO deletions of any tracked file. NO rm -rf. New code = Edit/Write
    into api/handlers/drain.py + tests/test_drain.py + this spec/report
    only.
D2. git add EXPLICIT paths only; commit on feat/drain-relation-remove
    only; no merge, no push, no branch/worktree ops.
D3. Long writes in small sections; parent diff-verifies everything.

## Report

notes/api119-relation-remove-report.md on the branch, committed: commits,
suite counts, gate evidence, deviations. Parent: diff review + suite
re-run + FF-merge + push + comment-then-close on #119 (gh issue close
takes no --body-file).
