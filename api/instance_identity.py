"""Instance identity keypair + satellite-handshake cryptographic material.

Wire truth: ``plan/satellite_handshake_specification_v0_3.md`` §3
(encodings, canonical strings, ext policy), §4 (mint lane + CA policy),
§5 (capability); parent ``plan/server_identity_handshake_specification_
v0_1.md`` §3 (keypair custody) + §4 (the /-/identity document + nonce
proof). Phase 1 (Core side) of the satellite handshake — the satellite
app itself is Phase 2.

Custody (parent spec §3 — the HACM-deviation file custody applies until
HACM migration): the Ed25519 instance identity keypair mints LAZILY at
first use and persists as a PKCS#8 PEM file named ``identity_key.pem``
with mode 0600 under ``settings.identity_dir`` (default
``~/.config/memogarden/identity/``; the directory is created 0700 on
first mint). Test convention (mirrors ``get_instance_id`` in
``api/middleware/platform.py``): when ``settings.database_path`` is
``":memory:"`` (the conftest default), the key stays IN-MEMORY — a
per-process ephemeral key, no disk write.

Encodings (spec §3, pinned): ``pubkey`` = standard base64 (with
padding, exactly 44 chars) of the raw 32-byte Ed25519 public key;
``key_id`` = first 16 hex chars of ``sha256(raw pubkey bytes)``,
lowercase; timestamps in canonical strings = exactly
``YYYY-MM-DDTHH:MM:SSZ`` (strict_utc_z truncates microseconds and never
emits an offset); ``ext_hash`` = lowercase hex sha256 of the ext STRING
value bytes (the decoded string itself, not its JSON-escaped transport
form); ``tls_spki_hash`` = lowercase hex sha256 of the DER
SubjectPublicKeyInfo.

Canonical strings (spec §3 — exact ASCII with ":" separators; §12's
vectors lock the byte sequences): mint v2, attestation v2, proof v2,
capability v1 — builders below. Verifiers MUST rebuild from the
document's parsed STRING values, never by splitting on colons (RFC 3339
timestamps contain colons).

Deviation of record (D7): ``/-/identity``'s TLS fingerprints read
``ca.crt``/``leaf.crt`` from ``settings.tls_dir`` and degrade to
``null`` when the files are absent — the document stays servable
before CA provisioning; the parent spec sketches always-present
fingerprints.
"""

import base64
import binascii
import hashlib
import ipaddress
import json
import logging
import os
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from system.exceptions import ValidationError

from . import ed25519_group
from .config import settings

logger = logging.getLogger(__name__)

# The instance identity key file (PKCS#8 PEM, mode 0600) — the custody
# file-name convention of record for this module.
_KEY_FILE_NAME = "identity_key.pem"

# Wire constants (spec §3/§5).
PROTO_MINT = "mg-satellite-mint-v2"
PROTO_ATTESTATION = "mg-satellite-attestation-v2"
PROTO_PROOF = "mg-satellite-proof-v2"
PROTO_CAPABILITY = "mg-satellite-capability-v1"
CAPABILITY_DOCUMENT_PROTO = "mg-satellite-capability-1"
CAPABILITY_SCOPES_V1 = "read,outbox"  # v1 fixed vocabulary (spec §5)

# Grammars are WIRE rules (spec §3), checked BEFORE any canonical-string
# rebuild.
_PUBKEY_B64_LEN = 44  # standard base64 of 32 raw bytes, padded
_SIG_B64_LEN = 88  # standard base64 of 64-byte Ed25519 signatures
_KEY_ID_LEN = 16  # first 16 hex of sha256(raw pubkey)
_STAMP_PATTERN = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z\Z")
_NONCE_PATTERN = re.compile(r"[0-9a-f]{32,128}\Z")
_PORT_PATTERN = re.compile(r"[1-9][0-9]{0,4}\Z")
_PARTICIPANT_PATTERN = re.compile(r"[a-z][a-z0-9-]*\Z")  # spec §5 grammar
_SCOPES_PATTERN = re.compile(r"[a-z]+(,[a-z]+)*\Z")
_UUID_PATTERN = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z"
)
# The leaf's subject is NON-IDENTIFYING by CA policy (spec §4 — no
# device/app name; the leaf is visible to any caller once TLS completes).
_LEAF_SUBJECT_CN = "MemoGarden Satellite"
# Hard-coded structural SAN (spec §4 CA policy as amended by Phase-0
# P-nc): loopback leaves name ONLY the loopback IP, and the minting
# helper takes NO SAN parameter at all — issuance-side refusal.
_LEAF_SAN_IP = "127.0.0.1"


# ============================================================================
# Canonical strings, timestamps, hashes
# ============================================================================


def strict_utc_z(value: datetime) -> str:
    """The strict canonical timestamp: exactly ``YYYY-MM-DDTHH:MM:SSZ``.

    Converts to UTC and TRUNCATES microseconds — never an offset, never
    sub-second precision (spec §3: the form is the wire rule; canonical-
    string rebuilds use the exact bytes).
    """
    value = value.astimezone(UTC).replace(microsecond=0)
    return value.strftime("%Y-%m-%dT%H:%M:%SZ")


def is_strict_timestamp(value: str) -> bool:
    """True when the value is in the exact strict form (grammar gate)."""
    return bool(isinstance(value, str) and _STAMP_PATTERN.fullmatch(value))


def sha256_hex(data: bytes) -> str:
    """Lowercase hex sha256 — the hash form of record (key_id, ext_hash,
    attestation_hash, tls_spki_hash, cert fingerprints)."""
    return hashlib.sha256(data).hexdigest()


def ext_hash(ext: str) -> str:
    """Lowercase hex sha256 of the ext STRING VALUE bytes — the decoded
    string itself, NOT its JSON-escaped transport form (spec §3: ext =
    "{}" hashes the 2-byte string)."""
    return sha256_hex(ext.encode("utf-8"))


def mint_string_v2(
    instance_id: str, app_pubkey_b64: str, tls_spki_hash: str, ext_hash_hex: str
) -> str:
    """``mg-satellite-mint-v2:<instance_id>:<app_pubkey_b64>:
    <tls_spki_hash>:<ext_hash>`` — the possession proof the satellite
    self-signs at registration; the instance_id binding is the
    anti-replay anchor, tls_spki_hash makes the identity key VOUCH FOR
    the TLS key (spec §4)."""
    return (
        f"{PROTO_MINT}:{instance_id}:{app_pubkey_b64}:"
        f"{tls_spki_hash}:{ext_hash_hex}"
    )


def attestation_string_v2(
    instance_id: str,
    app_pubkey_b64: str,
    issued_at: str,
    expires_at: str,
    ext_hash_hex: str,
    role: str = "satellite",
) -> str:
    """``mg-satellite-attestation-v2:<instance_id>:<role>:
    <app_pubkey_b64>:<issued_at>:<expires_at>:<ext_hash>``."""
    return (
        f"{PROTO_ATTESTATION}:{instance_id}:{role}:{app_pubkey_b64}:"
        f"{issued_at}:{expires_at}:{ext_hash_hex}"
    )


def proof_string_v2(
    nonce_hex: str,
    instance_id: str,
    port: str,
    attestation_hash_hex: str,
    ext_hash_hex: str,
) -> str:
    """``mg-satellite-proof-v2:<nonce_hex>:<instance_id>:<port>:
    <attestation_hash>:<ext_hash>`` — the transcript-bound live proof
    (spec §7 step 5; the satellite side mints this in Phase 2)."""
    return (
        f"{PROTO_PROOF}:{nonce_hex}:{instance_id}:{port}:"
        f"{attestation_hash_hex}:{ext_hash_hex}"
    )


def capability_string_v1(
    instance_id: str,
    participant: str,
    scopes: str,
    issued_at: str,
    expires_at: str,
    ext_hash_hex: str,
) -> str:
    """``mg-satellite-capability-v1:<instance_id>:<participant>:<scopes>:
    <issued_at>:<expires_at>:<ext_hash>`` (spec §5)."""
    return (
        f"{PROTO_CAPABILITY}:{instance_id}:{participant}:{scopes}:"
        f"{issued_at}:{expires_at}:{ext_hash_hex}"
    )


def identity_proof_string(nonce_hex: str, instance_id: str) -> str:
    """The parent spec §4 nonce proof: the exact ASCII string
    ``"<nonce-hex>:<instance_id>"`` signed by the instance key and
    served as /-/identity's proof object."""
    return f"{nonce_hex}:{instance_id}"


# ============================================================================
# Wire grammars (spec §3 — checked before any rebuild, review C5)
# ============================================================================


def strict_b64_decode(value: str) -> bytes | None:
    """Strict base64 = decode → re-encode → compare (spec §3; lenient
    decoders accept whitespace and non-canonical trailing bits that
    re-encode differently). Returns None on any mismatch."""
    try:
        raw = base64.b64decode(value.encode("ascii"), validate=True)
    except (binascii.Error, UnicodeEncodeError, ValueError):
        return None
    if base64.b64encode(raw).decode("ascii") != value:
        return None
    return raw


def validate_ext_policy(ext: str) -> None:
    """The verifier ext policy (spec §3, normative — review O5): the ext
    STRING must parse as JSON and be a JSON OBJECT; any key listed under
    ``critical`` that the verifier does not understand REJECTS. A v1
    verifier understands no ext keys, so ANY critical list rejects.
    Unknown non-critical keys are accepted and ignored (the ext_hash
    still binds the transcript). Grammar failure → ValidationError."""
    try:
        parsed = json.loads(ext)
    except (json.JSONDecodeError, TypeError):
        raise ValidationError(
            "ext does not parse as JSON",
            {"code": "ext_grammar"},
        ) from None
    if not isinstance(parsed, dict):
        raise ValidationError(
            "ext must be the JSON serialization of an object",
            {"code": "ext_grammar"},
        )
    critical = parsed.get("critical")
    if isinstance(critical, list) and critical:
        # Nothing under the sun is understood by a v1 verifier.
        raise ValidationError(
            "ext declares critical keys this verifier does not understand",
            {"code": "ext_critical", "critical": critical},
        )


def validate_nonce(nonce: str) -> None:
    """Nonce grammar (spec §3): 32–128 LOWERCASE hex chars — uppercase
    is REJECTED, never normalized (§12 neg/uppercase-nonce)."""
    if not isinstance(nonce, str) or not _NONCE_PATTERN.fullmatch(nonce):
        raise ValidationError(
            "nonce must be 32-128 lowercase hex characters",
            {"code": "nonce_grammar"},
        )


def is_valid_port_string(port: str) -> bool:
    """Decimal listening-port grammar (spec §3): digits, no leading
    zero, value 1-65535 (§12 neg/malformed-port pins the leading zero)."""
    if not isinstance(port, str) or not _PORT_PATTERN.fullmatch(port):
        return False
    return 1 <= int(port) <= 65535


def is_canonical_uuid(value: str) -> bool:
    """instance_id grammar (spec §3): canonical lowercase UUID,
    8-4-4-4-12."""
    return bool(isinstance(value, str) and _UUID_PATTERN.fullmatch(value))


# ============================================================================
# Mint-side pubkey hygiene (D2 — normative at mint, spec §7 O13)
# ============================================================================


def validate_ed25519_pubkey(raw32: bytes) -> None:
    """Mint-side Ed25519 pubkey hygiene: canonical encoding + on-curve +
    NOT small-order ([8]P == identity).

    `cryptography` leniently ACCEPTS small-order keys (spec §7 O13: the
    round-2 review tested it — they verify forged signatures), so the
    real group arithmetic in ``ed25519_group`` does the check. This is
    the NORMATIVE closure of the small-order problem: every pubkey that
    leaves this process (the instance key itself; every attested app
    key) passed through here.

    Raises:
        ValidationError: code ``ed25519_mint_reject`` on any failure
            (§12 neg/mint-small-order pins the identity encoding
            ``01 || 31 zero bytes`` as MUST-REJECT).
    """
    if len(raw32) != 32 or not ed25519_group.is_strict_pubkey(raw32):
        raise ValidationError(
            "Ed25519 public key rejected: non-canonical or small-order",
            {"code": "ed25519_mint_reject"},
        )


# ============================================================================
# Effective database path (deployment-config contract)
# ============================================================================


def effective_db_path() -> str | None:
    """The database path the instance's durable state keys off.

    ``settings.database_path`` stays None under the RFC-004 deployment
    config — the db path flows through MEMOGARDEN_DATA_DIR + verb via
    ``system.host.environment``; the field's own contract (api/config.py)
    says None means "resolved via get_db_path('core') using environment
    variables". Both durable-state consumers share this helper so
    custody lands next to the live database instead of a per-process
    vacuum: the Phase-1 live deploy (2026-12-29) found instance_id
    churning every restart AND the identity key taking its in-memory
    branch, because both keyed off the raw settings field.
    """
    if settings.database_path:
        return settings.database_path
    try:
        from system.host.environment import get_db_path as _canonical_db_path

        return str(_canonical_db_path("core"))
    except (OSError, ValueError):
        return None


# ============================================================================
# Instance identity keypair (D1) — lazy mint, per-process memo
# ============================================================================


@dataclass(frozen=True)
class InstanceIdentity:
    """The instance's identity material (parent spec §3)."""

    key: Ed25519PrivateKey
    raw_pubkey: bytes
    pubkey_b64: str
    key_id: str


_IDENTITY: InstanceIdentity | None = None


def _key_from_private(key: Ed25519PrivateKey) -> InstanceIdentity:
    """Wrap a private key with the pinned encodings; validates the minted
    pubkey with the small-order/canonical check as hygiene (D1 — a
    generated Ed25519 key is always a valid point, so failure here means
    the group arithmetic itself is broken: refuse loudly)."""
    raw = key.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )
    validate_ed25519_pubkey(raw)
    return InstanceIdentity(
        key=key,
        raw_pubkey=raw,
        pubkey_b64=base64.b64encode(raw).decode("ascii"),
        key_id=sha256_hex(raw)[:_KEY_ID_LEN],
    )


def _load_or_mint_key() -> Ed25519PrivateKey:
    """Custody per the module docstring: PEM file 0600 under
    settings.identity_dir (dir 0700) — except on ":memory:" databases
    (tests), where the key stays in-memory, mirroring get_instance_id().
    """
    db_path = effective_db_path()
    if not db_path or db_path == ":memory:":
        return Ed25519PrivateKey.generate()

    identity_dir = Path(settings.identity_dir)
    key_file = identity_dir / _KEY_FILE_NAME
    try:
        identity_dir.mkdir(mode=0o700, exist_ok=True)
    except OSError as e:
        raise RuntimeError(
            f"cannot create the instance identity directory "
            f"{identity_dir}: {e}"
        ) from e

    if key_file.is_file():
        try:
            key = serialization.load_pem_private_key(
                key_file.read_bytes(), password=None
            )
        except (ValueError, OSError) as e:
            raise RuntimeError(
                f"cannot load the instance identity key {key_file}: {e}"
            ) from e
        if not isinstance(key, Ed25519PrivateKey):
            raise RuntimeError(
                f"instance identity key {key_file} is not an Ed25519 key"
            )
        return key

    key = Ed25519PrivateKey.generate()
    pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    try:
        # O_CREAT|O_EXCL + mode 0600: a concurrent worker's mint loses
        # the race cleanly and reloads the winner's key below.
        fd = os.open(key_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return _load_or_mint_key()
    except OSError as e:
        raise RuntimeError(
            f"cannot write the instance identity key {key_file}: {e}"
        ) from e
    with os.fdopen(fd, "wb") as fh:
        fh.write(pem)
    os.chmod(key_file, 0o600)  # belt-and-braces: the mode is 0600
    logger.info("Minted instance identity key: %s", key_file)
    return key


def get_instance_identity() -> InstanceIdentity:
    """The instance identity material, minted lazily and memoized
    per-process (one key per process lifetime)."""
    global _IDENTITY
    if _IDENTITY is None:
        _IDENTITY = _key_from_private(_load_or_mint_key())
    return _IDENTITY


def sign_with_instance_key(message: bytes) -> bytes:
    """Ed25519-sign a canonical string's ASCII bytes with the instance
    identity key."""
    return get_instance_identity().key.sign(message)


def instance_pubkey_object() -> Ed25519PublicKey:
    """The instance public key object (verify-side helper)."""
    return get_instance_identity().key.public_key()


# ============================================================================
# Signature verify helpers (strict Ed25519)
# ============================================================================


def verify_ed25519_signature(pubkey_raw: bytes, message: bytes, sig: bytes) -> bool:
    """Strict Ed25519 verify (cryptography's Ed25519 is RFC 8032
    strict). Returns False on any failure — verifiers fail closed."""
    if len(pubkey_raw) != 32 or len(sig) != 64:
        return False
    try:
        Ed25519PublicKey.from_public_bytes(pubkey_raw).verify(sig, message)
    except InvalidSignature:
        return False
    return True


def verify_mint_self_signature(
    instance_id: str,
    app_pubkey_b64: str,
    tls_spki_hash: str,
    ext: str,
    mint_sig_b64: str,
) -> None:
    """Verify the registration payload's mint self-signature (spec §4,
    verify-before-sign): rebuild the mint string v2 with THIS instance's
    id (the anti-replay binding) and verify under ``app_pubkey``.

    Raises:
        ValidationError: grammar mismatch, or the signature does not
            verify under the app pubkey (§12 neg/mint-wrong-key — a
            third key's self-sig must fail closed).
    """
    raw = strict_b64_decode(app_pubkey_b64)
    if raw is None or len(raw) != 32 or len(app_pubkey_b64) != _PUBKEY_B64_LEN:
        raise ValidationError(
            "app_pubkey is not strict base64 of 32 bytes",
            {"code": "mint_grammar"},
        )
    sig = strict_b64_decode(mint_sig_b64)
    if sig is None or len(sig) != 64 or len(mint_sig_b64) != _SIG_B64_LEN:
        raise ValidationError(
            "mint_sig is not strict base64 of 64 bytes",
            {"code": "mint_grammar"},
        )
    if not (
        isinstance(tls_spki_hash, str)
        and re.fullmatch(r"[0-9a-f]{64}\Z", tls_spki_hash)
    ):
        raise ValidationError(
            "tls_spki_hash must be 64 lowercase hex characters",
            {"code": "mint_grammar"},
        )
    validate_ext_policy(ext)
    if not is_canonical_uuid(instance_id):
        raise ValidationError(
            "this instance's id is not a canonical UUID (operator action "
            "required)",
            {"code": "mint_grammar"},
        )
    message = mint_string_v2(
        instance_id, app_pubkey_b64, tls_spki_hash, ext_hash(ext)
    ).encode("ascii")
    if not verify_ed25519_signature(raw, message, sig):
        raise ValidationError(
            "mint self-signature does not verify under app_pubkey",
            {"code": "mint_signature_invalid"},
        )


# ============================================================================
# Attestation mint (D5 — approval, spec §4)
# ============================================================================


def mint_attestation_document(instance_id: str, app_pubkey_b64: str) -> dict:
    """Mint the attestation for an approved satellite (spec §4): the
    canonical string v2, Ed25519-signed by the INSTANCE identity key;
    strict-form timestamps; ``ext = "{}"``; validity =
    settings.attestation_validity_days (90, provisional).
    ``attestation_id`` = first 16 hex of sha256(canonical string).

    Returns:
        ``{"attestation": <document object per spec §7's response shape>,
        "attestation_string": <canonical string>, "attestation_id":
        <16 hex>}`` — the caller persists the document with the
        enrollment row so the claim response can serve it, and records
        attestation_id on the provider row (audit = the provider row,
        spec §4 A7).
    """
    now = datetime.now(UTC)
    issued_at = strict_utc_z(now)
    expires_at = strict_utc_z(now + timedelta(days=settings.attestation_validity_days))
    ext = "{}"
    canonical = attestation_string_v2(
        instance_id, app_pubkey_b64, issued_at, expires_at, ext_hash(ext)
    )
    sig = sign_with_instance_key(canonical.encode("ascii"))
    return {
        "attestation": {
            "instance_pubkey": get_instance_identity().pubkey_b64,
            "sig": base64.b64encode(sig).decode("ascii"),
            "issued_at": issued_at,
            "expires_at": expires_at,
            "ext": ext,
        },
        "attestation_string": canonical,
        "attestation_id": sha256_hex(canonical.encode("ascii"))[:_KEY_ID_LEN],
    }


# ============================================================================
# Capability mint (D6 — POST /mg/satellite-capability, spec §5)
# ============================================================================


def mint_capability_document(participant: str) -> dict:
    """Mint a per-app capability document (spec §5): canonical string v1
    signed by the instance key; ``scopes = "read,outbox"`` (v1 fixed
    vocabulary); ``ext = "{}"``; validity =
    settings.capability_validity_days (7, provisional). Re-minted fresh
    on every call — no server-side cache. The satellite verifies
    offline; lapsed capabilities surface DEGRADED, never a lockout
    (A8-consistent).

    Raises:
        ValidationError: the bound slug fails the participant grammar
            ``^[a-z][a-z0-9-]*$`` (a wire rule — the mint refuses to
            produce an unparseable document; this repo's /apps slugs may
            also carry underscores, which the v1 capability vocabulary
            does not admit).
    """
    if not isinstance(participant, str) or not _PARTICIPANT_PATTERN.fullmatch(
        participant
    ):
        raise ValidationError(
            "participant must match ^[a-z][a-z0-9-]*$",
            {"code": "capability_participant_grammar", "participant": participant},
        )
    now = datetime.now(UTC)
    issued_at = strict_utc_z(now)
    expires_at = strict_utc_z(now + timedelta(days=settings.capability_validity_days))
    ext = "{}"
    canonical = capability_string_v1(
        get_instance_id_of_record(),
        participant,
        CAPABILITY_SCOPES_V1,
        issued_at,
        expires_at,
        ext_hash(ext),
    )
    sig = sign_with_instance_key(canonical.encode("ascii"))
    return {
        "proto": CAPABILITY_DOCUMENT_PROTO,
        "instance_id": get_instance_id_of_record(),
        "participant": participant,
        "scopes": CAPABILITY_SCOPES_V1,
        "issued_at": issued_at,
        "expires_at": expires_at,
        "ext": ext,
        "instance_pubkey": get_instance_identity().pubkey_b64,
        "sig": base64.b64encode(sig).decode("ascii"),
    }


def get_instance_id_of_record() -> str:
    """The instance_id that canonical strings bind — the SAME id
    /-/health and /-/identity serve (api/middleware/platform.
    get_instance_id, imported lazily to keep this module free of the
    Flask import cycle at module load)."""
    from .middleware.platform import get_instance_id

    return get_instance_id()


# ============================================================================
# CSR verification + TLS leaf minting (D5 — approval, spec §4 CA policy)
# ============================================================================


def load_pkcs10_csr(csr_pem: str):
    """Parse a PEM PKCS#10 CSR. Raises ValidationError on any parse
    failure (grammar gate — the CSR is the TLS key's possession proof)."""
    if not isinstance(csr_pem, str):
        raise ValidationError(
            "csr_pem must be a PEM string", {"code": "csr_grammar"}
        )
    try:
        return x509.load_pem_x509_csr(csr_pem.encode("ascii"))
    except (ValueError, UnicodeEncodeError) as e:
        raise ValidationError(
            f"csr_pem does not parse as a PEM PKCS#10 CSR: {e}",
            {"code": "csr_grammar"},
        ) from None


def verify_csr_self_signature(csr) -> None:
    """Verify the CSR's self-signature: the signature over
    ``tbs_certrequest_bytes`` under the CSR's OWN public key
    (§12 neg/csr-badsig — the core-side check must fail closed).
    Subject and requested extensions are IGNORED, never honored (the
    core sets everything itself, spec §4) — this check never reads them.

    Raises:
        ValidationError: code ``csr_signature_invalid`` on failure.
    """
    public_key = csr.public_key()
    try:
        if isinstance(public_key, ec.EllipticCurvePublicKey):
            public_key.verify(
                csr.signature,
                csr.tbs_certrequest_bytes,
                ec.ECDSA(csr.signature_hash_algorithm),
            )
        else:
            public_key.verify(
                csr.signature,
                csr.tbs_certrequest_bytes,
                padding.PKCS1v15(),
                csr.signature_hash_algorithm,
            )
    except InvalidSignature:
        raise ValidationError(
            "CSR self-signature does not verify under its own public key",
            {"code": "csr_signature_invalid"},
        ) from None


def csr_spki_sha256(csr) -> str:
    """Lowercase hex sha256 of the CSR public key's DER
    SubjectPublicKeyInfo — the value the mint string's tls_spki_hash
    must equal (the identity key vouches for the TLS key, spec §4)."""
    spki_der = csr.public_key().public_bytes(
        serialization.Encoding.DER,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    return sha256_hex(spki_der)


def _load_internal_ca() -> tuple:
    """(ca_key, ca_cert) from settings.tls_dir (ca.key/ca.crt — the
    host CA of record, SECURITY-INVENTORY line 471). Absent material →
    a typed ValidationError (fail closed — a satellite approval cannot
    mint a leaf without its issuer; non-satellite approvals never touch
    this lane)."""
    tls_dir = Path(settings.tls_dir)
    try:
        ca_key = serialization.load_pem_private_key(
            (tls_dir / "ca.key").read_bytes(), password=None
        )
        ca_cert = x509.load_pem_x509_certificate((tls_dir / "ca.crt").read_bytes())
    except (OSError, ValueError) as e:
        raise ValidationError(
            f"satellite approval requires the internal CA "
            f"(ca.key/ca.crt) under {tls_dir}: {e}",
            {"code": "satellite_ca_unavailable"},
        ) from e
    return ca_key, ca_cert


def mint_satellite_leaf(csr, validity_days: int | None = None) -> str:
    """Sign the CSR's public key with the internal CA (spec §4 CA
    policy + the host leaf precedent, 1825 d):

    - subject NON-IDENTIFYING: ``CN=MemoGarden Satellite`` only;
    - opaque serial (x509.random_serial_number());
    - basicConstraints CA:false CRITICAL; keyUsage digitalSignature
      CRITICAL; extendedKeyUsage serverAuth;
    - SAN = ``IP:127.0.0.1`` ONLY, HARD-CODED — this helper takes NO
      SAN parameter (structural issuance-side refusal: loopback leaves
      cannot be minted outside the satellite approval path) and
      CSR-requested SANs are IGNORED, never honored;
    - SKI from the CSR pubkey, AKI from the CA cert.

    Returns:
        The leaf certificate PEM.
    """
    ca_key, ca_cert = _load_internal_ca()
    days = validity_days or settings.satellite_leaf_validity_days
    now = datetime.now(UTC).replace(microsecond=0)
    csr_public_key = csr.public_key()
    leaf = (
        x509.CertificateBuilder()
        .subject_name(
            x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, _LEAF_SUBJECT_CN)])
        )
        .issuer_name(ca_cert.subject)
        .public_key(csr_public_key)
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(hours=1))
        .not_valid_after(now + timedelta(days=days))
        .add_extension(
            x509.BasicConstraints(ca=False, path_length=None), critical=True
        )
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=False,
                crl_sign=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(
            x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]),
            critical=False,
        )
        .add_extension(
            x509.SubjectAlternativeName(
                [x509.IPAddress(ipaddress.ip_address(_LEAF_SAN_IP))]
            ),
            critical=False,
        )
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(csr_public_key),
            critical=False,
        )
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()),
            critical=False,
        )
        .sign(ca_key, hashes.SHA256())
    )
    return leaf.public_bytes(serialization.Encoding.PEM).decode("ascii")


def tls_cert_fingerprints() -> tuple[str | None, str | None]:
    """(tls_ca_fingerprint, tls_leaf_fingerprint) for /-/identity —
    lowercase hex sha256 of the DER ca.crt/leaf.crt under
    settings.tls_dir; (None, None) when absent (the documented D7
    deviation: the document stays servable before CA provisioning)."""
    tls_dir = Path(settings.tls_dir)
    try:
        ca_der = (tls_dir / "ca.crt").read_bytes()
        leaf_der = (tls_dir / "leaf.crt").read_bytes()
    except OSError:
        return None, None
    try:
        # The fingerprints are lowercase hex sha256 of the DER-encoded
        # certificates (parent spec §3 encodings of record).
        return sha256_hex(
            x509.load_pem_x509_certificate(ca_der).public_bytes(
                serialization.Encoding.DER
            )
        ), sha256_hex(
            x509.load_pem_x509_certificate(leaf_der).public_bytes(
                serialization.Encoding.DER
            )
        )
    except ValueError:
        return None, None
