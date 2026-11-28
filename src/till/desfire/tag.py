"""What the till does with a member's card: read its card id, or write a new one.

The card holds one application with three AES keys and one 16-byte file:

    key 0   application master key; also needed to create or change the file
    key 1   reads the file
    key 2   reads and writes the file
    file    the card id, a UUID as its 16 raw bytes, encrypted on the air

All three keys come from the one configured key by AN10922 (AES-128), so each
card has its own:

    key n = diversify(KEY, UID || AID || n)

with the 7-byte UID from GetVersion, the 3 AID bytes in the order they go to
the card (least significant first) and n as one byte.

Reading proves the card with key 1 before it reads (AuthenticateEV2First, or
AuthenticateAES on a DESFire EV1), so a card that answers is a card this
installation wrote.

The card id is a random UUID made for each write. Which account it opens is not
on the card: that is a `card_added` event in the ledger (spec 2.3), and a
`card_removed` event ends it, which is how a lost card is shut out.
"""

import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field

from till.cards import CardWrite
from till.desfire import cmk, crypto
from till.desfire.card import PICC_AID, Desfire, DesfireError, NotDesfire

KEY_MASTER, KEY_READ, KEY_WRITE = 0, 1, 2
NUMBER_OF_KEYS = 3
DEFAULT_KEY = bytes(16)  # what a new application's keys are on a card as delivered

# AppKeySettings (table 20): keys change with key 0; settings may change; files
# are created, deleted and listed with key 0 only; key 0 may be changed.
APP_KEY_SETTINGS = 0x09
# Access rights (table 25): Read key 1, Write nobody, ReadWrite key 2, Change key 0.
FILE_ACCESS_RIGHTS = 0x1F20
FILE_SIZE = 16


class TagError(Exception):
    """A card could not be read or written. `code` is stable and meant for the UI."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code


@dataclass(frozen=True)
class TagSettings:
    aid: bytes  # 3 bytes, in the order they go to the card
    file_no: int
    key: bytes = field(repr=False)
    cmk_providers: Sequence[cmk.CmkProvider] = (cmk.zeros,)

    def card_key(self, uid: bytes, key_no: int) -> bytes:
        return crypto.diversify_aes128(self.key, uid + self.aid + bytes([key_no]))


def _uid(card: Desfire) -> bytes:
    uid = card.get_version_uid()
    if not any(uid):
        raise TagError("card_foreign", "the card hides its UID (random ID)")
    return uid


def read_card(card: Desfire, settings: TagSettings) -> str:
    """The card id on the card. TagError `card_foreign` when it is not one of ours."""
    try:
        card.start()
        uid = _uid(card)
        if not card.select_application(settings.aid):
            raise TagError("card_foreign", "the card has no application of this till")
        if not card.authenticate(KEY_READ, settings.card_key(uid, KEY_READ)):
            raise TagError("card_foreign", "the card refused the read key")
        data = card.read_data(settings.file_no, FILE_SIZE)
    except DesfireError as error:
        raise TagError("card_foreign", str(error)) from None
    return str(uuid.UUID(bytes=data))


def is_desfire(card: Desfire) -> bool:
    """Whether the token on the reader speaks DESFire at all (its GetVersion answers)."""
    try:
        card.start()
        card.get_version_uid()
    except NotDesfire:
        return False
    except DesfireError:
        return True  # a DESFire card that answered GetVersion with some other fault
    return True


def write_card(card: Desfire, settings: TagSettings, card_id: str) -> CardWrite:
    """Give the card the id `card_id`: set it up if needed, write, read back.

    Returns the id the card held before, or None for a card that held none.
    Every step looks at what is already there, so a card that was pulled away
    half way is finished by the next try, and a used card is simply rewritten.
    """
    data = uuid.UUID(card_id).bytes
    try:
        card.start()
        uid = _uid(card)
        keys = {n: settings.card_key(uid, n) for n in range(NUMBER_OF_KEYS)}
        if not card.select_application(settings.aid):
            _create_application(card, settings, uid)

        # Key 0 is ours on a finished card and still the default on a half-made one.
        master = keys[KEY_MASTER]
        if not card.authenticate(KEY_MASTER, master):
            master = DEFAULT_KEY
            if not card.authenticate(KEY_MASTER, master):
                raise TagError("card_foreign", "the application on the card has other keys")
        card.create_std_data_file(settings.file_no, FILE_ACCESS_RIGHTS, FILE_SIZE)

        for key_no in (KEY_READ, KEY_WRITE):
            if card.authenticate(key_no, keys[key_no]):
                continue  # already ours
            _authenticate(card, KEY_MASTER, master)
            card.change_key(key_no, DEFAULT_KEY, keys[key_no])
        if master != keys[KEY_MASTER]:  # last, so that a half-made card stays recognisable
            _authenticate(card, KEY_MASTER, master)
            card.change_key(KEY_MASTER, master, keys[KEY_MASTER])

        _authenticate(card, KEY_READ, keys[KEY_READ])
        before = card.read_data(settings.file_no, FILE_SIZE)
        _authenticate(card, KEY_WRITE, keys[KEY_WRITE])
        card.write_data(settings.file_no, data)
        _authenticate(card, KEY_READ, keys[KEY_READ])
        if card.read_data(settings.file_no, FILE_SIZE) != data:
            raise TagError("card_failed", "the card did not keep what was written")
    except DesfireError as error:
        raise TagError("card_failed", str(error)) from None
    return CardWrite(previous=str(uuid.UUID(bytes=before)) if any(before) else None)


def _create_application(card: Desfire, settings: TagSettings, uid: bytes) -> None:
    # A card that lets anyone create an application needs no card master key:
    # make the application straight away, whatever (if anything) the CMK is.
    card.start()
    if not card.picc_allows_free_create():
        for key in cmk.candidate_keys(settings.cmk_providers, uid):
            card.start()  # also ends an attempt that stopped at the wrong key type
            if card.authenticate_card_master_key(key):
                break
        else:
            raise TagError("card_foreign", "no CMK provider has the master key of this card")
    card.create_application(settings.aid, APP_KEY_SETTINGS, NUMBER_OF_KEYS)
    if not card.select_application(settings.aid):
        raise TagError("card_failed", "the new application is not there")


def _authenticate(card: Desfire, key_no: int, key: bytes) -> None:
    if not card.authenticate(key_no, key):
        raise TagError("card_failed", f"the card refused key {key_no}")
