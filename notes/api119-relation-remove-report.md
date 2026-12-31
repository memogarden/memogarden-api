# Report: api#119 — drain fact-lane Relation remove op

Branch `feat/drain-relation-remove` (worktree
`/home/kureshii/.wt/api-relation-remove`, base api main `2ea5079`).
Executed per `notes/api119-relation-remove-spec.md` (the complete
authority). No deviations from spec semantics; deviations/notes at the
bottom.

## Commits

1. `api#119: drain Relation op "remove" — closed 3-field payload
   {relation_type, source, from_target}; retarget resolution order
   (source = fact resolver defer/reject, from_target = entity resolver
   strict REJECT); probe-then-delete raw SQL; verdicts
   mapped/duplicate-no-write/rejected/defer; existence-based replay
   idempotency; no delta emission (lane stays delta-silent)`
   — `api/handlers/drain.py` + `tests/test_drain.py` (explicit paths).
2. Report commit — this file (explicit path).

(Hashes filled in the parent-visible `git log`; both on
`feat/drain-relation-remove` only. No merge, no push.)

## Implementation (api/handlers/drain.py)

- Constants: `_REMOVE_OP = "remove"`,
  `_RELATION_REMOVE_PAYLOAD_FIELDS = frozenset({relation_type, source,
  from_target})`, and `_RELATION_PAYLOAD_FIELDS_BY_OP` mapping both ops
  to their closed field-sets (spec §Grammar: retarget keeps the 4-field
  set; remove has no `to_target`).
- `_validate_relation_record`: op gate is now
  `_RELATION_PAYLOAD_FIELDS_BY_OP.get(op)`; unknown op → loud rejected
  with the REWORDED message naming both ops ("relation records support
  only ops 'remove', 'retarget' (retarget moves an edge; remove deletes
  one; edges are not facts or entities to mint), got …"). Field-set
  checks (unknown-key + non-empty-string) run against the per-op set.
  `parsed` now carries `"op"` (sole consumer is
  `_process_relation_record`).
- `_process_relation_record`: shared `source` resolution via
  `_resolve_fact_relation_target` (unresolvable → defer/reject EXACTLY
  per the resolver/ledger), then `op == remove` dispatches to
  `_remove_relation_edge`; retarget path byte-identical to before.
- `_remove_relation_edge` (new): `from_target` via
  `_resolve_relation_target` (entity resolver) — unresolvable →
  REJECTED (retarget strictness verbatim); probe
  `SELECT uuid FROM system_relation WHERE kind = ? AND source = ? AND
  target = ?` with `uid.strip_prefix(from_uuid)` (stored item→entity
  form, retarget :1204-1208 precedent); PRESENT → DELETE → verdict
  **mapped**, `global_uuid = source`; ABSENT → verdict **duplicate**,
  NO write of any kind, still `global_uuid = source`. No delta
  emission — the lane is delta-silent (retarget precedent), documented
  in the docstring as-is.
- Docstring updates only where the retarget-only wording had gone stale
  (module header, both function docstrings, test module docstring) —
  spec G2-permitted.

## Tests (tests/test_drain.py — class `TestDrainRelationRemove`, 13 tests)

Helper `_remove()` (wire shape) beside `_retarget()`; seeder mirrors
the retarget family's `_seed_live_note`.

- T1 grammar (6): `test_remove_with_to_target_rejected` (unknown-field
  reject naming the allowed 3), `test_remove_missing_field_rejected`
  (parametrized × 3 fields), `test_remove_non_string_and_empty_fields_
  rejected` (17/""/None × 3 fields), `test_unknown_op_rejected_names_
  both_ops`, `test_retarget_payload_still_closed_four_fields` (op
  retarget unchanged).
- T2 `test_remove_deletes_present_edge_mapped`: edge deleted (asserted
  gone), verdict mapped, `global_uuid = source`, change_log = seed
  insert + one delete row.
- T3 `test_remove_absent_edge_is_duplicate_no_write`: verdict duplicate,
  change_log untouched (no write of any kind), `global_uuid = source`.
- T4 `test_remove_unknown_from_target_rejected`: verbatim retarget
  strictness, "unknown global" reason, change_log untouched.
- T5 `test_remove_unresolved_source_defers`: fact-resolver ledger defer
  ("not yet drained"), no partial application.
- T6 `test_remove_replay_is_duplicate_without_writes`: same remove in
  two batches → mapped then duplicate, not a single new change_log row
  (P6 pattern, the retarget family's no-op assertion).
- T7 `test_retarget_and_remove_same_edge_order_deterministic`: both wire
  orderings pinned — [event, remove, retarget] → mapped/mapped,
  [event, retarget, remove] → mapped/(remove) duplicate; both converge
  on the stored note→Event edge, with exact per-order change_log
  assertions (zero-rowcount deletes never reach the change_log — the
  retarget-replay precedent, now pinned for remove too).

## Gates

- G1 PASS — full suite via `./run_tests.sh` from the worktree root:
  baseline (pre-change, this session) **1715 passed**; post-change
  **1728 passed** (1715 + 13 new, 0 failed, 0 skipped-changes). Run IDs
  20261231-095015 (baseline) and 20261231-095900 (gate). PIPESTATUS 0
  on both.
- G2 PASS — `git status` shows only `api/handlers/drain.py` and
  `tests/test_drain.py` modified (+ this report). No tracked file
  deleted; `git add` explicit paths only.
- G3 PASS — this report.

Targeted runs: `TestDrainRelationRemove` 13/13; full `tests/test_drain.py`
143/143 (130 baseline + 13 new).

## Deviations / notes

1. **No spec deviations.** Every semantic point (resolution order,
   verdict mapping, probe-then-delete, no-write duplicate, no delta,
   global_uuid=source) is implemented as written.
2. The brief's "112 tests in test_drain.py today" was stale: the file's
   actual baseline was 130 collected tests (112 non-parametrized
   classes/tests by that earlier count method). Authoritative baseline
   is the suite's 1715, matched exactly. No existing test was modified
   — including `test_relation_record_op_create_rejected`, whose
   `"retarget" in result["reason"]` assertion the reworded op-error
   message deliberately keeps true.
3. Structural choice (within the retarget shape): the remove tail lives
   in `_remove_relation_edge`, dispatched from
   `_process_relation_record` after the shared `source` resolution —
   keeps one validator, one resolution order, one verdict vocabulary.
4. Pre-existing (not mine): run_tests.sh prints "Path
   /home/kureshii/.wt/memogarden-system for memogarden-system does not
   exist" poetry warnings (worktree-relative Poetry config from the
   primary checkout's env) — harmless, suite green, left untouched.
