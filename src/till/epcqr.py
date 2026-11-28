"""The EPC QR code (GiroCode) for a bank top-up (spec 6.2).

Follows the EPC guideline EPC069-12 version 3.0: section 2.1 gives the symbol
(level M, version 13 at most, character set codes), section 2.2 the twelve
data elements, their lengths, the separator and the 331-byte limit.
"""

import re
from dataclasses import dataclass
from typing import Any

import segno

from till import qr

MAX_PAYLOAD_BYTES = 331
MAX_VERSION = 13
MAX_NAME = 70
MAX_REMITTANCE = 140
MAX_AMOUNT_CENTS = 99_999_999_999  # EUR 999999999.99

_PURPOSE_CODE = re.compile(r"[A-Z0-9]{1,4}")


@dataclass(frozen=True)
class EpcQr:
    lines: tuple[str, ...]  # the lines in order, empty ones at the end left out
    text: str  # the QR content: the lines joined by line feeds
    svg: str  # the rendered code, a complete <svg> element


def build_epc_qr(
    bank: dict[str, Any], account_name: str, amount_cents: int, reference: str
) -> EpcQr:
    """Build the code from the snapshot's `bank` settings and a top-up.

    Same arguments as `till.upnqr.build_upn_qr`. The SI11 reference goes at the
    start of the unstructured remittance line, because the structured line is
    for ISO 11649 RF references. Raises ValueError when a value cannot be
    written in the format.
    """
    if not 0 < amount_cents <= MAX_AMOUNT_CENTS:
        raise ValueError("the amount does not fit the EPC QR amount line")
    iban = qr.iban(bank["iban"])
    purpose_code = bank["purpose_code"].strip().upper()
    if not _PURPOSE_CODE.fullmatch(purpose_code):
        raise ValueError("the purpose code does not fit its EPC QR line")
    reference = qr.one_line(reference)
    if len(reference) > MAX_REMITTANCE:
        raise ValueError("the reference does not fit the EPC QR remittance line")
    purpose = qr.filled_purpose(bank["purpose_text"], account_name)
    purpose = purpose[: max(0, MAX_REMITTANCE - len(reference) - 1)]

    while True:
        lines = (
            "BCD",
            "002",
            "1",  # character set: UTF-8
            "SCT",
            "",  # 5 BIC: optional in version 002
            qr.one_line(bank["recipient_name"])[:MAX_NAME].strip(),
            iban,
            f"EUR{amount_cents // 100}.{amount_cents % 100:02d}",
            purpose_code,
            "",  # 10 structured remittance
            f"{reference} {purpose}".strip(),
        )  # line 12, information for the payer, is empty and so left out
        text = "\n".join(lines)
        if len(text.encode()) <= MAX_PAYLOAD_BYTES:
            break
        if not purpose:
            raise ValueError(f"the EPC QR content is longer than {MAX_PAYLOAD_BYTES} bytes")
        purpose = purpose[:-1]  # the limit is in bytes: cut the purpose, never the reference

    symbol = segno.make(
        text, error="m", mode="byte", encoding="utf-8", micro=False, boost_error=False
    )
    if symbol.version > MAX_VERSION:
        raise ValueError(f"the EPC QR code needs a version above {MAX_VERSION}")
    return EpcQr(lines, text, qr.svg(symbol.matrix))
