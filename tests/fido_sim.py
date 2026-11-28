"""A software FIDO2 authenticator for the member-key tests (`till.fido.tag`).

It stands in for a fido2 `Ctap2` at the call boundary: `make_credential`,
`get_assertion`, `get_next_assertion`. The library owns the wire protocol, so
the tests exercise our policy around it. Signatures are real ES256, so a read's
verification runs the real COSE path against a real public key.

The PIN/UV protocol is not reimplemented here: tests that enroll with a PIN
replace `till.fido.tag._pin_uv`, as that is where the real library would do its
own PIN work. This authenticator only decides whether a resident key may be
stored without user verification (`require_uv`).
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass, field
from hashlib import sha256
from typing import Any

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from fido2.cose import ES256
from fido2.ctap import CtapError


@dataclass
class _Credential:
    rp_id: str
    user: dict[str, Any]
    credential_id: bytes
    private_key: ec.EllipticCurvePrivateKey
    public_key: ES256


@dataclass
class _Assertion:
    credential: dict[str, Any]
    auth_data: bytes
    signature: bytes
    user: dict[str, Any]
    number_of_credentials: int | None


@dataclass
class _Attestation:
    auth_data: Any


class FakeCtap2:
    """A software authenticator. `require_uv`: it will not store a resident key
    without a pinUvAuthParam. `counter` grows with each assertion."""

    def __init__(self, require_uv: bool = False) -> None:
        self.require_uv = require_uv
        self._credentials: list[_Credential] = []
        self._counter = 0
        self._next: list[_Credential] = []  # the rest of a get_assertion's matches

    # --- the Ctap2 methods till.fido.tag calls -------------------------------------

    def make_credential(
        self, client_data_hash, rp, user, key_params, *, options=None,
        pin_uv_param=None, pin_uv_protocol=None, **_: Any,
    ) -> _Attestation:
        if self.require_uv and pin_uv_param is None:
            raise CtapError(CtapError.ERR.PUAT_REQUIRED)
        private_key = ec.generate_private_key(ec.SECP256R1())
        credential = _Credential(
            rp_id=rp["id"],
            user=dict(user),
            credential_id=secrets.token_bytes(32),
            private_key=private_key,
            public_key=ES256.from_cryptography_key(private_key.public_key()),
        )
        self._credentials.append(credential)  # newest last; reads take newest first
        data = _AttestedCredentialData(credential.credential_id, credential.public_key)
        return _Attestation(auth_data=_AuthData(rp["id"], credential_data=data))

    def get_assertion(self, rp_id, client_data_hash, *_: Any, **__: Any) -> _Assertion:
        matches = [c for c in reversed(self._credentials) if c.rp_id == rp_id]
        if not matches:
            raise CtapError(CtapError.ERR.NO_CREDENTIALS)
        self._next = matches[1:]
        return self._assert(matches[0], client_data_hash, len(matches))

    def get_next_assertion(self) -> _Assertion:
        if not self._next:
            raise CtapError(CtapError.ERR.NOT_ALLOWED)
        credential, self._next = self._next[0], self._next[1:]
        return self._assert(credential, secrets.token_bytes(32), None)

    # --- internals -----------------------------------------------------------------

    def _assert(self, credential: _Credential, client_data_hash: bytes, count: int | None) -> _Assertion:
        self._counter += 1
        auth_data = sha256(credential.rp_id.encode()).digest() + b"\x01" + self._counter.to_bytes(4, "big")
        signature = credential.private_key.sign(
            auth_data + client_data_hash, ec.ECDSA(hashes.SHA256())
        )
        return _Assertion(
            credential={"id": credential.credential_id, "type": "public-key"},
            auth_data=auth_data,
            signature=signature,
            user=credential.user,
            number_of_credentials=count,
        )


@dataclass
class _AttestedCredentialData:
    credential_id: bytes
    public_key: ES256


@dataclass
class _AuthData:
    rp_id: str
    credential_data: _AttestedCredentialData

    def __bytes__(self) -> bytes:  # the assertion path uses real bytes; attestation does not
        return sha256(self.rp_id.encode()).digest()
