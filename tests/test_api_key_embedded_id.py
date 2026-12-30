"""api#113 — id-embedded API-key verify fast path.

Keys minted after api#113 embed their api_keys.id in the plaintext
(mg_sk_agent_<key_id hex, no dashes>_<secret>): verify routes by id,
checks revocation/expiry BEFORE bcrypt, and pays exactly ONE bcrypt
verify regardless of table position. Legacy 76-char keys keep the
full-table walk (deprecated); an embedded id that parses but matches
no row fails immediately with no walk, so a tampered id is no longer
a walk-amplification vector.
"""

import uuid

import pytest

from api.middleware import api_keys
from utils import hash_chain, isodatetime, secret

KEY_ID = "550e8400-e29b-41d4-a716-446655440000"
PAST = "2020-01-01T00:00:00Z"


@pytest.fixture
def bcrypt_calls(monkeypatch):
    """Record every verify_api_key (bcrypt) call made during a request."""
    calls = []
    original = api_keys.verify_api_key

    def counting(plain_key, key_hash):
        calls.append(plain_key)
        return original(plain_key, key_hash)

    monkeypatch.setattr(api_keys, "verify_api_key", counting)
    return calls


@pytest.fixture
def app_conn():
    """Direct connection to the Flask app's test database (conftest
    patches system.core._create_connection onto the per-test temp file
    while the flask_app fixture is active)."""
    from system.core import _create_connection

    conn = _create_connection()
    yield conn
    conn.close()


def _mint_key(client, auth_headers, name="embedded-key"):
    """Mint a key through the operator endpoint (JWT-gated)."""
    response = client.post("/api-keys/", json={"name": name}, headers=auth_headers)
    assert response.status_code == 201, response.get_json()
    return response.get_json()


def _insert_key(conn, user_id, plain_key):
    """Insert an api_keys row directly, mirroring conftest's
    auth_headers_apikey fixture (entity + api_keys pair)."""
    key_id = str(uuid.uuid4())
    now = isodatetime.now()
    entity_hash = hash_chain.compute_entity_hash(
        entity_type="ApiKey",
        created_at=now,
        updated_at=now,
        previous_hash=None,
    )
    conn.execute(
        """INSERT INTO entity (uuid, type, hash, version, created_at, updated_at, data)
        VALUES (?, 'ApiKey', ?, 1, ?, ?, '{}')""",
        (key_id, entity_hash, now, now),
    )
    conn.execute(
        """INSERT INTO api_keys (id, user_id, name, key_hash, key_prefix, created_at)
        VALUES (?, ?, 'decoy', ?, ?, ?)""",
        (key_id, user_id, api_keys.hash_api_key(plain_key),
         api_keys.get_api_key_prefix(plain_key), now),
    )
    conn.commit()
    return key_id


class TestMintFormat:
    def test_created_key_embeds_its_row_id(self, client, auth_headers):
        data = _mint_key(client, auth_headers)
        parts = data["key"].split("_")
        assert len(parts) == 5  # mg, sk, agent, key id, secret
        assert (parts[0], parts[1], parts[2]) == ("mg", "sk", "agent")
        assert len(parts[3]) == 32  # key id, hyphenless hex
        assert len(parts[4]) == 64  # secret hex
        assert secret.parse_api_key_id(data["key"]) == data["id"]

    def test_prefix_column_unchanged(self, client, auth_headers):
        # key_prefix stays api_key[:12] == "mg_sk_agent_" for every key
        data = _mint_key(client, auth_headers)
        assert data["prefix"] == "mg_sk_agent_"

    def test_derive_enrolled_key_embeds_its_key_id(self):
        # enrollment approval and claim both go through _derive_enrolled_key;
        # the embedded id makes the minted key fast-path routable
        from api.enrollments import _derive_enrolled_key

        key = _derive_enrolled_key("c" * 64, KEY_ID)
        assert secret.parse_api_key_id(key) == KEY_ID


class TestVerifyFastPath:
    def test_new_format_key_single_verify_at_last_position(
        self, client, auth_headers, test_user_app, app_conn, bcrypt_calls
    ):
        # two legacy decoys sit FIRST in walk order; the id-routed key
        # lands LAST — a walk would bcrypt all three rows
        _insert_key(app_conn, test_user_app["id"], secret.generate_api_key())
        _insert_key(app_conn, test_user_app["id"], secret.generate_api_key())
        data = _mint_key(client, auth_headers)

        response = client.get("/auth/me", headers={"X-API-Key": data["key"]})

        assert response.status_code == 200
        assert len(bcrypt_calls) == 1  # one verify, not a walk

    def test_unknown_embedded_id_rejected_without_walk(
        self, client, test_user_app, app_conn, bcrypt_calls
    ):
        # an active legacy row exists (a walk would bcrypt it); an
        # embedded id that parses but matches nothing must 401 with
        # ZERO verifies
        _insert_key(app_conn, test_user_app["id"], secret.generate_api_key())
        stray = secret.generate_api_key(key_id=str(uuid.uuid4()))

        response = client.get("/auth/me", headers={"X-API-Key": stray})

        assert response.status_code == 401
        assert bcrypt_calls == []

    def test_hash_mismatch_fails_closed_without_walk(
        self, client, auth_headers, test_user_app, app_conn, bcrypt_calls
    ):
        data = _mint_key(client, auth_headers)
        # Tamper INSIDE bcrypt's 72-byte input window — secret char #1 at
        # index 45 ("mg_sk_agent_" 12 + id hex 32 + "_" 1). bcrypt ignores
        # input bytes past 72, so a tail-only flip would still authenticate
        # (pre-existing bcrypt property: the legacy 76-char key already had
        # 4 hash-invisible tail chars).
        flipped = "0" if data["key"][45] != "0" else "1"
        wrong_secret = data["key"][:45] + flipped + data["key"][46:]
        # a decoy the legacy walk would try after the hash mismatch
        _insert_key(app_conn, test_user_app["id"], secret.generate_api_key())

        response = client.get("/auth/me", headers={"X-API-Key": wrong_secret})

        assert response.status_code == 401
        assert len(bcrypt_calls) == 1  # the id-matched row only — no fallback

    def test_out_of_window_tamper_rejected(
        self, client, auth_headers, test_user_app, app_conn, bcrypt_calls
    ):
        # api#114: bcrypt's 72-byte window used to leave the last 37
        # secret chars hash-invisible — a beyond-window flip still
        # authenticated. With the sha256 pre-hash every input byte feeds
        # the hash, so flipping the LAST secret char (secret index 63 ==
        # string index 108) now 401s. The tamper keeps the secret
        # hex-valid, so the id still routes: exactly one verify (the
        # dual-verify happens INSIDE verify_password; this fixture
        # counts verify_api_key wrapper calls).
        data = _mint_key(client, auth_headers)
        key = data["key"]
        assert len(key) == 109
        flipped = "0" if key[108] != "0" else "1"
        wrong_secret = key[:108] + flipped
        # a decoy the legacy walk would try after the hash mismatch
        _insert_key(app_conn, test_user_app["id"], secret.generate_api_key())

        response = client.get("/auth/me", headers={"X-API-Key": wrong_secret})

        assert response.status_code == 401
        assert len(bcrypt_calls) == 1  # the id-matched row only — no fallback

    def test_legacy_key_authenticates_via_walk(
        self, client, test_user_app, app_conn, bcrypt_calls
    ):
        legacy = secret.generate_api_key()  # 76 chars, no embedded id
        _insert_key(app_conn, test_user_app["id"], legacy)

        response = client.get("/auth/me", headers={"X-API-Key": legacy})

        assert response.status_code == 200
        assert len(bcrypt_calls) >= 1  # the (deprecated) legacy walk

    def test_expired_new_format_key_rejected_before_bcrypt(
        self, client, auth_headers, app_conn, bcrypt_calls
    ):
        data = _mint_key(client, auth_headers)
        app_conn.execute(
            "UPDATE api_keys SET expires_at = ? WHERE id = ?", (PAST, data["id"])
        )
        app_conn.commit()

        response = client.get("/auth/me", headers={"X-API-Key": data["key"]})

        assert response.status_code == 401
        assert bcrypt_calls == []  # expiry checked before bcrypt

    def test_revoked_new_format_key_rejected_before_bcrypt(
        self, client, auth_headers, app_conn, bcrypt_calls
    ):
        data = _mint_key(client, auth_headers)
        app_conn.execute(
            "UPDATE api_keys SET revoked_at = ? WHERE id = ?",
            (isodatetime.now(), data["id"]),
        )
        app_conn.commit()

        response = client.get("/auth/me", headers={"X-API-Key": data["key"]})

        assert response.status_code == 401
        assert bcrypt_calls == []  # revocation checked before bcrypt

    def test_garbage_key_rejected(self, client, test_user_app, app_conn):
        _insert_key(app_conn, test_user_app["id"], secret.generate_api_key())

        response = client.get("/auth/me", headers={"X-API-Key": "totally-not-a-key"})

        assert response.status_code == 401
