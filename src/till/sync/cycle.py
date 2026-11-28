"""One sync cycle (spec 3.2): device check, push, pull, snapshot.

Blocking: the worker runs `Syncer.cycle` on its own thread. Nothing here
logs or reports an event's content, so no PIN hash can leak.
"""

import logging
import sqlite3
import threading
import time
from collections.abc import Callable
from datetime import datetime

from till import syncstore
from till.clock import Clock
from till.config import Config
from till.db import Database
from till.events import InvalidEvent, timestamp
from till.sync.client import ServerClient, SyncError

CLOCK_WARNING_SECONDS = 120  # spec 3.4
_STOPS_PUSHING = ("seq_reused", "invalid_event")  # spec 2.5

log = logging.getLogger(__name__)


class _Cancelled(Exception):
    """The till is shutting down; the cycle ends without a result."""


class Syncer:
    def __init__(
        self,
        config: Config,
        db: Database,
        client: ServerClient,
        clock: Clock = time.time,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._config = config
        self._db = db
        self._client = client
        self._clock = clock
        self._monotonic = monotonic
        self._cancelled = threading.Event()
        self._device_checked_at: float | None = None
        self._last_device_seq = 0  # as the last device check reported it
        self._push_error: str | None = None  # set: the server refused our events
        self._succeeded_at: float | None = None
        self._reported: str | None = None  # the last error written to the log
        self.clock_diff_seconds: float | None = None  # till minus server

    @property
    def online(self) -> bool:
        """The last full cycle succeeded less than a minute ago (spec 3.2)."""
        if self._succeeded_at is None:
            return False
        return self._monotonic() - self._succeeded_at < self._config.sync.online_within_seconds

    def cancel(self) -> None:
        """Make a running cycle end before its next request. Safe from any thread."""
        self._cancelled.set()

    def cycle(self) -> bool:
        """Run one cycle and keep its result for Diagnostics.

        True when the server answered every step. A push the server refuses
        (2.5) does not by itself make the cycle fail: the till still pulls and
        counts as online, and the refusal stays as the last error until a push
        works. After `seq_reused` the pull fails as well, see `_pull`.
        """
        try:
            self._run()
        except _Cancelled:
            return False
        except SyncError as exc:
            failure = str(exc)
        except InvalidEvent as exc:
            failure = f"invalid_event from the server: {exc}"
        except Exception as exc:
            log.exception("sync cycle failed unexpectedly")
            failure = f"internal: {type(exc).__name__}"
        else:
            failure = None
            self._succeeded_at = self._monotonic()

        error = failure or self._push_error
        if error is not None and self._config.token:
            error = error.replace(self._config.token, "***")
        if error != self._reported:
            self._reported = error
            if error is None:
                log.info("sync works again")
            else:
                log.warning("sync: %s", error)
        syncstore.record_sync_result(self._db, timestamp(self._clock()), error)
        return failure is None

    def _run(self) -> None:
        state = syncstore.state(self._db)
        if not state.setup_complete or self._device_check_due():
            self._check_device()
        if state.setup_complete:  # before that there is nothing to push
            self._push()
        self._pull(state.pull_cursor)
        self._refresh_snapshot(state.snapshot_version)
        if not state.setup_complete:
            # The device check came before the pull, so every event the server
            # held for this device_id is here now and numbering can go on (3.3).
            syncstore.complete_setup(self._db, self._last_device_seq)
            log.info("first sync finished; device_seq continues after %d", self._last_device_seq)

    def _device_check_due(self) -> bool:
        if self._device_checked_at is None:
            return True
        age = self._monotonic() - self._device_checked_at
        return age >= self._config.sync.device_check_seconds

    def _check_device(self) -> None:
        self._continue()
        me = self._client.device_me()
        if me["device_id"] != self._config.device_id:
            raise SyncError("wrong_device", "the token belongs to another device_id")
        syncstore.store_device_info(self._db, me["device_no"], me["location_id"], me["location_name"])
        server_time = datetime.fromisoformat(me["server_time"]).timestamp()
        self.clock_diff_seconds = round(self._clock() - server_time, 3)
        if abs(self.clock_diff_seconds) > CLOCK_WARNING_SECONDS:
            log.warning("the till clock differs from the server by %.0f s", self.clock_diff_seconds)
        self._last_device_seq = me["last_device_seq"]
        self._device_checked_at = self._monotonic()
        # A refused push is tried again with every device check, so a fix on
        # the server needs no restart of the till.
        self._push_error = None

    def _push(self) -> None:
        """Send the events pending now, 500 at a time, until none of them remain.

        Events written while this runs wait for the next cycle, which they have
        already asked for. Otherwise a busy till on a slow link would push for
        ever, never pull and wrongly count as offline.
        """
        last = syncstore.state(self._db).next_device_seq - 1
        resent = False
        while self._push_error is None:
            batch = syncstore.pending_events(self._db, self._config.device_id)
            if not batch or batch[0]["device_seq"] > last:
                return
            self._continue()
            try:
                acked = self._client.push(batch)
            except SyncError as exc:
                if exc.code == "seq_gap" and exc.expected is not None and not resent:
                    syncstore.set_acked(self._db, exc.expected - 1)
                    resent = True
                elif exc.code in _STOPS_PUSHING:
                    self._push_error = f"push stopped: {exc}"
                else:
                    raise
                continue
            if acked < batch[0]["device_seq"]:  # would send the same batch for ever
                raise SyncError("bad_response", "the server took a push without acknowledging it")
            syncstore.set_acked(self._db, acked)
            resent = False

    def _pull(self, cursor: int) -> None:
        """Fetch what is new on the server, each page in one transaction."""
        while True:
            self._continue()
            page = self._client.pull(cursor)
            if page["events"]:
                try:
                    cursor = syncstore.apply_pulled_page(self._db, page["events"])
                except sqlite3.IntegrityError:
                    # The one constraint a pulled event can break is
                    # UNIQUE(device_id, device_seq): two events share a number.
                    raise SyncError(
                        "seq_clash",
                        "the server holds another event under a device_seq this till has used; "
                        "another till has been running with this device_id",
                    ) from None
            if not (page["has_more"] and page["events"]):
                return

    def _refresh_snapshot(self, known_version: int | None) -> None:
        self._continue()
        snapshot = self._client.snapshot(known_version)
        if snapshot is not None:
            syncstore.replace_snapshot(self._db, snapshot)

    def _continue(self) -> None:
        if self._cancelled.is_set():
            raise _Cancelled
