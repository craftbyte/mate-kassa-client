"""SQLite access: one file, WAL mode, synchronous=FULL (spec 3.1).

Every operation opens its own short-lived connection through `Database.read()`
or `Database.write()`. That is cheap in SQLite, safe across the worker threads
the API runs on, and leaves no shared state to lock.

`Database.write()` is the one write path. It takes the write lock up front
(`BEGIN IMMEDIATE`), so writers run strictly one after another and a local
action can read `next_device_seq`, write its event and update the projections
without anyone getting in between. With synchronous=FULL a commit that has
returned survives a power cut.
"""

import re
import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from importlib import resources
from pathlib import Path

BUSY_TIMEOUT_SECONDS = 30
_MIGRATION_NAME = re.compile(r"^(\d{4})_[a-z0-9_]+\.sql$")


class Database:
    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)

    def _connect(self) -> sqlite3.Connection:
        # isolation_level=None: no implicit transactions, we issue BEGIN ourselves.
        conn = sqlite3.connect(self.path, timeout=BUSY_TIMEOUT_SECONDS, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA synchronous = FULL")
        # Overwrite freed content with zeros, so a replaced PIN hash is gone for good.
        conn.execute("PRAGMA secure_delete = ON")
        return conn

    @contextmanager
    def read(self) -> Iterator[sqlite3.Connection]:
        """A read transaction: all queries inside see one consistent snapshot."""
        conn = self._connect()
        try:
            conn.execute("BEGIN")
            yield conn
        finally:
            conn.close()

    @contextmanager
    def write(self) -> Iterator[sqlite3.Connection]:
        """The write transaction: commits on success, rolls back on any exception."""
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        finally:
            conn.close()  # closing with an open transaction rolls it back

    def checkpoint(self) -> None:
        """Fold the WAL into the database file and empty it.

        Called after a PIN hash was replaced: until then the old hash would
        still sit in the WAL file.
        """
        conn = self._connect()
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            conn.close()

    def migrate(self) -> None:
        """Apply the numbered SQL migrations that this database has not seen yet."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = self._connect()
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations ("
                "version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at REAL NOT NULL)"
            )
            applied = {row[0] for row in conn.execute("SELECT version FROM schema_migrations")}
            for version, name, sql in _migrations():
                if version not in applied:
                    _apply_migration(conn, version, name, sql)
        finally:
            conn.close()


def _migrations() -> list[tuple[int, str, str]]:
    found = []
    for entry in resources.files("till.migrations").iterdir():
        match = _MIGRATION_NAME.match(entry.name)
        if match:
            found.append((int(match[1]), entry.name, entry.read_text(encoding="utf-8")))
    return sorted(found)


def _apply_migration(conn: sqlite3.Connection, version: int, name: str, sql: str) -> None:
    """Run one migration and record it, all or nothing."""
    # The record is inlined because executescript takes no parameters; the name
    # is safe to inline, it matched _MIGRATION_NAME.
    record = (
        "INSERT INTO schema_migrations (version, name, applied_at) "
        f"VALUES ({version}, '{name}', {time.time()});"
    )
    try:
        conn.executescript(f"BEGIN IMMEDIATE;\n{sql}\n{record}\nCOMMIT;")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
