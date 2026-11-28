"""DESFire member cards: the cryptography against published vectors, the rest against `SimCard`."""

import uuid

import pytest

from desfire_sim import SimCard
from till.desfire import cmk, crypto
from till.desfire.card import Desfire, DesfireError
from till.desfire.tag import TagError, TagSettings, read_card, write_card

AID = bytes.fromhex("3042F5")
KEY = bytes.fromhex("00112233445566778899AABBCCDDEEFF")
SETTINGS = TagSettings(aid=AID, file_no=1, key=KEY)
ANA = "0190a8c0-7e2b-7c3d-9f10-2a5b6c7d8e9f"
BOR = "0190a8c0-7e2b-7c3d-9f10-000000000002"


def test_an10922_aes128_vector():
    """The example of AN10922, section 2.2.1."""
    m = bytes.fromhex("04782E21801D80" "3042F5" "4E585020416275")
    assert crypto.diversify_aes128(KEY, m).hex().upper() == "A8DD63A3B89D54B37CA802473FDA9175"


def test_diversification_pads_short_input_to_two_blocks():
    """A plain CMAC would pad 11 bytes to one block; AN10922 always makes two."""
    m = bytes.fromhex("04112233445566") + AID
    assert crypto.diversify_aes128(KEY, m) != crypto.cmac(KEY, b"\x01" + m)
    assert len(crypto.diversify_aes128(KEY, bytes(31))) == 16
    with pytest.raises(ValueError):
        crypto.diversify_aes128(KEY, bytes(32))


@pytest.mark.parametrize(("message", "mac"), [
    ("", "bb1d6929e95937287fa37d129b756746"),
    ("6bc1bee22e409f96e93d7e117393172a", "070a16b46b4d4144f79bdd9dd04a287c"),
    ("6bc1bee22e409f96e93d7e117393172aae2d8a571e03ac9c9eb76fac45af8e5130c81c46a35ce411",
     "dfa66747de9ae63030ca32611497c827"),
])
def test_cmac_rfc4493_vectors(message, mac):
    key = bytes.fromhex("2b7e151628aed2a6abf7158809cf4f3c")
    assert crypto.cmac(key, bytes.fromhex(message)).hex() == mac


def test_mac_truncation_keeps_every_second_byte():
    assert crypto.truncate_mac(bytes(range(16))) == bytes([1, 3, 5, 7, 9, 11, 13, 15])


def test_each_card_and_each_key_number_gets_its_own_key():
    keys = {SETTINGS.card_key(uid, n) for uid in (bytes(6) + b"\x01", bytes(6) + b"\x02") for n in range(3)}
    assert len(keys) == 6


@pytest.mark.parametrize("master_key_type", ["2tdea", "aes"])
def test_write_then_read_a_new_card(master_key_type):
    sim = SimCard(master_key_type=master_key_type, free_create=False)
    write_card(Desfire(sim.transceive), SETTINGS, ANA)
    assert read_card(Desfire(sim.transceive), SETTINGS) == ANA


def test_the_card_ends_up_as_specified():
    sim = SimCard()
    write_card(Desfire(sim.transceive), SETTINGS, ANA)
    application = sim.applications[AID]
    assert application.keys == [SETTINGS.card_key(sim.uid, n) for n in range(3)]
    assert application.key_settings == 0x09
    file = application.files[1]
    assert file.access_rights == 0x1F20  # read key 1, write nobody, read-write key 2, change key 0
    assert bytes(file.data) == uuid.UUID(ANA).bytes  # the 16 raw bytes, not text


def test_reading_uses_get_version_then_ev2_authentication_then_read_data():
    sim = SimCard()
    write_card(Desfire(sim.transceive), SETTINGS, ANA)
    sim.commands.clear()
    read_card(Desfire(sim.transceive), SETTINGS)
    assert sim.commands == [0x5A, 0x60, 0xAF, 0xAF, 0x5A, 0x71, 0xAF, 0xBD]


def test_a_card_can_be_given_to_another_account():
    sim = SimCard()
    write_card(Desfire(sim.transceive), SETTINGS, ANA)
    write_card(Desfire(sim.transceive), SETTINGS, BOR)
    assert read_card(Desfire(sim.transceive), SETTINGS) == BOR


@pytest.mark.parametrize("commands_before_removal", range(0, 40))
def test_a_card_pulled_away_at_any_point_is_finished_by_the_next_try(commands_before_removal):
    sim = SimCard()
    sim.fail_after = commands_before_removal
    try:
        write_card(Desfire(sim.transceive), SETTINGS, ANA)
    except OSError:
        pass
    sim.fail_after = None
    write_card(Desfire(sim.transceive), SETTINGS, ANA)
    assert read_card(Desfire(sim.transceive), SETTINGS) == ANA


THREE_KEY = bytes(range(1, 25))


def test_a_card_with_a_3k3des_master_key_is_written():
    sim = SimCard(master_key=THREE_KEY, master_key_type="3tdea", free_create=False)
    settings = TagSettings(aid=AID, file_no=1, key=KEY, cmk_providers=(lambda uid: THREE_KEY,))
    write_card(Desfire(sim.transceive), settings, ANA)
    assert read_card(Desfire(sim.transceive), settings) == ANA
    assert 0x1A in sim.commands and 0xCA in sim.commands


@pytest.mark.parametrize(("card_key", "card_type"), [
    (bytes(16), "2tdea"), (bytes(16), "aes"), (THREE_KEY, "3tdea"),
])
def test_providers_of_every_key_type_are_tried_until_one_fits(card_key, card_type):
    """A key of the wrong type or length for the card is passed over, not an error."""
    providers = (
        lambda uid: bytes([0xEE] * 24),  # 3TDEA, wrong
        lambda uid: bytes([0xEE] * 16),  # AES or 2TDEA, wrong
        lambda uid: THREE_KEY,
        cmk.zeros,
    )
    sim = SimCard(master_key=card_key, master_key_type=card_type, free_create=False)
    settings = TagSettings(aid=AID, file_no=1, key=KEY, cmk_providers=providers)
    write_card(Desfire(sim.transceive), settings, ANA)
    assert read_card(Desfire(sim.transceive), settings) == ANA


def test_a_wrong_3k3des_key_is_refused_and_the_card_left_alone():
    sim = SimCard(master_key=THREE_KEY, master_key_type="3tdea", free_create=False)
    settings = TagSettings(aid=AID, file_no=1, key=KEY, cmk_providers=(lambda uid: bytes(24), cmk.zeros))
    with pytest.raises(TagError) as refused:
        write_card(Desfire(sim.transceive), settings, ANA)
    assert refused.value.code == "card_foreign" and sim.applications == {}


def test_cmk_providers_are_tried_in_order_with_the_uid():
    site_key = bytes(range(16))
    seen = []

    def unknown(uid):
        seen.append(("unknown", uid))
        return None

    def wrong(uid):
        seen.append(("wrong", uid))
        return bytes([0xEE] * 16)

    def by_uid(uid):
        seen.append(("by_uid", uid))
        return crypto.diversify_aes128(site_key, uid)

    sim = SimCard(master_key_type="aes", free_create=False)
    sim.master_key = crypto.diversify_aes128(site_key, sim.uid)
    settings = TagSettings(aid=AID, file_no=1, key=KEY, cmk_providers=(unknown, wrong, by_uid))
    write_card(Desfire(sim.transceive), settings, ANA)
    assert seen == [("unknown", sim.uid), ("wrong", sim.uid), ("by_uid", sim.uid)]
    assert read_card(Desfire(sim.transceive), settings) == ANA


def test_a_card_with_an_unknown_master_key_is_refused_and_left_alone():
    sim = SimCard(master_key=bytes([7] * 16), master_key_type="aes", free_create=False)
    with pytest.raises(TagError) as refused:
        write_card(Desfire(sim.transceive), SETTINGS, ANA)
    assert refused.value.code == "card_foreign"
    assert sim.applications == {}


def test_a_card_written_with_another_key_is_foreign():
    sim = SimCard()
    other = TagSettings(aid=AID, file_no=1, key=bytes(16))
    write_card(Desfire(sim.transceive), other, ANA)
    with pytest.raises(TagError) as refused:
        read_card(Desfire(sim.transceive), SETTINGS)
    assert refused.value.code == "card_foreign"
    with pytest.raises(TagError) as refused:
        write_card(Desfire(sim.transceive), SETTINGS, BOR)
    assert refused.value.code == "card_foreign"
    assert read_card(Desfire(sim.transceive), other) == ANA


def test_a_blank_card_and_a_card_that_is_not_desfire_are_foreign():
    with pytest.raises(TagError) as refused:
        read_card(Desfire(SimCard().transceive), SETTINGS)
    assert refused.value.code == "card_foreign"
    with pytest.raises(TagError) as refused:
        read_card(Desfire(lambda apdu: b"\x6d\x00"), SETTINGS)
    assert refused.value.code == "card_foreign"


def test_a_tampered_answer_is_not_believed():
    sim = SimCard()
    write_card(Desfire(sim.transceive), SETTINGS, ANA)

    def tamper(apdu):
        answer = sim.transceive(apdu)
        if apdu[1] == 0xBD:
            return bytes([answer[0] ^ 1]) + answer[1:]
        return answer

    with pytest.raises(TagError):
        read_card(Desfire(tamper), SETTINGS)


def test_the_card_checks_the_tills_mac():
    """SimCard is strict, so the passing tests above mean the till's MACs are right."""
    sim = SimCard()
    write_card(Desfire(sim.transceive), SETTINGS, ANA)
    card = Desfire(sim.transceive)
    card.select_application(AID)
    assert card.authenticate(1, SETTINGS.card_key(sim.uid, 1))
    card._counter += 1  # a command the card never saw
    with pytest.raises(DesfireError) as refused:
        card.read_data(1, 16)
    assert refused.value.status == 0x1E


def test_cmk_provider_names():
    assert cmk.load_providers(["zeros"]) == [cmk.zeros]
    assert cmk.load_providers(["till.desfire.cmk:zeros"]) == [cmk.zeros]
    for bad in ("nope", "till.desfire.cmk:nope", "no.such.module:f", "till.desfire.cmk:KEY_BYTES"):
        with pytest.raises(ValueError):
            cmk.load_providers([bad])
    with pytest.raises(ValueError):
        cmk.candidate_keys([lambda uid: b"short"], bytes(7))
    assert cmk.candidate_keys([lambda uid: bytes(24), lambda uid: None, cmk.zeros], bytes(7)) == [bytes(24), bytes(16)]


def test_a_card_left_inside_a_command_is_read_all_the_same():
    """The reader lost the connection, the card kept its power: it refuses once, then works."""
    sim = SimCard()
    write_card(Desfire(sim.transceive), SETTINGS, ANA)
    sim.transceive(bytes.fromhex("9060000000"))  # GetVersion, first frame only
    assert read_card(Desfire(sim.transceive), SETTINGS) == ANA


def test_writing_returns_the_id_the_card_held_before():
    sim = SimCard()
    assert write_card(Desfire(sim.transceive), SETTINGS, ANA).previous is None  # a new card held none
    assert write_card(Desfire(sim.transceive), SETTINGS, BOR).previous == ANA
    assert read_card(Desfire(sim.transceive), SETTINGS) == BOR


def test_a_cmk_provider_may_answer_with_several_keys():
    old, new = bytes([1] * 16), bytes(range(1, 25))
    sim = SimCard(master_key=new, master_key_type="3tdea", free_create=False)
    settings = TagSettings(aid=AID, file_no=1, key=KEY, cmk_providers=(lambda uid: [old, new],))
    write_card(Desfire(sim.transceive), settings, ANA)
    assert read_card(Desfire(sim.transceive), settings) == ANA

    providers = [lambda uid: (old, new), lambda uid: [], cmk.zeros, lambda uid: [new, bytes(16)]]
    assert cmk.candidate_keys(providers, bytes(7)) == [old, new, bytes(16)]  # in order, each once
    for bad in ([b"short"], ["00" * 16], [None], "00" * 16):
        with pytest.raises(ValueError):
            cmk.candidate_keys([lambda uid, bad=bad: bad], bytes(7))


# Expected values come from running the reference implementation of the scheme (pycryptodome).
EMK_VECTORS = [
    ("0123456789ABCDEF23456789ABCDEF01456789ABCDEF0123", "04112233445566",
     "86FCFE50FA44520CF9228DD3926811C6F46A32F8A3B0281E"),
    ("A1B2C3D4E5F60718293A4B5C6D7E8F900112233445566778", "04782E21801D80",
     "BA0C68027EB46A14ED6970C799A14C0E7F2C16D0CD0E7037"),
]


@pytest.mark.parametrize(("master", "uid", "diversified"), EMK_VECTORS)
def test_emk_master_key_diversification_matches_the_reference(master, uid, diversified):
    key = crypto.diversify_emk_master_key(bytes.fromhex(master), bytes.fromhex(uid))
    assert key.hex().upper() == diversified
    assert all(byte & 1 == 0 for byte in key[:8])  # key version 0 in the low bits


def test_emk_diversification_refuses_short_input():
    with pytest.raises(ValueError):
        crypto.diversify_emk_master_key(bytes(16), bytes(7))
    with pytest.raises(ValueError):
        crypto.diversify_emk_master_key(bytes(24), bytes(6))


def test_the_emk_provider_gives_one_key_per_master_key_and_the_right_one_opens_the_card():
    old, new = (bytes.fromhex(master) for master, _, _ in EMK_VECTORS)
    sim = SimCard(master_key_type="3tdea", free_create=False)
    sim.master_key = crypto.diversify_emk_master_key(new, sim.uid)
    (provider,) = cmk.load_providers(["emk"], [old, new])
    assert provider(sim.uid) == [crypto.diversify_emk_master_key(old, sim.uid), sim.master_key]
    settings = TagSettings(aid=AID, file_no=1, key=KEY, cmk_providers=(provider, cmk.zeros))
    write_card(Desfire(sim.transceive), settings, ANA)
    assert read_card(Desfire(sim.transceive), settings) == ANA

    other_card = SimCard(uid=bytes.fromhex("04AABBCCDDEEFF"), master_key=sim.master_key,
                         master_key_type="3tdea", free_create=False)
    with pytest.raises(TagError):  # the key of one card does not open another
        write_card(Desfire(other_card.transceive), TagSettings(aid=AID, file_no=1, key=KEY, cmk_providers=(provider,)), ANA)


def test_the_emk_provider_needs_its_master_keys():
    for keys in ([], [bytes(16)]):
        with pytest.raises(ValueError, match="emk_master_keys"):
            cmk.load_providers(["emk"], keys)


def test_the_aes_provider_offers_its_static_keys_unchanged_and_one_of_them_opens_the_card():
    old, new = bytes([1] * 16), bytes([2] * 16)
    (provider,) = cmk.load_providers(["aes"], aes_cmks=[old, new])
    assert provider(bytes(7)) == [old, new]  # as they are, not diversified
    assert provider(bytes.fromhex("04AABBCCDDEEFF")) == [old, new]  # the UID makes no difference
    sim = SimCard(master_key=new, master_key_type="aes", free_create=False)
    settings = TagSettings(aid=AID, file_no=1, key=KEY, cmk_providers=(provider, cmk.zeros))
    write_card(Desfire(sim.transceive), settings, ANA)
    assert read_card(Desfire(sim.transceive), settings) == ANA


def test_the_aes_provider_needs_its_keys_and_they_must_be_aes_128():
    for keys in ([], [bytes(24)]):
        with pytest.raises(ValueError, match="aes_cmks"):
            cmk.load_providers(["aes"], aes_cmks=keys)


# --- DESFire EV1: AuthenticateAES and EV1 secure messaging ---------------------------------


@pytest.mark.parametrize("master_key_type", ["2tdea", "aes", "3tdea"])
def test_an_ev1_card_is_written_and_read_with_authenticate_aes(master_key_type):
    master = bytes(range(1, 25)) if master_key_type == "3tdea" else bytes(16)
    sim = SimCard(generation="ev1", master_key=master, master_key_type=master_key_type, free_create=False)
    settings = TagSettings(aid=AID, file_no=1, key=KEY, cmk_providers=(lambda uid: master,))
    assert write_card(Desfire(sim.transceive), settings, ANA).previous is None
    assert 0x71 not in sim.commands and 0xAA in sim.commands
    application = sim.applications[AID]
    assert application.keys == [settings.card_key(sim.uid, n) for n in range(3)]
    assert bytes(application.files[1].data) == uuid.UUID(ANA).bytes
    sim.leave_field()
    sim.commands.clear()
    assert read_card(Desfire(sim.transceive), settings) == ANA
    assert sim.commands == [0x5A, 0x60, 0xAF, 0xAF, 0x5A, 0xAA, 0xAF, 0xBD]
    assert write_card(Desfire(sim.transceive), settings, BOR).previous == ANA
    assert read_card(Desfire(sim.transceive), settings) == BOR


def test_an_ev3_card_is_still_spoken_to_with_ev2_authentication():
    sim = SimCard()
    write_card(Desfire(sim.transceive), SETTINGS, ANA)
    assert 0xAA not in sim.commands and 0x71 in sim.commands


@pytest.mark.parametrize("commands_before_removal", range(0, 40))
def test_an_ev1_card_pulled_away_at_any_point_is_finished_by_the_next_try(commands_before_removal):
    sim = SimCard(generation="ev1")
    sim.fail_after = commands_before_removal
    try:
        write_card(Desfire(sim.transceive), SETTINGS, ANA)
    except OSError:
        pass
    sim.fail_after = None
    write_card(Desfire(sim.transceive), SETTINGS, ANA)
    assert read_card(Desfire(sim.transceive), SETTINGS) == ANA


def test_an_ev1_card_with_another_key_and_a_tampered_answer_are_refused():
    sim = SimCard(generation="ev1")
    write_card(Desfire(sim.transceive), SETTINGS, ANA)
    other = TagSettings(aid=AID, file_no=1, key=bytes(16))
    for action in (lambda: read_card(Desfire(sim.transceive), other), lambda: write_card(Desfire(sim.transceive), other, BOR)):
        with pytest.raises(TagError) as refused:
            action()
        assert refused.value.code == "card_foreign"

    def tamper(apdu):
        answer = sim.transceive(apdu)
        return bytes([answer[0] ^ 1]) + answer[1:] if apdu[1] == 0xBD else answer

    with pytest.raises(TagError):
        read_card(Desfire(tamper), SETTINGS)
    assert read_card(Desfire(sim.transceive), SETTINGS) == ANA


def test_the_ev1_card_checks_what_the_till_sends():
    """A wrong IV chain on the till's side makes the card's CRC check fail."""
    sim = SimCard(generation="ev1")
    write_card(Desfire(sim.transceive), SETTINGS, ANA)
    card = Desfire(sim.transceive)
    card.start()
    card.get_version_uid()
    card.select_application(AID)
    assert card.authenticate(2, SETTINGS.card_key(sim.uid, 2))
    card._session.iv = bytes([1] * 16)
    with pytest.raises(DesfireError) as refused:
        card.write_data(1, bytes(16))
    assert refused.value.status == 0x1E


def test_a_free_create_card_is_encoded_without_authenticating_the_master_key():
    """PICCKeySettings allow free create: CreateApplication goes out with no prior auth (8.4.6)."""
    sim = SimCard(master_key=bytes([9] * 16), master_key_type="aes", free_create=True)
    # No CMK provider knows this card's master key, yet the app can still be made.
    settings = TagSettings(aid=AID, file_no=1, key=KEY, cmk_providers=(cmk.zeros,))
    write_card(Desfire(sim.transceive), settings, ANA)
    assert read_card(Desfire(sim.transceive), settings) == ANA
    create = sim.commands.index(0xCA)
    assert not ({0xAA, 0x1A, 0x71} & set(sim.commands[:create]))  # GetKeySettings, then create


def test_a_lock_create_card_still_needs_the_master_key():
    sim = SimCard(master_key=bytes([9] * 16), master_key_type="aes", free_create=False)
    with pytest.raises(TagError) as refused:
        write_card(Desfire(sim.transceive), TagSettings(aid=AID, file_no=1, key=KEY, cmk_providers=(cmk.zeros,)), ANA)
    assert refused.value.code == "card_foreign"


def test_a_free_create_ev1_card_with_an_aes_master_key_still_needs_no_cmk():
    sim = SimCard(generation="ev1", master_key=bytes([7] * 16), master_key_type="aes", free_create=True)
    settings = TagSettings(aid=AID, file_no=1, key=KEY, cmk_providers=(cmk.zeros,))
    write_card(Desfire(sim.transceive), settings, ANA)
    assert read_card(Desfire(sim.transceive), settings) == ANA
