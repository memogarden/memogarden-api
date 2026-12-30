# api#114 implementation report — sha256-pre-hash before bcrypt + legacy dual-verify

Branch: `fix/api114-bcrypt-prehash` (memogarden-api worktree `/home/kureshii/.wt/api114-bcrypt-prehash`)
Spec: `notes/platform-harness-roadmap/specs/slice-api114-bcrypt-prehash.md` (incl. the 2026-12-30 matrix-3 amendment)
Commit (code + tests): **`11f9842`**

## Files changed

1. `api/middleware/service.py`
   - `hash_password`: pre-hashes with `hashlib.sha256(password.encode("utf-8")).hexdigest()` (64 ASCII chars) and bcrypts the hexdigest UTF-8 bytes. Work factor unchanged. Docstring updated (Google style, Example block kept).
   - `verify_password`: dual-verify — `bcrypt.checkpw` of the sha256-hexdigest bytes first (new mints); on False, falls back to direct `bcrypt.checkpw` of the raw input bytes (legacy hashes at rest). Sequential, no exception handling. Docstring updated.
   - Module docstring: api#114 paragraph added (problem, scheme, no schema change/no migration). `import hashlib` added (stdlib group). bcrypt dependency remains confined to this module; no other module touched.
2. `tests/test_bcrypt_prehash.py` (NEW, 14 tests) — covers spec matrix items 1–5:
   - `TestRoundTrip`: short + 109-char round-trips; plus a design pin that a new mint's hash verifies against the hexdigest bytes and NOT the raw bytes (hexdigest-visible-at-rest check, mirroring the parent's planned live check).
   - `TestBeyondWindowTamper.test_change_beyond_byte_72_fails`: tamper at string index 108 (secret index 63, 37 bytes past the 72-byte window) → False.
   - `TestLegacyCompat`: legacy hash minted by raw `bcrypt.hashpw` (bypassing the module, work factor 4) verifies via fallback (True), wrong input (differing WITHIN the first 72 bytes, per the amended matrix-3 note) False; api-key-shaped legacy row verifies via `verify_api_key`; `verify_credentials` True for a legacy-hash users-table row (entity + users insert on `db_conn`), wrong password None.
   - `TestApi114DemonstrationFlipped`: out-of-window tamper (secret index 63) of a new-format minted+module-hashed key → False; in-window tamper (secret index 0, string index 45) → False (sanity); plus `test_legacy_hash_accepts_beyond_window_tamper` pinning the amended matrix-3 NOTE — an input differing from the legacy key ONLY beyond byte 72 still authenticates against a LEGACY hash (information not in the legacy hash; the residual sheds at rotation/re-mint).
   - `TestWrongCredential`: wrong input fails on new mint and on legacy hash; plus a >72-byte wrong-credential case on a new mint (fails through both verify paths).
3. `tests/test_api_key_embedded_id.py` (ONE test added)
   - `TestVerifyFastPath.test_out_of_window_tamper_rejected`: mints through the operator endpoint (module-hashed → new vintage), flips the LAST secret char (string index 108; flip keeps the secret hex-valid so the embedded id still routes), expects 401 with `len(bcrypt_calls) == 1` (id-routed row only; a planted decoy proves no walk fallback). No existing lines/assertions modified — the `bcrypt_calls` fixture counts `verify_api_key` wrapper calls, and dual-verify happens inside `verify_password`, so every existing count assertion holds unchanged (confirmed by the full-file run).

## Test results

Run from the worktree via `./run_tests.sh` (primary checkout venv; conftest sets `bcrypt_work_factor=4`):

| File | Result |
| --- | --- |
| `tests/test_bcrypt_prehash.py` | 14 passed |
| `tests/test_api_key_embedded_id.py` | 11 passed (10 existing + 1 new) |
| `tests/test_key_grant_expiry.py` (grep hit) | 6 passed |
| `tests/test_drain_satellite.py` (grep hit) | 8 passed |

Named-file run: 25 passed in 2.02s (run 20261230-225619). Combined run with the two grep-hit files: 39 passed in 4.52s (run 20261230-225645). Zero skips, zero failures.

Grep scope: `hash_password|verify_password|hash_api_key|verify_api_key|verify_credentials` over `tests/` matched only conftest.py (fixtures — exercised within the runs above) and the four files listed. Full suite deliberately NOT run (parent step).

## Existing-test adjustments

None. The one existing-file edit is purely additive (one new test); all existing assertions in `test_api_key_embedded_id.py` hold with unchanged semantics.

## Spec deviations / notes

- None contradicting the spec. The committed spec's matrix-3 amendment (legacy-hash beyond-window input still authenticates) arrived before finalization and is implemented exactly: no test expects legacy beyond-window rejection; the legacy wrong-input assertion differs within the first 72 bytes; the residual is pinned as ACCEPTED by `test_legacy_hash_accepts_beyond_window_tamper`.
- Added beyond the letter of the matrix (flagged for review): the hexdigest-at-rest design pin (`test_new_mint_bcrypts_the_hexdigest_not_raw_bytes`) and the legacy residual pin above — both are direct consequences of pinned design decisions and document behavior the parent's live check would otherwise verify alone.

## Commit

- `11f9842` — `fix(auth): api#114 — sha256-pre-hash before bcrypt + legacy dual-verify (hash_password mints pre-hashed; verify_password tries pre-hash then legacy direct; hexdigest encoding; no schema change)` (3 files, 266 insertions, 9 deletions)
- Report commit: this file, `docs: api#114 implementation report`.
