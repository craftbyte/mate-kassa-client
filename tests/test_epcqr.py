"""The EPC QR code of spec 6.2, checked against EPC069-12 version 3.0 (sections 2.1, 2.2)."""

import pytest

from qrdecode import codeword, decode, modules
from till.epcqr import build_epc_qr
from till.reference import bank_reference

BANK = {
    "recipient_name": "Društvo Hackspace",
    "recipient_street": "Čopova ulica 5",
    "recipient_city": "1000 Ljubljana",
    "iban": "SI56 0203 6025 3863 406",
    "purpose_code": "OTHR",
    "purpose_text": "Polog {name}",
}
REFERENCE = bank_reference(12, 4711)


def build(bank=BANK, name="ana", amount_cents=2000, reference=REFERENCE):
    return build_epc_qr(bank, name, amount_cents, reference)


def test_the_lines_of_a_known_topup():
    code = build()
    assert code.lines == (
        "BCD",
        "002",
        "1",
        "SCT",
        "",
        "Društvo Hackspace",
        "SI56020360253863406",
        "EUR20.00",
        "OTHR",
        "",
        "SI11124-47112 Polog ana",
    )  # line 12 is empty, and empty lines at the end are left out
    assert code.text == "\n".join(code.lines)
    assert not code.text.endswith("\n")  # nothing follows the last populated element


def test_generated_code_decodes_back_to_its_lines():
    code = build()
    decoded = decode(code.svg)
    assert decoded.text == code.text
    assert decoded.raw == code.text.encode("utf-8")
    assert tuple(decoded.text.split("\n")) == code.lines


def test_symbol_is_level_m_at_most_version_13_in_plain_byte_mode():
    decoded = decode(build().svg)
    assert decoded.level == "M" and decoded.version <= 13
    assert codeword(decoded, 0) >> 4 == 0b0100  # byte mode straight away, no ECI header


@pytest.mark.parametrize(
    ("amount_cents", "line"),
    [(2000, "EUR20.00"), (50, "EUR0.50"), (50000, "EUR500.00"), (1, "EUR0.01"), (123456, "EUR1234.56")],
)
def test_amount_is_eur_with_a_decimal_point(amount_cents: int, line: str):
    assert build(amount_cents=amount_cents).lines[7] == line


def test_reference_starts_the_unstructured_line_and_the_structured_line_stays_empty():
    code = build(reference=bank_reference(3, 123456))
    assert code.lines[9] == ""
    assert code.lines[10] == "SI1135-1234560 Polog ana"
    assert build(bank=BANK | {"purpose_text": "  "}).lines[10] == REFERENCE


def test_slovenian_letters_round_trip_as_utf_8():
    code = build(name="čšž")
    decoded = decode(code.svg)
    assert "Polog čšž".encode() in decoded.raw
    assert decoded.text.split("\n")[5] == "Društvo Hackspace"
    assert decoded.text.split("\n")[10] == "SI11124-47112 Polog čšž"


def test_fields_are_trimmed_and_line_breaks_inside_them_removed():
    bank = BANK | {
        "recipient_name": "  Društvo\nHackspace \t",
        "purpose_text": " Polog\r\n{name} ",
        "purpose_code": " othr ",
        "iban": " si56 0203 6025 3863 406 ",
    }
    assert build(bank=bank, reference=f" {REFERENCE}\n").lines == build().lines


def test_recipient_name_is_cut_to_70_characters():
    assert build(bank=BANK | {"recipient_name": "N" * 80}).lines[5] == "N" * 70


def test_unstructured_line_is_cut_to_140_characters_in_the_purpose_never_the_reference():
    reference = bank_reference(99999999999, 99999999999)
    code = build(bank=BANK | {"purpose_text": "{name} " + "p" * 200}, reference=reference)
    line = code.lines[10]
    assert len(line) == 140
    assert line.startswith(f"{reference} ana ppp")
    assert decode(code.svg).text == code.text


def test_payload_is_cut_to_331_bytes_in_the_purpose_never_the_reference():
    bank = BANK | {"recipient_name": "č" * 70, "purpose_text": "ž" * 200}
    code = build(bank=bank)
    assert len(code.text.encode()) in (330, 331)  # a two-byte letter may leave one byte unused
    assert code.lines[5] == "č" * 70
    assert code.lines[10].startswith(f"{REFERENCE} žžž") and len(code.lines[10]) < 140
    decoded = decode(code.svg)
    assert decoded.text == code.text and decoded.version == 13 and decoded.level == "M"


@pytest.mark.parametrize(
    "change",
    [
        {"bank": BANK | {"iban": "not an iban"}},
        {"bank": BANK | {"purpose_code": "TOOLONG"}},
        {"amount_cents": 0},
        {"amount_cents": 100_000_000_000},
        {"reference": "R" * 141},
        {"reference": "ž" * 140, "bank": BANK | {"recipient_name": "č" * 70}},  # over 331 bytes
    ],
)
def test_values_that_do_not_fit_the_format_are_refused(change: dict):
    with pytest.raises(ValueError):
        build(**change)


def test_svg_is_black_on_white_with_a_quiet_zone_and_modules_of_4_px():
    code = build()
    grid = modules(code.svg)
    side = decode(code.svg).version * 4 + 17  # modules of a symbol of that version
    assert grid.shape == (side + 8, side + 8)
    assert not grid[:4].any() and not grid[-4:].any()
    assert not grid[:, :4].any() and not grid[:, -4:].any()
    assert grid[4, 4] and grid[4, -5] and grid[-5, 4]  # the three finder corners
    assert f'width="{(side + 8) * 4}" height="{(side + 8) * 4}"' in code.svg
    assert 'fill="#fff"' in code.svg and 'fill="#000"' in code.svg
