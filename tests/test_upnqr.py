"""The UPN QR code of spec 6.1, checked against the ZBS technical standard (chapter 5)."""

import pytest

from qrdecode import codeword, decode, modules
from till import upnqr
from till.reference import bank_reference
from till.upnqr import build_upn_qr, control_sum

BANK = {
    "recipient_name": "Društvo Hackspace",
    "recipient_street": "Čopova ulica 5",
    "recipient_city": "1000 Ljubljana",
    "iban": "SI56 0203 6025 3863 406",
    "purpose_code": "OTHR",
    "purpose_text": "Polog {name}",
}
REFERENCE = bank_reference(12, 4711)

# The contents of QR codes printed in the standard itself (the filled-in sample
# forms of chapters 3, 4 and 6), read from the PDF with a decoder. Each ends in
# the control sum its issuer computed. Reserve padding after field 20 removed.
STANDARD_EXAMPLES = [
    "UPNQR\n\n\n\n\nJanez Novak\nLepa cesta 10\n2000 Maribor\n00000001471\n\n\nSCVE\n"
    "Ravn. z odpadki 04/2016 0040098579\n25.06.2016\nSI56051008010486080\nSI121033842574531\n"
    "Snaga d.o.o.\nPovšetova ulica 6\n1000 Ljubljana\n198\n",
    "UPNQR\nSI56020170014356205\n\n\nSI003528-990\nZdruženje bank Slovenije\nŠubičeva 2\n"
    "1000 Ljubljana\n00000128067\n\n\nADVA\nPlačilo avansa-ponudba 2016/12\n\n"
    "SI56051008010486080\nSI00123456-67890-12345\nNovo podjetje d.o.o.\nLepa cesta 15\n"
    "3698 Loški Potok\n238\n",
    "UPNQR\n\nX\n\n\n\n\n\n00000028000\n30.11.2016\n\nCASH\nPolog iztržka za november\n\n"
    "SI56051008010486080\n\nNovo podjetje d.o.o.\nLepa cesta 15\n3698 Loški Potok\n143\n",
    "UPNQR\nSI56051008010486080\n\n\nRF81352ADD05899\nNovo podjetje d.o.o.\nLepa cesta 15\n"
    "3698 Loški Potok\n00000013167\n\n\nSUBS\nLetna naročnina na ZZYS\n\n"
    "DE12500105170648489890\nRF45SBO2010\nGesselshaft GmbH\nRosenthal 15\nDE-86807 Buchloe\n222\n",
]


def build(bank=BANK, name="ana", amount_cents=2000, reference=REFERENCE):
    return build_upn_qr(bank, name, amount_cents, reference)


@pytest.mark.parametrize("content", STANDARD_EXAMPLES)
def test_control_sum_matches_the_codes_printed_in_the_standard(content: str):
    *data, expected, after_last_line_feed = content.split("\n")
    assert len(data) == 19 and after_last_line_feed == ""
    assert control_sum(tuple(data)) == expected


def test_control_sum_counts_a_blank_field_as_its_line_feed_and_pads_to_three_digits():
    assert control_sum(("UPNQR", *[""] * 18)) == "024"


def test_the_20_fields_of_a_known_topup():
    code = build()
    assert code.fields == (
        "UPNQR", "", "", "", "",
        "ana", "", "",
        "00000002000", "", "",
        "OTHR", "Polog ana", "",
        "SI56020360253863406", "SI11124-47112",
        "Društvo Hackspace", "Čopova ulica 5", "1000 Ljubljana",
        "128",
    )  # fmt: skip
    assert code.text == "".join(f"{field}\n" for field in code.fields)
    assert code.fields[19] == f"{len(code.text) - len('128\n'):03d}"


def test_generated_code_decodes_back_to_its_20_fields():
    code = build()
    decoded = decode(code.svg)
    assert decoded.text == code.text
    assert decoded.raw == code.text.encode("iso-8859-2")
    assert tuple(decoded.text.split("\n")) == (*code.fields, "")  # every field ends with LF


@pytest.mark.parametrize("name", ["ana", "a-very.long_username_24c"])
def test_symbol_is_version_15_level_m_whatever_the_content(name: str):
    decoded = decode(build(name=name).svg)
    assert (decoded.version, decoded.level) == (15, "M")


def test_symbol_starts_with_the_eci_header_for_iso_8859_2_then_byte_mode():
    decoded = decode(build().svg)
    # Version 15-M has 10 blocks, so the first block's codewords sit 10 apart.
    bits = f"{codeword(decoded, 0):08b}{codeword(decoded, 10):08b}"
    assert bits == "0111" + "00000100" + "0100"  # ECI mode, assignment 000004, byte mode


def test_slovenian_letters_round_trip_as_iso_8859_2_bytes():
    code = build(name="čšž")
    decoded = decode(code.svg)
    assert "čšž".encode("iso-8859-2") == b"\xe8\xb9\xbe"
    assert b"\n\xe8\xb9\xbe\n" in decoded.raw and b"Dru\xb9tvo" in decoded.raw
    assert decoded.text.split("\n")[5] == "čšž"
    assert decoded.text.split("\n")[12] == "Polog čšž"


def test_characters_outside_iso_8859_2_are_replaced():
    bank = BANK | {"recipient_name": "Café “Ñandú” 🚀 €5", "recipient_street": "soft­hyphen"}
    code = build(bank=bank)
    assert code.fields[16] == "Café ?Nandú? ? ?5"
    assert code.fields[17] == "soft?hyphen"
    code.text.encode("iso-8859-2")  # does not raise
    assert decode(code.svg).text == code.text


def test_fields_are_trimmed_and_kept_on_one_line():
    bank = BANK | {
        "recipient_name": "  Društvo\nHackspace \t",
        "purpose_text": " Polog\r\n{name} ",
        "purpose_code": " othr ",
        "iban": " si56 0203 6025 3863 406 ",
    }
    code = build(bank=bank, reference=" SI11 124-47112 ")
    assert code.fields == build().fields
    assert code.text.count("\n") == 20


def test_names_are_cut_to_33_characters_and_the_purpose_to_42():
    bank = BANK | {
        "recipient_name": "N" * 40,
        "recipient_street": "S" * 40,
        "recipient_city": "C" * 40,
        "purpose_text": "{name} " + "p" * 60,
    }
    code = build(bank=bank, name="x" * 32 + " yz")  # no real username is this long
    assert code.fields[5] == "x" * 32  # cut at 33, then the space at the cut is trimmed
    assert [len(code.fields[n]) for n in (16, 17, 18)] == [33, 33, 33]
    assert len(code.fields[12]) == 42 and code.fields[12].startswith("x" * 32 + " yz ppp")
    assert code.fields[19] == control_sum(code.fields[:19])


@pytest.mark.parametrize(
    ("amount_cents", "field"),
    [(2000, "00000002000"), (50, "00000000050"), (50000, "00000050000"), (1, "00000000001")],
)
def test_amount_is_eleven_digits_in_cents(amount_cents: int, field: str):
    assert build(amount_cents=amount_cents).fields[8] == field


def test_reference_field_is_the_reference_of_the_topup_event():
    assert build(reference=bank_reference(12, 4711)).fields[15] == "SI11124-47112"
    assert build(reference=bank_reference(3, 123456)).fields[15] == "SI1135-1234560"
    longest = bank_reference(99999999, 99999999999)  # fills the 4 + 22 characters of the field
    assert len(longest) == 26 and build(reference=longest).fields[15] == longest


def test_longest_possible_content_stays_within_411_characters():
    bank = {
        "recipient_name": "N" * 99, "recipient_street": "S" * 99, "recipient_city": "C" * 99,
        "iban": "MT84MALT011000012345MTLCAST001S", "purpose_code": "OTHR",
        "purpose_text": "p" * 99,
    }  # fmt: skip
    code = build(bank=bank, name="n" * 99, reference=bank_reference(99999999, 99999999999))
    assert len(code.text) <= upnqr.MAX_CONTENT
    assert decode(code.svg).text == code.text


def test_content_over_the_limit_is_refused(monkeypatch):
    monkeypatch.setattr(upnqr, "MAX_CONTENT", 100)
    with pytest.raises(ValueError, match="longer than 100"):
        build()


@pytest.mark.parametrize(
    "change",
    [
        {"bank": BANK | {"iban": "not an iban"}},
        {"bank": BANK | {"purpose_code": "TOOLONG"}},
        {"bank": BANK | {"purpose_code": ""}},
        {"reference": "124-47112"},
        # 2.6 allows two 12-digit numbers; the field takes 22 characters after the model.
        {"reference": bank_reference(99999999999, 99999999999)},
        {"amount_cents": 0},
        {"amount_cents": 100_000_000_000},
    ],
)
def test_values_that_do_not_fit_the_format_are_refused(change: dict):
    with pytest.raises(ValueError):
        build(**change)


def test_svg_is_black_on_white_with_a_quiet_zone_and_modules_of_4_px():
    svg = build().svg
    assert svg.startswith("<svg ") and svg.endswith("</svg>")
    grid = modules(svg)
    assert grid.shape == (77 + 8, 77 + 8)  # version 15 plus 4 modules on every side
    assert not grid[:4].any() and not grid[-4:].any()
    assert not grid[:, :4].any() and not grid[:, -4:].any()
    assert grid[4, 4] and grid[4, -5] and grid[-5, 4]  # the three finder corners
    assert 'width="340" height="340"' in svg  # 85 modules at 4 px
    assert 'fill="#fff"' in svg and 'fill="#000"' in svg
