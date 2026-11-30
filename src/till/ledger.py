"""Local actions: each one writes its event(s) and updates the projections.

Every action runs in one `Database.write()` transaction: it reads
`next_device_seq`, writes the event, bumps the counter and updates the
projections. It returns only after the commit, so "done" on the screen means
the event survives a power cut (spec 3.1).

The ledger decides what the till refuses (`Refused`). Who may act on an account
is decided before, by the API: see `till.sessions` and `till.pin`.
"""

import re
import sqlite3
from dataclasses import dataclass
from typing import Any, Literal

from till import queries
from till.clock import Clock
from till.config import UiConfig
from till.db import Database
from till.errors import Refused
from till.eventlog import insert_event
from till.events import CARD_NAME_MAX, USERNAME_PATTERN, Event, timestamp, uuid7, validate_payload
from till.meta import read_state, set_meta
from till.projections import apply_events
from till.reference import bank_reference

_USERNAME = re.compile(USERNAME_PATTERN)


@dataclass(frozen=True)
class Line:
    """One cart line. A catalogue product needs only its id and a quantity."""

    product_id: str | None  # None: a custom amount, which brings its name and price
    qty: int
    name: str | None = None
    unit_price_cents: int | None = None


@dataclass(frozen=True)
class Written:
    """What an action committed."""

    event: dict[str, Any]  # the envelope of 2.2; for a new account, its account_created
    balance_cents: int | None  # the account's balance after it; None for a cash sale


class Ledger:
    def __init__(self, db: Database, device_id: str, limits: UiConfig, clock: Clock) -> None:
        self._db = db
        self._device_id = device_id
        self._limits = limits
        self._clock = clock

    def sale(
        self,
        payment: Literal["balance", "cash"],
        account_id: str | None,
        lines: list[Line],
        total_cents: int,
    ) -> Written:
        """Sell the cart. `total_cents` is what the UI showed; a difference stops the sale."""
        if (payment == "balance") != (account_id is not None):
            raise Refused("invalid_request", "balance needs an account, cash has none", 422)
        with self._db.write() as conn:
            if account_id is not None:
                _require_account(conn, account_id)
            items = [_item(conn, line) for line in lines]
            total = sum(item["qty"] * item["unit_price_cents"] for item in items)
            if total != total_cents:
                raise Refused(
                    "total_mismatch", "prices changed since the cart was filled", total_cents=total
                )
            payload = {"payment": payment, "total_cents": total, "items": items}
            amount = -total if payment == "balance" else 0
            written = self._append(conn, "sale", account_id, amount, payload)
        return written

    def topup(self, account_id: str, method: Literal["cash", "bank"], amount_cents: int) -> Written:
        """Top up a balance. A bank top-up carries the reference of spec 2.6."""
        low, high = self._limits.topup_min_cents, self._limits.topup_max_cents
        if not low <= amount_cents <= high:
            raise Refused(
                "amount_out_of_range", "outside the top-up limits", 422, min_cents=low, max_cents=high
            )
        with self._db.write() as conn:
            _require_account(conn, account_id)
            payload: dict[str, Any] = {"method": method, "amount_cents": amount_cents}
            if method == "bank":
                if queries.settings(conn)["bank"] is None:
                    raise Refused("bank_disabled", "bank top-ups are off")
                state = read_state(conn)
                if state.device_no is None:
                    raise Refused("setting_up", "the till does not know its device number yet", 503)
                # The event's own device_seq: _append takes the same number below.
                payload["reference"] = bank_reference(state.device_no, state.next_device_seq)
            written = self._append(conn, "topup", account_id, amount_cents, payload)
        return written

    def void(
        self, target_id: str, authorised_account: str | None, reason: str | None = None
    ) -> Written:
        """Void a sale or top-up of the authorised account, or a recent cash sale of this till."""
        with self._db.write() as conn:
            target = conn.execute(
                "SELECT type, account_id FROM events WHERE id = ?", (target_id,)
            ).fetchone()
            if target is None:
                raise Refused("unknown_event", "no such event on this till", 404)
            account_id = target["account_id"]
            if account_id is not None and account_id != authorised_account:
                raise Refused("session_required", "no session for the account of that event", 401)
            recent_cash = {e["id"] for e in queries.recent_cash_sales(conn, self._device_id)}
            if target["type"] not in ("sale", "topup") or (
                account_id is None and target_id not in recent_cash
            ):
                raise Refused("not_voidable", "only sales and top-ups can be voided here")
            if conn.execute("SELECT 1 FROM voided WHERE target_id = ?", (target_id,)).fetchone():
                raise Refused("already_voided", "that event is voided already")
            payload = {"target_id": target_id} | ({"reason": reason} if reason else {})
            written = self._append(conn, "void", account_id, 0, payload)
        return written

    def create_account(self, account_id: str, name: str, pin_hash: str | None = None) -> Written:
        """Create an account; with a PIN hash, `account_created` and `pin_set` go in together.

        The caller makes the id (`events.uuid7()`), because the PIN hash is
        bound to it and hashing is too slow to do inside the write transaction.
        """
        with self._db.write() as conn:
            written = self._append(
                conn, "account_created", account_id, 0, {"name": _free_username(conn, name)}
            )
            if pin_hash is not None:
                self._append(conn, "pin_set", account_id, 0, {"pin_hash": pin_hash})
        return written

    def rename(self, account_id: str, name: str) -> Written:
        with self._db.write() as conn:
            _require_account(conn, account_id)
            written = self._append(
                conn, "account_updated", account_id, 0, {"name": _free_username(conn, name)}
            )
        return written

    def set_pin(self, account_id: str, pin_hash: str | None) -> Written:
        """Set or change the PIN, or remove it with None. The older hashes are scrubbed."""
        with self._db.write() as conn:
            account = _require_account(conn, account_id)
            if pin_hash is None and not account.has_pin:
                raise Refused("no_pin", "the account has no PIN to remove")
            written = self._append(conn, "pin_set", account_id, 0, {"pin_hash": pin_hash})
        # The replaced hash is overwritten in the database file by now; this
        # also drops the copy of it in the WAL.
        self._db.checkpoint()
        return written

    def add_card(
        self,
        account_id: str,
        card_id: str,
        name: str,
        card_type: str = "desfire",
        replaces: str | None = None,
        fido_credential_id: str | None = None,
        fido_public_key: str | None = None,
    ) -> Written:
        """Record a card or key that was just written as this account's (spec 4.4).

        `card_type` is the carrier it was written on; a read later honours this id
        only from the same carrier. `replaces` is the id the token held before. It
        is gone from the token, so if it was anyone's it is removed here, in the
        same transaction -- the replaced id was on this same token, so of this same
        carrier. The fido fields are a key's verification material; both are None
        for a DESFire or SwissPass card.
        """
        payload: dict[str, Any] = {"card_id": card_id, "name": card_name(name), "card_type": card_type}
        if fido_credential_id is not None and fido_public_key is not None:
            payload["fido_credential_id"] = fido_credential_id
            payload["fido_public_key"] = fido_public_key
        with self._db.write() as conn:
            _require_account(conn, account_id)
            if replaces is not None and queries.card_is_active(conn, replaces, card_type):
                owner = queries.find_card_account(conn, replaces, card_type)
                self._append(
                    conn, "card_removed", owner.account_id if owner else account_id, 0,
                    {"card_id": replaces},
                )
            return self._append(conn, "card_added", account_id, 0, payload)

    def _append(
        self,
        conn: sqlite3.Connection,
        type_: str,
        account_id: str | None,
        amount: int,
        payload: dict[str, Any],
    ) -> Written:
        """Write one event of this till with the next device_seq and project it."""
        state = read_state(conn)
        if not state.setup_complete:
            # Until the first sync the till does not know where its numbering
            # continues; an event written now could reuse a device_seq (3.3).
            raise Refused("setting_up", "the till has not finished its first sync", 503)
        event = Event(
            id=uuid7(),
            device_id=self._device_id,
            device_seq=state.next_device_seq,
            location_id=state.location_id,
            created_at=timestamp(self._clock()),
            type=type_,
            account_id=account_id,
            amount=amount,
            payload=payload,
        )
        validate_payload(event)  # the server would refuse it, and every push after it
        insert_event(conn, event)
        set_meta(conn, next_device_seq=event.device_seq + 1)
        apply_events(conn, [event])
        account = queries.get_account(conn, account_id) if account_id else None
        return Written(
            event=queries.ui_event(event.model_dump()),
            balance_cents=account.balance_cents if account else None,
        )


def card_name(name: str) -> str:
    """A card's name as it is stored: trimmed, 1 to 40 characters."""
    name = " ".join(name.split())
    if not 1 <= len(name) <= CARD_NAME_MAX:
        raise Refused("invalid_card_name", "a card name is 1 to 40 characters", 422)
    return name


def _require_account(conn: sqlite3.Connection, account_id: str) -> queries.Account:
    account = queries.get_account(conn, account_id)
    if account is None:
        raise Refused("unknown_account", "no such account on this till", 404)
    return account


def _item(conn: sqlite3.Connection, line: Line) -> dict[str, Any]:
    """A sale item: name and price copied from the catalogue, or a custom amount."""
    if line.product_id is None:
        if not line.name or line.unit_price_cents is None or line.unit_price_cents < 1:
            raise Refused("invalid_request", "a custom line needs a name and a price", 422)
        name, price = line.name, line.unit_price_cents
    else:
        product = conn.execute(
            "SELECT name, price_cents FROM products WHERE id = ?", (line.product_id,)
        ).fetchone()
        if product is None:
            raise Refused("unknown_product", "a product in the cart left the catalogue")
        name, price = product["name"], product["price_cents"]
    return {"product_id": line.product_id, "name": name, "qty": line.qty, "unit_price_cents": price}


def _free_username(conn: sqlite3.Connection, name: str) -> str:
    """Trim and lowercase a username and refuse one that cannot be used (spec 5.4)."""
    name = name.strip().lower()
    if not _USERNAME.fullmatch(name):
        raise Refused("invalid_name", "2 to 24 of: a-z, č, š, ž, digits, '.', '_', '-'", 422)
    if queries.find_account_by_shown_name(conn, name) is not None:
        raise Refused("name_taken", "the till already knows that username")
    if queries.find_barcode(conn, name) is not None:
        raise Refused("name_is_barcode", "that username is a product barcode")
    return name
