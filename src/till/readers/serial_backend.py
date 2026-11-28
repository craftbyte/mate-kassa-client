"""A scanner on a serial port (USB CDC), read line by line. Optional (spec 4.2)."""

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import suppress
from typing import Any

from till.readers import Source
from till.readers.device import DeviceReader

# What ends a line, by the name used in the config file. CR LF gives one line
# and one empty string, which the reader drops as a short read.
TERMINATOR_BYTES: dict[str, bytes] = {"enter": b"\r\n", "tab": b"\t"}

READ_TIMEOUT_SECONDS = 0.5  # how long a read blocks its worker thread at most

# Opens a path and returns a `serial.Serial` with a read timeout, or something shaped like one.
OpenPort = Callable[[str], Any]


class LineSplitter:
    """Collects bytes into strings, cut at any of the terminator bytes."""

    def __init__(self, terminator: str = "enter") -> None:
        self._terminators = TERMINATOR_BYTES[terminator]
        self._buffer = bytearray()

    def feed(self, data: bytes) -> list[str]:
        lines = []
        for byte in data:
            if byte in self._terminators:
                lines.append(self._buffer.decode("utf-8", errors="replace"))
                self._buffer.clear()
            else:
                self._buffer.append(byte)
        return lines


class SerialDevice:
    def __init__(self, port: Any, terminator: str) -> None:
        self._port = port
        self._terminator = terminator

    async def strings(self) -> AsyncIterator[str]:
        splitter = LineSplitter(self._terminator)
        while True:
            # Blocks until a byte arrives or the timeout passes; raises OSError on unplug.
            data = await asyncio.to_thread(lambda: self._port.read(self._port.in_waiting or 1))
            for line in splitter.feed(data):
                yield line

    def close(self) -> None:
        with suppress(OSError):
            self._port.close()


def serial_reader(source: Source, path: str, terminator: str, open_port: OpenPort) -> DeviceReader:
    return DeviceReader(source, lambda: SerialDevice(open_port(path), terminator))


def open_port() -> OpenPort:
    """The real opener. Importing pyserial here keeps every other module portable."""
    import serial

    return lambda path: serial.Serial(path, timeout=READ_TIMEOUT_SECONDS)
