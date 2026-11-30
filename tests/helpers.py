"""Shared test helpers: contract fixtures, event builders, a view of the projections."""

import json
import threading
from pathlib import Path
from typing import Any

from till.db import Database
from till.events import timestamp, uuid7

CONTRACT = Path(__file__).parent.parent / "contract"


def contract(name: str) -> dict[str, Any]:
    return json.loads((CONTRACT / name).read_text(encoding="utf-8"))


class FakeClock:
    """A clock that only moves when a test says so."""

    def __init__(self, now: float = 1_800_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


_seq = iter(range(1, 10**9))


def foreign_event(
    type_: str,
    account_id: str | None = None,
    amount: int = 0,
    payload: dict | None = None,
    device_id: str = "till-other",
) -> dict[str, Any]:
    """An event of another device as a pull delivers it, `server_seq` included."""
    n = next(_seq)
    return {
        "id": uuid7(),
        "device_id": device_id,
        "device_seq": n,
        "location_id": "workshop",
        "created_at": timestamp(1_800_000_000 + n),
        "type": type_,
        "account_id": account_id,
        "amount": amount,
        "payload": payload or {},
        "server_seq": n,
    }


def projection_state(db: Database) -> dict[str, Any]:
    """The projections in the shape of `expected` in contract/projection.json."""
    with db.read() as conn:
        accounts = [
            dict(row) | {"active": bool(row["active"])}
            for row in conn.execute(
                "SELECT s.account_id, s.name, s.shown_name, s.active, s.balance_cents, a.pin_hash "
                "FROM accounts_shown s JOIN accounts a USING (account_id) ORDER BY s.account_id"
            )
        ]
        voided = [row[0] for row in conn.execute("SELECT target_id FROM voided ORDER BY 1")]
        pins = {
            row["id"]: json.loads(row["payload"])["pin_hash"]
            for row in conn.execute("SELECT id, payload FROM events WHERE type = 'pin_set'")
        }
        cards = [_card(row) for row in conn.execute(
            "SELECT card_id, account_id, name, removed, fido_credential_id, fido_public_key "
            "FROM cards ORDER BY 1"
        )]
    return {"accounts": accounts, "voided": voided, "stored_pin_hashes": pins, "cards": cards}


def _card(row: Any) -> dict[str, Any]:
    card = {"card_id": row["card_id"], "account_id": row["account_id"],
            "name": row["name"], "removed": bool(row["removed"])}
    if row["fido_credential_id"] is not None:  # a FIDO2 key; a DESFire card has none
        card["fido_credential_id"] = row["fido_credential_id"]
        card["fido_public_key"] = row["fido_public_key"]
    return card


def event_count(db: Database) -> int:
    with db.read() as conn:
        return conn.execute("SELECT count(*) FROM events").fetchone()[0]


def own_events(db: Database, device_id: str = "till-test") -> list[dict[str, Any]]:
    with db.read() as conn:
        rows = conn.execute(
            "SELECT * FROM events WHERE device_id = ? ORDER BY device_seq", (device_id,)
        )
        return [dict(row) | {"payload": json.loads(row["payload"])} for row in rows]


class FakeTags:
    """Stands for the PC/SC card reader in the app (spec 4.4).

    A test taps cards with `tap`, and decides how a write ends: at once, with
    `outcome` as its error, or, after `hold()`, only when `release()` is called.
    `previous` is the id the written card held before.
    """

    source = "card"
    state = "ok"

    def __init__(self) -> None:
        self.written: list[str] = []
        self.key_pins: list[str | None] = []
        self.outcome: Exception | None = None
        self.cancelled = 0
        self.previous: str | None = None
        self.fido: tuple[str, str] | None = None  # (credential_id, public_key), base64url
        self.carries_id: str | None = None  # a token with its own id (SwissPass); overrides card_id
        self.needs_key_pin = False  # a FIDO2 key that asks for its PIN until one is given
        self._callback = None
        self._release = threading.Event()
        self._release.set()

    def on_tag(self, callback) -> None:
        self._callback = callback

    async def start(self, on_scan, on_state) -> None:
        pass

    async def stop(self) -> None:
        self._release.set()

    @property
    def card_type(self) -> str:
        """The carrier this token presents, from the mode a test put it in."""
        if self.carries_id is not None:
            return "swisspass"
        if self.fido is not None:
            return "fido"
        return "desfire"

    def tap(self, card_id: str | None, card_type: str | None = None) -> None:
        # None card_id means "not one of ours"; otherwise report the carrier it
        # was read from, or the one a test forces (to prove a cross-carrier read).
        if card_id is None:
            self._callback(None, None)
        else:
            self._callback(card_id, card_type or self.card_type)

    def hold(self) -> None:
        self._release.clear()

    def release(self) -> None:
        self._release.set()

    def write(self, card_id: str, timeout_seconds: float, key_pin: str | None = None):
        from till.cards import CardWrite

        self._release.wait(30)
        self.key_pins.append(key_pin)
        if self.needs_key_pin and key_pin is None:
            from till.fido.tag import FidoError

            raise FidoError("fido_pin_required", "the key needs its PIN")
        if self.outcome is not None:
            raise self.outcome
        self.written.append(self.carries_id or card_id)
        fido_id, fido_key = self.fido or (None, None)
        return CardWrite(
            card_type=self.card_type, previous=self.previous, card_id=self.carries_id,
            fido_credential_id=fido_id, fido_public_key=fido_key,
        )

    def cancel_write(self) -> None:
        from till.desfire.tag import TagError

        self.cancelled += 1
        self.outcome = TagError("card_cancelled", "cancelled")
        self._release.set()
