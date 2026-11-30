"""Reaching a FIDO2 key through the PC/SC connection the reader already holds.

`open_ctap(connection)` wraps a live till `Connection` as the pyscard
CardConnection that python-fido2's `CtapPcscDevice` expects, and returns a
`Ctap2` for the token on it, or None when that token is not a FIDO2 key. The
same card handle is reused rather than released and taken again.

The handoff keeps only what a read or an enrollment needs: the FIDO applet is
selected, then the assertion or the credential is made. Both `CtapPcscDevice`
and `Ctap2` would otherwise each send an `authenticatorGetInfo` on construction
-- two extra NFC round trips per tap that nothing here reads -- so the two thin
subclasses below skip them. A token that is not CTAP2 fails the SELECT (or the
later call) and is treated as not one of ours. fido2 is imported here only.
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
    try:
        return _ctap2(_pcsc_device(_CardConnection(connection)))
    except ValueError:
        return None  # the FIDO applet is not there, or the token speaks no CTAP


def _pcsc_device(connection: Any) -> Any:
    """A CtapPcscDevice that selects the FIDO applet but skips the GET_INFO probe."""
    from fido2.hid import CAPABILITY
    from fido2.pcsc import CtapPcscDevice

    device = CtapPcscDevice.__new__(CtapPcscDevice)
    device._name = "till"
    device._capabilities = CAPABILITY.CBOR  # assumed; a non-CTAP2 token fails the call
    device.use_ext_apdu = False
    device.use_nfcctap_getresponse = True
    device._conn = connection
    device.connect()  # _conn.connect() (a no-op here) then _select(), which raises on no applet
    return device


def _ctap2(device: Any) -> Any:
    """A Ctap2 that skips the GET_INFO its constructor would send; `.info` is never read."""
    from fido2.ctap2 import Ctap2

    ctap = Ctap2.__new__(Ctap2)
    ctap.device = device
    ctap._strict_cbor = True
    ctap._max_msg_size = 1024  # send_cbor's only use of GET_INFO data; ample for our messages
    return ctap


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
