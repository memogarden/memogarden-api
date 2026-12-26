# api#113: API-key auth cost — verification + design record (2026-12-27)

Verification and fix design for the per-request bcrypt walk over all active
`api_keys` rows. **Decision-of-record is the issue comment:**
https://github.com/memogarden/memogarden-api/issues/113#issuecomment-8099671272
This note only pins the facts and the chosen design for the implementer.

## Verified facts

- Walk: `verify_api_key_and_get_user` (`api/middleware/api_keys.py:404-441`) —
  all active rows in rowid order, bcrypt-verify until match. Expired keys are
  verified before the expiry check skips them (`:418`).
- Cost 12 everywhere: `api/config.py:106` default; every prod hash carries
  `$2b$12$`. Benchmarked (api venv bcrypt, this box): cost 12 = 309ms min /
  367ms avg per verify; cost 10 = 102ms.
- Prod `api_keys` (sqlite mode=ro, 2026-12-27): 17 rows, 10 active, none
  active-but-expired. Live companion key `enrolled:mg-android` (2dc9b6c4) is
  LAST in walk order → ~3.1s/request; early keys ~0.31s.
- Single caller: `api/middleware/decorators.py:116` (X-API-Key branch).
  JWT/IdP/BFF-cookie lanes never touch bcrypt. Tada presents X-API-Key per
  request (`trigger.ts:91`, appkit `core.ts:58`).
- Gunicorn: 1 gthread worker × 12 threads (`gunicorn.conf.py:60-67`) — each
  API-key request holds a thread + a full core for the whole walk.
- Mint sites (only two, both `mg_sk_agent_` + 64 hex, no embedded id):
  - `api/middleware/api_keys.py:155` (`create_api_key` ← `POST /api-keys/`,
    `api/middleware/api.py:559`) — random 32 bytes via
    `utils.secret.generate_api_key`.
  - `api/enrollments.py:752` (`_derive_enrolled_key`, `:248-262`) —
    `HMAC-SHA256(jwt_secret, "enrollment-key:<key_id>:<claim_token_hash>")`;
    key_id is an HMAC input, not extractable.
- `key_prefix` column = `api_key[:12]` = `mg_sk_agent_` for every key —
  cannot discriminate rows. No client validates key length/shape
  (`API_KEY_LENGTH` referenced by tests only; nothing in tada, studio, or
  mg_client hardcodes the format).

## Chosen design — option (a): id-embedding + lookup-by-id + single verify

New key format `mg_sk_agent_<32-hex key uuid>_<64-hex secret>`; verify parses
the id, routes by `api_keys.id` (PK — zero schema delta), checks
revoked/expiry BEFORE bcrypt, then one `checkpw` of the full presented string.
Legacy 76-char keys fall back to the existing walk (deprecated; rotation is
lazy — companion re-mints at next re-enrollment, CLI keys at next operator
touch). Unknown-id-after-parse fails fast with no walk.

Rejected: (b) sha256(key) verified-key cache — sound at 256-bit key entropy +
single-process bust, but a second security-sensitive invalidation surface for
latency (a) already buys; (c) cost-10 machine keys — partial (walk stays
O(N)), stacks with (a) later since `checkpw` honors the hash's embedded
rounds; (d) HMAC machine lane — plaintext-equivalent storage or collapses
into (a).

Touch points for implementation: `memogarden-utils/utils/secret.py`
(`generate_api_key` gains `key_id` param), `api/middleware/api_keys.py`
(`create_api_key` passes the already-generated id; verify path), and
`api/enrollments.py` (`_derive_enrolled_key` embeds `key_id`). Test plan and
before/after estimates: see the issue comment.
