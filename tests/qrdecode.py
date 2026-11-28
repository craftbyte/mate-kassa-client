"""Read a payment QR code back from its SVG, for the tests of spec section 6.

The SVG is rasterised from its own path data and handed to ZXing, a real
decoder, so the tests see what a phone camera would see.
"""

import re
from dataclasses import dataclass

import numpy as np
import zxingcpp

from till.qr import MODULE_PX, QUIET_ZONE

_RUN = re.compile(r"M(\d+) (\d+)h(\d+)v1h-(\d+)z")

# ISO/IEC 18004 data mask patterns: a module is flipped where its condition holds.
_MASKS = (
    lambda i, j: (i + j) % 2 == 0,
    lambda i, j: i % 2 == 0,
    lambda i, j: j % 3 == 0,
    lambda i, j: (i + j) % 3 == 0,
    lambda i, j: (i // 2 + j // 3) % 2 == 0,
    lambda i, j: (i * j) % 2 + (i * j) % 3 == 0,
    lambda i, j: ((i * j) % 2 + (i * j) % 3) % 2 == 0,
    lambda i, j: ((i + j) % 2 + (i * j) % 3) % 2 == 0,
)


@dataclass(frozen=True)
class Decoded:
    text: str
    raw: bytes  # the bytes of the symbol, before any character set is applied
    version: int
    level: str
    mask: int
    modules: np.ndarray  # True where dark, quiet zone included


def modules(svg: str) -> np.ndarray:
    """The drawing as a square grid, one cell per viewBox unit, True where black."""
    size = int(re.search(r'viewBox="0 0 (\d+) \1"', svg).group(1))
    assert f'<rect width="{size}" height="{size}" fill="#fff"/>' in svg
    path = re.search(r'<path fill="#000" d="([^"]*)"/>', svg).group(1)
    grid = np.zeros((size, size), dtype=bool)
    consumed = 0
    for run in _RUN.finditer(path):
        x, y, length, back = map(int, run.groups())
        assert length == back and not grid[y, x : x + length].any()
        grid[y, x : x + length] = True
        consumed += len(run.group(0))
    assert consumed == len(path), "the path holds something other than module runs"
    return grid


def decode(svg: str) -> Decoded:
    grid = modules(svg)
    pixels = np.kron(~grid, np.ones((MODULE_PX, MODULE_PX), dtype=bool)).astype(np.uint8) * 255
    (result,) = zxingcpp.read_barcodes(pixels, formats=zxingcpp.BarcodeFormat.QRCode)
    return Decoded(
        text=result.text,
        raw=result.bytes,
        version=int(result.extra["Version"]),
        level=result.extra["ECLevel"],
        mask=result.extra["DataMask"],
        modules=grid,
    )


def codeword(decoded: Decoded, index: int) -> int:
    """Codeword `index` of the symbol as placed, read from the modules themselves.

    Placement starts in the bottom right corner and climbs the last two
    columns, right module first. That stretch has no function patterns below
    the finder, which is as far as this reads.
    """
    symbol = decoded.modules[QUIET_ZONE:-QUIET_ZONE, QUIET_ZONE:-QUIET_ZONE]
    last = len(symbol) - 1
    value = 0
    for bit in range(index * 8, index * 8 + 8):
        row, column = last - bit // 2, last - bit % 2
        assert row > 8, "reading into the finder pattern"
        value = value << 1 | int(symbol[row, column] ^ _MASKS[decoded.mask](row, column))
    return value
