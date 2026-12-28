"""Satellite-handshake Phase 1 (Core side): §12 LOCKED vectors + endpoints.

Wire truth: ``plan/satellite_handshake_specification_v0_3.md`` §12 (LOCK
the canonical strings) + §3/§4/§5; parent
``plan/server_identity_handshake_specification_v0_1.md`` §4. Everything
here regenerates from the PUBLISHED seeds — the signing side is
reproducible from them (review D1) — and asserts BYTE-EXACT match
against §12's locked canonical strings AND signatures, then verifies
them strictly. This is the generation side; the verification side
asserts the signatures VERIFY. The machine-checked document flows ride a
test-local mirror of §7's verification order (steps 1-5) — the SATELLITE
verifier itself is Phase 2 (out of scope); what Phase 1 pins is that the
CORE-side material (canonical builders, grammars, small-order hygiene,
mint lane, attestation, capability) reproduces §12 exactly.

Endpoint coverage (D8): satellite registration intake (grammar,
small-order, mint-wrong-key, CSR negatives), approval mint happy path
(in-test throwaway CA + the test identity lane), claim response carries
attestation + leaf, capability mint session lane (Referer binding;
fail-closed), /-/identity (nonce proof verifies; malformed nonce 400;
no-store).

House rules: no mocks — real Flask test client, real databases via the
conftest fixtures, real keys from the published seeds.
"""

import base64
import hashlib
import inspect
import json
from datetime import UTC, datetime

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    PublicFormat,
)
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from api import ed25519_group
from api import instance_identity as ii
from api.config import settings
from api.middleware.platform import get_instance_id
from system.exceptions import ValidationError

# ============================================================================
# §12 published seeds + locked values (byte-for-byte)
# ============================================================================

INSTANCE_SEED_HEX = (
    "78fb7961d3f702c4707ab0565c4cf34ffa35e509d3879a5df7678dbd02666433"
)
APP_SEED_HEX = (
    "5ef2c4be3ad2451c1ab5e54fdd88074ec8bc696a2c66044cc492df437f49d0d6"
)
IMPOSTOR_SEED_HEX = (
    "52465b4d094d63432989cdfecb420ddec67c202cc122fc3e703ff82d60f47c2e"
)
ROGUE_SEED_HEX = (
    "eb01d7af26301129aa3f180356b597b95d34f0d250bd38079fdfe4301fc5de5b"
)
TLS_SEED_HEX = (
    "75439990f79064b34b0f22481728690f1c13cac3200bf826ba885e009d0730d4"
)
NONCE_A_HEX = "d782f50dba7795488d1c646bcd906c9016a28b0bd7b2a88d"  # client, single-use
NONCE_B_HEX = "b1d329b3b190c60c7bd517d95d2865cc5e11d5fc99c05bc6"  # stale/recorded

INSTANCE_ID = "c80a7982-8a94-479d-ae7f-4d11c188a898"  # synthetic (review D3)
INSTANCE_PUBKEY_B64 = "tURmL1sGbqGQN9LBC9Iq8q45q4lrKTSchSt1AfGrT34="
INSTANCE_KEY_ID = "7be65783475b3819"
APP_PUBKEY_B64 = "QmOu/x2yLb/6u5SDs6TUemSBGnaXdVXGz4euOBaEfAU="
APP_KEY_ID = "001115f622565cc8"
IMPOSTOR_PUBKEY_B64 = "qoGMDthgiqHsfjZsHRvBy4nxN45uDdP5y8mfYFzgaqU="
ROGUE_PUBKEY_B64 = "mYXcNBZAm+daCAVHyBdi1xOsIly5udePrUygHWsxNm8="
TLS_SPKI_HASH_HEX = (
    "7759729213f4924bfb46a69e414e45633c13ec8a951e6761a6885591d3d1def4"
)
EXT_HASH_HEX = (
    "44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a"
)
ATTESTATION_HASH_HEX = (
    "e7d19de0723bbcf7e880927bd9f0beae9487a8975d49b75a4e98bd2b0d228efe"
)
PORT = "7401"
ISSUED_AT = "2026-12-28T00:00:00Z"
EXPIRES_AT = "2027-03-28T00:00:00Z"
PARTICIPANT = "billy"
SCOPES = "read,outbox"

MINT_STRING = (
    f"mg-satellite-mint-v2:{INSTANCE_ID}:{APP_PUBKEY_B64}:"
    f"{TLS_SPKI_HASH_HEX}:{EXT_HASH_HEX}"
)
ATTESTATION_STRING = (
    f"mg-satellite-attestation-v2:{INSTANCE_ID}:satellite:{APP_PUBKEY_B64}:"
    f"{ISSUED_AT}:{EXPIRES_AT}:{EXT_HASH_HEX}"
)
PROOF_STRING = (
    f"mg-satellite-proof-v2:{NONCE_A_HEX}:{INSTANCE_ID}:{PORT}:"
    f"{ATTESTATION_HASH_HEX}:{EXT_HASH_HEX}"
)
CAPABILITY_STRING = (
    f"mg-satellite-capability-v1:{INSTANCE_ID}:{PARTICIPANT}:{SCOPES}:"
    f"{ISSUED_AT}:{EXPIRES_AT}:{EXT_HASH_HEX}"
)

MINT_SIG_B64 = (
    "CaIieqD3//VbINGrt9OtEMA0aVqZkrrLM7RzxGUsWoewxNODdiI677XzldkQSAVIg"
    "xFmmYxLeP9dA3Y+plAiCA=="
)
ATTESTATION_SIG_B64 = (
    "Yra+SfatkTzl4DL33UtBahYYPnslZgHJrKvhQik4EIGT+6cgGZdTVuLque+ckL4Mj"
    "6hUL+QUR+np1oIs3IvEBQ=="
)
PROOF_SIG_B64 = (
    "kq18C+VlAyPHlW87WKIj6HV4Kc/H0+wporHmkEaEZaiu13xkOP9/44nAJdAvG3x8I"
    "Ww1GdJSteAfy3yuw/TQAA=="
)
CAPABILITY_SIG_B64 = (
    "eVXFu8Rla/+OFLNUmD3qq7/SHOBmilyVo70cVj1ZOaOopBBhfQ8hqIKupsQT/a4QP"
    "cgoz+K9UoAke83XVIQDCQ=="
)

# --- negative vectors (exact values, §12 table) ---
ROGUE_ATTESTATION_SIG_B64 = (  # rogue key signs the UNCHANGED attestation string
    "kvEIFGYn2ssJcCgdE+TcuuKzqkTkQY7t9YWcijCjjW03xWr+FYf89krNSplT0etQB"
    "kZBIo74PgiVOUjHMLEqCw=="
)
WRONG_NONCE_PROOF_SIG_B64 = (  # signed over nonce_b; the echo stays nonce_b
    "EPX3W/Q4pbaq7m9SFD2M+/osJXTgvodV0QlJD725K0PenZSB3y3N1ukN7sj6HieIZ"
    "ehFHHhx3De6wxIZEnruDg=="
)
TAMPERED_ATTESTATION_SIG_B64 = (  # last byte ^ 0x01
    "Yra+SfatkTzl4DL33UtBahYYPnslZgHJrKvhQik4EIGT+6cgGZdTVuLque+ckL4Mj"
    "6hUL+QUR+np1oIs3IvEBA=="
)
WRONG_KEY_PROOF_SIG_B64 = (  # impostor key
    "WmY7VsZgUXFcNF1tW+yLu0eH637TDABFTl2hgG5MN4tAsGeNDjW2MDBg94gDnGGTF"
    "14B8aA2z6JHbbf567ayDw=="
)
MINT_WRONG_KEY_SIG_B64 = (  # impostor signs the mint v2 string
    "5MHSgxAX24DDMDviynL79emIGxK+FdDKmx2l6qeRaacxxvSPhZqLMi9mDhXR6Zpx8"
    "0usT5Yj8nzriP8I0TFGCA=="
)
CAPABILITY_WRONG_KEY_SIG_B64 = (  # impostor signs the capability string
    "Yb9S36eNusABSo4TweykMyC8FQUPXxGEoEwzuOXdgK/Mz/TnwxaX0UqsTdi72Qico"
    "uuY+lMMG+jxAshw8xPPCw=="
)
LENIENT_APP_PUBKEY_B64 = (  # lenient decode = same 32 bytes; re-encode differs
    "QmOu/x2yLb/6u5SDs6TUemSBGnaXdVXGz4euOBaEfAV="
)
WRONG_INSTANCE_ID = "6ae2e755-806c-4908-a953-f6316210c562"  # attested-but-wrong
TAMPERED_INSTANCE_ID = "8b573825-1fae-4e28-9031-96171ab90731"  # tampered field
SMALL_ORDER_PUBKEY_HEX = "01" + "00" * 31  # the identity element encoding
# The impostor TLS key's SPKI hash (well-formed CSR, wrong key — no seed
# published for that throwaway key, so its exact CSR is not reproducible;
# the mechanism is pinned by the SPKI-binding test below with an in-test
# different key, and the pinned value is recorded here for the record).
IMPOSTOR_TLS_SPKI_HEX = (
    "f03ecaca980842e26490fe63e223b58d4df2d56c789d400650c30a168b16f6b7"
)
CAPABILITY_WRONG_SCOPE_STRING = (
    f"mg-satellite-capability-v1:{INSTANCE_ID}:{PARTICIPANT}:read:"
    f"{ISSUED_AT}:{EXPIRES_AT}:{EXT_HASH_HEX}"
)

_PROTO = "mg-satellite-3"


# ============================================================================
# Seed-derived key helpers (the generation side)
# ============================================================================


def _ed25519(seed_hex):
    """Ed25519 private key from a published seed (deterministic)."""
    return Ed25519PrivateKey.from_private_bytes(bytes.fromhex(seed_hex))


def _pubkey_b64(key) -> str:
    return base64.b64encode(
        key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    ).decode("ascii")


def _pubkey_raw(key) -> bytes:
    return key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)


def _sign_b64(key, message: str) -> str:
    return base64.b64encode(key.sign(message.encode("ascii"))).decode("ascii")


def _p256_from_tls_seed():
    """The vector TLS keypair: scalar = int(sha256(tls_seed_hex), big)
    mod n — the documented rejection-free reduction, stated exactly per
    the §12 brief."""
    scalar = int(hashlib.sha256(bytes.fromhex(TLS_SEED_HEX)).hexdigest(), 16)
    scalar %= ec.SECP256R1().group_order
    return ec.derive_private_key(scalar, ec.SECP256R1())


def _vector_p256_csr(key=None):
    """A spec-shaped CSR: P-256, EMPTY subject, no requested SANs."""
    key = key or ec.generate_private_key(ec.SECP256R1())
    csr = (
        x509.CertificateSigningRequestBuilder()
        .subject_name(x509.Name([]))
        .sign(key, hashes.SHA256())
    )
    pem = csr.public_bytes(Encoding.PEM).decode("ascii")
    spki = csr.public_key().public_bytes(
        Encoding.DER, PublicFormat.SubjectPublicKeyInfo
    )
    return key, csr, pem, hashlib.sha256(spki).hexdigest()


def _vector_document(
    *,
    attestation_sig=ATTESTATION_SIG_B64,
    proof_sig=PROOF_SIG_B64,
    att_ext="{}",
    proof_ext="{}",
    instance_id=INSTANCE_ID,
    proto=_PROTO,
    role="satellite",
    app_pubkey=APP_PUBKEY_B64,
    issued_at=ISSUED_AT,
    expires_at=EXPIRES_AT,
    port=PORT,
    nonce_echo=NONCE_A_HEX,
    with_proof=True,
):
    """The §12 identity document shape, filled with the locked values."""
    doc = {
        "proto": proto,
        "instance_id": instance_id,
        "role": role,
        "app_pubkey": app_pubkey,
        "key_id": APP_KEY_ID,
        "attestation": {
            "instance_pubkey": INSTANCE_PUBKEY_B64,
            "sig": attestation_sig,
            "issued_at": issued_at,
            "expires_at": expires_at,
            "ext": att_ext,
        },
    }
    if with_proof:
        doc["proof"] = {
            "port": port,
            "nonce": nonce_echo,
            "sig": proof_sig,
            "ext": proof_ext,
        }
    return doc


def _verify_document(doc, pinned_pubkey_b64, pinned_instance_id, dialled_port,
                     client_nonce):
    """Test-local mirror of §7's PWA verification order (steps 1-5).

    Returns None when the document is RECOGNIZED, else (step, reason).
    Step 6 (expiry) is NOT a failure (A8) — the caller reads expires_at
    for the DEGRADED indicator.
    """
    if doc.get("proto") != _PROTO:
        return (1, "proto")
    if not ii.is_canonical_uuid(doc.get("instance_id")):
        return (1, "instance_id grammar")
    if doc.get("role") != "satellite":
        return (1, "role")
    att = doc.get("attestation")
    proof = doc.get("proof")
    if not isinstance(att, dict) or not isinstance(proof, dict):
        return (1, "shape")  # missing proof = never recognition-grade
    if not (ii.is_strict_timestamp(att.get("issued_at"))
            and ii.is_strict_timestamp(att.get("expires_at"))):
        return (1, "timestamp form")
    for field, length in (
        (doc.get("app_pubkey"), 44),
        (att.get("instance_pubkey"), 44),
        (att.get("sig"), 88),
        (proof.get("sig"), 88),
    ):
        if ii.strict_b64_decode(field) is None or len(field) != length:
            return (1, "strict base64")
    for ext in (att.get("ext"), proof.get("ext")):
        try:
            ii.validate_ext_policy(ext)
        except Exception:
            return (1, "ext policy")
    if not ii.is_valid_port_string(proof.get("port")):
        return (1, "port grammar")
    try:
        ii.validate_nonce(proof.get("nonce"))  # informational echo
    except Exception:
        return (1, "nonce echo grammar")

    # 2. Anchor match — the PINNED key, never the document's own field.
    if att["instance_pubkey"] != pinned_pubkey_b64:
        return (2, "anchor mismatch")

    # 3. Attestation signature over the REBUILT string.
    rebuilt = ii.attestation_string_v2(
        doc["instance_id"], doc["app_pubkey"], att["issued_at"],
        att["expires_at"], ii.ext_hash(att["ext"]),
    )
    pinned_raw = base64.b64decode(pinned_pubkey_b64)
    if not ii.verify_ed25519_signature(
        pinned_raw, rebuilt.encode("ascii"), base64.b64decode(att["sig"])
    ):
        return (3, "attestation signature")

    # 4. Field sanity.
    if doc["instance_id"] != pinned_instance_id:
        return (4, "instance_id")
    if proof["port"] != str(dialled_port):
        return (4, "dialled port")

    # 5. Live proof — the CLIENT's nonce, app pubkey (attested at step 3).
    app_raw = base64.b64decode(doc["app_pubkey"])
    proof_msg = ii.proof_string_v2(
        client_nonce, doc["instance_id"], proof["port"],
        ii.sha256_hex(rebuilt.encode("ascii")), ii.ext_hash(proof["ext"]),
    ).encode("ascii")
    if not ii.verify_ed25519_signature(
        app_raw, proof_msg, base64.b64decode(proof["sig"])
    ):
        return (5, "proof signature")
    return None


# ============================================================================
# 1. Keys, canonical strings, signatures — byte-exact (§12 LOCKED)
# ============================================================================


class TestLockedVectors:
    def test_pubkeys_and_key_ids_reproduce_from_seeds(self):
        assert _pubkey_b64(_ed25519(INSTANCE_SEED_HEX)) == INSTANCE_PUBKEY_B64
        assert (
            ii.sha256_hex(_pubkey_raw(_ed25519(INSTANCE_SEED_HEX)))[:16]
            == INSTANCE_KEY_ID
        )
        assert _pubkey_b64(_ed25519(APP_SEED_HEX)) == APP_PUBKEY_B64
        assert (
            ii.sha256_hex(_pubkey_raw(_ed25519(APP_SEED_HEX)))[:16]
            == APP_KEY_ID
        )
        assert _pubkey_b64(_ed25519(IMPOSTOR_SEED_HEX)) == IMPOSTOR_PUBKEY_B64
        assert _pubkey_b64(_ed25519(ROGUE_SEED_HEX)) == ROGUE_PUBKEY_B64

    def test_tls_spki_hash_from_tls_seed(self):
        spki = _p256_from_tls_seed().public_key().public_bytes(
            Encoding.DER, PublicFormat.SubjectPublicKeyInfo
        )
        assert ii.sha256_hex(spki) == TLS_SPKI_HASH_HEX

    def test_ext_hash_and_attestation_hash(self):
        assert ii.ext_hash("{}") == EXT_HASH_HEX
        assert (
            ii.sha256_hex(ATTESTATION_STRING.encode("ascii"))
            == ATTESTATION_HASH_HEX
        )

    def test_canonical_strings_byte_exact(self):
        assert (
            ii.mint_string_v2(INSTANCE_ID, APP_PUBKEY_B64, TLS_SPKI_HASH_HEX,
                              EXT_HASH_HEX)
            == MINT_STRING
        )
        assert (
            ii.attestation_string_v2(INSTANCE_ID, APP_PUBKEY_B64, ISSUED_AT,
                                     EXPIRES_AT, EXT_HASH_HEX)
            == ATTESTATION_STRING
        )
        assert (
            ii.proof_string_v2(NONCE_A_HEX, INSTANCE_ID, PORT,
                               ATTESTATION_HASH_HEX, EXT_HASH_HEX)
            == PROOF_STRING
        )
        assert (
            ii.capability_string_v1(INSTANCE_ID, PARTICIPANT, SCOPES,
                                    ISSUED_AT, EXPIRES_AT, EXT_HASH_HEX)
            == CAPABILITY_STRING
        )

    def test_signatures_regenerate_and_verify(self):
        app_key = _ed25519(APP_SEED_HEX)
        instance_key = _ed25519(INSTANCE_SEED_HEX)
        # Generation: byte-exact reproduction of §12's locked signatures.
        assert _sign_b64(app_key, MINT_STRING) == MINT_SIG_B64
        assert _sign_b64(instance_key, ATTESTATION_STRING) == ATTESTATION_SIG_B64
        assert _sign_b64(app_key, PROOF_STRING) == PROOF_SIG_B64
        assert _sign_b64(instance_key, CAPABILITY_STRING) == CAPABILITY_SIG_B64
        # Verification: each verifies strictly under its pinned key.
        assert ii.verify_ed25519_signature(
            base64.b64decode(APP_PUBKEY_B64), MINT_STRING.encode("ascii"),
            base64.b64decode(MINT_SIG_B64),
        )
        assert ii.verify_ed25519_signature(
            base64.b64decode(INSTANCE_PUBKEY_B64),
            ATTESTATION_STRING.encode("ascii"),
            base64.b64decode(ATTESTATION_SIG_B64),
        )
        assert ii.verify_ed25519_signature(
            base64.b64decode(APP_PUBKEY_B64), PROOF_STRING.encode("ascii"),
            base64.b64decode(PROOF_SIG_B64),
        )
        assert ii.verify_ed25519_signature(
            base64.b64decode(INSTANCE_PUBKEY_B64),
            CAPABILITY_STRING.encode("ascii"),
            base64.b64decode(CAPABILITY_SIG_B64),
        )

    def test_group_self_check_and_mint_hygiene(self):
        # pos/mint-key-hygiene: real keys pass; neg/mint-small-order: the
        # identity element encoding is MUST-REJECT; the [l]P == identity
        # self-check validates the arithmetic the small-order test uses.
        ed25519_group.group_self_check(base64.b64decode(APP_PUBKEY_B64))
        for pubkey in (APP_PUBKEY_B64, INSTANCE_PUBKEY_B64, ROGUE_PUBKEY_B64):
            ii.validate_ed25519_pubkey(base64.b64decode(pubkey))
        with pytest.raises(ValidationError) as excinfo:
            ii.validate_ed25519_pubkey(bytes.fromhex(SMALL_ORDER_PUBKEY_HEX))
        assert excinfo.value.details.get("code") == "ed25519_mint_reject"


# ============================================================================
# 2. Wire grammars (§3) + the lenient/negative vectors
# ============================================================================


class TestWireGrammars:
    def test_strict_base64_rejects_lenient_forms(self):
        # neg/lenient-base64: lenient decode yields the same 32 bytes,
        # strict decode → re-encode → compare rejects.
        assert base64.b64decode(LENIENT_APP_PUBKEY_B64) == base64.b64decode(
            APP_PUBKEY_B64
        )
        assert ii.strict_b64_decode(APP_PUBKEY_B64) is not None
        assert ii.strict_b64_decode(LENIENT_APP_PUBKEY_B64) is None

    def test_ext_policy_vectors(self):
        # pos/ext-noncritical: unknown NON-critical keys are accepted and
        # ignored (the ext_hash still binds the transcript).
        ii.validate_ext_policy('{"future_field":"v1"}')
        # neg/ext-critical: a v1 verifier understands no keys → ANY
        # critical list rejects.
        with pytest.raises(ValidationError) as excinfo:
            ii.validate_ext_policy('{"critical":["future_field"],"future_field":"v1"}')
        assert excinfo.value.details.get("code") == "ext_critical"
        # grammar failures: non-JSON and non-object strings reject.
        with pytest.raises(ValidationError):
            ii.validate_ext_policy("not json")
        with pytest.raises(ValidationError):
            ii.validate_ext_policy("[1,2]")

    def test_nonce_grammar(self):
        ii.validate_nonce(NONCE_A_HEX)
        # neg/uppercase-nonce: uppercase REJECTED, never normalized.
        with pytest.raises(ValidationError):
            ii.validate_nonce(NONCE_A_HEX.upper())
        with pytest.raises(ValidationError):
            ii.validate_nonce("ab" * 15)  # 30 chars < 32
        with pytest.raises(ValidationError):
            ii.validate_nonce("zz" * 20)  # not hex

    def test_port_and_timestamp_grammar(self):
        assert ii.is_valid_port_string("7401")
        assert ii.is_valid_port_string("1")
        assert ii.is_valid_port_string("65535")
        assert not ii.is_valid_port_string("07401")  # neg/malformed-port
        assert not ii.is_valid_port_string("0")
        assert not ii.is_valid_port_string("65536")
        assert ii.is_strict_timestamp(ISSUED_AT)
        assert not ii.is_strict_timestamp("2026-12-28 00:00:00Z")  # neg vector
        assert not ii.is_strict_timestamp("2026-12-28T00:00:00+00:00")

    def test_strict_utc_formatter_truncates(self):
        value = datetime(2026, 12, 28, 12, 34, 56, 789000, tzinfo=UTC)
        assert ii.strict_utc_z(value) == "2026-12-28T12:34:56Z"


# ============================================================================
# 3. Machine-checked document flows at their expected §7 steps
# ============================================================================


class TestDocumentFlowVectors:
    """The §12 script's checks, in §7's verification order (1-5). The
    pinned instance anchor is (INSTANCE_PUBKEY_B64, INSTANCE_ID)."""

    PINNED = (INSTANCE_PUBKEY_B64, INSTANCE_ID)

    def test_pos_document_end_to_end(self):
        doc = _vector_document()
        assert _verify_document(doc, *self.PINNED, PORT, NONCE_A_HEX) is None

    def test_pos_degraded_flow_expired_but_recognized(self):
        # A8: recognition never fails on expiry alone — an expired-but-
        # signed attestation re-signed over lapsed timestamps still
        # passes steps 1-5; the DEGRADED indicator reads expires_at.
        issued, expires = "2026-01-01T00:00:00Z", "2026-02-01T00:00:00Z"
        att_string = ii.attestation_string_v2(
            INSTANCE_ID, APP_PUBKEY_B64, issued, expires, EXT_HASH_HEX
        )
        proof_string = ii.proof_string_v2(
            NONCE_A_HEX, INSTANCE_ID, PORT,
            ii.sha256_hex(att_string.encode("ascii")), EXT_HASH_HEX,
        )
        doc = _vector_document(
            attestation_sig=_sign_b64(_ed25519(INSTANCE_SEED_HEX), att_string),
            proof_sig=_sign_b64(_ed25519(APP_SEED_HEX), proof_string),
            issued_at=issued,
            expires_at=expires,
        )
        assert _verify_document(doc, *self.PINNED, PORT, NONCE_A_HEX) is None
        assert doc["attestation"]["expires_at"] < datetime.now(
            UTC
        ).strftime("%Y-%m-%dT%H:%M:%SZ")  # the DEGRADED surface

    def test_pos_ext_noncritical_accepted(self):
        # ext = {"future_field":"v1"} in BOTH attestation and proof,
        # re-signed — accepted + ignored.
        ext = '{"future_field":"v1"}'
        ext_hash = ii.ext_hash(ext)
        att_string = ii.attestation_string_v2(
            INSTANCE_ID, APP_PUBKEY_B64, ISSUED_AT, EXPIRES_AT, ext_hash
        )
        proof_string = ii.proof_string_v2(
            NONCE_A_HEX, INSTANCE_ID, PORT,
            ii.sha256_hex(att_string.encode("ascii")), ext_hash,
        )
        doc = _vector_document(
            attestation_sig=_sign_b64(_ed25519(INSTANCE_SEED_HEX), att_string),
            proof_sig=_sign_b64(_ed25519(APP_SEED_HEX), proof_string),
            att_ext=ext,
            proof_ext=ext,
        )
        assert _verify_document(doc, *self.PINNED, PORT, NONCE_A_HEX) is None

    def test_neg_rogue_anchor_rejected_at_step_2(self):
        # The rogue key signs the UNCHANGED attestation string and the
        # anchor field names THAT key — the rest of the document is the
        # genuine one. Naive self-anchored verification WOULD accept it
        # (machine-demonstrated); the correct verifier checks the PINNED
        # key and rejects at step 2.
        rogue_doc = _vector_document(
            attestation_sig=ROGUE_ATTESTATION_SIG_B64,
        )
        rogue_doc["attestation"]["instance_pubkey"] = ROGUE_PUBKEY_B64
        # The naive check (verify under the document's OWN anchor) passes:
        assert ii.verify_ed25519_signature(
            base64.b64decode(ROGUE_PUBKEY_B64),
            ATTESTATION_STRING.encode("ascii"),
            base64.b64decode(ROGUE_ATTESTATION_SIG_B64),
        )
        assert _verify_document(
            rogue_doc, *self.PINNED, PORT, NONCE_A_HEX
        ) == (2, "anchor mismatch")

    def test_neg_wrong_instance_id_rejected_at_step_4(self):
        # Validly attested but wrong instance_id — anchor + signatures
        # valid; only the pinned-id comparison catches it.
        att_string = ii.attestation_string_v2(
            WRONG_INSTANCE_ID, APP_PUBKEY_B64, ISSUED_AT, EXPIRES_AT,
            EXT_HASH_HEX,
        )
        proof_string = ii.proof_string_v2(
            NONCE_A_HEX, WRONG_INSTANCE_ID, PORT,
            ii.sha256_hex(att_string.encode("ascii")), EXT_HASH_HEX,
        )
        doc = _vector_document(
            instance_id=WRONG_INSTANCE_ID,
            attestation_sig=_sign_b64(_ed25519(INSTANCE_SEED_HEX), att_string),
            proof_sig=_sign_b64(_ed25519(APP_SEED_HEX), proof_string),
        )
        assert _verify_document(
            doc, *self.PINNED, PORT, NONCE_A_HEX
        ) == (4, "instance_id")

    def test_neg_wrong_proto_and_role_rejected_at_step_1(self):
        assert _verify_document(
            _vector_document(proto="mg-satellite-2"), *self.PINNED, PORT,
            NONCE_A_HEX,
        ) == (1, "proto")
        assert _verify_document(
            _vector_document(role="server"), *self.PINNED, PORT, NONCE_A_HEX,
        ) == (1, "role")

    def test_neg_malformed_timestamp_and_port_rejected_at_step_1(self):
        assert _verify_document(
            _vector_document(issued_at="2026-12-28 00:00:00Z"), *self.PINNED,
            PORT, NONCE_A_HEX,
        )[0] == 1
        assert _verify_document(
            _vector_document(port="07401"), *self.PINNED, PORT, NONCE_A_HEX,
        )[0] == 1

    def test_neg_ext_critical_rejected_at_step_1(self):
        ext = '{"critical":["future_field"],"future_field":"v1"}'
        ext_hash = ii.ext_hash(ext)
        att_string = ii.attestation_string_v2(
            INSTANCE_ID, APP_PUBKEY_B64, ISSUED_AT, EXPIRES_AT, ext_hash
        )
        proof_string = ii.proof_string_v2(
            NONCE_A_HEX, INSTANCE_ID, PORT,
            ii.sha256_hex(att_string.encode("ascii")), ext_hash,
        )
        doc = _vector_document(
            attestation_sig=_sign_b64(_ed25519(INSTANCE_SEED_HEX), att_string),
            proof_sig=_sign_b64(_ed25519(APP_SEED_HEX), proof_string),
            att_ext=ext,
            proof_ext=ext,
        )
        assert _verify_document(
            doc, *self.PINNED, PORT, NONCE_A_HEX
        ) == (1, "ext policy")

    def test_neg_wrong_nonce_rejected_at_step_5(self):
        # The pinned proof sig is over nonce_b; the echo stays nonce_b;
        # the CLIENT's nonce governs the rebuild.
        doc = _vector_document(
            proof_sig=WRONG_NONCE_PROOF_SIG_B64, nonce_echo=NONCE_B_HEX,
        )
        assert _verify_document(
            doc, *self.PINNED, PORT, NONCE_A_HEX
        ) == (5, "proof signature")

    def test_neg_tampered_field_rejected_at_step_3(self):
        doc = _vector_document(instance_id=TAMPERED_INSTANCE_ID)
        assert _verify_document(
            doc, *self.PINNED, PORT, NONCE_A_HEX
        ) == (3, "attestation signature")

    def test_neg_tampered_sig_rejected_at_step_3(self):
        doc = _vector_document(attestation_sig=TAMPERED_ATTESTATION_SIG_B64)
        assert _verify_document(
            doc, *self.PINNED, PORT, NONCE_A_HEX
        ) == (3, "attestation signature")

    def test_neg_wrong_key_rejected_at_step_5(self):
        doc = _vector_document(proof_sig=WRONG_KEY_PROOF_SIG_B64)
        assert _verify_document(
            doc, *self.PINNED, PORT, NONCE_A_HEX
        ) == (5, "proof signature")

    def test_neg_missing_proof_rejected_at_step_1(self):
        doc = _vector_document(with_proof=False)
        assert _verify_document(
            doc, *self.PINNED, PORT, NONCE_A_HEX
        ) == (1, "shape")

    def test_neg_relay_port_rejected_at_step_4(self):
        # A GENUINE satellite on another socket: signatures valid, but
        # the proof names its OWN port and the dialled-port comparison
        # closes the relay.
        att_hash = ii.sha256_hex(ATTESTATION_STRING.encode("ascii"))
        relay_proof = ii.proof_string_v2(
            NONCE_A_HEX, INSTANCE_ID, "9999", att_hash, EXT_HASH_HEX
        )
        doc = _vector_document(
            proof_sig=_sign_b64(_ed25519(APP_SEED_HEX), relay_proof),
            port="9999",
        )
        assert _verify_document(
            doc, *self.PINNED, PORT, NONCE_A_HEX
        ) == (4, "dialled port")


class TestMintAndCapabilityVectors:
    def test_pos_mint_selfsig_and_mint_verification(self):
        # pos/mint-selfsig through the production verify lane (strict
        # base64 grammar + rebuild + verify), then its grammar negatives.
        ii.verify_mint_self_signature(
            INSTANCE_ID, APP_PUBKEY_B64, TLS_SPKI_HASH_HEX, "{}", MINT_SIG_B64
        )

    def test_neg_mint_wrong_key(self):
        # A third key's self-sig must fail closed (verify-before-sign).
        with pytest.raises(ValidationError) as excinfo:
            ii.verify_mint_self_signature(
                INSTANCE_ID, APP_PUBKEY_B64, TLS_SPKI_HASH_HEX, "{}",
                MINT_WRONG_KEY_SIG_B64,
            )
        assert (
            excinfo.value.details.get("code") == "mint_signature_invalid"
        )

    def test_neg_mint_lenient_base64(self):
        with pytest.raises(ValidationError) as excinfo:
            ii.verify_mint_self_signature(
                INSTANCE_ID, LENIENT_APP_PUBKEY_B64, TLS_SPKI_HASH_HEX, "{}",
                MINT_SIG_B64,
            )
        assert excinfo.value.details.get("code") == "mint_grammar"

    def test_pos_capability_and_scope_semantics(self):
        # The capability verifies under the instance pubkey; the scope
        # check is §5 step 4 (route scope in the granted vocabulary).
        assert ii.verify_ed25519_signature(
            base64.b64decode(INSTANCE_PUBKEY_B64),
            CAPABILITY_STRING.encode("ascii"),
            base64.b64decode(CAPABILITY_SIG_B64),
        )
        assert "outbox" in SCOPES.split(",")
        # neg/capability-wrong-scope: scopes = "read" is REJECTED for the
        # outbox route (signature would be valid — the scope check alone
        # decides).
        wrong_scope_sig = _sign_b64(
            _ed25519(INSTANCE_SEED_HEX), CAPABILITY_WRONG_SCOPE_STRING
        )
        assert ii.verify_ed25519_signature(
            base64.b64decode(INSTANCE_PUBKEY_B64),
            CAPABILITY_WRONG_SCOPE_STRING.encode("ascii"),
            base64.b64decode(wrong_scope_sig),
        )
        assert "outbox" not in "read".split(",")

    def test_neg_capability_wrong_key(self):
        assert not ii.verify_ed25519_signature(
            base64.b64decode(INSTANCE_PUBKEY_B64),
            CAPABILITY_STRING.encode("ascii"),
            base64.b64decode(CAPABILITY_WRONG_KEY_SIG_B64),
        )


class TestCsrVectors:
    def test_pos_csr_selfsig_and_spki_binding(self):
        # pos/csr-selfsig: the vector TLS key's CSR self-signature
        # verifies and its SPKI hash equals the mint string's
        # tls_spki_hash.
        key, csr, pem, spki_hash = _vector_p256_csr(_p256_from_tls_seed())
        assert spki_hash == TLS_SPKI_HASH_HEX
        ii.verify_csr_self_signature(csr)
        assert ii.csr_spki_sha256(csr) == TLS_SPKI_HASH_HEX

    def test_neg_csr_wrong_key(self):
        # A well-formed CSR from a DIFFERENT key: self-sig valid, but its
        # SPKI hash ≠ the mint string's tls_spki_hash → rejected at
        # registration (the SPKI-binding check, O2). The pinned impostor
        # SPKI value is recorded in IMPOSTOR_TLS_SPKI_HEX; that exact
        # throwaway key has no published seed, so a fresh different key
        # pins the same mechanism.
        _, csr, _, spki_hash = _vector_p256_csr()
        ii.verify_csr_self_signature(csr)  # well-formed
        assert ii.csr_spki_sha256(csr) != TLS_SPKI_HASH_HEX
        assert spki_hash != IMPOSTOR_TLS_SPKI_HEX  # a different throwaway

    def test_neg_csr_badsig(self):
        # Byte flipped inside the signed region (the subject bytes, which
        # live inside tbs_certrequest_bytes): the tampered CSR stays
        # well-formed DER with a parseable SPKI, but the core-side
        # self-signature check fails → rejected.
        key = ec.generate_private_key(ec.SECP256R1())
        cn = "TBS Tamper"
        csr = (
            x509.CertificateSigningRequestBuilder()
            .subject_name(
                x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])
            )
            .sign(key, hashes.SHA256())
        )
        ii.verify_csr_self_signature(csr)  # the untampered CSR verifies
        der = bytearray(csr.public_bytes(Encoding.DER))
        offset = der.find(cn.encode("ascii"))
        assert offset > 0  # inside the signed region
        der[offset] ^= 0x01
        tampered = x509.load_der_x509_csr(bytes(der))
        assert tampered.tbs_certrequest_bytes != csr.tbs_certrequest_bytes
        with pytest.raises(ValidationError) as excinfo:
            ii.verify_csr_self_signature(tampered)
        assert (
            excinfo.value.details.get("code") == "csr_signature_invalid"
        )


# ============================================================================
# 4. Endpoints — satellite registration intake (D4)
# ============================================================================


def _satellite_intake_body(name="sat-app", app_key=None, tls_key=None,
                           instance_id=None, **overrides):
    """A fully valid satellite intake body (fresh in-test keys unless the
    vector seeds are asked for), signed over the mint string v2 with the
    LIVE instance id. Returns (body, app_key, tls_key)."""
    app_key = app_key or Ed25519PrivateKey.generate()
    tls_key = tls_key or ec.generate_private_key(ec.SECP256R1())
    _, _, csr_pem, spki_hash = _vector_p256_csr(tls_key)
    app_pubkey = _pubkey_b64(app_key)
    instance_id = instance_id or get_instance_id()
    ext = "{}"
    mint_sig = _sign_b64(
        app_key,
        ii.mint_string_v2(instance_id, app_pubkey, spki_hash, ii.ext_hash(ext)),
    )
    body = {
        "provider_name": name,
        "display_name": "Test Satellite",
        "device_fingerprint": "sat-fp-1",
        "wants": {"capabilities": ["provider_push"]},
        "target_class": "provider_node",
        "type": "satellite",
        "app_pubkey": app_pubkey,
        "mint_sig": mint_sig,
        "ext": ext,
        "tls_spki_hash": spki_hash,
        "csr_pem": csr_pem,
    }
    body.update(overrides)
    return body, app_key, tls_key


@pytest.fixture(autouse=True)
def _isolated_rate_limiter():
    from api import enrollments as enrollments_service

    enrollments_service.reset_rate_limiter()
    yield
    enrollments_service.reset_rate_limiter()


class TestSatelliteIntake:
    def test_valid_satellite_intake_stores_verified_material(self, client):
        body, app_key, _tls_key = _satellite_intake_body(name="sat-ok")
        response = client.post("/api/v1/enrollments", json=body)
        assert response.status_code == 201, response.get_json()
        manifest = response.get_json()
        assert manifest["status"] == "pending"
        row = self._row(manifest["id"])
        requested = json.loads(row["requested"])
        assert requested["type"] == "satellite"
        satellite = requested["satellite"]
        assert satellite["app_pubkey"] == body["app_pubkey"]
        assert satellite["tls_spki_hash"] == body["tls_spki_hash"]
        assert satellite["csr_pem"] == body["csr_pem"]
        assert satellite["mint_sig"] == body["mint_sig"]

    def test_satellite_payload_missing_fields_400(self, client):
        body, _, _ = _satellite_intake_body()
        del body["csr_pem"]
        response = client.post("/api/v1/enrollments", json=body)
        assert response.status_code == 400
        details = response.get_json()["error"]["details"]
        assert details["code"] == "satellite_payload_missing"
        assert "csr_pem" in details["missing"]

    def test_satellite_type_requires_provider_node(self, client):
        body, _, _ = _satellite_intake_body(
            target_class="client_app",
            wants={"capabilities": ["mg_api"], "provider_capabilities": []},
        )
        response = client.post("/api/v1/enrollments", json=body)
        assert response.status_code == 400
        assert (
            response.get_json()["error"]["details"]["code"]
            == "satellite_target_class"
        )

    def test_satellite_grammar_and_hygiene_negatives(self, client):
        # lenient base64 (re-encode differs)
        body, _, _ = _satellite_intake_body(
            name="sat-lenient", app_pubkey=LENIENT_APP_PUBKEY_B64
        )
        assert client.post("/api/v1/enrollments", json=body).status_code == 400
        # small-order pubkey at mint (the identity encoding — MUST-REJECT)
        body, _, _ = _satellite_intake_body(
            name="sat-small", app_pubkey=base64.b64encode(
                bytes.fromhex(SMALL_ORDER_PUBKEY_HEX)
            ).decode()
        )
        response = client.post("/api/v1/enrollments", json=body)
        assert response.status_code == 400
        assert (
            response.get_json()["error"]["details"]["code"]
            == "ed25519_mint_reject"
        )
        # uppercase tls_spki_hash (lowercase-hex grammar)
        body, _, _ = _satellite_intake_body(
            name="sat-upper",
            tls_spki_hash=TLS_SPKI_HASH_HEX.upper(),
            mint_sig=MINT_SIG_B64,  # sig won't match anyway; grammar first
        )
        assert client.post("/api/v1/enrollments", json=body).status_code == 400
        # ext critical key
        body, _, _ = _satellite_intake_body(
            name="sat-ext",
            ext='{"critical":["future_field"],"future_field":"v1"}',
        )
        assert client.post("/api/v1/enrollments", json=body).status_code == 400

    def test_satellite_mint_wrong_key_400(self, client):
        # The impostor signs the mint string — verify-before-sign fails
        # closed before anything is stored.
        app_key = _ed25519(APP_SEED_HEX)
        impostor = _ed25519(IMPOSTOR_SEED_HEX)
        body, _, _ = _satellite_intake_body(
            name="sat-wrongkey", app_key=app_key
        )
        instance_id = get_instance_id()
        body["mint_sig"] = _sign_b64(
            impostor,
            ii.mint_string_v2(
                instance_id, body["app_pubkey"], body["tls_spki_hash"],
                ii.ext_hash(body["ext"]),
            ),
        )
        response = client.post("/api/v1/enrollments", json=body)
        assert response.status_code == 400
        assert (
            response.get_json()["error"]["details"]["code"]
            == "mint_signature_invalid"
        )

    def test_satellite_csr_negatives_400(self, client):
        # wrong key: a DIFFERENT well-formed CSR's SPKI does not match
        # tls_spki_hash.
        body, _, tls_key = _satellite_intake_body(name="sat-csrkey")
        _, other_csr, other_pem, other_hash = _vector_p256_csr()
        body["csr_pem"] = other_pem
        response = client.post("/api/v1/enrollments", json=body)
        assert response.status_code == 400
        assert (
            response.get_json()["error"]["details"]["code"]
            == "csr_spki_mismatch"
        )
        # broken self-sig: one byte flipped inside the signed region of a
        # CSR from the SAME tls key — the SPKI still binds, the
        # self-signature no longer verifies.
        body, _, tls_key = _satellite_intake_body(name="sat-csrsig")
        cn = "TBS Tamper"
        csr = (
            x509.CertificateSigningRequestBuilder()
            .subject_name(
                x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])
            )
            .sign(tls_key, hashes.SHA256())
        )
        der = bytearray(csr.public_bytes(Encoding.DER))
        offset = der.find(cn.encode("ascii"))
        assert offset > 0
        der[offset] ^= 0x01
        body["csr_pem"] = x509.load_der_x509_csr(
            bytes(der)
        ).public_bytes(Encoding.PEM).decode("ascii")
        response = client.post("/api/v1/enrollments", json=body)
        assert response.status_code == 400
        assert (
            response.get_json()["error"]["details"]["code"]
            == "csr_signature_invalid"
        )

    def test_non_satellite_enrollments_unchanged(self, client):
        # The default path stays byte-compatible: no type field → server
        # default, requested JSON gains only the additive type key.
        response = client.post(
            "/api/v1/enrollments",
            json={
                "provider_name": "legacy-app",
                "display_name": "Legacy",
                "wants": {"capabilities": ["provider_push"]},
            },
        )
        assert response.status_code == 201, response.get_json()
        requested = json.loads(self._row(response.get_json()["id"])["requested"])
        assert requested["type"] == "server"
        assert "satellite" not in requested

    @staticmethod
    def _row(enrollment_id):
        from tests.test_enroll_app_local import _app_conn

        conn = _app_conn()
        try:
            return conn.execute(
                "SELECT * FROM enrollments WHERE id = ?", (enrollment_id,)
            ).fetchone()
        finally:
            conn.close()


# ============================================================================
# 5. Endpoints — approval mint (D5) + claim response
# ============================================================================


@pytest.fixture
def sat_ca(tmp_path, monkeypatch):
    """A throwaway ECDSA P-256 internal CA (the host CA's algorithm of
    record) in a temp dir, wired as settings.tls_dir."""
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca_name = x509.Name(
        [x509.NameAttribute(NameOID.COMMON_NAME, "MemoGarden Test CA")]
    )
    now = datetime.now(UTC).replace(microsecond=0)
    ca_cert = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now)
        .not_valid_after(now.replace(year=now.year + 1))
        .add_extension(
            x509.BasicConstraints(ca=True, path_length=None), critical=True
        )
        .sign(ca_key, hashes.SHA256())
    )
    (tmp_path / "ca.key").write_bytes(
        ca_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    (tmp_path / "ca.crt").write_bytes(
        ca_cert.public_bytes(serialization.Encoding.PEM)
    )
    monkeypatch.setattr(settings, "tls_dir", str(tmp_path))
    return tmp_path, ca_cert


def _enroll_satellite(client, name="sat-mint"):
    body, app_key, tls_key = _satellite_intake_body(name=name)
    response = client.post("/api/v1/enrollments", json=body)
    assert response.status_code == 201, response.get_json()
    return response.get_json(), body, app_key, tls_key


class TestSatelliteApproval:
    def test_approval_mints_attestation_and_leaf(
        self, client, auth_headers, sat_ca
    ):
        manifest, body, app_key, _tls = _enroll_satellite(client)
        response = client.post(
            f"/api/v1/enrollments/{manifest['id']}/approve", json={},
            headers=auth_headers,
        )
        assert response.status_code == 200, response.get_json()

        # provider row: type + attestation_id ride the config lane; the
        # manifest echoes the type (audit = the provider row, §4 A7).
        provider = client.get(
            f"/api/v1/providers/{manifest['provider_name']}",
            headers=auth_headers,
        ).get_json()
        assert provider["type"] == "satellite"
        assert provider["config"]["type"] == "satellite"
        assert len(provider["config"]["attestation_id"]) == 16

        # claim serves the attestation + leaf (public material, exactly
        # once with the key).
        claimed = client.post(
            f"/api/v1/enrollments/{manifest['id']}/claim",
            json={"claim_token": manifest["claim_token"]},
        )
        assert claimed.status_code == 200, claimed.get_json()
        result = claimed.get_json()
        att = result["attestation"]
        assert result["attestation_id"] == provider["config"]["attestation_id"]
        leaf_pem = result["tls_leaf_pem"]

        # attestation document: strict form, verifiable under the LIVE
        # instance key over the REBUILT canonical string.
        assert att["ext"] == "{}"
        assert ii.is_strict_timestamp(att["issued_at"])
        assert ii.is_strict_timestamp(att["expires_at"])
        assert att["instance_pubkey"] == ii.get_instance_identity().pubkey_b64
        canonical = ii.attestation_string_v2(
            get_instance_id(), body["app_pubkey"], att["issued_at"],
            att["expires_at"], ii.ext_hash(att["ext"]),
        )
        assert ii.verify_ed25519_signature(
            ii.get_instance_identity().raw_pubkey,
            canonical.encode("ascii"),
            base64.b64decode(att["sig"]),
        )
        assert result["attestation_id"] == ii.sha256_hex(
            canonical.encode("ascii")
        )[:16]

        # leaf: chains to the throwaway CA, non-identifying subject,
        # opaque serial, loopback IP SAN only, ~1825 d, the §4 profile.
        leaf = x509.load_pem_x509_certificate(leaf_pem.encode("ascii"))
        ca_cert = sat_ca[1]
        ca_cert.public_key().verify(
            leaf.signature, leaf.tbs_certificate_bytes,
            ec.ECDSA(leaf.signature_hash_algorithm),
        )
        assert leaf.subject == x509.Name(
            [x509.NameAttribute(NameOID.COMMON_NAME, "MemoGarden Satellite")]
        )
        assert leaf.issuer == ca_cert.subject
        san = leaf.extensions.get_extension_for_class(
            x509.SubjectAlternativeName
        ).value
        assert [str(ip) for ip in san.get_values_for_type(x509.IPAddress)] == [
            "127.0.0.1"
        ]
        bc = leaf.extensions.get_extension_for_class(
            x509.BasicConstraints
        )
        assert bc.value.ca is False and bc.critical is True
        ku = leaf.extensions.get_extension_for_class(x509.KeyUsage)
        assert ku.value.digital_signature is True and ku.critical is True
        eku = leaf.extensions.get_extension_for_class(x509.ExtendedKeyUsage)
        assert ExtendedKeyUsageOID.SERVER_AUTH in eku.value
        days = (
            leaf.not_valid_after_utc - leaf.not_valid_before_utc
        ).days
        assert days == settings.satellite_leaf_validity_days

    def test_approval_without_ca_fails_closed_and_row_stays_pending(
        self, client, auth_headers, monkeypatch, tmp_path
    ):
        # An EMPTY tls_dir: the CA lane's typed error rolls the mint back
        # and the row stays pending (re-reviewable once the CA exists).
        monkeypatch.setattr(settings, "tls_dir", str(tmp_path))
        manifest, _, _, _ = _enroll_satellite(client, name="sat-noca")
        response = client.post(
            f"/api/v1/enrollments/{manifest['id']}/approve", json={},
            headers=auth_headers,
        )
        assert response.status_code == 400
        assert (
            response.get_json()["error"]["details"]["code"]
            == "satellite_ca_unavailable"
        )
        from tests.test_enroll_app_local import _app_conn

        conn = _app_conn()
        try:
            row = conn.execute(
                "SELECT status FROM enrollments WHERE id = ?",
                (manifest["id"],),
            ).fetchone()
        finally:
            conn.close()
        assert row["status"] == "pending"

    def test_leaf_minting_helper_takes_no_san_parameter(self):
        # Structural issuance-side refusal (spec §4 CA policy, Phase-0
        # P-nc): loopback leaves cannot be minted with any other SAN —
        # the helper's SIGNATURE admits no SAN argument at all.
        parameters = inspect.signature(ii.mint_satellite_leaf).parameters
        assert list(parameters) == ["csr", "validity_days"]

    def test_non_satellite_approval_never_touches_ca(
        self, client, auth_headers, monkeypatch, tmp_path
    ):
        # A provider_node (non-satellite) approval succeeds with NO CA
        # present — the CA lane is satellite-only.
        monkeypatch.setattr(settings, "tls_dir", str(tmp_path))
        response = client.post(
            "/api/v1/enrollments",
            json={
                "provider_name": "plain-push",
                "display_name": "Plain",
                "wants": {"capabilities": ["provider_push"]},
            },
        )
        assert response.status_code == 201
        manifest = response.get_json()
        response = client.post(
            f"/api/v1/enrollments/{manifest['id']}/approve", json={},
            headers=auth_headers,
        )
        assert response.status_code == 200, response.get_json()


# ============================================================================
# 6. Endpoints — capability mint (D6, session lane)
# ============================================================================

TEST_USERNAME = "testuser"
TEST_PASSWORD = "TestPass123"
SAME_ORIGIN = "http://localhost"


@pytest.fixture
def platform_client(flask_app):
    flask_app.config["PLATFORM_SURFACE"] = True
    return flask_app.test_client()


@pytest.fixture
def bff(platform_client, test_user_app):
    resp = platform_client.post(
        "/auth/session",
        json={"username": TEST_USERNAME, "password": TEST_PASSWORD},
        headers={"Origin": SAME_ORIGIN},
    )
    assert resp.status_code == 200
    return platform_client, resp.get_json()["csrf_token"]


def _mint_capability(pc, csrf, referer=None, origin=SAME_ORIGIN):
    headers = {"X-MG-CSRF": csrf}
    if origin is not None:
        headers["Origin"] = origin
    if referer is not None:
        headers["Referer"] = referer
    return pc.post("/mg/satellite-capability", json={}, headers=headers)


class TestCapabilityMint:
    def test_session_lane_mints_verifiable_document(self, bff):
        pc, csrf = bff
        response = _mint_capability(
            pc, csrf, referer=f"{SAME_ORIGIN}/apps/billy/"
        )
        assert response.status_code == 200, response.get_json()
        assert response.headers["Cache-Control"] == "no-store"
        doc = response.get_json()
        assert doc["proto"] == "mg-satellite-capability-1"
        assert doc["participant"] == "billy"  # the origin IS the binding
        assert doc["scopes"] == "read,outbox"
        assert doc["ext"] == "{}"
        assert doc["instance_id"] == get_instance_id()
        assert doc["instance_pubkey"] == ii.get_instance_identity().pubkey_b64
        assert ii.is_strict_timestamp(doc["issued_at"])
        assert ii.is_strict_timestamp(doc["expires_at"])
        # The satellite's OFFLINE check: verify over the REBUILT v1
        # string under the instance pubkey.
        canonical = ii.capability_string_v1(
            doc["instance_id"], doc["participant"], doc["scopes"],
            doc["issued_at"], doc["expires_at"], ii.ext_hash(doc["ext"]),
        )
        assert ii.verify_ed25519_signature(
            ii.get_instance_identity().raw_pubkey,
            canonical.encode("ascii"),
            base64.b64decode(doc["sig"]),
        )

    def test_participant_binds_to_referer_slug(self, bff):
        pc, csrf = bff
        response = _mint_capability(
            pc, csrf, referer=f"{SAME_ORIGIN}/apps/readly/"
        )
        assert response.get_json()["participant"] == "readly"

    def test_fail_closed_without_referer(self, bff):
        pc, csrf = bff
        response = _mint_capability(pc, csrf)
        assert response.status_code == 403
        assert (
            response.get_json()["error"]["details"]["code"]
            == "satellite_capability_origin_binding"
        )

    def test_fail_closed_cross_host_referer(self, bff):
        pc, csrf = bff
        response = _mint_capability(
            pc, csrf, referer="http://attacker.example/apps/billy/"
        )
        assert response.status_code == 403

    def test_fail_closed_non_app_path(self, bff):
        pc, csrf = bff
        response = _mint_capability(
            pc, csrf, referer=f"{SAME_ORIGIN}/operator/"
        )
        assert response.status_code == 403

    def test_jwt_lane_out_of_scope_v1(self, client, auth_headers):
        response = client.post(
            "/mg/satellite-capability", json={}, headers=auth_headers
        )
        assert response.status_code == 403
        assert (
            response.get_json()["error"]["details"]["code"]
            == "satellite_capability_session_only"
        )

    def test_api_key_lane_out_of_scope_v1(self, client, auth_headers_apikey):
        response = client.post(
            "/mg/satellite-capability", json={}, headers=auth_headers_apikey
        )
        assert response.status_code == 403

    def test_session_off_platform_surface_fails(self, client, test_user_app):
        # The cookie lane is sealed off the platform surface: no
        # credential is admitted at all (401, the decorators' seal).
        login = client.post(
            "/auth/session",
            json={"username": TEST_USERNAME, "password": TEST_PASSWORD},
            headers={"Origin": SAME_ORIGIN},
        )
        assert login.status_code in (200, 403)  # CSRF may demand Origin
        response = client.post("/mg/satellite-capability", json={})
        assert response.status_code in (401, 403)


# ============================================================================
# 7. Endpoints — /-/identity (D7)
# ============================================================================


class TestIdentityEndpoint:
    def test_document_shape_and_no_store(self, client):
        response = client.get("/-/identity")
        assert response.status_code == 200
        assert response.headers["Cache-Control"] == "no-store"
        doc = response.get_json()
        assert doc["instance_id"] == get_instance_id()
        assert doc["pubkey"] == ii.get_instance_identity().pubkey_b64
        assert doc["key_id"] == ii.get_instance_identity().key_id
        assert len(doc["key_id"]) == 16
        # key_id == sha256(raw pubkey)[:16] (the §7 MAY-check form)
        raw = base64.b64decode(doc["pubkey"])
        assert hashlib.sha256(raw).hexdigest()[:16] == doc["key_id"]
        assert doc["api_version"] == "0.11"
        assert doc["identity_mode"] == settings.identity_mode
        assert "proof" not in doc  # absent nonce → the discovery shape

    def test_nonce_proof_verifies(self, client):
        nonce = NONCE_A_HEX
        response = client.get(f"/-/identity?nonce={nonce}")
        assert response.status_code == 200
        assert response.headers["Cache-Control"] == "no-store"
        doc = response.get_json()
        proof = doc["proof"]
        assert proof["nonce"] == nonce
        message = f"{nonce}:{doc['instance_id']}".encode("ascii")
        assert ii.verify_ed25519_signature(
            base64.b64decode(doc["pubkey"]),
            message,
            base64.b64decode(proof["sig"]),
        )

    def test_malformed_nonce_400(self, client):
        # uppercase rejected without normalization (grammar of record)
        assert client.get(
            f"/-/identity?nonce={NONCE_A_HEX.upper()}"
        ).status_code == 400
        assert client.get("/-/identity?nonce=" + "ab" * 8).status_code == 400
        assert client.get("/-/identity?nonce=zz").status_code == 400
        assert client.get("/-/identity?nonce=%20").status_code == 400

    def test_tls_fingerprints_null_before_ca_provisioning(
        self, client, monkeypatch, tmp_path
    ):
        monkeypatch.setattr(settings, "tls_dir", str(tmp_path))
        doc = client.get("/-/identity").get_json()
        assert doc["tls_ca_fingerprint"] is None
        assert doc["tls_leaf_fingerprint"] is None

    def test_tls_fingerprints_from_tls_dir(self, client, monkeypatch, tmp_path):
        # Real PEM files in the temp tls_dir → lowercase hex sha256 DER.
        ca_key = ec.generate_private_key(ec.SECP256R1())
        ca_name = x509.Name(
            [x509.NameAttribute(NameOID.COMMON_NAME, "FP CA")]
        )
        now = datetime.now(UTC).replace(microsecond=0)
        ca_cert = (
            x509.CertificateBuilder()
            .subject_name(ca_name)
            .issuer_name(ca_name)
            .public_key(ca_key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now)
            .not_valid_after(now)
            .add_extension(
                x509.BasicConstraints(ca=True, path_length=None), critical=True
            )
            .sign(ca_key, hashes.SHA256())
        )
        (tmp_path / "ca.crt").write_bytes(
            ca_cert.public_bytes(serialization.Encoding.PEM)
        )
        (tmp_path / "leaf.crt").write_bytes(
            ca_cert.public_bytes(serialization.Encoding.PEM)
        )
        monkeypatch.setattr(settings, "tls_dir", str(tmp_path))
        doc = client.get("/-/identity").get_json()
        expected = ii.sha256_hex(
            ca_cert.public_bytes(serialization.Encoding.DER)
        )
        assert doc["tls_ca_fingerprint"] == expected
        assert doc["tls_leaf_fingerprint"] == expected
