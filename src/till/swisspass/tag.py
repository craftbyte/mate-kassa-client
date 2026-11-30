"""What the till does with a member's SwissPass card: read the card id it carries.

A SwissPass is a third carrier for a member's card id, beside a DESFire card
(`till.desfire.tag`) and a FIDO2 key (`till.fido.tag`). Unlike those it is
read-only: nothing is written to it. Its own identity *is* the card id.

A SwissPass carries, in a proprietary applet (AID below), a 16-byte MediumID and
a compressed P-256 card key, bound together by a compact certificate whose issuer
signature chains to the pinned `SwissPass_CA_1` key. The applet also signs a
challenge with the card key. So the card is a self-contained PKI token, and the
till stores no per-card secret. On every read it:

1. checks the certificate is a genuine, in-date SwissPass (issuer signature against
   the pinned CA) -- which binds a *unique* MediumID to the card key, the CA being
   trusted to issue unique MediumIDs;
2. checks a fresh random challenge signed by that certificate's key -- possession.

The card id is the MediumID as a UUID, so a genuine SwissPass resolves to the same
account on every till with nothing enrolled onto the card. Enrolling a SwissPass is
just the usual `card_added` tying that card id to an account.

The protocol was reverse-engineered from PC/SC traces (see the `swisspass` project),
not an official spec. `cryptography` does the ECDSA/ASN.1 work and is imported
lazily, so a till without SwissPass needs neither it nor pyscard. Nothing here
logs: every value is card content.
"""

from __future__ import annotations

import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from till.cards import CardWrite

AID = bytes.fromhex("A0000006260101010001")

SEL_SIGN, SEL_ID, SEL_KEY, SEL_CERT = 0x01, 0x02, 0x04, 0x08
TAG_SIG, TAG_CERT, TAG_ID, TAG_KEY = 0x01, 0x03, 0x04, 0x05

# SwissPass_CA_1 key: recovered from three certificates, confirmed correct by the
# project owner, so it is pinned as the trust anchor.
RECOVERED_CA_NAME = "SwissPass_CA_1"
RECOVERED_CA_KEY = bytes.fromhex("03C0773809C2D673A8FAC85A1AF2F3AF131E53743E5E42EA07697B85D536E0F2DE")
_SIG_ALG = bytes.fromhex("300A06082A8648CE3D040302")  # ecdsa-with-SHA256, parameters absent
_EC_ALG = bytes.fromhex("301306072A8648CE3D020106082A8648CE3D030107")
CHALLENGE_LENGTHS = (32, 64)  # other lengths return 6700


@dataclass(frozen=True)
class SwisspassSettings:
    """Turns the carrier on. The CA is pinned in this module; genuineness is required."""


class SwissPassError(Exception):
    """A card could not be read or enrolled. `code` is stable and meant for the UI."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code


@dataclass
class Certificate:
    version: int
    medium_id: bytes
    issuer_name: str
    not_before: datetime
    not_after: datetime
    public_key: bytes  # compressed P-256 point
    signature_der: bytes


def require() -> None:
    """Raise ImportError if the crypto this needs is missing (checked at config time)."""
    import cryptography  # noqa: F401


# --- the applet -----------------------------------------------------------------------


class _Channel:
    """ISO 7816 APDUs over the reader's live connection, with 61xx/6Cxx handling."""

    def __init__(self, connection: Any) -> None:
        self._connection = connection

    def _send(self, apdu: bytes) -> tuple[bytes, int]:
        answer = self._connection.transceive(apdu)  # OSError here means the card has gone
        if len(answer) < 2:
            raise SwissPassError("swisspass_failed", "short response from the card")
        return answer[:-2], (answer[-2] << 8) | answer[-1]

    def tx(self, apdu: list[int]) -> tuple[bytes, int]:
        data, sw = self._send(bytes(apdu))
        while sw >> 8 == 0x61:  # more data: GET RESPONSE
            more, sw = self._send(bytes([0x00, 0xC0, 0x00, 0x00, sw & 0xFF]))
            data += more
        if sw >> 8 == 0x6C:  # wrong Le: retry with the length the card asks for
            data, sw = self._send(bytes(apdu[:4]) + bytes([sw & 0xFF]))
        return data, sw

    def select(self, aid: bytes) -> tuple[bytes, int]:
        return self.tx([0x00, 0xA4, 0x04, 0x00, len(aid), *aid, 0x00])


def select_swisspass(connection: Any) -> bool:
    """Whether the token answers the SwissPass application SELECT. Non-destructive."""
    _, sw = _Channel(connection).select(AID)
    return sw == 0x9000


def read_swisspass(connection: Any, settings: SwisspassSettings) -> str | None:
    """The card id a SwissPass carries, or None when it is not a genuine, live one.

    A genuine but un-enrolled SwissPass still yields its card id; the usual card
    resolution then reports it unknown.
    """
    try:
        return _authenticate(_Channel(connection))
    except SwissPassError:
        return None  # not a SwissPass, or not genuine/live: not one of ours


def write_swisspass(connection: Any, settings: SwisspassSettings) -> CardWrite:
    """Enroll the SwissPass on the reader: prove it is genuine and live, return its id.

    The id is the card's own MediumID (as a UUID), not one the till picks, so
    `CardWrite.card_id` carries it back for the `card_added` event. SwissPassError
    with a stable `code` (`swisspass_not_genuine`, `swisspass_expired`, `swisspass_failed`).
    """
    return CardWrite(card_type="swisspass", card_id=_authenticate(_Channel(connection)), previous=None)


def _authenticate(channel: _Channel) -> str:
    """SELECT, prove the certificate is a genuine live SwissPass and the card holds
    its key, and return the MediumID as a UUID. Raises SwissPassError otherwise."""
    _, sw = channel.select(AID)
    if sw != 0x9000:
        raise SwissPassError("swisspass_failed", "not a SwissPass")
    cert = _read_certificate(channel)
    if verify_certificate_signature(cert) is not True:
        raise SwissPassError("swisspass_not_genuine", "not a genuine SwissPass certificate")
    now = datetime.now(timezone.utc)
    if not cert.not_before <= now <= cert.not_after:
        raise SwissPassError("swisspass_expired", "the SwissPass certificate is not valid now")
    challenge = secrets.token_bytes(32)
    if not _verify_challenge(cert.public_key, challenge, _sign_challenge(channel, challenge)):
        raise SwissPassError("swisspass_failed", "the card did not prove its key")
    return str(uuid.UUID(bytes=cert.medium_id))


def _read_certificate(channel: _Channel) -> Certificate:
    data, sw = channel.tx([0xA0, 0x02, 0x00, 0x00, 0x01, SEL_CERT])
    if sw != 0x9000:
        raise SwissPassError("swisspass_failed", f"certificate read SW={sw:04X}")
    return parse_certificate(data)


def _sign_challenge(channel: _Channel, challenge: bytes) -> bytes:
    if len(challenge) not in CHALLENGE_LENGTHS:
        raise SwissPassError("swisspass_failed", "challenge must be 32 or 64 bytes")
    data, sw = channel.tx([0xA0, 0x02, 0x00, 0x00, 1 + len(challenge), SEL_SIGN, *challenge])
    if sw != 0x9000:
        raise SwissPassError("swisspass_failed", f"sign SW={sw:04X}")
    objs = parse_tlv(data)
    if list(objs) != [TAG_SIG] or len(objs[TAG_SIG]) != 1:
        raise SwissPassError("swisspass_failed", "unexpected sign response")
    sig = objs[TAG_SIG][0]
    _check_der_signature(sig)
    return sig


# --- parsing and verification (ported from the swisspass project, proven on real cards) ---


def parse_tlv(data: bytes) -> dict[int, list[bytes]]:
    """Proprietary 1-byte tag / 1-byte length TLV. Strict: no truncation, no trailing bytes."""
    out: dict[int, list[bytes]] = {}
    i = 0
    while i < len(data):
        if len(data) - i < 2:
            raise SwissPassError("swisspass_failed", "truncated TLV header")
        tag, ln = data[i], data[i + 1]
        i += 2
        if ln > len(data) - i:
            raise SwissPassError("swisspass_failed", f"TLV tag {tag:02X} length exceeds response")
        out.setdefault(tag, []).append(data[i:i + ln])
        i += ln
    return out


def load_public_key(point: bytes) -> Any:
    from cryptography.hazmat.primitives.asymmetric import ec

    if len(point) != 33 or point[0] not in (2, 3):
        raise SwissPassError("swisspass_failed", "malformed compressed P-256 point")
    try:
        return ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), point)
    except ValueError as ex:
        raise SwissPassError("swisspass_failed", f"invalid P-256 point: {ex}") from ex


def _check_der_signature(sig: bytes) -> None:
    from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

    try:
        decode_dss_signature(sig)
    except ValueError as ex:
        raise SwissPassError("swisspass_failed", "malformed DER ECDSA signature") from ex


def parse_certificate(raw: bytes) -> Certificate:
    """Parse a full `03 LL ...` compact certificate object."""
    objs = parse_tlv(raw)
    if list(objs) != [TAG_CERT] or len(objs[TAG_CERT]) != 1:
        raise SwissPassError("swisspass_failed", "certificate object is not a single tag 03")
    body = objs[TAG_CERT][0]
    pos = 0

    def take(n: int) -> bytes:
        nonlocal pos
        if n > len(body) - pos:
            raise SwissPassError("swisspass_failed", "truncated certificate")
        chunk = body[pos:pos + n]
        pos += n
        return chunk

    version = take(1)[0]
    medium_id = take(16)
    name_raw = take(take(1)[0])
    try:
        issuer = name_raw.decode("ascii")
    except UnicodeDecodeError as ex:
        raise SwissPassError("swisspass_failed", "issuer name is not ASCII") from ex
    nb, na = (int.from_bytes(take(5), "big") for _ in range(2))
    key = take(take(1)[0])
    sig = take(take(1)[0])
    if pos != len(body):
        raise SwissPassError("swisspass_failed", "trailing bytes in certificate")
    load_public_key(key)
    _check_der_signature(sig)
    try:
        not_before = datetime.fromtimestamp(nb, timezone.utc)
        not_after = datetime.fromtimestamp(na, timezone.utc)
    except (OverflowError, OSError, ValueError) as ex:
        raise SwissPassError("swisspass_failed", "certificate validity out of range") from ex
    if not_after < not_before:
        raise SwissPassError("swisspass_failed", "certificate validity ends before it starts")
    return Certificate(version, medium_id, issuer, not_before, not_after, key, sig)


def _der(tag: int, value: bytes) -> bytes:
    n = len(value)
    if n < 128:
        head = bytes([n])
    else:
        k = (n.bit_length() + 7) // 8
        head = bytes([0x80 | k]) + n.to_bytes(k, "big")
    return bytes([tag]) + head + value


def _signed_integer(raw: bytes) -> bytes:
    """Minimal two's-complement INTEGER. Must NOT force the MediumID positive (signature would break)."""
    while len(raw) > 1 and ((raw[0] == 0 and raw[1] < 128) or (raw[0] == 255 and raw[1] >= 128)):
        raw = raw[1:]
    return _der(0x02, raw)


def _cn(value: bytes) -> bytes:
    return _der(0x30, _der(0x31, _der(0x30, bytes.fromhex("0603550403") + _der(0x0C, value))))


def _utc_time(dt: datetime) -> bytes:
    if not 1950 <= dt.year <= 2049:
        raise SwissPassError("swisspass_failed", "date outside the verified UTCTime profile")
    return _der(0x17, dt.strftime("%y%m%d%H%M%SZ").encode("ascii"))


def reconstruct_tbs(cert: Certificate) -> bytes:
    """The DER TBSCertificate that the issuer signed (profile verified on three cards)."""
    from cryptography.hazmat.primitives import serialization

    if cert.version != 2:
        raise SwissPassError("swisspass_failed", f"unsupported certificate version {cert.version}")
    key = load_public_key(cert.public_key)
    point = key.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    spki = _der(0x30, _EC_ALG + _der(0x03, b"\x00" + point))
    return _der(0x30,
                _der(0xA0, _der(0x02, bytes([cert.version])))
                + _signed_integer(cert.medium_id)
                + _SIG_ALG
                + _cn(cert.issuer_name.encode("ascii"))
                + _der(0x30, _utc_time(cert.not_before) + _utc_time(cert.not_after))
                + _cn(cert.medium_id.hex().upper().encode("ascii"))
                + spki)


def verify_certificate_signature(cert: Certificate, issuer_key: bytes | None = None) -> bool | None:
    """Issuer-signature check. None if the profile/issuer is not one we can rebuild."""
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec

    if issuer_key is None:  # read here, not as a default, so tests can pin another CA
        issuer_key = RECOVERED_CA_KEY
    if cert.issuer_name != RECOVERED_CA_NAME:
        return None
    try:
        tbs = reconstruct_tbs(cert)
    except SwissPassError:
        return None
    try:
        load_public_key(issuer_key).verify(cert.signature_der, tbs, ec.ECDSA(hashes.SHA256()))
        return True
    except InvalidSignature:
        return False


def _verify_challenge(card_public_key: bytes, challenge: bytes, signature_der: bytes) -> bool:
    """ECDSA-SHA256 over the exact challenge bytes, against the certificate's card key."""
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec

    try:
        load_public_key(card_public_key).verify(signature_der, challenge, ec.ECDSA(hashes.SHA256()))
        return True
    except InvalidSignature:
        return False
