"""From a raw string of a reader to a message for the UI (spec 4.3).

Nothing a reader delivers is stored or logged. It only becomes a WebSocket
message, and what happens next is the UI's decision.
"""

import asyncio
from typing import Any

from till import queries
from till.clock import Clock
from till.db import Database
from till.hub import Hub
from till.readers import Source
from till.readers.lookup import Lookup, ScanResult
from till.sessions import CardTickets


class ScanPipeline:
    def __init__(
        self,
        db: Database,
        hub: Hub,
        lookup: Lookup,
        repeat_seconds: float,
        clock: Clock,
        tickets: CardTickets | None = None,
    ) -> None:
        self._db = db
        self._hub = hub
        self._lookup = lookup
        self._repeat_seconds = repeat_seconds
        self._clock = clock
        self._tickets = tickets or CardTickets(clock)
        self._last_username: tuple[str, float] | None = None

    async def handle(self, text: str, source: Source) -> None:
        """Look one string up and tell the UI what it is."""
        result = await asyncio.to_thread(self._lookup, self._db, text)
        if result.kind == "username" and self._is_repeat(result.text):
            return
        self._hub.publish(_message(result, source))

    def fido_credentials(self, card_id: str) -> Any:
        """A FIDO key's stored verification material for `card_id`, or None.

        Given to the card reader so a read can verify a key against what was
        kept when it was enrolled. Called from the reader's thread.
        """
        from till.fido.tag import stored_credential

        with self._db.read() as conn:
            found = queries.find_card_fido(conn, card_id)
        return stored_credential(*found) if found is not None else None

    def handle_tag(self, card_id: str | None, card_type: str | None = None) -> None:
        """A member card on the PC/SC reader (spec 4.4). Called from the reader's thread.

        `card_id` is what a card that proved its identity holds, or None for a
        card that is not one of ours; `card_type` is the carrier it was read from
        (`desfire`, `fido` or `swisspass`). The id opens an account only when it
        was enrolled on that same carrier -- a SwissPass MediumID is public, so an
        id read from a DESFire must not open a SwissPass-enrolled account. The
        account of a card that was added and not removed goes to the UI as a
        `username` message with a ticket that opens it without the PIN.
        """
        account = None
        if card_id is not None and card_type is not None:
            with self._db.read() as conn:
                account = queries.find_card_account(conn, card_id, card_type)
        if account is None:
            self._hub.publish({"type": "card_unknown", "source": "card"})
            return
        self._hub.publish({
            "type": "username",
            "name": account.shown_name,
            "account_id": account.account_id,
            "has_pin": account.has_pin,
            "source": "card",
            "ticket": self._tickets.issue(account.account_id),
        })

    def _is_repeat(self, name: str) -> bool:
        """A card left on the reader types its username again and again."""
        now = self._clock()
        last = self._last_username
        self._last_username = (name, now)
        return last is not None and last[0] == name and now - last[1] < self._repeat_seconds


def _message(result: ScanResult, source: Source) -> dict[str, Any]:
    match result.kind:
        case "barcode":
            body = {"code": result.text, "product_id": result.product_id}
        case "username":
            body = {
                "name": result.text,
                "account_id": result.account_id,
                "has_pin": result.has_pin,
            }
        case _:
            body = {"text": result.text}
    return {"type": result.kind, **body, "source": source}
