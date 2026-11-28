"""Reading and writing rows of the `events` table."""

import json
import sqlite3
from typing import Any

from till.events import Event

ENVELOPE_COLUMNS = (
    "id, device_id, device_seq, location_id, created_at, type, account_id, amount, payload"
)


def insert_event(conn: sqlite3.Connection, event: Event, server_seq: int | None = None) -> None:
    conn.execute(
        f"INSERT INTO events ({ENVELOPE_COLUMNS}, server_seq) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            event.id,
            event.device_id,
            event.device_seq,
            event.location_id,
            event.created_at,
            event.type,
            event.account_id,
            event.amount,
            json.dumps(event.payload, ensure_ascii=False),
            server_seq,
        ),
    )


def envelope(row: sqlite3.Row) -> dict[str, Any]:
    """A stored row as the envelope of 2.2, without `server_seq`: what a push sends."""
    event = {key: row[key] for key in ENVELOPE_COLUMNS.split(", ")}
    event["payload"] = json.loads(event["payload"])
    return event
