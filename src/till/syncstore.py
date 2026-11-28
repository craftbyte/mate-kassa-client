"""Storage for the sync worker (spec 3.2 and 3.3).

The worker (till/sync/) talks to the server; these functions are everything it
needs from the local database. Each one is a single transaction.
"""

import json
from typing import Any

from till.db import Database
from till.eventlog import ENVELOPE_COLUMNS, envelope, insert_event
from till.events import validate_event
from till.meta import TillState, read_state, set_meta
from till.projections import apply_events

PUSH_BATCH = 500


def state(db: Database) -> TillState:
    """Cursor, acknowledged device_seq, snapshot version, device info, setup flag."""
    with db.read() as conn:
        return read_state(conn)


def store_device_info(
    db: Database, device_no: int, location_id: str | None, location_name: str | None
) -> None:
    """Keep what `GET /v1/device/me` said about this till."""
    with db.write() as conn:
        set_meta(conn, device_no=device_no, location_id=location_id, location_name=location_name)


def pending_events(db: Database, device_id: str, limit: int = PUSH_BATCH) -> list[dict[str, Any]]:
    """The till's own unacknowledged events in device_seq order, ready to push."""
    with db.read() as conn:
        rows = conn.execute(
            f"SELECT {ENVELOPE_COLUMNS} FROM events WHERE device_id = ? AND device_seq > ? "
            "ORDER BY device_seq LIMIT ?",
            (device_id, read_state(conn).acked_device_seq, limit),
        )
        return [envelope(row) for row in rows]


def set_acked(db: Database, device_seq: int) -> None:
    """The server holds this till's events up to `device_seq`.

    After a 200 pass the response's `last_device_seq`; after `seq_gap` pass
    `expected - 1`, so the next push resends from `expected`.
    """
    with db.write() as conn:
        set_meta(conn, acked_device_seq=device_seq)


def apply_pulled_page(db: Database, events: list[dict[str, Any]]) -> int:
    """Store one page of `GET /v1/events` and return the new pull cursor.

    New ids are inserted and projected; a known id (one of this till's own
    events coming back) only gets its `server_seq`. The cursor moves in the
    same transaction. An event that fails validation raises `InvalidEvent`
    and nothing of the page is stored.
    """
    with db.write() as conn:
        cursor = read_state(conn).pull_cursor
        new = []
        pin_changed = False
        for pulled in events:
            raw = dict(pulled)
            server_seq = raw.pop("server_seq")
            event = validate_event(raw)
            known = conn.execute(
                "UPDATE events SET server_seq = ? WHERE id = ?", (server_seq, event.id)
            ).rowcount
            if not known:
                insert_event(conn, event, server_seq)
                new.append(event)
                pin_changed |= event.type == "pin_set"
            cursor = max(cursor, server_seq)
        apply_events(conn, new)
        set_meta(conn, pull_cursor=cursor)
    if pin_changed:
        db.checkpoint()  # a scrubbed PIN hash must not linger in the WAL
    return cursor


def replace_snapshot(db: Database, snapshot: dict[str, Any]) -> None:
    """Replace the catalogue and settings as a whole with a `GET /v1/snapshot` body."""
    with db.write() as conn:
        for table in ("locations", "products", "product_barcodes", "product_locations", "settings"):
            conn.execute(f"DELETE FROM {table}")
        conn.executemany(
            "INSERT INTO locations (id, name) VALUES (:id, :name)", snapshot["locations"]
        )
        for product in snapshot["products"]:
            conn.execute(
                "INSERT INTO products (id, name, price_cents, category, sort, active) "
                "VALUES (:id, :name, :price_cents, :category, :sort, :active)",
                product,
            )
            conn.executemany(
                "INSERT INTO product_barcodes (barcode, product_id) VALUES (?, ?)",
                [(barcode, product["id"]) for barcode in product["barcodes"]],
            )
            conn.executemany(
                "INSERT INTO product_locations (product_id, location_id) VALUES (?, ?)",
                [(product["id"], location_id) for location_id in product["location_ids"]],
            )
        for key in ("topup_presets_cents", "bank"):
            conn.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?)",
                (key, json.dumps(snapshot[key], ensure_ascii=False)),
            )
        set_meta(conn, snapshot_version=snapshot["version"])


def complete_setup(db: Database, last_device_seq: int) -> None:
    """Open the till for local actions; call after the first full pull and snapshot.

    `last_device_seq` is what `GET /v1/device/me` reported before that pull.
    Above 0 it means this till replaces a lost one (spec 3.3): its earlier
    events came back in the pull, and numbering continues after them. Calling
    this again later changes nothing.
    """
    with db.write() as conn:
        if read_state(conn).setup_complete:
            return
        set_meta(
            conn,
            next_device_seq=last_device_seq + 1,
            acked_device_seq=last_device_seq,
            setup_complete=True,
        )


def record_sync_result(db: Database, at: str, error: str | None) -> None:
    """Keep the outcome of a cycle for Diagnostics: `at` is a contract timestamp.

    `error` must not contain the device token.
    """
    with db.write() as conn:
        if error is None:
            set_meta(conn, last_sync_at=at, last_sync_error=None)
        else:
            set_meta(conn, last_sync_error=error)
