"""Decoding of keyboard-mode devices: Linux key codes to characters, US layout.

Pure code with no evdev import, so it is tested on every platform. The numbers
are the kernel's `KEY_*` codes from input-event-codes.h, which never change.
"""

EV_KEY = 1  # the event type of key presses and releases
KEY_DOWN = 1  # event value; 0 is a release, 2 an auto-repeat

_SHIFT_KEYS = {42, 54}  # KEY_LEFTSHIFT, KEY_RIGHTSHIFT

# Key codes that end a read, by the name used in the config file.
TERMINATOR_KEYS: dict[str, frozenset[int]] = {
    "enter": frozenset({28, 96}),  # KEY_ENTER, KEY_KPENTER
    "tab": frozenset({15}),
}


def _rows(*rows: tuple[int, str, str]) -> dict[int, tuple[str, str]]:
    """Runs of consecutive key codes: (first code, plain characters, shifted characters)."""
    return {
        first + offset: pair
        for first, plain, shifted in rows
        for offset, pair in enumerate(zip(plain, shifted, strict=True))
    }


# key code -> (plain, shifted)
US_LAYOUT: dict[int, tuple[str, str]] = _rows(
    (2, "1234567890-=", "!@#$%^&*()_+"),
    (16, "qwertyuiop[]", "QWERTYUIOP{}"),
    (30, "asdfghjkl;'`", 'ASDFGHJKL:"~'),
    (43, "\\zxcvbnm,./", "|ZXCVBNM<>?"),
    (57, " ", " "),
    # The keypad, as with Num Lock on: some scanners type digits there.
    (71, "789-456+1230.", "789-456+1230."),
    (55, "*", "*"),
    (98, "/", "/"),
)


class KeyDecoder:
    """Collects key events into strings. One instance per opened device."""

    def __init__(self, terminator: str = "enter") -> None:
        self._terminator_keys = TERMINATOR_KEYS[terminator]
        self._shifts_down: set[int] = set()
        self._chars: list[str] = []

    def feed(self, code: int, value: int) -> str | None:
        """Take one key event; return the collected string when it is the terminator.

        Short strings are returned too: dropping them is the reader's job.
        Keys outside the layout (Ctrl, arrows, ...) are skipped.
        """
        if code in _SHIFT_KEYS:
            if value == KEY_DOWN:
                self._shifts_down.add(code)
            elif value == 0:
                self._shifts_down.discard(code)
            return None
        if value != KEY_DOWN:
            return None
        if code in self._terminator_keys:
            text = "".join(self._chars)
            self._chars.clear()
            return text
        if code in US_LAYOUT:
            self._chars.append(US_LAYOUT[code][bool(self._shifts_down)])
        return None
