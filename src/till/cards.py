"""What writing a member credential leaves to record (spec 4.4).

A credential is carried by a DESFire card (`till.desfire.tag`), a FIDO2 key
(`till.fido.tag`) or a SwissPass card (`till.swisspass.tag`); each returns this
when written. The FIDO fields are the verification material of an enrolled key,
empty otherwise. `card_id` is set only when the token dictates its own id (a
SwissPass, whose MediumID is the id), else the till's generated id is used.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class CardWrite:
    card_type: str = "desfire"  # the carrier written: 'desfire', 'fido' or 'swisspass'
    previous: str | None = None  # the card id this token held before, if any
    card_id: str | None = None  # the id the token itself carries (SwissPass); else None
    fido_credential_id: str | None = None  # base64url, for a FIDO key
    fido_public_key: str | None = None  # base64url COSE key, for a FIDO key
