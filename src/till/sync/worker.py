"""The background task that runs sync cycles, and the rule for when (spec 3.2).

The task lives on the event loop but only waits there. Each cycle, with its
HTTP requests and database work, runs on a worker thread, so a slow or dead
server never delays the UI.
"""

import asyncio
import logging
import time
from contextlib import suppress

import httpx

from till import syncstore
from till.clock import Clock
from till.config import Config, SyncConfig
from till.db import Database
from till.sync.client import ServerClient
from till.sync.cycle import Syncer
from till.sync.interface import OnChange, SyncStatus

log = logging.getLogger(__name__)


class Schedule:
    """When the next cycle runs. Times are seconds on any steady clock.

    At start; every 15 seconds after a success; after failures with a wait
    that doubles from 5 to 60 seconds; and one second after a request. While
    the server is failing a request cannot bring the next try closer than the
    shortest backoff, so a busy till does not hammer a struggling server.
    """

    def __init__(self, config: SyncConfig) -> None:
        self._config = config
        self._failures = 0
        self._running = False
        self._requested = False  # asked for while a cycle was running
        self._not_before = 0.0
        self.next_at = 0.0  # at once

    def started(self) -> None:
        self._running = True

    def finished(self, ok: bool, now: float) -> None:
        config = self._config
        self._running = False
        self._failures = 0 if ok else self._failures + 1
        if ok:
            wait = config.interval_seconds
            self._not_before = now
        else:
            wait = min(
                config.backoff_min_seconds * 2 ** (self._failures - 1), config.backoff_max_seconds
            )
            self._not_before = now + config.backoff_min_seconds
        self.next_at = now + wait
        if self._requested:
            self._requested = False
            self.request(now)

    def request(self, now: float) -> None:
        if self._running:
            # The running cycle may be past its push already: run one more.
            self._requested = True
            return
        wanted = max(now + self._config.after_event_seconds, self._not_before)
        self.next_at = min(self.next_at, wanted)


class HttpSync:
    """The sync worker that talks to the server. Tests pass a transport and a clock."""

    def __init__(
        self,
        config: Config,
        db: Database,
        *,
        transport: httpx.BaseTransport | None = None,
        clock: Clock = time.time,
    ) -> None:
        self._db = db
        self._client = ServerClient(
            config.server_url, config.token, config.sync.request_timeout_seconds, transport
        )
        self._syncer = Syncer(config, db, self._client, clock)
        self._schedule = Schedule(config.sync)
        self._on_change: OnChange = lambda: None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._wake = asyncio.Event()
        self._stopping = False
        self._task: asyncio.Task[None] | None = None

    async def start(self, on_change: OnChange) -> None:
        self._on_change = on_change
        self._loop = asyncio.get_running_loop()
        self._task = asyncio.create_task(self._run(), name="sync")

    async def stop(self) -> None:
        """End the loop. A request in flight is waited for, at most its timeout."""
        self._stopping = True
        self._syncer.cancel()
        self._wake.set()
        if self._task is not None:
            await self._task
        self._loop = None
        self._client.close()

    def request_cycle(self) -> None:
        loop = self._loop
        if loop is not None:
            with suppress(RuntimeError):  # the loop closed under us: shutting down
                loop.call_soon_threadsafe(self._on_request)

    def status(self) -> SyncStatus:
        state = syncstore.state(self._db)
        return SyncStatus(
            online=self._syncer.online,
            setup_complete=state.setup_complete,
            last_sync_at=state.last_sync_at,
            last_error=state.last_sync_error,
            clock_diff_seconds=self._syncer.clock_diff_seconds,
        )

    def _on_request(self) -> None:
        self._schedule.request(asyncio.get_running_loop().time())
        self._wake.set()

    async def _run(self) -> None:
        loop = asyncio.get_running_loop()
        while not self._stopping:
            self._schedule.started()
            ok = await asyncio.to_thread(self._cycle)
            self._schedule.finished(ok, loop.time())
            while not self._stopping and (delay := self._schedule.next_at - loop.time()) > 0:
                self._wake.clear()
                with suppress(TimeoutError):
                    await asyncio.wait_for(self._wake.wait(), delay)

    def _cycle(self) -> bool:
        """One cycle on the worker thread; tells the UI afterwards. Never raises."""
        try:
            ok = self._syncer.cycle()
            self._on_change()
        except Exception:
            log.exception("sync cycle crashed")
            return False
        return ok
