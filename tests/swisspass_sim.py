"""A fake SwissPass card for the tests: a real-ECDSA applet over the APDU channel.

The card signs challenges and carries a compact certificate whose issuer signature
is a real ECDSA over the rebuilt TBS. Tests pin a test CA in place of the recovered
SwissPass CA (`monkeypatch.setattr(swisspass.tag, "RECOVERED_CA_KEY", ...)`), so the
genuine path runs without a real card. No card data here is real.
"""

from __future__ import annotations

import time
from datetime import datetime, timezone

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

from till.swisspass import tag as sp

MID = bytes(range(16))  # 00 01 .. 0F
NB = int(datetime(2024, 10, 10, tzinfo=timezone.utc).timestamp())
NA = int(datetime(2034, 10, 10, tzinfo=timezone.utc).timestamp())
PAST = int(datetime(2001, 1, 1, tzinfo=timezone.utc).timestamp())


def compressed(priv: ec.EllipticCurvePrivateKey) -> bytes:
    return priv.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.CompressedPoint
    )


def _tlv(tag: int, value: bytes) -> bytes:
    return bytes([tag, len(value)]) + value


def _sw(data: bytes, sw: int) -> bytes:
    return data + bytes([sw >> 8, sw & 0xFF])


def cert_bytes(mid: bytes, card_pub: bytes, ca_priv: ec.EllipticCurvePrivateKey,
               issuer: str = sp.RECOVERED_CA_NAME, nb: int = NB, na: int = NA,
               version: int = 2) -> bytes:
    """A compact certificate whose issuer signature really verifies against `ca_priv`."""
    cert = sp.Certificate(version, mid, issuer,
                          datetime.fromtimestamp(nb, timezone.utc),
                          datetime.fromtimestamp(na, timezone.utc),
                          card_pub, bytes.fromhex("3006020100020100"))  # placeholder sig
    sig = ca_priv.sign(sp.reconstruct_tbs(cert), ec.ECDSA(hashes.SHA256()))
    name = issuer.encode("ascii")
    body = (bytes([version]) + mid + bytes([len(name)]) + name
            + nb.to_bytes(5, "big") + na.to_bytes(5, "big")
            + bytes([len(card_pub)]) + card_pub + bytes([len(sig)]) + sig)
    return _tlv(sp.TAG_CERT, body)


class FakeConnection:
    """A SwissPass applet over `transceive(apdu)->bytes` (data + SW), signing for real."""

    def __init__(self, card_priv, cert, mid=MID, select_sw=0x9000, gone=False):
        self.card_priv = card_priv  # the key the card signs challenges with
        self.cert = cert
        self.mid = mid
        self.select_sw = select_sw
        self.gone = gone

    def transceive(self, apdu: bytes) -> bytes:
        if self.gone:
            raise OSError("the card has gone")
        apdu = bytes(apdu)
        if apdu[:4] == bytes([0x00, 0xA4, 0x04, 0x00]):
            return _sw(b"", self.select_sw)
        if apdu[:4] == bytes([0xA0, 0x02, 0x00, 0x00]):
            data = apdu[5:5 + apdu[4]]
            sel = data[0]
            if sel == sp.SEL_CERT:
                return _sw(self.cert, 0x9000)
            if sel == sp.SEL_SIGN:
                return _sw(_tlv(sp.TAG_SIG, self.card_priv.sign(data[1:], ec.ECDSA(hashes.SHA256()))), 0x9000)
            if sel == sp.SEL_ID:
                return _sw(_tlv(sp.TAG_ID, self.mid), 0x9000)
            if sel == sp.SEL_KEY:
                return _sw(_tlv(sp.TAG_KEY, compressed(self.card_priv)), 0x9000)
            return _sw(b"", 0x6A80)
        return _sw(b"", 0x6D00)  # e.g. DESFire GetVersion: not a DESFire card

    def close(self) -> None:
        pass


def genuine(ca_priv: ec.EllipticCurvePrivateKey, mid: bytes = MID, **kw) -> FakeConnection:
    """A fake card with a genuine (CA-signed) certificate and a matching signing key."""
    card_priv = ec.generate_private_key(ec.SECP256R1())
    return FakeConnection(card_priv, cert_bytes(mid, compressed(card_priv), ca_priv, **kw), mid=mid)


class FakePort:
    """A PC/SC reader with one SwissPass `FakeConnection` on it, for reader-level tests."""

    def __init__(self, connection: FakeConnection) -> None:
        self.connection = connection
        self.gone = False

    def wait(self, timeout_seconds: float) -> bool:
        # Ticks fast rather than truly blocking; good enough for reader-level tests.
        if self.gone:
            raise OSError("reader unplugged")
        time.sleep(min(timeout_seconds, 0.005))
        return self.connection is not None

    def cancel(self) -> None:
        pass

    def connect(self) -> FakeConnection:
        if self.connection is None:
            raise OSError("no card")
        return self.connection

    def close(self) -> None:
        pass
