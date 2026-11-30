"""The projection rules of spec 2.4, one by one. The contract fixture covers them together."""

import itertools

from helpers import foreign_event, projection_state
from till import syncstore
from till.db import Database
from till.events import uuid7
from till.projections import rebuild_projections

HASH_1 = "$argon2id$v=19$m=8,t=1,p=1$c2FsdHNhbHQ$aGFzaGhhc2gx"
HASH_2 = "$argon2id$v=19$m=8,t=1,p=1$c2FsdHNhbHQ$aGFzaGhhc2gy"


def account(db: Database, account_id: str) -> dict:
    return next(a for a in projection_state(db)["accounts"] if a["account_id"] == account_id)


def created(account_id: str, name: str) -> dict:
    return foreign_event("account_created", account_id, payload={"name": name})


def topup(account_id: str, cents: int) -> dict:
    return foreign_event("topup", account_id, cents, {"method": "cash", "amount_cents": cents})


def void(target: dict) -> dict:
    return foreign_event("void", target["account_id"], payload={"target_id": target["id"]})


def test_a_void_takes_effect_whether_it_arrives_before_or_after_its_target(db: Database):
    ana = uuid7()
    first, second = topup(ana, 500), topup(ana, 700)
    syncstore.apply_pulled_page(db, [void(first)])  # the target is not here yet
    assert projection_state(db)["voided"] == []
    syncstore.apply_pulled_page(db, [first, second])
    assert projection_state(db)["voided"] == [first["id"]]
    assert account(db, ana)["balance_cents"] == 700
    syncstore.apply_pulled_page(db, [void(second), void(second)])  # a second void changes nothing
    assert account(db, ana)["balance_cents"] == 0


def test_a_void_of_another_type_is_ignored(db: Database):
    ana = uuid7()
    create = created(ana, "ana")
    syncstore.apply_pulled_page(db, [create, void(create), void(void(create))])
    assert projection_state(db)["voided"] == []
    assert account(db, ana)["name"] == "ana"


def test_name_and_active_come_from_the_update_with_the_greatest_id(db: Database):
    ana = uuid7()
    events = [
        created(ana, "ana"),
        foreign_event("account_updated", ana, payload={"name": "anja", "active": False}),
        foreign_event("account_updated", ana, payload={"active": True}),
        foreign_event("account_updated", ana, payload={"name": "ana.b"}),
        foreign_event("account_updated", ana, payload={}),
    ]
    for order in itertools.islice(itertools.permutations(events), 0, None, 7):
        with db.write() as conn:
            conn.execute("DELETE FROM events")
            rebuild_projections(conn)
        syncstore.apply_pulled_page(db, list(order))
        assert (account(db, ana)["name"], account(db, ana)["active"]) == ("ana.b", True)


def test_username_clash_gives_numbered_shown_names_until_a_rename(db: Database):
    first, second, third = sorted(uuid7() for _ in range(3))
    syncstore.apply_pulled_page(
        db, [created(third, "ana"), created(first, "ana"), created(second, "ana")]
    )
    shown = {a["account_id"]: a["shown_name"] for a in projection_state(db)["accounts"]}
    assert shown == {first: "ana", second: "ana#2", third: "ana#3"}
    rename = foreign_event("account_updated", second, payload={"name": "anja"})
    syncstore.apply_pulled_page(db, [rename])
    shown = {a["account_id"]: a["shown_name"] for a in projection_state(db)["accounts"]}
    assert shown == {first: "ana", second: "anja", third: "ana#2"}


def test_a_missing_account_has_a_balance_and_no_name(db: Database):
    ghost = uuid7()
    syncstore.apply_pulled_page(db, [topup(ghost, 300)])
    assert account(db, ghost) == {
        "account_id": ghost, "name": None, "shown_name": None, "active": True,
        "balance_cents": 300, "pin_hash": None,
    }
    syncstore.apply_pulled_page(db, [created(ghost, "ghost")])
    assert account(db, ghost)["shown_name"] == "ghost"


def test_unknown_types_count_towards_the_balance_and_nothing_else(db: Database):
    ana = uuid7()
    syncstore.apply_pulled_page(db, [foreign_event("gift", ana, 250, {"anything": [1, {"x": 2}]})])
    assert account(db, ana)["balance_cents"] == 250


def test_pin_is_the_newest_pin_set_and_older_hashes_are_scrubbed(db: Database):
    ana = uuid7()
    old = foreign_event("pin_set", ana, payload={"pin_hash": HASH_1, "extra": "kept"})
    new = foreign_event("pin_set", ana, payload={"pin_hash": HASH_2})
    removal = foreign_event("pin_set", ana, payload={"pin_hash": None})

    syncstore.apply_pulled_page(db, [new])
    syncstore.apply_pulled_page(db, [old])  # an older one arriving late is scrubbed at once
    state = projection_state(db)
    assert account(db, ana)["pin_hash"] == HASH_2
    assert state["stored_pin_hashes"] == {old["id"]: None, new["id"]: HASH_2}
    with db.read() as conn:
        payload = conn.execute("SELECT payload FROM events WHERE id = ?", (old["id"],)).fetchone()[0]
    assert '"extra": "kept"' in payload  # only pin_hash changes

    syncstore.apply_pulled_page(db, [removal])
    assert account(db, ana)["pin_hash"] is None
    assert set(projection_state(db)["stored_pin_hashes"].values()) == {None}


def test_card_type_is_kept_from_the_event_or_inferred_for_legacy_events(db: Database):
    """A read honours an id only from its carrier, so each card_added keeps a carrier."""
    ana = uuid7()
    cards = {
        "5f0c2b6e-8a51-4d0e-9b7a-3c1d2e4f6a80": {"name": "DESFire"},  # no card_type, v4 id
        "5f0c2b6e-8a51-4d0e-9b7a-3c1d2e4f6a81": {
            "name": "Key", "fido_credential_id": "Y3JlZA", "fido_public_key": "cHVi",
        },  # no card_type, fido material -> fido
        "00010203-0405-0607-0809-0a0b0c0d0e0f": {"name": "Legacy SwissPass"},  # non-v4 id -> swisspass
        # A real MediumID with '4' in the version nibble but a non-RFC-4122 variant ('e'): swisspass.
        "be1044f2-f61c-40d5-eab4-c63ac8d4d816": {"name": "Real SwissPass"},
        "5f0c2b6e-8a51-4d0e-9b7a-3c1d2e4f6a82": {"name": "SwissPass", "card_type": "swisspass"},
    }
    events = [created(ana, "ana")] + [
        foreign_event("card_added", ana, payload={"card_id": card_id, **extra})
        for card_id, extra in cards.items()
    ]
    syncstore.apply_pulled_page(db, events)
    with db.read() as conn:
        stored = dict(conn.execute("SELECT card_id, card_type FROM cards"))
    assert stored == {
        "5f0c2b6e-8a51-4d0e-9b7a-3c1d2e4f6a80": "desfire",
        "5f0c2b6e-8a51-4d0e-9b7a-3c1d2e4f6a81": "fido",
        "00010203-0405-0607-0809-0a0b0c0d0e0f": "swisspass",
        "be1044f2-f61c-40d5-eab4-c63ac8d4d816": "swisspass",
        "5f0c2b6e-8a51-4d0e-9b7a-3c1d2e4f6a82": "swisspass",
    }


def test_a_card_added_after_its_removal_is_active_again(db: Database):
    """Re-adding a deleted card revives it (a SwissPass keeps the same MediumID)."""
    ana = uuid7()
    syncstore.apply_pulled_page(db, [created(ana, "ana")])
    big = lambda n: f"01930001-0000-7000-8000-{n:012d}"

    def removed(card: str, *steps) -> bool:
        events = [
            {**foreign_event(kind, ana, payload={"card_id": card} | ({"name": "C"} if kind == "card_added" else {})),
             "id": eid}
            for kind, eid in steps
        ]
        syncstore.apply_pulled_page(db, events)
        with db.read() as conn:
            (flag,) = conn.execute("SELECT removed FROM cards WHERE card_id = ?", (card,)).fetchone()
        return bool(flag)

    revived = "0c000000-0000-4000-8000-0000000000aa"
    stale = "0c000000-0000-4000-8000-0000000000bb"
    # add -> remove -> add again: newest event is an add, so the card is active.
    assert not removed(revived, ("card_added", big(1)), ("card_removed", big(2)), ("card_added", big(3)))
    # A removal newer than every add removes it; a stale add (id below the removal) cannot revive it.
    assert removed(stale, ("card_added", big(12)), ("card_removed", big(13)), ("card_added", big(11)))


def test_rebuild_restores_projections_that_were_lost(db: Database):
    ana = uuid7()
    first = topup(ana, 500)
    syncstore.apply_pulled_page(db, [created(ana, "ana"), first, topup(ana, 100), void(first)])
    before = projection_state(db)
    with db.write() as conn:
        conn.execute("DELETE FROM voided")
        conn.execute("UPDATE accounts SET balance_cents = 99, name = 'x'")
    with db.write() as conn:
        rebuild_projections(conn)
    assert projection_state(db) == before
