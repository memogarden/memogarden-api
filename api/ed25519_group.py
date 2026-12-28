"""Pure-python RFC 8032 Ed25519 group arithmetic — point validation only.

The `cryptography` library (51.0.1) exposes no curve-point operations and
leniently ACCEPTS small-order Ed25519 public keys (satellite-handshake
spec §7 O13 note: mainstream verifiers accept small-order keys with
forged signatures), so the mint-side hygiene check needs real group
arithmetic: decode the point, compute ``[8]P``, reject when the result
is the identity element. This module is the standard public-domain
reference implementation (RFC 8032 §5.1 / the classic ed25519.py shape),
trimmed to exactly what the check needs:

- ``decompress`` — §5.1.3 point decompression with the canonical checks
  (y < p, x sign bit, x = 0 with sign bit set is rejected as
  non-canonical; a non-residue x² is rejected as off-curve);
- ``point_add`` / ``scalarmult`` — extended-coordinate Edwards arithmetic;
- ``is_identity`` — the affine identity test (projective tuple equality
  is not meaningful — Z varies);
- ``is_strict_pubkey`` — the mint-side check itself: canonical encoding,
  on-curve, and NOT small-order (``[8]P == identity``);
- ``group_self_check`` — the ``[l]P == identity`` sanity that validates
  the group arithmetic used by the small-order test (§12's O13 note).

Content-agnostic, stdlib-only, no MemoGarden imports — it mirrors the
artifact-handler workers' posture: safe to import from anywhere.
"""

# Field and group constants (RFC 8032 §5.1).
p = 2**255 - 19
# The group order l.
group_order = 2**252 + 27742317777372353535851937790883648493
# Edwards curve constant d = -121665/121666 (mod p).
d = -121665 * pow(121666, p - 2, p) % p
# sqrt(-1) (mod p) — used to pick the other square root when the first
# candidate x² is not a residue.
sqrt_m1 = pow(2, (p - 1) // 4, p)

# Identity element, extended coordinates (X:Y:Z:T) — x = X/Z, y = Y/Z.
IDENTITY = (0, 1, 1, 0)


def _inv(x: int) -> int:
    """Modular inverse mod p (p prime — Fermat)."""
    return pow(x, p - 2, p)


def decompress(encoded: bytes) -> tuple[int, int, int, int] | None:
    """§5.1.3 point decompression with canonical checks.

    Returns the point in extended coordinates, or None when the encoding
    is non-canonical (y >= p, or the sign bit set on x = 0) or off-curve
    (x² has no square root). The caller distinguishes rejection reasons
    only as "invalid" — the grammar gate treats them identically.
    """
    if len(encoded) != 32:
        return None
    y = int.from_bytes(encoded, "little")
    sign = y >> 255
    y &= (1 << 255) - 1
    if y >= p:  # non-canonical y encoding
        return None
    xx = (y * y - 1) * (_inv(d * y * y + 1)) % p
    x = pow(xx, (p + 3) // 8, p)
    if (x * x - xx) % p != 0:
        x = x * sqrt_m1 % p
    if (x * x - xx) % p != 0:  # x² is a non-residue → point not on curve
        return None
    if x == 0 and sign:  # non-canonical: x = 0 has no negative encoding
        return None
    if x % 2 != sign:
        x = p - x
    return (x, y, 1, x * y % p)


def point_add(P: tuple, Q: tuple) -> tuple:
    """Extended-coordinate Edwards addition (the standard birational
    form — complete for twisted Edwards curves with d non-square)."""
    x1, y1, z1, t1 = P
    x2, y2, z2, t2 = Q
    a = (y1 - x1) * (y2 - x2) % p
    b = (y1 + x1) * (y2 + x2) % p
    c = 2 * d * t1 * t2 % p
    dd = 2 * z1 * z2 % p
    e = b - a
    f = dd - c
    g = dd + c
    h = b + a
    return (e * f % p, g * h % p, f * g % p, e * h % p)


def scalarmult(P: tuple, e: int) -> tuple:
    """[e]P by double-and-add (LSB first)."""
    Q = IDENTITY
    while e > 0:
        if e & 1:
            Q = point_add(Q, P)
        P = point_add(P, P)
        e >>= 1
    return Q


def is_identity(P: tuple) -> bool:
    """Affine identity test (x, y) == (0, 1) — never compare projective
    tuples directly (Z varies)."""
    X, Y, Z, _T = P
    zinv = _inv(Z)
    return X * zinv % p == 0 and Y * zinv % p == 1


def is_strict_pubkey(encoded: bytes) -> bool:
    """The mint-side hygiene check (satellite spec §7 O13, normative at
    mint): canonical encoding + on-curve + NOT small-order.

    Small order means the point's order divides the cofactor 8, i.e.
    [8]P is the identity — such keys enable signature-forgeries against
    lenient verifiers, so the mint refuses them before any material is
    signed or stored.
    """
    P = decompress(encoded)
    if P is None:
        return False
    return not is_identity(scalarmult(P, 8))


def group_self_check(encoded: bytes) -> None:
    """The [l]P == identity self-check (§12 O13 note): decompress a REAL
    group member (any valid pubkey) and verify the full-order scalar
    annihilates it — the check that validates the group arithmetic used
    by the small-order test. Raises AssertionError when the arithmetic
    is broken; called by the vector tests with a vector pubkey."""
    P = decompress(encoded)
    assert P is not None, "self-check input must decode to a valid point"
    assert is_identity(scalarmult(P, group_order)), (
        "Ed25519 group arithmetic broken: [l]P != identity"
    )
