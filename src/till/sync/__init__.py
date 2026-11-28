"""The sync worker (spec 3.2): pushes, pulls and refreshes the snapshot in the background.

    interface.py   what the rest of the till uses: SyncWorker, SyncStatus, OnChange
    client.py      the HTTP calls of spec 2.5
    cycle.py       one sync cycle: device check, push, pull, snapshot
    worker.py      when cycles run, and the background task that runs them

Storage is `till.syncstore`.
"""

from till.config import Config
from till.db import Database
from till.sync.interface import OnChange, SyncStatus, SyncWorker
from till.sync.worker import HttpSync

__all__ = ["HttpSync", "OnChange", "SyncStatus", "SyncWorker", "build_sync_worker"]


def build_sync_worker(config: Config, db: Database) -> SyncWorker:
    """The worker `till run` uses."""
    return HttpSync(config, db)
