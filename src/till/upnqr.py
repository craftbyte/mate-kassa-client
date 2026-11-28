"""The UPN QR code for a bank top-up (spec 6.1).

Follows the ZBS technical standard "Universal Payment Order - UPN QR Form",
chapter 5: 5.1 gives the symbol (version 15, byte mode, level M, ISO 8859-2
with ECI 000004), 5.2 the record of 19 data fields plus the control sum, each
ended by a line feed. The standard's optional "reserve" after field 20 is left
out, which it allows.
"""

import re
import unicodedata
from dataclasses import dataclass
from typing import Any

import segno

from till import qr

ENCODING = "iso-8859-2"
MAX_CONTENT = 411  # characters, line feeds included (5.2, footnote)
MAX_NAME = 33  # payer and recipient name, street and city
MAX_PURPOSE = 42
MAX_AMOUNT_CENTS = 99_999_999_999  # 11 digits

_PURPOSE_CODE = re.compile(r"[A-Z]{4}")
_REFERENCE = re.compile(r"(SI[0-9]{2}|RF[0-9]{2})[A-Z0-9-]{1,22}")  # model, then the number


@dataclass(frozen=True)
class UpnQr:
    fields: tuple[str, ...]  # the 20 fields in order, without their line feeds
    text: str  # the QR content: every field followed by a line feed
    svg: str  # the rendered code, a complete <svg> element


def build_upn_qr(
    bank: dict[str, Any], account_name: str, amount_cents: int, reference: str
) -> UpnQr:
    """Build the code from the snapshot's `bank` settings and a top-up.

    `bank` has the keys of spec 2.5: recipient_name, recipient_street,
    recipient_city, iban, purpose_code, purpose_text. `reference` is the SI11
    reference of 2.6, as stored in the top-up event. Raises ValueError when a
    value cannot be written in the format.
    """
    if not 0 < amount_cents <= MAX_AMOUNT_CENTS:
        raise ValueError("the amount does not fit the UPN QR amount field")
    data = (
        "UPNQR",
        "",  # 2 payer IBAN
        "",  # 3 deposit
        "",  # 4 withdrawal
        "",  # 5 payer reference
        _text(account_name, MAX_NAME),
        "",  # 7 payer street
        "",  # 8 payer city
        f"{amount_cents:011d}",
        "",  # 10 payment date
        "",  # 11 urgent
        _matching(_PURPOSE_CODE, bank["purpose_code"].strip().upper(), "purpose code"),
        _text(qr.filled_purpose(bank["purpose_text"], account_name), MAX_PURPOSE),
        "",  # 14 payment deadline
        qr.iban(bank["iban"]),
        _matching(_REFERENCE, "".join(reference.split()).upper(), "reference"),
        _text(bank["recipient_name"], MAX_NAME),
        _text(bank["recipient_street"], MAX_NAME),
        _text(bank["recipient_city"], MAX_NAME),
    )
    fields = (*data, control_sum(data))
    text = "".join(f"{field}\n" for field in fields)
    if len(text) > MAX_CONTENT:
        raise ValueError(f"the UPN QR content is longer than {MAX_CONTENT} characters")
    symbol = segno.make(
        text, version=15, error="m", mode="byte", encoding=ENCODING, eci=True,
        micro=False, boost_error=False,
    )  # fmt: skip
    return UpnQr(fields, text, qr.svg(symbol.matrix))


def control_sum(data_fields: tuple[str, ...]) -> str:
    """Field 20: the lengths of fields 1 to 19 added up, each with its line feed."""
    return f"{sum(len(field) + 1 for field in data_fields):03d}"


def _text(value: str, width: int) -> str:
    """A free-text field: one line, only ISO 8859-2 characters, cut to its width."""
    return _latin2(qr.one_line(value))[:width].strip()


def _latin2(text: str) -> str:
    return "".join(char if _encodable(char) else _substitute(char) for char in text)


def _encodable(char: str) -> bool:
    try:
        char.encode(ENCODING)
    except UnicodeEncodeError:
        return False
    return char.isprintable()  # the control ranges of the code table are "not used"


def _substitute(char: str) -> str:
    """The letter without its accent where that helps (ñ gives n), else a question mark."""
    return "".join(filter(_encodable, unicodedata.normalize("NFKD", char))) or "?"


def _matching(pattern: re.Pattern[str], value: str, what: str) -> str:
    if not pattern.fullmatch(value):
        raise ValueError(f"the {what} does not fit its UPN QR field")
    return value
