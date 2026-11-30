"""Member keys on a FIDO2 security key (spec 4.4): till.fido.tag over FakeCtap2."""

import uuid

import pytest
from fido2.ctap import CtapError

from fido_sim import FakeCtap2
from till.fido import tag
from till.fido.tag import FidoError, FidoSettings, read_fido, stored_credential, write_fido

SETTINGS = FidoSettings(rp_id="till.test")
ANA = "0190a8c0-7e2b-7c3d-9f10-2a5b6c7d8e9f"
BOR = "0190a8c0-7e2b-7c3d-9f10-2a5b6c7d8e90"


def _lookup_for(write):
    """A credential lookup that trusts exactly what a write produced."""
    credential = stored_credential(write.fido_credential_id, write.fido_public_key)
    return lambda card_id: credential


# --- enrolling ----------------------------------------------------------------------


def test_enroll_stores_a_credential_and_returns_its_material():
    ctap = FakeCtap2()
    write = write_fido(ctap, SETTINGS, ANA)
    assert write.previous is None  # the key held nothing
    assert write.fido_credential_id and write.fido_public_key  # verification material to keep
    assert read_fido(ctap, SETTINGS, _lookup_for(write)) == ANA


def test_a_read_verifies_against_the_stored_key():
    ctap = FakeCtap2()
    write = write_fido(ctap, SETTINGS, ANA)
    assert read_fido(ctap, SETTINGS, _lookup_for(write)) == ANA


def test_re_enrolling_reports_the_id_the_key_held_before():
    ctap = FakeCtap2()
    write_fido(ctap, SETTINGS, ANA)
    again = write_fido(ctap, SETTINGS, BOR)
    assert again.previous == ANA  # the newest credential's handle


# --- reading: what is not ours -----------------------------------------------------


def test_a_key_with_no_credential_is_not_ours():
    assert read_fido(FakeCtap2(), SETTINGS, lambda card_id: None) is None


def test_an_unknown_card_is_not_ours():
    ctap = FakeCtap2()
    write_fido(ctap, SETTINGS, ANA)
    assert read_fido(ctap, SETTINGS, lambda card_id: None) is None  # nothing stored for it


def test_a_credential_from_another_key_does_not_verify():
    ctap = FakeCtap2()
    write_fido(ctap, SETTINGS, ANA)
    other = write_fido(FakeCtap2(), SETTINGS, ANA)  # a different key, different private key
    assert read_fido(ctap, SETTINGS, _lookup_for(other)) is None


def test_a_mismatched_credential_id_does_not_verify():
    ctap = FakeCtap2()
    write = write_fido(ctap, SETTINGS, ANA)
    wrong = stored_credential("AAAA", write.fido_public_key)  # right key, wrong credential id
    assert read_fido(ctap, SETTINGS, lambda card_id: wrong) is None


# --- user verification on enrollment -----------------------------------------------


def test_a_key_that_demands_uv_asks_for_its_pin():
    ctap = FakeCtap2(require_uv=True)
    with pytest.raises(FidoError) as raised:
        write_fido(ctap, SETTINGS, ANA)
    assert raised.value.code == "fido_pin_required"


def test_enrolling_with_the_pin_stores_the_credential(monkeypatch):
    ctap = FakeCtap2(require_uv=True)
    # The real library does the PIN/UV protocol in _pin_uv; stub it here.
    monkeypatch.setattr(tag, "_pin_uv", lambda *a, **k: {"pin_uv_param": b"ok", "pin_uv_protocol": 2})
    write = write_fido(ctap, SETTINGS, ANA, key_pin="1234")
    assert read_fido(ctap, SETTINGS, _lookup_for(write)) == ANA


def test_a_wrong_pin_propagates(monkeypatch):
    def refuse(*a, **k):
        raise FidoError("fido_pin_wrong", "nope")

    monkeypatch.setattr(tag, "_pin_uv", refuse)
    with pytest.raises(FidoError) as raised:
        write_fido(FakeCtap2(require_uv=True), SETTINGS, ANA, key_pin="0000")
    assert raised.value.code == "fido_pin_wrong"


# --- error mapping -----------------------------------------------------------------


# --- the PC/SC adapter over a live connection ---------------------------------------


class _FakeConnection:
    """A till Connection whose transceive answers SELECT with a given status word."""

    def __init__(self, answer: bytes) -> None:
        self.answer = answer
        self.sent: bytes | None = None

    def transceive(self, apdu: bytes) -> bytes:
        self.sent = apdu
        return self.answer

    def close(self) -> None:
        pass


def test_the_adapter_splits_data_and_status_word():
    from till.fido.pcsc import _CardConnection

    connection = _FakeConnection(b"\xde\xad\x90\x00")
    assert _CardConnection(connection).transmit([0x00, 0xA4, 0x04, 0x00]) == ([0xDE, 0xAD], 0x90, 0x00)
    assert connection.sent == b"\x00\xa4\x04\x00"  # the same handle, driven in place


def test_open_ctap_is_none_when_the_token_has_no_fido_applet():
    from till.fido.pcsc import open_ctap

    assert open_ctap(_FakeConnection(b"\x6a\x82")) is None  # applet not found


class _RecordingConnection:
    """A till Connection that records every APDU and answers SELECT with FIDO_2_0."""

    def __init__(self) -> None:
        self.apdus: list[bytes] = []

    def transceive(self, apdu: bytes) -> bytes:
        self.apdus.append(bytes(apdu))
        return b"FIDO_2_0\x90\x00" if apdu[1] == 0xA4 else b"\x90\x00"

    def close(self) -> None:
        pass


def test_the_handoff_selects_the_applet_without_a_getinfo_round_trip():
    from fido2.ctap2 import Ctap2

    from till.fido.pcsc import open_ctap

    connection = _RecordingConnection()
    ctap = open_ctap(connection)
    assert isinstance(ctap, Ctap2)
    # Only the FIDO applet SELECT (INS A4) is sent; no authenticatorGetInfo, which
    # would be an NFCCTAP_MSG (CLA 80, INS 10). Two getInfo calls per tap were the cost.
    assert len(connection.apdus) == 1
    assert connection.apdus[0][1] == 0xA4


@pytest.mark.parametrize(("code", "expected"), [
    (CtapError.ERR.PUAT_REQUIRED, "fido_pin_required"),
    (CtapError.ERR.OPERATION_DENIED, "fido_pin_required"),
    (CtapError.ERR.PIN_NOT_SET, "fido_pin_unset"),
    (CtapError.ERR.PIN_INVALID, "fido_pin_wrong"),
    (CtapError.ERR.PIN_AUTH_INVALID, "fido_pin_wrong"),
    (CtapError.ERR.PIN_BLOCKED, "fido_pin_blocked"),
    (CtapError.ERR.PIN_AUTH_BLOCKED, "fido_pin_blocked"),
    (CtapError.ERR.NO_OPERATIONS, "fido_failed"),
])
def test_make_errors_map_to_codes(code, expected):
    with pytest.raises(FidoError) as raised:
        tag._raise_make_error(CtapError(code), key_pin=None)
    assert raised.value.code == expected
