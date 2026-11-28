"""What writing a member credential leaves to record (spec 4.4).

A credential is carried by either a DESFire card (`till.desfire.tag`) or a FIDO2
key (`till.fido.tag`); both return this when written. The FIDO fields are the
verification material of an enrolled key, empty for a DESFire card.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class CardWrite:
    previous: str | None = None  # the card id this token held before, if any
    fido_credential_id: str | None = None  # base64url, for a FIDO key
    fido_public_key: str | None = None  # base64url COSE key, for a FIDO key
