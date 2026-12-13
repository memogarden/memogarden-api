# Explore survey: Core entity minting + platform routes (phase-3 drain, 2026-12-13)
Subagent survey on f2335a0 basis. Key findings (full detail preserved verbatim below).

## Design-deciding facts
- Core entity.create mints its own uuid4 (policy, system/core/entity.py:10-15,98); NO caller-supplied uuid anywhere.
- External-id mapping precedent: data.refs.<system> on entity.data + json_extract lookup — billy: idx_entity_refs_billy partial unique index (core.sql:60-75) + core.entity.find_by_data(entity_type, filters) natural-key upsert lookup (entity.py:558-607). Drain reuses this shape: data.refs.<app_id> = internal_uuid, NO new index (check-then-insert posture accepted since phase-2 Agent mint).
- Gate wiring: CAPABILITY_ROUTES["app_drain"] currently empty fail-closed (api/middleware/capabilities.py:37-40) — add endpoint name; CLIENT_APP_CAPABILITIES already includes app_drain (enrollments.py:88).
- One Flask app; :7400 vs :8600 per-request via is_platform_request() (platform.py:108-127). RESERVED_TOP_LEVEL includes mg — /mg/drain passes the platform router; /api/* can never serve on :7400.
- Capability gate compares request.endpoint against union of CAPABILITY_ROUTES (decorators.py:126-142); JWT/cookie operator sessions SKIP the gate — drain must self-check agent binding (key.agent_entity_id → Agent with data.app_id, cross-check request app_id).
- Core update = edit verb (set/unset on data, handle_edit handlers/core.py:291); Soil amend = facts. Drain op=amend → Core entity data update.
- handle_create validates type against BASELINE_ENTITY_TYPES minus operator-gated (Scope, identity types) — reuse the same allowed set.
- Schema version 20261211 — no new table/index needed → no bump.
- Write convention: with get_core() as core: with core.write_txn(): ... ; @with_audit handles actor Action facts; publish_event post-commit only.

## Full survey
(See conversation record; key paths:)
- system/core/entity.py:71-132 create; 558-607 find_by_data; 181 supersede; 281 update_data
- api/handlers/core.py:186-253 handle_create; :291 handle_edit
- api/semantic.py:85 semantic_bp url_prefix=/mg; :178 semantic_api; HANDLERS dict :90-123
- api/platform_enrollments.py:45-47 platform bp at /auth/enrollments; main.py:450-452 registration
- api/middleware/decorators.py:101-142 _authenticate_request unpack; :342-375 @auth_required
- api/middleware/api_keys.py:373 verify_api_key_and_get_user; api_keys.agent_entity_id binding
- system/schemas/memogarden/sql/core.sql:60-75 refs.billy index; EXPECTED_SCHEMA_VERSION core/__init__.py:465
