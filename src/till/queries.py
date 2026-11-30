"""Read-only questions the UI and the readers ask the local database.

Every function takes an open connection, so several can share one consistent
`Database.read()` snapshot. Nothing here returns a PIN hash.
"""

import json
import sqlite3
from dataclasses import dataclass
from typing import Any

from till.eventlog import ENVELOPE_COLUMNS, envelope
from till.meta import read_state

_ACCOUNT_COLUMNS = "account_id, name, shown_name, active, balance_cents, has_pin"


@dataclass(frozen=True)
class Account:
    account_id: str
    name: str | None  # None: a missing account (2.4), shown as "Unknown account"
    shown_name: str | None  # name, or name#2, name#3, ... on a username clash
    active: bool
    balance_cents: int
    has_pin: bool


def _account(row: sqlite3.Row) -> Account:
    return Account(
        account_id=row["account_id"],
        name=row["name"],
        shown_name=row["shown_name"],
        active=bool(row["active"]),
        balance_cents=row["balance_cents"],
        has_pin=bool(row["has_pin"]),
    )


def get_account(conn: sqlite3.Connection, account_id: str) -> Account | None:
    row = conn.execute(
        f"SELECT {_ACCOUNT_COLUMNS} FROM accounts_shown WHERE account_id = ?", (account_id,)
    ).fetchone()
    return _account(row) if row else None


def find_card_account(conn: sqlite3.Connection, card_id: str, card_type: str) -> Account | None:
    """The account a member card opens (spec 4.4): none for an unknown or removed card.

    The id must be read from the carrier it was enrolled on: an id enrolled as one
    `card_type` is never honoured from another. A SwissPass MediumID is public, so
    without this a DESFire carrying that id would open the member's account.
    """
    row = conn.execute(
        "SELECT account_id FROM cards WHERE card_id = ? AND card_type = ? AND removed = 0",
        (card_id, card_type),
    ).fetchone()
    return get_account(conn, row["account_id"]) if row else None


def card_is_active(conn: sqlite3.Connection, card_id: str, card_type: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM cards WHERE card_id = ? AND card_type = ? AND removed = 0",
        (card_id, card_type),
    ).fetchone()
    return row is not None


def find_card_fido(conn: sqlite3.Connection, card_id: str) -> tuple[str, str] | None:
    """An active FIDO key's stored (credential_id, public_key), both base64url.

    None when the card is unknown, removed, or a DESFire card (no key material).
    """
    row = conn.execute(
        "SELECT fido_credential_id, fido_public_key FROM cards "
        "WHERE card_id = ? AND removed = 0 AND fido_credential_id IS NOT NULL",
        (card_id,),
    ).fetchone()
    return (row["fido_credential_id"], row["fido_public_key"]) if row else None


def find_account_by_shown_name(conn: sqlite3.Connection, shown_name: str) -> Account | None:
    """Look an account up by the name it is shown under, active or not.

    A hit for a plain username also means "this username is taken", because one
    holder always keeps the plain name.
    """
    row = conn.execute(
        f"SELECT {_ACCOUNT_COLUMNS} FROM accounts_shown WHERE shown_name = ?", (shown_name,)
    ).fetchone()
    return _account(row) if row else None


def search_accounts(conn: sqlite3.Connection, device_id: str, query: str) -> list[Account]:
    """Active accounts whose shown name contains `query`, for the picker.

    Accounts used most recently on this till come first, the rest by name.
    """
    rows = conn.execute(
        f"SELECT {_ACCOUNT_COLUMNS} FROM accounts_shown LEFT JOIN ("
        "  SELECT account_id AS used_id, max(device_seq) AS last_used FROM events"
        "  WHERE device_id = ? AND account_id IS NOT NULL GROUP BY account_id"
        ") ON used_id = account_id "
        "WHERE active AND shown_name IS NOT NULL AND instr(shown_name, ?) > 0 "
        "ORDER BY last_used IS NULL, last_used DESC, shown_name",
        (device_id, query.strip().lower()),
    )
    return [_account(row) for row in rows]


def account_events(conn: sqlite3.Connection, account_id: str, limit: int = 20) -> list[dict]:
    """The account's newest events, newest first, for Account and History."""
    rows = conn.execute(
        f"SELECT {ENVELOPE_COLUMNS}, id IN (SELECT target_id FROM voided) AS voided "
        "FROM events WHERE account_id = ? ORDER BY created_at DESC, id DESC LIMIT ?",
        (account_id, limit),
    )
    return [ui_event(envelope(row), bool(row["voided"])) for row in rows]


def recent_cash_sales(conn: sqlite3.Connection, device_id: str, limit: int = 20) -> list[dict]:
    """The newest cash sales made on this till, newest first, for Recent."""
    rows = conn.execute(
        f"SELECT {ENVELOPE_COLUMNS}, id IN (SELECT target_id FROM voided) AS voided "
        "FROM events WHERE device_id = ? AND type = 'sale' AND account_id IS NULL "
        "ORDER BY device_seq DESC LIMIT ?",
        (device_id, limit),
    )
    return [ui_event(envelope(row), bool(row["voided"])) for row in rows]


def ui_event(event: dict[str, Any], voided: bool = False) -> dict[str, Any]:
    """An envelope as the UI gets it: with a `voided` flag and without any PIN hash."""
    if event["type"] == "pin_set":
        has_pin = event["payload"].get("pin_hash") is not None
        event = {**event, "payload": {"has_pin": has_pin}}
    return {**event, "voided": voided}


def products_for_sale(conn: sqlite3.Connection) -> list[dict]:
    """Active products sold at this till's location, ordered by category, sort, name."""
    location_id = read_state(conn).location_id
    rows = conn.execute(
        "SELECT id, name, price_cents, category, sort, ("
        "  SELECT json_group_array(barcode) FROM ("
        "    SELECT barcode FROM product_barcodes WHERE product_id = products.id ORDER BY barcode)"
        ") AS barcodes "
        "FROM products WHERE active AND ("
        "  NOT EXISTS (SELECT 1 FROM product_locations WHERE product_id = products.id)"
        "  OR EXISTS (SELECT 1 FROM product_locations"
        "             WHERE product_id = products.id AND location_id = ?)"
        ") ORDER BY category, sort, name, id",
        (location_id,),
    )
    return [{**dict(row), "barcodes": json.loads(row["barcodes"])} for row in rows]


def find_barcode(conn: sqlite3.Connection, code: str) -> str | None:
    """The id of the catalogue product with this barcode, by the rules of spec 4.3.

    UPC-A and EAN-13 are the same code with and without a leading zero, and
    scanners differ in which one they send: a 12-digit miss is retried with a
    leading `0`, a 13-digit miss that starts with `0` without it.
    """
    candidates = [code]
    if code.isascii() and code.isdigit():
        if len(code) == 12:
            candidates.append("0" + code)
        elif len(code) == 13 and code.startswith("0"):
            candidates.append(code[1:])
    for candidate in candidates:
        row = conn.execute(
            "SELECT product_id FROM product_barcodes WHERE barcode = ?", (candidate,)
        ).fetchone()
        if row:
            return row["product_id"]
    return None


def settings(conn: sqlite3.Connection) -> dict[str, Any]:
    """The snapshot's settings: `topup_presets_cents` and `bank` (None when off)."""
    stored = {row["key"]: json.loads(row["value"]) for row in conn.execute("SELECT * FROM settings")}
    return {"topup_presets_cents": [], "bank": None, **stored}


def pending_count(conn: sqlite3.Connection, device_id: str) -> int:
    """How many of this till's events the server has not acknowledged yet."""
    (count,) = conn.execute(
        "SELECT count(*) FROM events WHERE device_id = ? AND device_seq > ?",
        (device_id, read_state(conn).acked_device_seq),
    ).fetchone()
    return count
