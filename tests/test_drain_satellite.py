"""Satellite drain lane tests (api#115, satellite handshake spec §5
data path).

The enrolled satellite's data path rides POST /mg/drain: its approval
mint grants ``app_drain`` approval-side (the device requests only
``provider_push`` — frozen wire contract, intake vocabulary untouched),
and the lane dispatch admits the satellite's UNBOUND key through a
sub-lane keyed on the providers row's config ``type: "satellite"`` —
the provider row IS the authority (retire/delete it and the key falls
through to the app-key lane's ``drain_unbound_key`` rejection, fail
closed). Provenance stamps ``lane = "satellite"`` with ``actor`` = the
provider name.

Covers:

- satellite E2E: satellite intake (verify-before-sign payload signed
  for THIS instance) → approve → claim → drain as ``app_id`` the
  capability participant — 200/mapped, provenance lane/actor;
- approval grant: minted capabilities = requested ∪ {app_drain}, and
  an empty request still mints a RESTRICTED key (["app_drain"] exactly
  — the union guarantee);
- the grant is satellite-scoped: a plain provider_node approval grants
  NO app_drain (its key stays capability_denied at the gate);
- participant allowlist: a non-empty ``drain_participants`` list in
  the provider row's config pins the drainable app_ids
  (``drain_participant_mismatch`` off-list);
- non-satellite enrolled-shaped unbound keys keep today's exact
  ``drain_unbound_key`` rejection (config without ``type:`` satellite
  falls through — crafted rows, since no live mint produces that
  shape);
- fail closed: a satellite whose provider row is deleted is no longer
  admitted.

House rules: no mocks — real Flask test client, real databases via the
conftest fixtures, real crypto for the verify-before-sign payload.
"""

import base64
import hashlib
import json
from datetime import UTC, datetime, timedelta

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
    PublicFormat,
)
from cryptography.x509.oid import NameOID

from api import instance_identity as ii
from api.config import settings
from api.middleware.platform import get_instance_id
from utils import isodatetime

from tests.test_drain import (
    _batch,
    _create,
    _drain,
    _entity_by_ref,
)
from tests.test_enroll_app_local import (
    _app_conn,
    _key_row,
)


@pytest.fixture(autouse=True)
def _isolated_rate_limiter():
    """Same per-test reset as test_drain.py — the intake limiter is
    module-level state keyed by the test client's constant source IP,
    and this file enrolls satellites."""
    from api import enrollments as enrollments_service

    enrollments_service.reset_rate_limiter()
    yield
    enrollments_service.reset_rate_limiter()


@pytest.fixture(autouse=True)
def _satellite_ca(tmp_path, monkeypatch):
    """A throwaway internal CA for the approval mint (satellite spec
    §4: approval signs the TLS leaf with the internal CA under
    settings.tls_dir) — both custody dirs are read at CALL time, so the
    monkeypatch needs no app rebuild. identity_dir joins the tmp
    posture so a test-run instance-identity mint never lands in the
    operator's real custody dir."""
    tls_dir = tmp_path / "tls"
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca_name = x509.Name(
        [x509.NameAttribute(NameOID.COMMON_NAME, "MemoGarden Test CA")]
    )
    now = datetime.now(UTC)
    ca_cert = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(hours=1))
        .not_valid_after(now + timedelta(days=3650))
        .add_extension(
            x509.BasicConstraints(ca=True, path_length=None), critical=True
        )
        .sign(ca_key, hashes.SHA256())
    )
    tls_dir.mkdir(parents=True, exist_ok=True)
    (tls_dir / "ca.key").write_bytes(
        ca_key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption())
    )
    (tls_dir / "ca.crt").write_bytes(ca_cert.public_bytes(Encoding.PEM))
    monkeypatch.setattr(settings, "tls_dir", str(tls_dir))
    monkeypatch.setattr(settings, "identity_dir", str(tmp_path / "identity"))


# ============================================================================
# Helpers (conventions from test_satellite_vectors / test_enroll_app_local)
# ============================================================================


def _satellite_payload() -> dict:
    """A valid verify-before-sign payload (satellite spec §3/§4): fresh
    Ed25519 identity key, P-256 CSR, the mint self-signature over the
    rebuilt mint string v2 with THIS instance's id."""
    app_key = Ed25519PrivateKey.generate()
    app_pubkey = base64.b64encode(
        app_key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    ).decode("ascii")
    csr_key = ec.generate_private_key(ec.SECP256R1())
    csr = (
        x509.CertificateSigningRequestBuilder()
        .subject_name(x509.Name([]))
        .sign(csr_key, hashes.SHA256())
    )
    csr_pem = csr.public_bytes(Encoding.PEM).decode("ascii")
    spki = csr.public_key().public_bytes(
        Encoding.DER, PublicFormat.SubjectPublicKeyInfo
    )
    tls_spki_hash = hashlib.sha256(spki).hexdigest()
    ext = "{}"
    message = ii.mint_string_v2(
        get_instance_id(), app_pubkey, tls_spki_hash, ii.ext_hash(ext)
    )
    mint_sig = base64.b64encode(app_key.sign(message.encode("ascii"))).decode(
        "ascii"
    )
    return {
        "app_pubkey": app_pubkey,
        "mint_sig": mint_sig,
        "ext": ext,
        "tls_spki_hash": tls_spki_hash,
        "csr_pem": csr_pem,
    }


def _satellite_enroll_approve_claim(client, auth_headers, name,
                                    capabilities=("provider_push",)):
    """The full satellite arc for one device: intake (type: satellite,
    verify-before-sign payload) → approve (JWT) → claim. Returns the
    claim response dict (api_key, key_id, capabilities, attestation,
    tls_leaf_pem, attestation_id)."""
    body = {
        "provider_name": name,
        "display_name": "Test Satellite",
        "device_fingerprint": "fp-satellite",
        "wants": {"capabilities": list(capabilities)},
        "target_class": "provider_node",
        "type": "satellite",
        **_satellite_payload(),
    }
    enrolled = client.post("/api/v1/enrollments", json=body)
    assert enrolled.status_code == 201, enrolled.get_json()
    enroll_body = enrolled.get_json()
    approval = client.post(
        f"/api/v1/enrollments/{enroll_body['id']}/approve",
        json={},
        headers=auth_headers,
    )
    assert approval.status_code == 200, approval.get_json()
    claimed = client.post(
        f"/api/v1/enrollments/{enroll_body['id']}/claim",
        json={"claim_token": enroll_body["claim_token"]},
    )
    assert claimed.status_code == 200, claimed.get_json()
    return claimed.get_json()


def _provider_row(name):
    conn = _app_conn()
    try:
        return conn.execute(
            "SELECT * FROM providers WHERE name = ?", (name,)
        ).fetchone()
    finally:
        conn.close()


def _add_drain_participants(name, participants):
    """Operator-side config edit: merge a drain_participants allowlist
    into the satellite provider row's config (the mint writes type +
    attestation_id; the allowlist is the operator's drain policy)."""
    config = json.loads(_provider_row(name)["config"])
    config["drain_participants"] = list(participants)
    conn = _app_conn()
    try:
        conn.execute(
            "UPDATE providers SET config = ? WHERE name = ?",
            (json.dumps(config), name),
        )
        conn.commit()
    finally:
        conn.close()


def _craft_enrolled_unbound_key(name, capabilities):
    """An enrolled-shaped UNBOUND key + a NON-satellite provider row
    (config '{}' — no type), inserted straight into the DB. No live
    mint produces this shape (a provider_node approval rejects
    app_drain at the class check; client_app keys are bound) — the
    crafted rows pin the lane DISPATCH's fall-through, not the mint.
    Same insert shapes as conftest's auth_headers_apikey and the
    enrollment mint."""
    from api.middleware.api_keys import get_api_key_prefix, hash_api_key
    from utils import hash_chain, secret

    raw_key = secret.generate_api_key()
    key_id = secret.generate_uuid()
    now = isodatetime.now()
    conn = _app_conn()
    try:
        user_id = conn.execute(
            "SELECT id FROM users WHERE username = 'testuser'"
        ).fetchone()[0]
        entity_hash = hash_chain.compute_entity_hash(
            entity_type="ApiKey", created_at=now, updated_at=now,
            previous_hash=None,
        )
        conn.execute(
            """INSERT INTO entity (uuid, type, hash, version, created_at,
               updated_at, data) VALUES (?, 'ApiKey', ?, 1, ?, ?, '{}')""",
            (key_id, entity_hash, now, now),
        )
        conn.execute(
            """INSERT INTO api_keys (id, user_id, name, description,
               key_hash, key_prefix, agent_entity_id, grants,
               capabilities, expires_at, created_at)
               VALUES (?, ?, ?, ?, ?, ?, NULL, '[]', ?, NULL, ?)""",
            (
                key_id,
                user_id,
                f"enrolled:{name}",
                f"api#115 crafted non-satellite enrolled key ({name})",
                hash_api_key(raw_key),
                get_api_key_prefix(raw_key),
                json.dumps(list(capabilities)),
                now,
            ),
        )
        conn.execute(
            """INSERT INTO providers (name, module, class, transport,
               interval, enabled, description, config, capabilities,
               registered_at)
               VALUES (?, '', '', 'push', 3600, 1, ?, '{}', '[]', ?)""",
            (name, f"api#115 crafted non-satellite provider ({name})", now),
        )
        conn.commit()
    finally:
        conn.close()
    return raw_key


# ============================================================================
# 1. Satellite lane drain (api#115)
# ============================================================================


class TestSatelliteLaneDrain:
    def test_satellite_key_drains_and_stamps_provenance(
        self, client, auth_headers
    ):
        """The satellite's claimed key drains with app_id = the
        capability participant: 200, mapped, and the minted entity's
        drain provenance carries lane "satellite" + actor = the
        provider name (handshake spec §5 data path)."""
        claimed = _satellite_enroll_approve_claim(
            client, auth_headers, "billysat"
        )
        response = _drain(
            client, claimed["api_key"], _batch([_create("u-1")], app_id="billy")
        )
        assert response.status_code == 200, response.get_json()
        results = response.get_json()["results"]
        assert results[0]["status"] == "mapped"
        assert results[0]["global_uuid"].startswith("core_")

        entity = _entity_by_ref("billy", "u-1")
        assert entity is not None
        drain_block = json.loads(entity["data"])["drain"]
        assert drain_block["lane"] == "satellite"
        assert drain_block["actor"] == "billysat"
        assert drain_block["device"] == "test-device"

    def test_replay_on_satellite_lane_is_duplicate(self, client, auth_headers):
        """Idempotency is lane-agnostic: replaying the same internal
        uuid through the satellite lane stays a duplicate (spec §7.3)."""
        claimed = _satellite_enroll_approve_claim(
            client, auth_headers, "replaysat"
        )
        body = _batch([_create("u-1")], app_id="billy")
        first = _drain(client, claimed["api_key"], body)
        assert first.status_code == 200
        replay = _drain(client, claimed["api_key"], body)
        assert replay.status_code == 200
        result = replay.get_json()["results"][0]
        assert result["status"] == "duplicate"
        assert result["global_uuid"] == (
            first.get_json()["results"][0]["global_uuid"]
        )


# ============================================================================
# 2. Approval-side app_drain grant
# ============================================================================


class TestSatelliteApprovalGrant:
    def test_granted_alongside_requested_provider_push(
        self, client, auth_headers
    ):
        """The minted key's capability set = requested ∪ {app_drain}:
        the device asked only provider_push (frozen wire contract), the
        grant is approval-side (handshake spec §5, api#115)."""
        claimed = _satellite_enroll_approve_claim(
            client, auth_headers, "capsat"
        )
        assert claimed["capabilities"] == ["provider_push", "app_drain"]
        key_row = _key_row(claimed["key_id"])
        assert json.loads(key_row["capabilities"]) == [
            "provider_push",
            "app_drain",
        ]

    def test_empty_request_still_mints_restricted(self, client, auth_headers):
        """The union guarantee: a satellite intake requesting NO
        capabilities still mints a RESTRICTED key — ["app_drain"]
        exactly, never the unrestricted empty set."""
        claimed = _satellite_enroll_approve_claim(
            client, auth_headers, "emptysat", capabilities=[]
        )
        assert claimed["capabilities"] == ["app_drain"]
        key_row = _key_row(claimed["key_id"])
        assert json.loads(key_row["capabilities"]) == ["app_drain"]

    def test_non_satellite_approval_grants_no_app_drain(
        self, client, auth_headers
    ):
        """The grant is satellite-scoped: a plain provider_node approval
        keeps the requested set verbatim (no app_drain — its key stays
        capability_denied at the gate, today's posture byte-identical)."""
        body = {
            "provider_name": "plainpush",
            "display_name": "Plain Provider",
            "device_fingerprint": "fp-plain",
            "wants": {"capabilities": ["provider_push"]},
        }
        enrolled = client.post("/api/v1/enrollments", json=body)
        assert enrolled.status_code == 201, enrolled.get_json()
        enroll_body = enrolled.get_json()
        approval = client.post(
            f"/api/v1/enrollments/{enroll_body['id']}/approve",
            json={},
            headers=auth_headers,
        )
        assert approval.status_code == 200, approval.get_json()
        claimed = client.post(
            f"/api/v1/enrollments/{enroll_body['id']}/claim",
            json={"claim_token": enroll_body["claim_token"]},
        )
        assert claimed.status_code == 200, claimed.get_json()
        claimed_body = claimed.get_json()
        assert claimed_body["capabilities"] == ["provider_push"]
        response = _drain(
            client, claimed_body["api_key"], _batch([], app_id="plainpush")
        )
        assert response.status_code == 403
        assert (
            response.get_json()["error"]["details"]["code"]
            == "capability_denied"
        )


# ============================================================================
# 3. Participant allowlist + fail-closed dispatch
# ============================================================================


class TestSatelliteParticipantPolicy:
    def test_allowlist_member_drains_off_list_403(self, client, auth_headers):
        """A non-empty drain_participants list in the provider row's
        config pins the drainable app_ids (core never sees the
        capability document — this config policy IS the verification):
        on-list drains, off-list is a 403 drain_participant_mismatch."""
        claimed = _satellite_enroll_approve_claim(
            client, auth_headers, "allowsat"
        )
        _add_drain_participants("allowsat", ["tada"])

        ok = _drain(
            client, claimed["api_key"], _batch([_create("t-1")], app_id="tada")
        )
        assert ok.status_code == 200, ok.get_json()
        assert ok.get_json()["results"][0]["status"] == "mapped"

        denied = _drain(client, claimed["api_key"], _batch([], app_id="billy"))
        assert denied.status_code == 403
        error = denied.get_json()["error"]
        assert error["details"]["code"] == "drain_participant_mismatch"
        assert error["details"]["provider"] == "allowsat"

    def test_non_satellite_enrolled_key_keeps_unbound_rejection(
        self, client, auth_headers
    ):
        """An enrolled-shaped unbound key whose provider config has no
        satellite type is NOT the satellite lane: it falls through to
        the app-key lane and keeps today's exact drain_unbound_key
        code (crafted rows — no live mint produces this shape)."""
        raw_key = _craft_enrolled_unbound_key("plainnode", ["app_drain"])
        response = _drain(
            client, raw_key, _batch([], app_id="plainnode")
        )
        assert response.status_code == 403
        assert (
            response.get_json()["error"]["details"]["code"]
            == "drain_unbound_key"
        )

    def test_provider_row_deleted_fails_closed(self, client, auth_headers):
        """Fail closed: retiring/deleting the provider row un-admits the
        satellite key — the lookup misses, the dispatch falls through,
        and the key gets the unbound rejection instead of draining."""
        claimed = _satellite_enroll_approve_claim(
            client, auth_headers, "gonesat"
        )
        conn = _app_conn()
        try:
            conn.execute("DELETE FROM providers WHERE name = ?", ("gonesat",))
            conn.commit()
        finally:
            conn.close()
        response = _drain(
            client, claimed["api_key"], _batch([_create("u-1")], app_id="billy")
        )
        assert response.status_code == 403
        assert (
            response.get_json()["error"]["details"]["code"]
            == "drain_unbound_key"
        )
