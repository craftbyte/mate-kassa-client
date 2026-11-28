"""Keyboard-mode (HID) devices read through evdev (spec 4.2 and 4.3). Linux only."""

from collections.abc import AsyncIterator, Callable
from contextlib import suppress
from typing import Any

from till.readers import Source
from till.readers.device import DeviceReader
from till.readers.keymap import EV_KEY, KeyDecoder

# Opens a path and returns an `evdev.InputDevice`, or something shaped like one.
OpenInput = Callable[[str], Any]


class EvdevDevice:
    """One opened input device, grabbed so its keystrokes never reach the browser."""

    def __init__(self, input_device: Any, terminator: str) -> None:
        self._input = input_device
        self._terminator = terminator
        try:
            input_device.grab()
        except OSError:
            self.close()
            raise

    async def strings(self) -> AsyncIterator[str]:
        decoder = KeyDecoder(self._terminator)  # per open: an unplug drops a half-read string
        async for event in self._input.async_read_loop():
            if event.type == EV_KEY:
                text = decoder.feed(event.code, event.value)
                if text is not None:
                    yield text

    def close(self) -> None:
        with suppress(OSError):  # the device may be gone already
            self._input.close()


def evdev_reader(source: Source, path: str, terminator: str, open_input: OpenInput) -> DeviceReader:
    return DeviceReader(source, lambda: EvdevDevice(open_input(path), terminator))


def open_input() -> OpenInput:
    """The real opener. Importing evdev here keeps every other module portable."""
    import evdev

    return evdev.InputDevice
