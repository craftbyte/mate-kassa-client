"""What the two payment QR codes share: field clean-up and the SVG drawing (spec 6)."""

import re
from collections.abc import Sequence

QUIET_ZONE = 4  # modules of white on every side
MODULE_PX = 4  # smallest drawn size of a module; the UI may scale the code up

_IBAN = re.compile(r"[A-Z]{2}[0-9]{2}[A-Z0-9]{1,30}")


def one_line(text: str) -> str:
    """Trim, and turn every run of whitespace (line breaks included) into one space."""
    return " ".join(text.split())


def iban(value: str) -> str:
    """The IBAN as both formats want it: no spaces, upper case."""
    compact = "".join(value.split()).upper()
    if not _IBAN.fullmatch(compact):
        raise ValueError("the recipient IBAN is not an IBAN")
    return compact


def filled_purpose(bank_purpose_text: str, account_name: str) -> str:
    return one_line(bank_purpose_text.replace("{name}", account_name))


def svg(matrix: Sequence[Sequence[int]]) -> str:
    """Draw a symbol's modules (rows of 0 and 1, no border) black on white.

    One unit of the viewBox is one module. Each run of dark modules in a row
    is one closed sub-path `M<x> <y>h<length>v1h-<length>z`.
    """
    size = len(matrix) + 2 * QUIET_ZONE
    runs = []
    for y, row in enumerate(matrix, start=QUIET_ZONE):
        start = None
        for x, dark in enumerate([*row, 0]):
            if dark and start is None:
                start = x
            elif not dark and start is not None:
                runs.append(f"M{start + QUIET_ZONE} {y}h{x - start}v1h-{x - start}z")
                start = None
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {size} {size}"'
        f' width="{size * MODULE_PX}" height="{size * MODULE_PX}" shape-rendering="crispEdges">'
        f'<rect width="{size}" height="{size}" fill="#fff"/>'
        f'<path fill="#000" d="{"".join(runs)}"/>'
        "</svg>"
    )
