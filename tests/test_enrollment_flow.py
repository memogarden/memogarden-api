"""App enrollment flow (RFC-018): intake → pending → review → claim → live.

Covers the full lifecycle and its rejected paths (interface testing per
the house rule — every assertion rides HTTP endpoints or the enrollment
row itself, never service internals):

- intake: public (no auth), validation, name-taken, queue depth, rate limit
- review: JWT gating, approve/reject, shrink, scope resolution, name conflicts
- claim: single-show key delivery, wrong token, replay, expiry (410s)
- startup sweep: stale pending + approved-unclaimed (+ minted key revoked)
- E2E: intake → poll → approve → claim → push with the claimed key
"""

import json

import pytest

from api.config import settings
from system.core import get_core
from utils import uid
from utils.scope import resolve_scope_ref

# ============================================================================
# Helpers
# ============================================================================


def _app_conn():
    """A connection to the flask_app fixture's database.

    Resolved at CALL time (not import time): conftest patches
    system.core._create_connection for the duration of each test, and an
    import-time binding would capture the unpatched production resolver.
    """
    from system.core import _create_connection

    return _create_connection()


def _register_push_provider(client, auth_headers, name, capabilities=()):
    """Register a push provider through the JWT-gated break-glass path
    (same pattern as test_provider_push)."""
    payload = {
        "name": name,
        "transport": "push",
        "description": "test push provider",
    }
    if capabilities:
        payload["capabilities"] = list(capabilities)
    response = client.post("/api/v1/providers", json=payload,
                           headers=auth_headers)
    assert response.status_code == 201, response.get_json()
    return response.get_json()


def _enroll(client, name="test-app", **overrides):
    """Public intake with a conventional body; overrides patch the top
    level (pass wants=... to replace the whole wants object)."""
    body = {
        "provider_name": name,
        "display_name": "Test Device",
        "device_fingerprint": "fp-123",
        "wants": {"capabilities": ["provider_push"]},
    }
    body.update(overrides)
    return client.post("/api/v1/enrollments", json=body)


def _approve(client, auth_headers, enrollment_id, body=None):
    return client.post(
        f"/api/v1/enrollments/{enrollment_id}/approve",
        json=body if body is not None else {},
        headers=auth_headers,
    )


def _reject(client, auth_headers, enrollment_id):
    return client.post(
        f"/api/v1/enrollments/{enrollment_id}/reject", headers=auth_headers
    )


def _claim(client, enrollment_id, token):
    return client.post(
        f"/api/v1/enrollments/{enrollment_id}/claim",
        json={"claim_token": token},
    )


def _expire_column(enrollment_id, column):
    """Force a TTL column into the past via direct SQL (the deterministic
    variant of 'patch the TTL setting')."""
    conn = _app_conn()
    try:
        conn.execute(
            f"UPDATE enrollments SET {column} = '2020-01-01T00:00:00+00:00' "
            "WHERE id = ?",
            (enrollment_id,),
        )
        conn.commit()
    finally:
        conn.close()


def _enrollment_row(enrollment_id):
    conn = _app_conn()
    try:
        return conn.execute(
            "SELECT * FROM enrollments WHERE id = ?", (enrollment_id,)
        ).fetchone()
    finally:
        conn.close()


def _key_row(key_id):
    conn = _app_conn()
    try:
        return conn.execute(
            "SELECT * FROM api_keys WHERE id = ?", (key_id,)
        ).fetchone()
    finally:
        conn.close()


@pytest.fixture()
def builtin_scopes(client):
    """Provision the RFC-011 builtin scopes (same as test_provider_push's
    fixture — production seeds them at boot; tests skip that path)."""
    from system.core import ensure_builtin_scopes

    ensure_builtin_scopes()


@pytest.fixture(autouse=True)
def _isolated_rate_limiter():
    """The intake limiter is a module-level window keyed by the test
    client's constant source IP — clear it around every test (same
    isolation pattern as conftest's matchers_tx_index reset)."""
    from api import enrollments as enrollments_service

    enrollments_service.reset_rate_limiter()
    yield
    enrollments_service.reset_rate_limiter()


# ============================================================================
# 1-2. Intake: public, single-show token, validation
# ============================================================================


class TestIntake:
    def test_intake_public_creates_pending_and_returns_token_once(
        self, client
    ):
        response = _enroll(client)
        assert response.status_code == 201, response.get_json()
        body = response.get_json()
        assert body["status"] == "pending"
        assert body["provider_name"] == "test-app"
        assert body["display_name"] == "Test Device"
        assert body["created_at"] and body["expires_at"]
        # The claim token rides ONCE — it is the app's redemption
        # credential, minted at intake (RFC-018 device-flow shape).
        assert body["claim_token"]
        assert json.dumps(body).count(body["claim_token"]) == 1

        row = _enrollment_row(body["id"])
        assert row["status"] == "pending"
        assert row["claim_token_hash"]  # hashed at rest
        assert row["api_key_id"] is None  # nothing minted yet
        assert row["source_ip"]  # intake forensics recorded

    def test_intake_validation(self, client):
        # bad slug
        response = client.post(
            "/api/v1/enrollments",
            json={"provider_name": "Bad App", "display_name": "x"},
        )
        assert response.status_code == 400
        # unknown key capability (Literal vocabulary)
        response = client.post(
            "/api/v1/enrollments",
            json={"provider_name": "vocab-app", "display_name": "x",
                  "wants": {"capabilities": ["admin"]}},
        )
        assert response.status_code == 400
        # extra fields forbidden (strict envelope on a public surface)
        response = client.post(
            "/api/v1/enrollments",
            json={"provider_name": "extra-app", "display_name": "x",
                  "surprise": True},
        )
        assert response.status_code == 400
        # reserved registry name (would collide with POST /providers/run)
        response = client.post(
            "/api/v1/enrollments",
            json={"provider_name": "run", "display_name": "x"},
        )
        assert response.status_code == 400
        # empty wants is valid: fact/File-only app, unrestricted key
        response = client.post(
            "/api/v1/enrollments",
            json={"provider_name": "plain-app", "display_name": "x",
                  "wants": {}},
        )
        assert response.status_code == 201, response.get_json()

    def test_intake_name_taken_by_registered_provider(self, client,
                                                      auth_headers):
        _register_push_provider(client, auth_headers, "taken-app")
        response = _enroll(client, name="taken-app")
        assert response.status_code == 409
        assert "already" in response.get_json()["error"]["message"]

    def test_intake_after_retire_frees_name(self, client, auth_headers):
        """api#117: retiring the registered provider frees the name —
        enrollment intake for it succeeds instead of 409 (the retire
        lane's get_provider 404 IS intake's free-name oracle)."""
        _register_push_provider(client, auth_headers, "retired-app")
        response = client.delete("/api/v1/providers/retired-app",
                                 headers=auth_headers)
        assert response.status_code == 200, response.get_json()
        response = _enroll(client, name="retired-app")
        assert response.status_code == 201, response.get_json()

    def test_intake_queue_depth_429(self, client, monkeypatch):
        monkeypatch.setattr(settings, "enrollment_max_pending", 1)
        first = _enroll(client, name="queue-app-1")
        assert first.status_code == 201, first.get_json()
        second = _enroll(client, name="queue-app-2")
        assert second.status_code == 429
        error = second.get_json()["error"]
        assert error["details"]["code"] == "queue_full"

    def test_intake_rate_limit_429(self, client, monkeypatch):
        monkeypatch.setattr(settings, "enrollment_rate_limit_per_hour", 2)
        assert _enroll(client, name="rl-app-1").status_code == 201
        assert _enroll(client, name="rl-app-2").status_code == 201
        third = _enroll(client, name="rl-app-3")
        assert third.status_code == 429
        error = third.get_json()["error"]
        assert error["type"] == "RateLimited"
        assert error["details"]["code"] == "rate_limited"


# ============================================================================
# 5. Review queue listing
# ============================================================================


class TestReviewList:
    def test_review_list_requires_jwt_and_shows_context(self, client,
                                                        auth_headers):
        response = client.get("/api/v1/enrollments")
        assert response.status_code == 401

        _enroll(client, name="rev-app")
        response = client.get("/api/v1/enrollments", headers=auth_headers)
        assert response.status_code == 200
        data = response.get_json()
        assert data["count"] == 1
        item = data["enrollments"][0]
        assert item["provider_name"] == "rev-app"
        assert item["device_fingerprint"] == "fp-123"
        assert item["source_ip"]  # operator forensics for the review card
        assert item["requested"]["capabilities"] == ["provider_push"]


# ============================================================================
# 3-4, 6-9, 10. Review verbs: approve / reject
# ============================================================================


class TestReviewDecisions:
    def test_approve_requires_jwt(self, client):
        response = _enroll(client, name="gate-app")
        enrollment_id = response.get_json()["id"]
        response = client.post(
            f"/api/v1/enrollments/{enrollment_id}/approve", json={}
        )
        assert response.status_code == 401
        response = client.post(
            f"/api/v1/enrollments/{enrollment_id}/reject"
        )
        assert response.status_code == 401

    def test_approve_mints_provider_and_working_key(self, client,
                                                    auth_headers):
        response = _enroll(
            client, name="minted-app",
            # NO key capabilities → unrestricted key → /auth/me works;
            # the restricted-key paths are covered by the shrink test
            # (403 caps echo) and the full-arc push test.
            wants={"capabilities": [],
                   "provider_capabilities": ["upsert_entities"]},
        )
        body = response.get_json()
        enrollment_id, token = body["id"], body["claim_token"]

        response = _approve(client, auth_headers, enrollment_id)
        assert response.status_code == 200, response.get_json()
        payload = response.get_json()
        # The operator handles no credential material: approve's return is
        # the manifest only (the app holds the intake token).
        assert token not in json.dumps(payload)
        assert payload["enrollment"]["status"] == "approved"

        # provider row minted in the push shape with the requested lanes
        # (provider_capabilities — the key's capabilities are the other axis)
        manifest = client.get("/api/v1/providers/minted-app",
                              headers=auth_headers).get_json()
        assert manifest["transport"] == "push"
        assert manifest["capabilities"] == ["upsert_entities"]

        # claim delivers a key that authenticates
        claimed = _claim(client, enrollment_id, token)
        assert claimed.status_code == 200, claimed.get_json()
        key = claimed.get_json()["api_key"]
        me = client.get("/auth/me", headers={"X-API-Key": key})
        assert me.status_code == 200
        assert me.get_json()["actor_type"] == "api_key"

    def test_shrink_approval_mints_shrunk_caps(self, client, auth_headers):
        response = _enroll(
            client, name="shrink-app",
            wants={"capabilities": ["provider_push", "artifact_write"]},
        )
        body = response.get_json()
        response = _approve(client, auth_headers, body["id"],
                            body={"capabilities": ["artifact_write"]})
        assert response.status_code == 200
        assert (response.get_json()["enrollment"]["approved"]["capabilities"]
                == ["artifact_write"])

        claimed = _claim(client, body["id"], body["claim_token"])
        assert claimed.status_code == 200
        key = claimed.get_json()["api_key"]
        # A restricted key is capability-gated: /auth/me denies with the
        # minted capability set in the envelope — the shrink held.
        me = client.get("/auth/me", headers={"X-API-Key": key})
        assert me.status_code == 403
        assert (me.get_json()["error"]["details"]["capabilities"]
                == ["artifact_write"])

    def test_scope_grants_flow_to_claimed_key(self, client, auth_headers,
                                              builtin_scopes):
        with get_core() as core:
            personal_uuid = resolve_scope_ref(core._conn, "personal")
        response = _enroll(
            client, name="grants-app", wants={"scope_grants": ["personal"]}
        )
        body = response.get_json()
        response = _approve(client, auth_headers, body["id"],
                            body={"scope_grants": ["personal"]})
        assert response.status_code == 200, response.get_json()

        claimed = _claim(client, body["id"], body["claim_token"])
        assert claimed.status_code == 200
        result = claimed.get_json()
        assert len(result["scope_grants"]) == 1
        assert uid.strip_prefix(result["scope_grants"][0]) == uid.strip_prefix(
            personal_uuid
        )

        key = result["api_key"]
        me = client.get("/auth/me", headers={"X-API-Key": key})
        assert me.status_code == 200
        grants = me.get_json()["grants"]
        assert len(grants) == 1
        assert uid.strip_prefix(grants[0]["scope_uuid"]) == uid.strip_prefix(
            personal_uuid
        )

    def test_approve_unknown_scope_ref_400_stays_pending(self, client,
                                                         auth_headers):
        response = _enroll(
            client, name="badscope-app", wants={"scope_grants": ["no-such"]}
        )
        enrollment_id = response.get_json()["id"]
        response = _approve(client, auth_headers, enrollment_id)
        assert response.status_code == 400
        assert "no-such" in response.get_json()["error"]["message"]
        assert _enrollment_row(enrollment_id)["status"] == "pending"

    def test_approve_name_conflict_409_stays_pending(self, client,
                                                     auth_headers):
        response = _enroll(client, name="freename-app")
        enrollment_id = response.get_json()["id"]
        # Meanwhile the name is registered through the break-glass path.
        _register_push_provider(client, auth_headers, "freename-app")
        response = _approve(client, auth_headers, enrollment_id)
        assert response.status_code == 409
        assert _enrollment_row(enrollment_id)["status"] == "pending"

    def test_reject_lifecycle(self, client, auth_headers):
        response = _enroll(client, name="reject-app")
        enrollment_id = response.get_json()["id"]
        response = _reject(client, auth_headers, enrollment_id)
        assert response.status_code == 200
        assert response.get_json()["enrollment"]["status"] == "rejected"
        assert client.get(
            f"/api/v1/enrollments/{enrollment_id}"
        ).get_json()["status"] == "rejected"
        # decided rows are terminal for review
        response = _reject(client, auth_headers, enrollment_id)
        assert response.status_code == 409
        response = _approve(client, auth_headers, enrollment_id)
        assert response.status_code == 409


# ============================================================================
# 11. The full arc: intake → poll → approve → claim → push
# ============================================================================


class TestFullArc:
    def test_intake_poll_approve_claim_push(self, client, auth_headers):
        response = _enroll(
            client, name="e2e-app",
            wants={"capabilities": ["provider_push"],
                   "provider_capabilities": ["upsert_entities"]},
        )
        body = response.get_json()
        enrollment_id, token = body["id"], body["claim_token"]

        # pending poll: no credential material, no request detail
        status = client.get(f"/api/v1/enrollments/{enrollment_id}")
        assert status.status_code == 200
        poll = status.get_json()
        assert poll["status"] == "pending"
        for forbidden in ("api_key", "claim_token", "claim_token_hash",
                          "requested", "approved", "source_ip"):
            assert forbidden not in poll

        # claim before approval → 409 not_approved
        response = _claim(client, enrollment_id, token)
        assert response.status_code == 409

        response = _approve(client, auth_headers, enrollment_id)
        assert response.status_code == 200
        poll = client.get(f"/api/v1/enrollments/{enrollment_id}").get_json()
        assert poll["status"] == "approved"

        # wrong token → 403
        response = _claim(client, enrollment_id, "wrong-token")
        assert response.status_code == 403
        assert (response.get_json()["error"]["details"]["code"]
                == "invalid_claim_token")

        # right token → the key, once
        response = _claim(client, enrollment_id, token)
        assert response.status_code == 200, response.get_json()
        claimed = response.get_json()
        assert claimed["api_key"].startswith("mg_sk_")
        assert claimed["key_id"]
        assert claimed["provider_name"] == "e2e-app"
        assert claimed["capabilities"] == ["provider_push"]

        # replay → 409 already_claimed; status locks
        response = _claim(client, enrollment_id, token)
        assert response.status_code == 409
        assert (response.get_json()["error"]["details"]["code"]
                == "already_claimed")
        poll = client.get(f"/api/v1/enrollments/{enrollment_id}").get_json()
        assert poll["status"] == "claimed"

        # post-claim the stored hash is gone: the derived key is
        # unreconstructable even given the server secret (parent review —
        # the derivation window must close at claim)
        from system.core import _create_connection as _cc

        conn = _cc()
        try:
            hash_row = conn.execute(
                "SELECT claim_token_hash FROM enrollments WHERE id = ?",
                (enrollment_id,),
            ).fetchone()
        finally:
            conn.close()
        assert hash_row["claim_token_hash"] is None

        # the claimed key pushes — enrolled authority is indistinguishable
        # from hand-registered authority in enforcement
        push = client.post(
            "/api/v1/providers/e2e-app/push",
            json={"events": [{"type": "Message",
                              "data": {"text": "hello"},
                              "metadata": {}}]},
            headers={"X-API-Key": claimed["api_key"]},
        )
        assert push.status_code == 200, push.get_json()
        assert push.get_json()["status"] == "success"
        assert push.get_json()["detail"]["facts_inserted"] == 1


# ============================================================================
# 12-13. Expiry: pending TTL, approved-unclaimed claim TTL (410s)
# ============================================================================


class TestExpiry:
    def test_expired_pending_410_on_approve_and_claim(self, client,
                                                      auth_headers):
        response = _enroll(client, name="old-app")
        body = response.get_json()
        _expire_column(body["id"], "expires_at")

        response = _approve(client, auth_headers, body["id"])
        assert response.status_code == 410
        assert response.get_json()["error"]["type"] == "Expired"
        assert _enrollment_row(body["id"])["status"] == "expired"

        # claim on the expired row → 410
        response = _claim(client, body["id"], body["claim_token"])
        assert response.status_code == 410

    def test_approved_unclaimed_past_claim_ttl(self, client, auth_headers):
        response = _enroll(client, name="stale-claim-app")
        body = response.get_json()
        assert _approve(client, auth_headers, body["id"]).status_code == 200
        _expire_column(body["id"], "claim_expires_at")

        response = _claim(client, body["id"], body["claim_token"])
        assert response.status_code == 410

        row = _enrollment_row(body["id"])
        assert row["status"] == "expired"
        # the minted-but-never-delivered key was revoked with the row
        key_row = _key_row(row["api_key_id"])
        assert key_row["revoked_at"] is not None

        # re-approval of a decided row → 409 (re-review = new enrollment)
        response = _approve(client, auth_headers, body["id"])
        assert response.status_code == 409

    def test_startup_sweep_expires_stale(self, client, auth_headers):
        from api.enrollments import expire_stale_enrollments

        stale_pending = _enroll(client, name="sweep-pending").get_json()
        _expire_column(stale_pending["id"], "expires_at")

        stale_approved = _enroll(client, name="sweep-approved").get_json()
        assert _approve(
            client, auth_headers, stale_approved["id"]
        ).status_code == 200
        _expire_column(stale_approved["id"], "claim_expires_at")

        fresh = _enroll(client, name="sweep-fresh").get_json()

        flipped = expire_stale_enrollments()
        assert flipped == 2
        assert _enrollment_row(stale_pending["id"])["status"] == "expired"
        expired_approved = _enrollment_row(stale_approved["id"])
        assert expired_approved["status"] == "expired"
        assert _key_row(expired_approved["api_key_id"])["revoked_at"]
        assert _enrollment_row(fresh["id"])["status"] == "pending"


# ============================================================================
# 17. Status surface: unknown id, material never exposed
# ============================================================================


class TestStatusSurface:
    def test_unknown_enrollment_404(self, client):
        response = client.get("/api/v1/enrollments/00000000-0000-0000-0000-000000000000")
        assert response.status_code == 404


# ============================================================================
# Console review card (RFC-018 §8): the page renders, nav entry rides
# ============================================================================


class TestConsoleCard:
    def test_console_page_renders_with_nav(self, client):
        page = client.get("/console/enrollments")
        assert page.status_code == 200
        body = page.get_data(as_text=True)
        assert "Pending review" in body
        assert "/console/enrollments" in body
        assert "badgeEnrollments" in body
        # the base chrome (with the new nav entry) still renders elsewhere
        providers = client.get("/console/providers")
        assert providers.status_code == 200
        assert "console/enrollments" in providers.get_data(as_text=True)

