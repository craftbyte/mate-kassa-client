"""Reaching a FIDO2 key through the PC/SC connection the reader already holds.

`open_ctap(connection)` wraps a live till `Connection` as the pyscard
CardConnection that python-fido2's `CtapPcscDevice` expects, and returns a
`Ctap2` for the token on it, or None when that token is not a FIDO2 key.
CtapPcscDevice selects the FIDO applet itself, so the same card handle is reused
rather than released and taken again. fido2 is imported here only.
"""

from collections.abc import Callable
from typing import Any

# (a till Connection with `transceive`) -> fido2.ctap2.Ctap2 | None
OpenCtap = Callable[[Any], Any]


def require() -> None:
    """Raise ImportError when FIDO2 support (fido2) is not installed."""
    import fido2.ctap2  # noqa: F401
    import fido2.pcsc  # noqa: F401


def open_ctap(connection: Any) -> Any:
    """A Ctap2 over an already-open connection, or None when the token is not a FIDO2 key."""
    from fido2.ctap2 import Ctap2
    from fido2.pcsc import CtapPcscDevice

    try:
        device = CtapPcscDevice(_CardConnection(connection), "till")
    except ValueError:
        return None  # the FIDO applet is not there, or the token speaks no CTAP
    return Ctap2(device)


class _CardConnection:
    """A live till `Connection` in the shape CtapPcscDevice drives (connect/getATR/transmit).

    The card is already connected, so `connect` does nothing and the handle is
    never released here: the reader owns it.
    """

    def __init__(self, connection: Any) -> None:
        self._connection = connection

    def connect(self) -> None:
        pass

    def getATR(self) -> list[int]:
        return []  # the CTAP2 path does not use it

    def transmit(self, apdu: list[int], protocol: Any = None) -> tuple[list[int], int, int]:
        answer = self._connection.transceive(bytes(apdu))
        return list(answer[:-2]), answer[-2], answer[-1]
