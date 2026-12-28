# W1 subagent spec — stmt.explain mints Note FACTS (not entities)

**You are building in worktree `/home/kureshii/.wt/w1-note-facts` (branch `feat/recon-note-facts`, off memogarden-api `main` @ `ebacc55`). Do NOT touch any other checkout. Do NOT push, merge, deploy, or restart anything — the parent session does all of that.**

## Mission

The `stmt.explain` verb (memogarden-api `api/handlers/reconcile.py` `handle_stmt_explain`, :1071–1157) currently mints a core **Note ENTITY** (`core.entity.create`) + an `explained_by` system_relation to the row. Per the Q5 ruling + operator AUQ rulings of 2026-12-28, it must mint a soil **Note FACT** instead (soil `item` row, `_type="Note"`), parented by a `contained_by` relation to the statement Artifact, keeping the `explained_by` edge to the row. Lane context: W1 of `notes/platform-harness-roadmap/` (memogarden root repo), spec A (`specs/spec-A-recon-note-fix.md`), amended by the rulings below.

## Rulings (operator, 2026-12-28 — binding)

1. **Backport parent = Artifact, uniform.** All backported notes get `contained_by` → the statement Artifact entity, resolved mechanically from each note's explained_by edge (parse the artifact uuid from the `stmt_row:<artifact_plain>#^<table_fp>:<row_key>` address).
2. **The 2 orphan notes (Lazada pair) are superseded WITHOUT backport** — their content is disproved ("purchase tx deleted from Billy per operator", displaced by the 12-11 rule that LINKS Lazada refund pairs instead of explaining them).
3. **Re-explain = no-op when text identical; supersede old fact + mint new fact when text changed.** Facts are immutable; the explained_by edge retargets to the new fact.
4. **The fix applies to the VERB (all callers)** — nightly automation, console, operator manual explains all mint facts after this change. The automation prompt is NOT modified (it consumes `.ok` only).

## Pinned live evidence (verified 2026-12-28, parent session)

- 149 live Note entities; ALL minted by `handle_stmt_explain` (the ONLY Note-entity mint site in the codebase). `Note` is NOT in `BASELINE_ENTITY_TYPES` (api/handlers/core.py:82) — `/mg create type=Note` is already rejected; `/mg add` (BASELINE_ITEM_TYPES, api/handlers/soil.py:50) already accepts Note **facts**.
- 147/149 carry `explained_by` edges (these are the ONLY 147 explained_by edges in the system); 2 orphans (Lazada pair, uuids starting `273ecd11` / `3a355e2b`, created 2026-12-09) have no edges.
- Edge-address conventions (live-verified): `explained_by` stores source as a **PLAIN** uuid; `contained_by` stores source **soil_-prefixed** + target = **plain** entity uuid (16,770 item→entity precedents).
- Only 3/147 explained rows are also reconciled — 144 annotate rows with NO transaction (that is why they exist), so tx-parenting is unexecutable for 98%.
- Fact-side infra all live: Note fact schema `schemas/types/facts/note.schema.json` (its file says title+description REQUIRED, but `create_fact` does NOT validate and live tada Note facts carry `description`-only data — **follow the live precedent: `data={"description": <text>}`**); fact supersession columns exist (`item.superseded_by`/`superseded_at`); `/mg add` accepts Note facts.
- All 147 edge-backed notes' artifacts are Finances-scoped; artifacts carry scopes in `data.scopes`; facts carry them in `metadata.scopes` (PLAIN scope uuids, INGEST-RECIPE §Scope).
- Current mint block (reconcile.py:1125–1146): core entity mint + explained_by edge `source=note_plain, source_type="entity", target=target, target_type="stmt_row", created_at=current_day(), metadata={"actor": actor}`.

## Change 1 — handle_stmt_explain (api/handlers/reconcile.py:1071–1157)

Rewrite the mint path; keep the resolution + probe path as-is:

- **No existing edge → fresh explain:** NO core entity. Mint ONE soil Note fact: `Fact(uuid=generate_soil_uuid(), _type="Note", realized_at=<now iso>, canonical_at=<now iso>, fidelity="full", data={"description": request.note}, metadata={"scopes": list(scopes), "source": "stmt-explain"})` via `soil.create_fact`, inside the same `with get_soil() block as the edge`. `Fact` joins the existing `from system.soil import (...)` block; `isodatetime` from `utils` (provider_runtime precedent: `isodatetime.now()`).
- Then, in the SAME soil txn: explained_by edge with `source=<plain fact uuid>` (strip the soil_ prefix for the edge source — the explained_by grammar), `source_type="item"`, `target=target`, `target_type="stmt_row"`, `created_at=current_day()`, `metadata={"actor": actor}`; PLUS contained_by edge `kind="contained_by"`, `source=uid.add_soil_prefix(fact_uuid)` (soil_-prefixed), `source_type="item"`, `target=artifact_plain` (plain), `target_type="entity"`, `created_at=current_day()`, `metadata={"actor": actor}`.
- **Existing edge found → re-explain:**
  - Read the existing fact (edge source, add soil_ prefix, `soil.get_fact` or item-table read). If `fact.data.description == request.note` → **no-op**: return the existing note uuid / relation uuid with `created: False` (and no writes — not even touching the fact).
  - Else: mint the new fact (same shape as fresh), **supersede the old fact** (set `superseded_by` = new fact uuid, `superseded_at` = now — mirror how core entities supersede; soil Fact model has these fields and `create_fact` inserts them; check system/soil/database.py create_fact signature — Fact carries superseded_by/superseded_at fields — and get_fact/update paths for the supersession write; if no update_fact primitive exists, use the raw connection like handle_stmt_unexplain does for its DELETE), then retarget the edge: UPDATE the existing relation row `SET source = <new plain fact uuid>, source_type = 'item'` (raw SQL on the soil connection is house precedent — handle_stmt_unexplain does raw DELETE there). Exactly ONE explained_by edge per row must remain.
  - The new fact gets the contained_by edge too; the old fact keeps its contained_by edge (history).
  - Return `created: False` (the row's explanation was already present — this matches today's "created" semantics: False on re-explain) — and note that the fact itself is new.

Today's response keys: `{relation, note, note_version, created, source_type, target, target_type}`. New: same keys; `note` = **soil_-prefixed** fact uuid; `note_version` = `None` (facts have no version); `source_type` = `"item"`.

## Change 2 — handle_stmt_unexplain (reconcile.py:1161–1191)

Behavior unchanged (delete edge, keep note). Update ONLY the docstring: "The Note entity is deliberately KEPT" → note = fact now kept; plus the module docstring (:45–49) wording Note entity → Note fact.

## Completeness (reconcile.py:972–1010) — no change needed

Read-only logic reads edges only — NO code change needed. Confirm no other surface reads Note entities (search daemon INDEXED_TYPES "Note" = fact type, soil items — unaffected).

## Change 3 — console detail read (api/v1/reconciliation.py:333–350, 389–396)

`endpoint_plain` collects explained sources (line 340) + link sources (line 333–339, core entities). Today: one core fetch populates `entities[plain] = data`; `explanation.text = entities.get(note_plain, {}).get("text")`. Under facts, the core fetch misses facts. Add a soil fallback: after the core fetch, for the endpoint uuids NOT found in core, `SELECT uuid, data FROM item WHERE uuid IN (...)` via `get_soil()` raw connection (house pattern: v1 already reads soil raw at :124–133), parse data JSON, store `entities[plain] = {"text": data.get("description")}` — the rendering side expects key "text".

## Change 4 — tests

Extend `tests/test_stmt_explain.py` (exists; currently asserts entity mint) + `tests/test_reconciliation_reads.py` (console reads). Cases:

1. fresh explain → soil item row `_type=Note` exists (integrity_hash non-null, metadata.scopes = artifact's data.scopes, data.description = the note text); explained_by edge source=plain fact uuid source_type='item'; contained_by edge source=soil_-prefixed fact uuid target=plain artifact uuid target_type='entity'; **zero new core entity rows of type Note** (count before/after).
2. re-explain identical text → no new fact row, `created: False`, still exactly one explained_by edge, old fact NOT superseded.
3. re-explain changed text → 2 fact rows (old superseded_by → new uuid, superseded_at set), edge retargeted to new fact, exactly one explained_by edge for the row, new fact has contained_by.
4. unexplain → edge gone, fact row still live (NOT superseded), contained_by edge still there.
5. console detail read: explanation.text comes from the fact (description) for a fact-explained row; for a legacy entity-explained row (fixture mints an entity + edge directly), text still resolves (core fetch path).
6. guard: `handle_stmt_explain` creates ZERO core entities of type Note (same as case 1, asserted explicitly).

## Change 5 — backport script (NEW file `scripts/backport_recon_note_facts.py`)

One-shot migration, INGEST-RECIPE hygiene (read-only pre-checks, short txns, mint-once, journal+resume, verify after). Runs under the api venv from `~/memogarden/memogarden-api` against the live data dir DIRECT-DB (system-layer, no API auth — the INGEST-RECIPE pattern). **Default = --dry (print plan). `--apply` flag. The subagent NEVER runs --apply.**

- **Pre-checks (read-only, abort on mismatch):** live Note-entity count == 149; exactly 2 without edges; every edge-backed note's edge target parses as `stmt_row:<artifact>#^<tfp>:<rk>`; artifact exists (type Artifact) + `data.scopes` is a list; no soil Note fact with `metadata.source='stmt-explain-backport'` already exists (mint-once).
- **Dry plan:** per-note line: note uuid, text snippet, artifact uuid + row address, action (mint+retarget+retire / retire-only).
- **Apply, per note (one short txn each, journal line after each commit to `~/.cache/memogarden-recon/backport/journal.jsonl`):**
  1. Mint Note fact: `data={"description": entity_data["text"]}`; `metadata={"scopes": entity_data["scopes"], "source": "stmt-explain-backport"}`; `canonical_at = entity.created_at` (preserves the authoring moment); `realized_at = now`.
  1b. contained_by: `source=soil_-prefixed fact uuid, source_type='item', target=<plain artifact uuid>, target_type='entity', created_at=current_day(), metadata={"actor": "backport"}`.
  2. Retarget explained_by: delete old (entity-sourced) edge + create new edge (source = plain fact uuid, source_type='item', same target, metadata.actor preserved from the old edge metadata). One explained_by per row remains.
  3. Retire the entity: Tombstone entity + `core.entity.supersede` + EntityDelta audit fact (mirror `api/provider_runtime.py::_retire_entity` :781–830: `tombstone_id = core.entity.create(entity_type="Tombstone")`; `core.entity.supersede(entity_id, tombstone_id)`; EntityDelta fact with ops {"retired": ...}) — attribution "backport" in the delta data.
  - **The 2 orphans: step 3 only** (retire, no mint).
- **Post-verify (in-script, after --apply):** 149/149 superseded; 147 facts live with source=stmt-explain-backport; zero entity-sourced explained_by edges remain; 147 contained_by edges fact→artifact; 3 spot-reads (description preserved, metadata.scopes == artifact data.scopes, edge target == old target). Report prints PASS/FAIL per gate.
- Report prints totals: minted, retargeted, retired, orphans-retired, failures (any failure = abort + report, journal enables resume).

## Verify (parent-runnable)

- `cd /home/kureshii/.wt/w1-note-facts && ./run_tests.sh` — full suite green (worktree recipe: uses the PRIMARY checkout's venv with the worktree on PYTHONPATH).
- Parent runs these commands; the subagent runs the suite itself to check its work.

## Constraints (binding)

- **NO deletions of anything** (files, code blocks, worktrees) — modify/add only. No `rm` of anything outside `~/.cache/memogarden-recon/backport/` scratch.
- NO live-DB access AT ALL (no reads of `~/.local/share/memogarden/*` — fixtures only; the parent already pinned all live counts/grammar; do NOT re-verify against live).
- NO push/merge/deploy/restart; NO changes outside the worktree; NO memogarden-system changes (the fix is api-only: existing system primitives cover every write).
- Shell discipline: no kill/pkill; absolute paths; no compound commands after kill-like steps; if a command fails, diagnose, don't force.
- The automation prompt / automation registry: DO NOT TOUCH.
- House style: match surrounding code (docstrings in the reconcile.py voice, tests in the existing test files' style/fixture shapes).
