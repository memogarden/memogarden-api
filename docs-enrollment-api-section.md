## App enrollment (RFC-018)

Linking an app to the instance is an **operator-consented grant flow**
(RFC-018): the app submits a pending request describing itself and what it
wants; the operator reviews it on the console (`/console/enrollments`) and
approves or rejects; approval **atomically mints** the app's provider row
(push transport) and API key with exactly the approved access. The app then
completes the flow and learns its key **exactly once**.

Flow shape (device-flow style): the **claim token is minted at intake** and
returned to the app once; the app holds it, polls `GET /<id>` until the
status flips to `approved`, then trades the token at `/claim` for its key.
The console operator never handles credential material. The JWT-gated
registration endpoints (`POST /api/v1/providers` + `POST /api-keys/`)
remain unchanged as the break-glass manual path (RFC-018 §11).

### Verbs

| Verb | Path | Auth | Purpose |
|------|------|------|---------|
| POST | `/api/v1/enrollments` | public | Intake — create a pending request; returns `{id, status, provider_name, display_name, created_at, expires_at, claim_token}` (token shown once) |
| GET | `/api/v1/enrollments/<id>` | public | Status poll — `{id, status, provider_name, display_name, created_at, expires_at, decided_at?}`; never exposes request detail, hashes, or key ids |
| POST | `/api/v1/enrollments/<id>/claim` | public | Completion — `{claim_token}` → `{api_key, key_id, provider_name, capabilities, scope_grants}` **once**, row locks to `claimed` |
| GET | `/api/v1/enrollments` | JWT | Review queue — pending only, newest first, with `source_ip`, `device_fingerprint`, and the requested set |
| POST | `/api/v1/enrollments/<id>/approve` | JWT | Approve (optionally shrink) — atomically mints provider row + key; body fields all optional (`capabilities`, `provider_capabilities`, `scope_grants`, `provider_name`); omitted = as-requested |
| POST | `/api/v1/enrollments/<id>/reject` | JWT | Reject — decision record; a re-requesting app is a new review |

### App-side flow (curl)

```bash
# 1. Intake — the app knows only the instance URL. Save id + claim_token.
curl -s -X POST https://host.example/api/v1/enrollments \
  -H 'Content-Type: application/json' \
  -d '{"provider_name":"mg-android","display_name":"Pixel 9",
       "device_fingerprint":"andro-9f2a",
       "wants":{"capabilities":["provider_push"],
                "provider_capabilities":["upsert_entities"],
                "scope_grants":["personal"]}}'
# → 201 {"id":"…","status":"pending",…,"claim_token":"9a2b…"}

# 2. Poll until the operator approves.
curl -s https://host.example/api/v1/enrollments/<id>     # → {"status":"pending"}
curl -s https://host.example/api/v1/enrollments/<id>     # → {"status":"approved",…}

# 3. Claim — once. Store the key; discard the token.
curl -s -X POST https://host.example/api/v1/enrollments/<id>/claim \
  -H 'Content-Type: application/json' -d '{"claim_token":"9a2b…"}'
# → 200 {"api_key":"mg_sk_agent_…","key_id":"…","provider_name":"mg-android",
#        "capabilities":["provider_push"],"scope_grants":["…uuid…"]}

# 4. Live — the key authenticates like any restricted key.
curl -s -X POST https://host.example/api/v1/providers/mg-android/push \
  -H "X-API-Key: mg_sk_agent_…" -H 'Content-Type: application/json' \
  -d '{"events":[{"type":"Message","data":{"text":"hi"},"metadata":{}}]}'
```

### Operator approval (curl)

```bash
TOKEN=…  # operator JWT
curl -s https://host.example/api/v1/enrollments -H "Authorization: Bearer $TOKEN"
curl -s -X POST https://host.example/api/v1/enrollments/<id>/approve \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' -d '{}'
# shrink: {"capabilities":["artifact_write"],"scope_grants":[]}
# rename: {"provider_name":"mg-android-pixel9"}
curl -s -X POST https://host.example/api/v1/enrollments/<id>/reject \
  -H "Authorization: Bearer $TOKEN"
```

### Status semantics

`pending` → `approved` → `claimed` is the live path; `rejected` and
`expired` are terminals the verbs answer precisely:

- approve/reject on a pending request past its TTL → flips `expired`, **410**.
- claim on an expired row → **410**; claim before approval → **409**
  (`not_approved`); claim after claim → **409** (`already_claimed`);
  wrong token → **403** (`invalid_claim_token`).
- approved-unclaimed past the claim TTL → **410** on claim, and the minted
  (never-delivered) key is **revoked** — an expired approval is a decision
  record, never a live credential. Re-approval of a decided row → **409**.

### Limits and configuration (`[api]` TOML section)

| Key | Default | Meaning |
|-----|---------|---------|
| `enrollment_pending_ttl_minutes` | 60 | Pending request TTL |
| `enrollment_claim_ttl_minutes` | 60 | Approved-unclaimed TTL |
| `enrollment_max_pending` | 10 | Pending queue depth bound (429 `queue_full` over) |
| `enrollment_rate_limit_per_hour` | 20 | Intake rate per source IP (429 `rate_limited` over) |

### Security notes

- **Single-show key**: plaintext key material exists only in the claim
  response; at rest only bcrypt hashes. The minted key is derived
  (HMAC over the claim-token hash + server secret), so approval can mint
  atomically while the plaintext exists nowhere — and the claim NULLs the
  stored claim-token hash, so post-claim the key is unreconstructable
  even given the server secret (the derivation window is exactly
  approve→claim, bounded by the claim TTL and the sweep's revoke).
- **Claim token**: minted at intake, hashed at rest (bcrypt), redeemable
  once; `claimed` locks the row.
- **Nothing but approval creates authority** — RFC-010 INV-1's carve-out
  (RFC-018 §9): intake writes inert pending state only; credentials exist
  solely as the attributed consequence of a JWT-gated approval, recorded
  as an operator-attributed Action fact (`enrollment_approve`).
- Intake is unauthenticated by design and fails closed: unknown scope
  references fail the approval (row stays pending); names of registered
  providers and the reserved `run` are refused; capabilities are pinned
  vocabularies (`provider_push`/`artifact_write` for the key,
  `upsert_entities`/`retire_entities` for the provider row).
- Enrolled keys carry **no default expiry** in v1 (RFC-018 §18 rec);
  rotation/re-link is out of scope; namespacing is convention only.
