"""SwissPass carrier tests: a fake card that produces real ECDSA, over the APDU channel.

The pinned SwissPass CA is swapped for a test CA (monkeypatch) so the genuine path
can be exercised without a real card; the ported crypto is otherwise unchanged, and
`reconstruct_tbs` is proven against the real CA in the `swisspass` project.
"""

from __future__ import annotations

import dataclasses
import uuid

import pytest
from cryptography.hazmat.primitives.asymmetric import ec

from swisspass_sim import MID, PAST, FakeConnection, cert_bytes, compressed, genuine
from till.swisspass import tag as sp

SETTINGS = sp.SwisspassSettings()


@pytest.fixture
def ca(monkeypatch):
    """Pin a test CA in place of the recovered SwissPass CA, and return its private key."""
    ca_priv = ec.generate_private_key(ec.SECP256R1())
    monkeypatch.setattr(sp, "RECOVERED_CA_KEY", compressed(ca_priv))
    return ca_priv


def test_genuine_card_reads_its_medium_id(ca):
    conn = genuine(ca)
    assert sp.select_swisspass(conn) is True
    assert sp.read_swisspass(conn, SETTINGS) == str(uuid.UUID(bytes=MID))


def test_genuine_card_enrolls_with_its_own_id(ca):
    write = sp.write_swisspass(genuine(ca), SETTINGS)
    assert write.card_id == str(uuid.UUID(bytes=MID))
    assert write.previous is None
    assert write.fido_public_key is None


def test_a_card_not_signed_by_the_ca_is_not_ours(ca):
    other = ec.generate_private_key(ec.SECP256R1())  # a different, untrusted CA
    card_priv = ec.generate_private_key(ec.SECP256R1())
    conn = FakeConnection(card_priv, cert_bytes(MID, compressed(card_priv), other))
    assert sp.read_swisspass(conn, SETTINGS) is None
    with pytest.raises(sp.SwissPassError) as ex:
        sp.write_swisspass(conn, SETTINGS)
    assert ex.value.code == "swisspass_not_genuine"


def test_an_expired_certificate_is_refused(ca):
    conn = genuine(ca, nb=PAST, na=PAST + 10)
    assert sp.read_swisspass(conn, SETTINGS) is None
    with pytest.raises(sp.SwissPassError) as ex:
        sp.write_swisspass(conn, SETTINGS)
    assert ex.value.code == "swisspass_expired"


def test_a_card_that_cannot_prove_its_key_is_refused(ca):
    # Genuine certificate, but the card signs challenges with a different key.
    card_priv = ec.generate_private_key(ec.SECP256R1())
    cert = cert_bytes(MID, compressed(card_priv), ca)
    conn = FakeConnection(ec.generate_private_key(ec.SECP256R1()), cert)
    assert sp.read_swisspass(conn, SETTINGS) is None
    with pytest.raises(sp.SwissPassError) as ex:
        sp.write_swisspass(conn, SETTINGS)
    assert ex.value.code == "swisspass_failed"


def test_a_non_swisspass_token_is_not_ours(ca):
    conn = genuine(ca)
    conn.select_sw = 0x6A82  # SELECT fails: no SwissPass application
    assert sp.select_swisspass(conn) is False
    assert sp.read_swisspass(conn, SETTINGS) is None
    with pytest.raises(sp.SwissPassError) as ex:
        sp.write_swisspass(conn, SETTINGS)
    assert ex.value.code == "swisspass_failed"


def test_a_card_that_leaves_propagates_oserror(ca):
    conn = genuine(ca)
    conn.gone = True
    with pytest.raises(OSError):
        sp.read_swisspass(conn, SETTINGS)


def test_tbs_roundtrip_and_tamper():
    ca_priv = ec.generate_private_key(ec.SECP256R1())
    ca_pub = compressed(ca_priv)
    card_pub = compressed(ec.generate_private_key(ec.SECP256R1()))
    cert = sp.parse_certificate(cert_bytes(MID, card_pub, ca_priv))
    assert sp.verify_certificate_signature(cert, issuer_key=ca_pub) is True
    tampered = dataclasses.replace(cert, medium_id=bytes([cert.medium_id[0] ^ 1]) + cert.medium_id[1:])
    assert sp.verify_certificate_signature(tampered, issuer_key=ca_pub) is False


def test_unknown_issuer_is_unchecked():
    ca_priv = ec.generate_private_key(ec.SECP256R1())
    card_pub = compressed(ec.generate_private_key(ec.SECP256R1()))
    cert = sp.parse_certificate(cert_bytes(MID, card_pub, ca_priv, issuer="Other_CA"))
    assert sp.verify_certificate_signature(cert, issuer_key=compressed(ca_priv)) is None


def test_malformed_certificates_are_rejected():
    for bad in (b"\x03", b"\x03\x05\x02", b"\x03\x00"):
        with pytest.raises(sp.SwissPassError):
            sp.parse_certificate(bad)
    ca_priv = ec.generate_private_key(ec.SECP256R1())
    card_pub = compressed(ec.generate_private_key(ec.SECP256R1()))
    good = cert_bytes(MID, card_pub, ca_priv)
    with pytest.raises(sp.SwissPassError):  # truncated body
        sp.parse_certificate(good[:-3])
    with pytest.raises(sp.SwissPassError):  # trailing byte in the body
        sp.parse_certificate(good + b"\x00")


def test_invalid_compressed_point_is_rejected():
    with pytest.raises(sp.SwissPassError):
        sp.load_public_key(b"\x02" + b"\xff" * 32)


def test_sixtyfour_byte_challenge_verifies(ca):
    conn = genuine(ca)
    challenge = bytes(range(64))
    sig = sp._sign_challenge(sp._Channel(conn), challenge)
    assert sp._verify_challenge(compressed(conn.card_priv), challenge, sig) is True
    assert sp._verify_challenge(compressed(conn.card_priv), bytes(64), sig) is False
