"""The `meta` table: the till's own bookkeeping, one small JSON value per key."""

import json
import sqlite3
from dataclasses import dataclass, fields
from typing import Any


@dataclass(frozen=True)
class TillState:
    """Everything in `meta`. A fresh database has only the defaults."""

    next_device_seq: int = 1
    acked_device_seq: int = 0  # the server holds this till's events up to here
    pull_cursor: int = 0  # the highest server_seq pulled
    snapshot_version: int | None = None
    device_no: int | None = None
    location_id: str | None = None
    location_name: str | None = None
    setup_complete: bool = False  # one full pull and one snapshot are in (spec 3.3)
    last_sync_at: str | None = None  # end of the last successful cycle
    last_sync_error: str | None = None  # kept here because logs are lost on reboot


_KEYS = {f.name for f in fields(TillState)}


def read_state(conn: sqlite3.Connection) -> TillState:
    rows = conn.execute("SELECT key, value FROM meta")
    return TillState(**{row["key"]: json.loads(row["value"]) for row in rows})


def set_meta(conn: sqlite3.Connection, **values: Any) -> None:
    """Set some `TillState` fields. Must run inside `Database.write()`."""
    for key, value in values.items():
        if key not in _KEYS:
            raise KeyError(key)
        conn.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (key, json.dumps(value))
        )
