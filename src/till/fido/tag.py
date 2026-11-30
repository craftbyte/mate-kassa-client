"""What the till does with a member's FIDO2 key: read its card id, or enroll one.

A security key can carry a member's card id instead of a DESFire card. The id
(a random UUID) is the *user handle* of a discoverable (resident) credential
under a configured relying-party id (`rp_id`). Opening an account from a key
never asks for user verification; enrolling asks for the key's PIN only when the
key refuses to store a resident credential without it.

Reading verifies the assertion signature against the credential public key that
was stored, with the credential id, in the `card_added` event when the key was
enrolled (spec 2.3). So a key that answers is a key this installation enrolled,
just as a DESFire read key proves a card. The fresh random challenge of each
read makes a captured answer useless on the next one.

python-fido2 does the CTAP2, CBOR, COSE and PIN/UV work; this module is the
policy around it. It is imported lazily, so a till without member keys needs
neither fido2 nor pyscard. Nothing here logs: every value is key material or
card content.
"""

from __future__ import annotations

import base64
import secrets
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from hashlib import sha256
from typing import Any

from till.cards import CardWrite

# Offered at enrollment, best first: ES256 then EdDSA (COSE algorithm ids).
_KEY_PARAMS = [{"type": "public-key", "alg": -7}, {"type": "public-key", "alg": -8}]


@dataclass(frozen=True)
class FidoSettings:
    rp_id: str  # the relying-party id whose resident credential carries the card id


@dataclass(frozen=True)
class Credential:
    """What a read needs to trust a key: its credential id and COSE public key."""

    credential_id: bytes
    public_key: bytes  # the COSE key, CBOR-encoded


# Given a card id, the credential stored for it, or None for an unknown card.
CredentialLookup = Callable[[str], "Credential | None"]


class FidoError(Exception):
    """A key could not be read or enrolled. `code` is stable and meant for the UI."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code


def read_fido(ctap: Any, settings: FidoSettings, lookup: CredentialLookup) -> str | None:
    """The card id a key holds, or None when it is not one of ours (or unverified).

    Asks for an assertion with no user verification, then checks its signature
    against the stored public key of the card it claims. `ctap` is a fido2 Ctap2.
    """
    from fido2.ctap import CtapError

    challenge = sha256(secrets.token_bytes(32)).digest()
    try:
        assertion = ctap.get_assertion(settings.rp_id, challenge)
    except CtapError as error:
        if error.code == CtapError.ERR.NO_CREDENTIALS:
            return None  # no credential of this rp_id: not one of ours
        raise
    count = assertion.number_of_credentials or 1
    for index in range(count):  # a re-enrolled key may hold older, inert credentials
        if index:
            assertion = ctap.get_next_assertion()
        card_id = _verified_card_id(assertion, challenge, lookup)
        if card_id is not None:
            return card_id
    return None


def write_fido(
    ctap: Any, settings: FidoSettings, card_id: str, key_pin: str | None = None
) -> CardWrite:
    """Store `card_id` on the key as a resident credential, newly made each time.

    Returns the id the key held before (for `replaces`) and the new credential's
    verification material. FidoError `fido_pin_required` when the key will not
    store a credential without its PIN and none was given, `fido_pin_wrong` or
    `fido_pin_blocked` for a bad or locked PIN, `fido_pin_unset` when the key has
    no PIN to verify with, `fido_failed` otherwise.
    """
    from fido2.ctap import CtapError

    previous = _current_card_id(ctap, settings)
    challenge = sha256(secrets.token_bytes(32)).digest()
    rp = {"id": settings.rp_id, "name": settings.rp_id}
    user = {"id": uuid.UUID(card_id).bytes, "name": "till card", "displayName": "till card"}
    extra = _pin_uv(ctap, key_pin, challenge, settings.rp_id) if key_pin is not None else {}
    try:
        attestation = ctap.make_credential(
            challenge, rp, user, _KEY_PARAMS, options={"rk": True}, **extra
        )
    except CtapError as error:
        _raise_make_error(error, key_pin)
    data = attestation.auth_data.credential_data
    if data is None:  # a conforming authenticator always returns it
        raise FidoError("fido_failed", "the key returned no credential")
    return CardWrite(
        card_type="fido",
        previous=previous,
        fido_credential_id=_b64(data.credential_id),
        fido_public_key=_b64(_cose_bytes(data.public_key)),
    )


def stored_credential(credential_id: str, public_key: str) -> Credential:
    """A `Credential` from the base64url strings kept in a `card_added` event."""
    return Credential(_unb64(credential_id), _unb64(public_key))


# --- internals ----------------------------------------------------------------------


def _verified_card_id(assertion: Any, challenge: bytes, lookup: CredentialLookup) -> str | None:
    from fido2 import cbor
    from fido2.cose import CoseKey

    handle = (assertion.user or {}).get("id")
    if not isinstance(handle, (bytes, bytearray)) or len(handle) != 16:
        return None
    card_id = str(uuid.UUID(bytes=bytes(handle)))
    credential = lookup(card_id)
    if credential is None:  # unknown, removed, or a key some other till enrolled
        return None
    if bytes((assertion.credential or {}).get("id", b"")) != credential.credential_id:
        return None
    try:
        key = CoseKey.parse(cbor.decode(credential.public_key))
        key.verify(bytes(assertion.auth_data) + challenge, assertion.signature)
    except Exception:  # bad signature, unknown key type: treat as not ours
        return None
    return card_id


def _current_card_id(ctap: Any, settings: FidoSettings) -> str | None:
    """The handle a key already holds, unverified: only to report what is replaced."""
    from fido2.ctap import CtapError

    try:
        assertion = ctap.get_assertion(settings.rp_id, sha256(secrets.token_bytes(32)).digest())
    except CtapError:
        return None
    handle = (assertion.user or {}).get("id")
    if isinstance(handle, (bytes, bytearray)) and len(handle) == 16:
        return str(uuid.UUID(bytes=bytes(handle)))
    return None


def _pin_uv(ctap: Any, key_pin: str, challenge: bytes, rp_id: str) -> dict[str, Any]:
    from fido2.ctap import CtapError
    from fido2.ctap2.pin import ClientPin

    client_pin = ClientPin(ctap)
    try:
        token = client_pin.get_pin_token(key_pin, ClientPin.PERMISSION.MAKE_CREDENTIAL, rp_id)
    except CtapError as error:
        _raise_pin_error(error)
        raise FidoError("fido_failed", f"the key refused the PIN (0x{error.code:02X})") from None
    protocol = client_pin.protocol
    return {
        "pin_uv_param": protocol.authenticate(token, challenge),
        "pin_uv_protocol": protocol.VERSION,
    }


def _raise_make_error(error: Any, key_pin: str | None) -> None:
    from fido2.ctap import CtapError

    err = CtapError.ERR
    if key_pin is None and error.code in (err.PUAT_REQUIRED, err.OPERATION_DENIED):
        raise FidoError("fido_pin_required", "the key needs its PIN to store a credential") from None
    if error.code == err.PIN_NOT_SET:
        raise FidoError("fido_pin_unset", "the key has no PIN to verify with") from None
    _raise_pin_error(error)
    raise FidoError("fido_failed", f"the key refused enrollment (0x{error.code:02X})") from None


def _raise_pin_error(error: Any) -> None:
    from fido2.ctap import CtapError

    err = CtapError.ERR
    if error.code in (err.PIN_INVALID, err.PIN_AUTH_INVALID):
        raise FidoError("fido_pin_wrong", "the key PIN was wrong") from None
    if error.code in (err.PIN_BLOCKED, err.PIN_AUTH_BLOCKED):
        raise FidoError("fido_pin_blocked", "the key is locked after wrong PINs") from None


def _cose_bytes(public_key: Any) -> bytes:
    from fido2 import cbor

    return cbor.encode(dict(public_key))


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
