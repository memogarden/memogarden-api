"""api#114 — sha256-pre-hash before bcrypt + legacy dual-verify.

bcrypt truncates its input at 72 bytes, so in the 109-char embedded-id
API key format (mg_sk_agent_<32-hex id>_<64-hex secret>) the last 37
secret chars were hash-invisible — tampering beyond the window still
authenticated (the issue's demonstration). The fix: hash_password
pre-hashes with the sha256 HEXDIGEST (64 ASCII chars — no NUL bytes,
fits the 72-byte window with margin) before bcrypt, and verify_password
tries the pre-hash path first then falls back to direct bcrypt so
legacy hashes at rest keep working. No schema change, no migration.
"""

import hashlib
import uuid

import bcrypt

from api.middleware import api_keys
from api.middleware.service import hash_password, verify_credentials, verify_password
from utils import hash_chain, isodatetime

# Mirrors conftest's settings.bcrypt_work_factor = 4 override — used for
# the legacy hashes minted directly with bcrypt below (bypassing the
# module), so verify cost matches the module's own hashes.
LEGACY_WORK_FACTOR = 4

KEY_ID = "550e8400-e29b-41d4-a716-446655440000"


def _legacy_hash(plain: str) -> str:
    """Mint a hash the PRE-api#114 way: raw bcrypt over the input bytes,
    bypassing the module — exactly what legacy rows at rest hold."""
    salt = bcrypt.gensalt(rounds=LEGACY_WORK_FACTOR)
    return bcrypt.hashpw(plain.encode("utf-8"), salt).decode("utf-8")


def _minted_key() -> str:
    """A 109-char embedded-id key: mg_sk_agent_<32-hex>_<64-hex>."""
    return api_keys.generate_api_key(key_id=KEY_ID)


# ============================================================================
# Matrix 1 — Round-trip: hash_password → verify_password True
# ============================================================================


class TestRoundTrip:
    def test_short_input_round_trip(self):
        h = hash_password("SecurePass123")
        assert verify_password("SecurePass123", h) is True

    def test_over_72_byte_input_round_trip(self):
        # the 109-char api-key shape: 45-char prefix + 64-char secret
        long_input = _minted_key()
        assert len(long_input.encode("utf-8")) == 109
        h = hash_password(long_input)
        assert verify_password(long_input, h) is True

    def test_new_mint_bcrypts_the_hexdigest_not_raw_bytes(self):
        # design pin: the stored hash is of the sha256 hexdigest — the
        # raw input alone does NOT verify against it directly
        plain = "SecurePass123"
        prehash = hashlib.sha256(plain.encode("utf-8")).hexdigest()
        h = hash_password(plain)
        assert bcrypt.checkpw(prehash.encode("utf-8"), h.encode("utf-8"))
        assert not bcrypt.checkpw(plain.encode("utf-8"), h.encode("utf-8"))


# ============================================================================
# Matrix 2 — Beyond-byte-72 tamper fails (the bug shape, flipped)
# ============================================================================


class TestBeyondWindowTamper:
    def test_change_beyond_byte_72_fails(self):
        # pre-fix, a change past bcrypt's 72-byte window authenticated as
        # the original — the api#114 bug shape. Secret index 63 (string
        # index 108) sits 37 bytes beyond the window.
        base = _minted_key()
        tampered = base[:108] + ("0" if base[108] != "0" else "1")
        assert tampered != base

        h = hash_password(base)
        assert verify_password(tampered, h) is False


# ============================================================================
# Matrix 3 — Legacy compat: raw-bcrypt hashes verify via the fallback
# ============================================================================


class TestLegacyCompat:
    def test_legacy_hash_verifies_via_fallback(self):
        legacy = _legacy_hash("SecurePass123")
        assert verify_password("SecurePass123", legacy) is True

    def test_legacy_hash_wrong_input_fails(self):
        # qualification (spec matrix 3): the wrong input differs WITHIN
        # the first 72 bytes — an input differing only beyond byte 72
        # still authenticates against a legacy hash (that information is
        # not in the legacy hash; see the residual test below)
        legacy = _legacy_hash("SecurePass123")
        assert verify_password("WrongPass456", legacy) is False

    def test_legacy_api_key_shaped_hash_verifies_via_api_key(self):
        # an api-key row hashed by the OLD scheme still authenticates
        plain_key = _minted_key()
        legacy = _legacy_hash(plain_key)
        assert api_keys.verify_api_key(plain_key, legacy) is True

    def test_verify_credentials_legacy_user_row(self, db_conn):
        # users-table password flow: a pre-api#114 user row logs in
        password = "LegacyPass123"
        username = "legacyuser"
        user_id = str(uuid.uuid4())
        now = isodatetime.now()
        entity_hash = hash_chain.compute_entity_hash(
            entity_type="User",
            created_at=now,
            updated_at=now,
            previous_hash=None,
        )
        db_conn.execute(
            """INSERT INTO entity (uuid, type, hash, version, created_at, updated_at, data)
            VALUES (?, 'User', ?, 1, ?, ?, '{}')""",
            (user_id, entity_hash, now, now),
        )
        db_conn.execute(
            """INSERT INTO users (id, username, password_hash, is_admin, created_at)
            VALUES (?, ?, ?, ?, ?)""",
            (user_id, username, _legacy_hash(password), True, now),
        )
        db_conn.commit()

        user = verify_credentials(db_conn, username, password)
        assert user is not None
        assert user.id == user_id

        # wrong password on the same legacy row fails
        assert verify_credentials(db_conn, username, "WrongPass456") is None


# ============================================================================
# Matrix 4 — api#114 demonstration flipped (out-of-window tamper fails)
# ============================================================================


class TestApi114DemonstrationFlipped:
    def test_out_of_window_tamper_fails(self):
        # the issue's demonstration, flipped: flip the LAST secret char
        # (secret index 63 == string index 108, beyond byte 72)
        key = _minted_key()
        stored = api_keys.hash_api_key(key)
        tampered = key[:108] + ("0" if key[108] != "0" else "1")
        assert tampered != key

        assert api_keys.verify_api_key(tampered, stored) is False

    def test_in_window_tamper_fails_sanity(self):
        # secret index 0 (string index 45) sits inside the 72-byte
        # window — always failed, sanity check that it still does
        key = _minted_key()
        stored = api_keys.hash_api_key(key)
        flipped = "0" if key[45] != "0" else "1"
        tampered = key[:45] + flipped + key[46:]
        assert tampered != key

        assert api_keys.verify_api_key(tampered, stored) is False

    def test_legacy_hash_accepts_beyond_window_tamper(self):
        # Spec matrix 3 NOTE (amended 2026-12-30): an input differing
        # from the legacy key ONLY beyond byte 72 still authenticates
        # against a LEGACY hash — that information is not contained in
        # the legacy hash, and the fallback must accept it. The property
        # closes only for NEW mints (see test_out_of_window_tamper_fails
        # above); legacy rows shed the residual at rotation (re-mint).
        key = _minted_key()
        legacy = _legacy_hash(key)
        tampered = key[:108] + ("0" if key[108] != "0" else "1")
        assert verify_password(tampered, legacy) is True


# ============================================================================
# Matrix 5 — Wrong credential fails on both mint vintages
# ============================================================================


class TestWrongCredential:
    def test_wrong_input_fails_on_new_mint(self):
        h = hash_password("SecurePass123")
        assert verify_password("WrongPass456", h) is False

    def test_wrong_input_fails_on_legacy_hash(self):
        h = _legacy_hash("SecurePass123")
        assert verify_password("WrongPass456", h) is False

    def test_wrong_over_72_byte_input_fails_on_new_mint(self):
        # a different >72-byte credential must not authenticate even
        # through the legacy fallback (the fallback compares raw bytes
        # against a hash of the hexdigest — mismatch on both paths)
        key = _minted_key()
        stored = api_keys.hash_api_key(key)
        other = _minted_key()
        assert other[:72] != key[:72]  # independent mints differ in-window

        assert verify_password(other, stored) is False
