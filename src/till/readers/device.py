"""The loop shared by the hardware backends: open, read, and reopen after an unplug.

A backend supplies `open_device`. It raises `OSError` while the device is
missing, and the device's `strings()` raises `OSError` when it disappears.
Nothing that was read is logged, only how long it was (spec 4.3).
"""

import asyncio
import logging
from collections.abc import AsyncIterator, Callable
from contextlib import suppress
from typing import Protocol

from till.readers import OnScan, OnState, ReaderState, Source

log = logging.getLogger(__name__)

RETRY_SECONDS = 2.0
MIN_LENGTH = 2  # shorter reads are noise: a stray Enter, a bounced key


class Device(Protocol):
    def strings(self) -> AsyncIterator[str]:
        """Complete strings, terminator removed, for as long as the device is there."""

    def close(self) -> None:
        """Release the device. Must not raise."""


OpenDevice = Callable[[], Device]


class DeviceReader:
    """A reader on one hardware device that survives the device coming and going."""

    def __init__(
        self, source: Source, open_device: OpenDevice, retry_seconds: float = RETRY_SECONDS
    ) -> None:
        self.source: Source = source
        self._open_device = open_device
        self._retry_seconds = retry_seconds
        self._state: ReaderState = "offline"
        self._on_state: OnState | None = None
        self._task: asyncio.Task[None] | None = None

    @property
    def state(self) -> ReaderState:
        return self._state

    async def start(self, on_scan: OnScan, on_state: OnState) -> None:
        self._on_state = on_state
        self._task = asyncio.create_task(self._run(on_scan), name=f"reader-{self.source}")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    async def _run(self, on_scan: OnScan) -> None:
        while True:
            try:
                device = self._open_device()
            except OSError as exc:
                self._set_state("offline", exc)
            else:
                self._set_state("ok")
                try:
                    async for text in device.strings():
                        await self._deliver(text, on_scan)
                except OSError as exc:  # unplugged
                    self._set_state("offline", exc)
                finally:
                    device.close()
            await asyncio.sleep(self._retry_seconds)

    async def _deliver(self, text: str, on_scan: OnScan) -> None:
        log.debug("%s: read of %d characters", self.source, len(text))
        if len(text) < MIN_LENGTH:
            return
        try:
            await on_scan(text)
        except Exception as exc:
            # Only the kind of error: its message could quote what was read.
            log.error("%s: could not handle a read (%s)", self.source, type(exc).__name__)

    def _set_state(self, state: ReaderState, error: OSError | None = None) -> None:
        if state == self._state:
            return
        self._state = state
        if error is None:
            log.info("%s: connected", self.source)
        else:
            log.warning(
                "%s: offline (%s), retrying every %g s",
                self.source, error.strerror or type(error).__name__, self._retry_seconds,
            )
        if self._on_state is not None:
            self._on_state()
