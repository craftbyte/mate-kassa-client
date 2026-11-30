"""Projections of spec section 2.4: voids, balances, names, active flags, PINs, cards.

Order independence comes from never updating a projection row in place. An
account row is always recomputed from all stored events of that account, so
the incremental result and a full rebuild are the same computation, whatever
order the events arrived in. At a few hundred accounts this is cheap.

Balance follows 2.4 to the letter: the sum of `amount` over the non-voided
events with that `account_id`, whatever their type (see contract/README.md).
"""

import json
import sqlite3
import uuid
from collections.abc import Iterable

from till.events import CARD_TYPES, VOIDABLE_TYPES, Event

_VOIDABLE_SQL = ", ".join(f"'{name}'" for name in VOIDABLE_TYPES)


def apply_events(conn: sqlite3.Connection, events: Iterable[Event]) -> None:
    """Bring the projections up to date with events that were just inserted."""
    events = list(events)
    for card_id in sorted(_card_ids(events)):
        _refresh_card(conn, card_id)
    touched: set[str] = set()
    for event in events:
        if event.account_id is not None:
            touched.add(event.account_id)
        if event.type == "void":
            touched |= _void(conn, event.payload["target_id"])
        elif event.type in VOIDABLE_TYPES and _has_void(conn, event.id):
            conn.execute("INSERT OR IGNORE INTO voided (target_id) VALUES (?)", (event.id,))
    for account_id in sorted(touched):
        _refresh_account(conn, account_id)


def rebuild_projections(conn: sqlite3.Connection) -> None:
    """Recompute every projection from the events table alone."""
    conn.execute("DELETE FROM voided")
    conn.execute("DELETE FROM accounts")
    conn.execute(
        "INSERT INTO voided (target_id) "
        "SELECT DISTINCT target.id FROM events AS void "
        "JOIN events AS target ON target.id = json_extract(void.payload, '$.target_id') "
        f"WHERE void.type = 'void' AND target.type IN ({_VOIDABLE_SQL})"
    )
    rows = conn.execute(
        "SELECT DISTINCT account_id FROM events WHERE account_id IS NOT NULL ORDER BY account_id"
    ).fetchall()
    for (account_id,) in rows:
        _refresh_account(conn, account_id)
    conn.execute("DELETE FROM cards")
    rows = conn.execute(
        "SELECT DISTINCT json_extract(payload, '$.card_id') FROM events "
        "WHERE type IN ('card_added', 'card_removed') ORDER BY 1"
    ).fetchall()
    for (card_id,) in rows:
        if isinstance(card_id, str):
            _refresh_card(conn, card_id)


def _card_ids(events: Iterable[Event]) -> set[str]:
    """The cards that `card_added` and `card_removed` events among `events` name."""
    return {
        event.payload["card_id"]
        for event in events
        if event.type in CARD_TYPES and isinstance(event.payload.get("card_id"), str)
    }


def _refresh_card(conn: sqlite3.Connection, card_id: str) -> None:
    """Recompute one card row from the events that name it (2.4).

    The most recent event naming the card (greatest id) decides, as everywhere
    else in the projection: the `card_added` with the greatest id gives the
    account and the name, so a card can move to another account or be added again
    after a removal (a SwissPass needs this, as its MediumID is fixed and cannot be
    rewritten). The card is removed when a `card_removed` has a greater id than that
    newest `card_added`; a `card_removed` with a smaller id does not remove it (a
    stale or replayed removal cannot kill a fresh enrolment).
    """
    added = conn.execute(
        "SELECT account_id, created_at, payload FROM events "
        "WHERE json_extract(payload, '$.card_id') = ? AND type = 'card_added' "
        "ORDER BY id DESC LIMIT 1",
        (card_id,),
    ).fetchone()
    conn.execute("DELETE FROM cards WHERE card_id = ?", (card_id,))
    if added is None:
        return
    removed = conn.execute(
        "SELECT 1 FROM events WHERE json_extract(payload, '$.card_id') = ? "
        "AND type = 'card_removed' AND id > (SELECT max(id) FROM events "
        "WHERE json_extract(payload, '$.card_id') = ? AND type = 'card_added') LIMIT 1",
        (card_id, card_id),
    ).fetchone()
    payload = json.loads(added["payload"])
    conn.execute(
        "INSERT INTO cards (card_id, account_id, name, added_at, removed, card_type, "
        "fido_credential_id, fido_public_key) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (card_id, added["account_id"], payload["name"], added["created_at"],
         int(removed is not None), _card_type(payload), payload.get("fido_credential_id"),
         payload.get("fido_public_key")),
    )


def _card_type(payload: dict) -> str:
    """The carrier of a `card_added`, inferring it for events written before the field.

    Older events carry no `card_type`. A key is the one the stored material still
    tells apart. Otherwise the id itself tells: a till makes a DESFire or FIDO id
    with `uuid4` (a genuine RFC-4122 version-4 UUID), while a SwissPass carries its
    own MediumID, which is not -- so an id that is not a real uuid4 was dictated by
    the token, which is a SwissPass. A MediumID may happen to have '4' in the
    version nibble; it is the variant that tells them apart, so both are checked
    (`UUID.version` is None unless the variant is RFC-4122). New events record
    `card_type` and skip all of this.
    """
    recorded = payload.get("card_type")
    if recorded in ("desfire", "fido", "swisspass"):
        return recorded
    if payload.get("fido_credential_id") is not None:
        return "fido"
    try:
        token = uuid.UUID(payload["card_id"])
    except (ValueError, KeyError):
        return "desfire"
    return "desfire" if token.version == 4 and token.variant == uuid.RFC_4122 else "swisspass"


def _void(conn: sqlite3.Connection, target_id: str) -> set[str]:
    """Mark a target voided if it is here and voidable; return the account it changes."""
    target = conn.execute(
        f"SELECT account_id FROM events WHERE id = ? AND type IN ({_VOIDABLE_SQL})", (target_id,)
    ).fetchone()
    if target is None:
        return set()  # not arrived yet, or a type that cannot be voided
    conn.execute("INSERT OR IGNORE INTO voided (target_id) VALUES (?)", (target_id,))
    return {target["account_id"]} - {None}


def _has_void(conn: sqlite3.Connection, target_id: str) -> bool:
    """True when a void of this target arrived before the target did."""
    row = conn.execute(
        "SELECT 1 FROM events WHERE type = 'void' AND json_extract(payload, '$.target_id') = ?",
        (target_id,),
    ).fetchone()
    return row is not None


def _refresh_account(conn: sqlite3.Connection, account_id: str) -> None:
    """Recompute one account row from its events, and scrub its older PIN hashes.

    A changed PIN also ends the account's lockout on this till.
    """
    name: str | None = None
    active = True
    pin_sets: list[tuple[str, dict]] = []
    updates: list[dict] = []
    # Ascending id, so that a later assignment is the one with the greater id.
    rows = conn.execute(
        "SELECT id, type, payload FROM events WHERE account_id = ? "
        "AND type IN ('account_created', 'account_updated', 'pin_set') ORDER BY id",
        (account_id,),
    ).fetchall()
    for row in rows:
        payload = json.loads(row["payload"])
        if row["type"] == "account_created":
            name = payload["name"]
        elif row["type"] == "account_updated":
            updates.append(payload)
        else:
            pin_sets.append((row["id"], payload))
    for payload in updates:  # any account_updated beats account_created
        name = payload.get("name", name)
        active = payload.get("active", active)

    pin_hash = pin_sets[-1][1]["pin_hash"] if pin_sets else None
    for event_id, payload in pin_sets[:-1]:
        if payload["pin_hash"] is not None:
            scrubbed = json.dumps({**payload, "pin_hash": None}, ensure_ascii=False)
            conn.execute("UPDATE events SET payload = ? WHERE id = ?", (scrubbed, event_id))

    # Wrong guesses were counted against the PIN that was valid then. Once it
    # is changed or cleared (spec 5.3: an admin clears a forgotten PIN on the
    # server) the count and the lock must not hold up the new one. A changed
    # hash always differs, because the salt is random.
    conn.execute(
        "DELETE FROM pin_attempts WHERE account_id = ? AND EXISTS "
        "(SELECT 1 FROM accounts WHERE account_id = ? AND pin_hash IS NOT ?)",
        (account_id, account_id, pin_hash),
    )

    (balance,) = conn.execute(
        "SELECT coalesce(sum(amount), 0) FROM events "
        "WHERE account_id = ? AND id NOT IN (SELECT target_id FROM voided)",
        (account_id,),
    ).fetchone()
    conn.execute(
        "INSERT OR REPLACE INTO accounts (account_id, name, active, balance_cents, pin_hash) "
        "VALUES (?, ?, ?, ?, ?)",
        (account_id, name, int(active), balance, pin_hash),
    )
