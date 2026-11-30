#!/usr/bin/env python3
"""Make an OMNIKEY 5022 poll only ISO/IEC 14443 Type A.

Out of the box the reader polls Type A, Type B, ISO 15693, iCLASS and FeliCa in
turn. Every member token this till reads -- MIFARE DESFire cards and FIDO2
security keys over NFC -- is ISO/IEC 14443 Type A, so the other protocols only
add polling latency and the occasional spurious detection. This sets the
reader's persistent `pollingSearchOrder` to Type A alone and applies it.

How it talks to the reader
--------------------------
The settings are HID "OMNIKEY Specific" pseudo-APDUs (CLA 0xFF, INS 0x70) from
the OMNIKEY 5022 Software Developer Guide (PLT-03092), chapter 7. PC/SC will not
let us SCardTransmit without a card on the reader, so -- per the guide's
Appendix A -- we open the reader in SCARD_SHARE_DIRECT mode (no card needed) and
send each APDU through the vendor escape control code SCARD_CTL_CODE(3500).

  * pollingSearchOrder (sec. 7.4.2): five bytes, one protocol id per slot in
    priority order; 0x02 is Type A, 0x00 is "none". 02 00 00 00 00 => only
    Type A is ever polled. The guide notes a protocol absent from this table is
    never recognised even if its own enable flag is set, so this one setting is
    enough; we need not touch the per-protocol enables.
  * applySettings (sec. 7.6.1): accepts the pending change and resets the
    reader. The setting is stored in the reader and survives a power cycle, so
    this only needs running once per reader.

Running it
----------
The reader must be free, so stop the till first (it holds the reader open).
Only the `till` user is granted PC/SC access by the polkit rule, so run as till:

    sudo systemctl stop till
    sudo -u till /opt/till/.venv/bin/python configure-omnikey.py
    sudo systemctl start till

Pass a reader-name substring as the first argument to pick a specific reader
(default: the first whose name contains "OMNIKEY"). Exits non-zero on failure.
"""

import sys
import time

from smartcard.scard import (
    SCARD_CTL_CODE,
    SCARD_LEAVE_CARD,
    SCARD_PROTOCOL_UNDEFINED,
    SCARD_S_SUCCESS,
    SCARD_SCOPE_USER,
    SCARD_SHARE_DIRECT,
    SCardConnect,
    SCardControl,
    SCardDisconnect,
    SCardEstablishContext,
    SCardGetErrorMessage,
    SCardListReaders,
    SCardReleaseContext,
)

READER_DEFAULT_MATCH = "OMNIKEY"
# The vendor escape control code. HID's guide quotes SCARD_CTL_CODE(3500) -- the
# Windows CCID class driver value -- but this runs on pcsc-lite, whose CCID
# driver (libccid) takes its escape on SCARD_CTL_CODE(1). Escape must also be
# authorised in the driver: ifdDriverOptions bit 0x0001 in libccid_Info.plist.
IOCTL_ESCAPE = SCARD_CTL_CODE(1)


def _apdu(hex_bytes: str) -> list[int]:
    return list(bytes.fromhex(hex_bytes.replace(" ", "")))


# OMNIKEY 5022 Software Developer Guide (PLT-03092), sections 7.4.2 and 7.6.1.
SET_POLL_14443A_ONLY = _apdu("FF 70 07 6B 0F A2 0D A1 0B A4 09 A0 07 89 05 02 00 00 00 00 00")
GET_POLL = _apdu("FF 70 07 6B 0A A2 08 A0 06 A4 04 A0 02 89 00 00")
APPLY_SETTINGS = _apdu("FF 70 07 6B 08 A2 06 A1 04 A9 02 80 00 00")

# pollingSearchOrder bytes for "ISO 14443 Type A, then nothing".
TARGET_ORDER = [0x02, 0x00, 0x00, 0x00, 0x00]

PROTOCOL_NAMES = {
    0x00: "none",
    0x01: "ISO 15693",
    0x02: "ISO 14443 Type A",
    0x03: "ISO 14443 Type B",
    0x04: "iCLASS 15693",
    0x06: "FeliCa",
}


def _hex(data: list[int]) -> str:
    return " ".join(f"{b:02X}" for b in data)


def _check(result: int, what: str) -> None:
    if result != SCARD_S_SUCCESS:
        raise SystemExit(f"error: {what}: {SCardGetErrorMessage(result)}")


def _escape(card: int, apdu: list[int], what: str) -> list[int]:
    result, response = SCardControl(card, IOCTL_ESCAPE, apdu)
    _check(result, what)
    if response[-2:] != [0x90, 0x00]:
        raise SystemExit(f"error: {what}: reader answered {_hex(response)}")
    return response


def _polling_order(response: list[int]) -> list[int] | None:
    # A get answers BD 07 89 05 <5 bytes> 90 00; find the 89 05 tag-length pair.
    for i in range(len(response) - 1):
        if response[i] == 0x89 and response[i + 1] == 0x05:
            return response[i + 2 : i + 7]
    return None


def _describe(order: list[int] | None) -> str:
    if not order:
        return "unknown"
    live = [PROTOCOL_NAMES.get(b, f"0x{b:02X}") for b in order if b != 0x00]
    return ", ".join(live) if live else "none"


def _find_reader(context: int, match: str) -> str | None:
    result, readers = SCardListReaders(context, [])
    if result != SCARD_S_SUCCESS:
        return None
    return next((r for r in readers if match.lower() in r.lower()), None)


def _read_order(match: str) -> tuple[str | None, list[int] | None]:
    """Best-effort read of the polling order over a fresh direct connection.

    Returns (reader name or None, 5-byte order or None). Any transient failure
    (reader still resetting after applySettings, PC/SC busy) yields a None order
    rather than raising, so the caller can retry.
    """
    result, context = SCardEstablishContext(SCARD_SCOPE_USER)
    if result != SCARD_S_SUCCESS:
        return None, None
    try:
        reader = _find_reader(context, match)
        if reader is None:
            return None, None
        result, card, _ = SCardConnect(
            context, reader, SCARD_SHARE_DIRECT, SCARD_PROTOCOL_UNDEFINED
        )
        if result != SCARD_S_SUCCESS:
            return reader, None
        try:
            result, response = SCardControl(card, IOCTL_ESCAPE, GET_POLL)
            if result != SCARD_S_SUCCESS or list(response[-2:]) != [0x90, 0x00]:
                return reader, None
            return reader, _polling_order(response)
        finally:
            SCardDisconnect(card, SCARD_LEAVE_CARD)
    finally:
        SCardReleaseContext(context)


def _read_order_retry(match: str, attempts: int, delay: float = 1.0) -> tuple[str | None, list[int] | None]:
    reader = None
    for attempt in range(attempts):
        reader, order = _read_order(match)
        if order is not None:
            return reader, order
        if attempt + 1 < attempts:
            time.sleep(delay)
    return reader, None


def _apply(match: str) -> None:
    """Set pollingSearchOrder to Type A only and apply it. Resets the reader."""
    result, context = SCardEstablishContext(SCARD_SCOPE_USER)
    _check(result, "establish PC/SC context")
    try:
        reader = _find_reader(context, match)
        if reader is None:
            raise SystemExit(f"error: no PC/SC reader whose name contains {match!r}")
        result, card, _ = SCardConnect(
            context, reader, SCARD_SHARE_DIRECT, SCARD_PROTOCOL_UNDEFINED
        )
        _check(result, "connect in direct mode (is the till stopped?)")
        try:
            _escape(card, SET_POLL_14443A_ONLY, "set polling order to Type A only")
            _escape(card, APPLY_SETTINGS, "apply settings")
        finally:
            SCardDisconnect(card, SCARD_LEAVE_CARD)
    finally:
        SCardReleaseContext(context)


def main() -> None:
    match = sys.argv[1] if len(sys.argv) > 1 else READER_DEFAULT_MATCH

    # The reader may not be enumerated yet at boot; wait for it and read the order.
    reader, before = _read_order_retry(match, attempts=15)
    if reader is None:
        raise SystemExit(f"error: no PC/SC reader whose name contains {match!r} appeared")
    print(f"reader: {reader}")
    if before is None:
        raise SystemExit(
            "error: could not read the polling order "
            "(is the till stopped and CCID escape enabled in libccid_Info.plist?)"
        )
    print(f"before: polls {_describe(before)}")
    if before == TARGET_ORDER:
        print("already ISO 14443 Type A only; nothing to do")
        return

    _apply(match)
    # applySettings resets the reader; wait for it to re-appear, then confirm.
    _, after = _read_order_retry(match, attempts=20)
    print(f"after:  polls {_describe(after)}")
    if after != TARGET_ORDER:
        raise SystemExit(f"error: setting did not take; reader reports {_hex(after or [])}")
    print("done: the reader now polls only ISO 14443 Type A")


if __name__ == "__main__":
    main()
