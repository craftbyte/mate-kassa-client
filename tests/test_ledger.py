"""Local actions (till/ledger.py) and the queries the UI asks (till/queries.py)."""

import pytest

from helpers import FakeClock, event_count, foreign_event, own_events
from till import queries, syncstore
from till.db import Database
from till.errors import Refused
from till.events import timestamp, uuid7, validate_event
from till.ledger import Ledger, Line
from till.meta import read_state

HASH = "$argon2id$v=19$m=8,t=1,p=1$c2FsdHNhbHQ$aGFzaGhhc2gx"
HASH_2 = "$argon2id$v=19$m=8,t=1,p=1$c2FsdHNhbHQ$aGFzaGhhc2gy"
COLA, BAR = Line("cola-05", 2), Line("bar", 1)


def new_account(ledger: Ledger, name: str, pin_hash: str | None = None) -> str:
    return ledger.create_account(uuid7(), name, pin_hash).event["account_id"]


def refusal(call, *args, **kwargs) -> Refused:
    with pytest.raises(Refused) as caught:
        call(*args, **kwargs)
    return caught.value


def envelope(event: dict) -> dict:
    return {key: value for key, value in event.items() if key != "voided"}


# --- sales -----------------------------------------------------------------------


def test_balance_sale_copies_items_from_the_catalogue(ledger: Ledger, ready: Database, clock: FakeClock):
    ana = new_account(ledger, "ana")
    written = ledger.sale("balance", ana, [COLA, BAR, Line(None, 3, "Custom", 70)], 830)
    assert written.balance_cents == -830  # a negative balance never blocks
    assert written.event == {
        "id": written.event["id"], "device_id": "till-test", "device_seq": 2,
        "location_id": "kitchen", "created_at": timestamp(clock()), "type": "sale",
        "account_id": ana, "amount": -830, "voided": False,
        "payload": {
            "payment": "balance", "total_cents": 830,
            "items": [
                {"product_id": "cola-05", "name": "Cola 0.5 l", "qty": 2, "unit_price_cents": 250},
                {"product_id": "bar", "name": "Chocolate bar", "qty": 1, "unit_price_cents": 120},
                {"product_id": None, "name": "Custom", "qty": 3, "unit_price_cents": 70},
            ],
        },
    }
    validate_event(envelope(written.event))
    assert [envelope(written.event)] == syncstore.pending_events(ready, "till-test")[1:]


def test_cash_sale_has_no_account_and_no_amount(ledger: Ledger):
    written = ledger.sale("cash", None, [COLA], 500)
    assert (written.event["account_id"], written.event["amount"], written.balance_cents) == (None, 0, None)
    assert written.event["payload"]["payment"] == "cash"


def test_sale_refusals_write_nothing(ledger: Ledger, ready: Database, load_catalogue):
    ana = new_account(ledger, "ana")
    mismatch = refusal(ledger.sale, "cash", None, [COLA], 400)
    assert (mismatch.code, mismatch.status, mismatch.extra) == ("total_mismatch", 409, {"total_cents": 500})
    assert refusal(ledger.sale, "cash", None, [Line("nope", 1)], 0).code == "unknown_product"
    assert refusal(ledger.sale, "cash", None, [Line(None, 1)], 0).code == "invalid_request"
    assert refusal(ledger.sale, "cash", ana, [COLA], 500).code == "invalid_request"
    assert refusal(ledger.sale, "balance", None, [COLA], 500).code == "invalid_request"
    assert refusal(ledger.sale, "balance", uuid7(), [COLA], 500).code == "unknown_account"
    assert event_count(ready) == 1
    assert read_state_of(ready).next_device_seq == 2


def read_state_of(db: Database):
    with db.read() as conn:
        return read_state(conn)


def test_a_price_change_shows_as_a_mismatch_and_old_sales_keep_their_price(
    ledger: Ledger, load_catalogue, ready: Database
):
    from conftest import SNAPSHOT

    first = ledger.sale("cash", None, [COLA], 500)
    dearer = [{**p, "price_cents": 300} if p["id"] == "cola-05" else p for p in SNAPSHOT["products"]]
    load_catalogue(products=dearer)
    assert refusal(ledger.sale, "cash", None, [COLA], 500).extra == {"total_cents": 600}
    ledger.sale("cash", None, [COLA], 600)
    stored = own_events(ready)
    assert stored[0]["id"] == first.event["id"]
    assert [e["payload"]["items"][0]["unit_price_cents"] for e in stored] == [250, 300]


def test_nothing_about_the_account_or_the_product_blocks_a_sale(ledger: Ledger, ready: Database):
    ana = new_account(ledger, "ana")
    syncstore.apply_pulled_page(ready, [foreign_event("account_updated", ana, payload={"active": False})])
    ledger.sale("balance", ana, [Line("old", 1), Line("solder", 1)], 600)  # inactive, other location


# --- top-ups -----------------------------------------------------------------------


def test_cash_and_bank_topup(ledger: Ledger):
    ana = new_account(ledger, "ana")
    cash = ledger.topup(ana, "cash", 1000)
    assert cash.event["payload"] == {"method": "cash", "amount_cents": 1000}
    assert (cash.event["amount"], cash.balance_cents) == (1000, 1000)
    bank = ledger.topup(ana, "bank", 2000)
    # device 12 and the event's own device_seq (3): SI11 + "12" "4" - "3" check
    assert bank.event["device_seq"] == 3
    assert bank.event["payload"] == {"method": "bank", "amount_cents": 2000, "reference": "SI11124-35"}
    assert bank.balance_cents == 3000
    validate_event(envelope(bank.event))


def test_topup_limits_and_refusals(ledger: Ledger, ready: Database, load_catalogue):
    ana = new_account(ledger, "ana")
    low = refusal(ledger.topup, ana, "cash", 99)
    assert (low.code, low.status) == ("amount_out_of_range", 422)
    assert low.extra == {"min_cents": 100, "max_cents": 50000}
    assert refusal(ledger.topup, ana, "cash", 50001).code == "amount_out_of_range"
    ledger.topup(ana, "cash", 100)
    ledger.topup(ana, "cash", 50000)
    assert refusal(ledger.topup, uuid7(), "cash", 500).code == "unknown_account"
    load_catalogue(bank=None)
    assert refusal(ledger.topup, ana, "bank", 500).code == "bank_disabled"
    assert event_count(ready) == 3


# --- voids -----------------------------------------------------------------------


def test_void_of_an_account_event_restores_the_balance(ledger: Ledger, ready: Database):
    ana = new_account(ledger, "ana")
    topup = ledger.topup(ana, "cash", 1000)
    sale = ledger.sale("balance", ana, [COLA], 500)
    void = ledger.void(sale.event["id"], ana, reason="wrong item")
    assert void.event["type"] == "void" and void.event["account_id"] == ana
    assert void.event["payload"] == {"target_id": sale.event["id"], "reason": "wrong item"}
    assert void.balance_cents == 1000
    assert ledger.void(topup.event["id"], ana).balance_cents == 0
    assert refusal(ledger.void, sale.event["id"], ana).code == "already_voided"


def test_void_needs_the_account_of_the_target(ledger: Ledger, ready: Database):
    ana, bor = new_account(ledger, "ana"), new_account(ledger, "bor")
    sale = ledger.sale("balance", ana, [COLA], 500)
    for authorised in (None, bor):
        denied = refusal(ledger.void, sale.event["id"], authorised)
        assert (denied.code, denied.status) == ("session_required", 401)
    assert refusal(ledger.void, uuid7(), ana).code == "unknown_event"
    created = own_events(ready)[0]
    assert refusal(ledger.void, created["id"], ana).code == "not_voidable"
    assert event_count(ready) == 3


def test_void_of_a_cash_sale_needs_no_account_but_must_be_recent_and_local(ledger: Ledger, ready: Database):
    first = ledger.sale("cash", None, [COLA], 500)
    void = ledger.void(first.event["id"], None)
    assert (void.event["account_id"], void.balance_cents) == (None, None)

    elsewhere = foreign_event(
        "sale", None, 0,
        {"payment": "cash", "total_cents": 1, "items": [{"product_id": None, "name": "x", "qty": 1, "unit_price_cents": 1}]},
    )
    syncstore.apply_pulled_page(ready, [elsewhere])
    assert refusal(ledger.void, elsewhere["id"], None).code == "not_voidable"

    old = ledger.sale("cash", None, [COLA], 500)
    for _ in range(20):
        ledger.sale("cash", None, [BAR], 120)
    assert refusal(ledger.void, old.event["id"], None).code == "not_voidable"


# --- accounts ------------------------------------------------------------------------


def test_create_account_trims_and_lowercases(ledger: Ledger, ready: Database):
    written = ledger.create_account(uuid7(), "  Ana.Č-1 ")
    assert written.event["type"] == "account_created"
    assert written.event["payload"] == {"name": "ana.č-1"}
    assert written.balance_cents == 0
    assert event_count(ready) == 1


def test_create_account_with_a_pin_writes_two_events_together(ledger: Ledger, ready: Database):
    account_id = uuid7()
    written = ledger.create_account(account_id, "ana", HASH)
    assert written.event["type"] == "account_created"
    stored = own_events(ready)
    assert [(e["type"], e["device_seq"], e["account_id"]) for e in stored] == [
        ("account_created", 1, account_id), ("pin_set", 2, account_id),
    ]
    assert stored[1]["payload"] == {"pin_hash": HASH}
    assert stored[0]["id"] < stored[1]["id"]
    with ready.read() as conn:
        assert queries.get_account(conn, account_id).has_pin
        assert read_state(conn).next_device_seq == 3


@pytest.mark.parametrize("name", ["a", "x" * 25, "ana banana", "ana#2", "añ", "", "ANA!"])
def test_create_account_refuses_a_bad_format(ledger: Ledger, ready: Database, name):
    bad = refusal(ledger.create_account, uuid7(), name, HASH)
    assert (bad.code, bad.status) == ("invalid_name", 422)
    assert event_count(ready) == 0


def test_create_account_refuses_a_known_name_and_a_barcode(ledger: Ledger, ready: Database):
    ana = new_account(ledger, "ana")
    assert refusal(ledger.create_account, uuid7(), " ANA ").code == "name_taken"
    # Inactive accounts keep their name too.
    syncstore.apply_pulled_page(ready, [foreign_event("account_updated", ana, payload={"active": False})])
    assert refusal(ledger.create_account, uuid7(), "ana").code == "name_taken"
    assert refusal(ledger.create_account, uuid7(), "ana.banana").code == "name_is_barcode"
    # 13 digits that a scanner would resolve to the 12-digit barcode of a product (4.3).
    assert refusal(ledger.create_account, uuid7(), "0012345678905").code == "name_is_barcode"
    assert event_count(ready) == 2  # ana and the pulled update


def test_rename(ledger: Ledger, ready: Database):
    ana, bor = new_account(ledger, "ana"), new_account(ledger, "bor")
    written = ledger.rename(ana, " Anja ")
    assert (written.event["type"], written.event["payload"]) == ("account_updated", {"name": "anja"})
    assert refusal(ledger.rename, bor, "anja").code == "name_taken"
    assert refusal(ledger.rename, bor, "x").code == "invalid_name"
    assert refusal(ledger.rename, bor, "ana.banana").code == "name_is_barcode"
    assert refusal(ledger.rename, uuid7(), "cene").code == "unknown_account"
    new_account(ledger, "ana")  # the old name is free again


def test_set_change_and_remove_pin_never_return_a_hash(ledger: Ledger, ready: Database):
    ana = new_account(ledger, "ana")
    assert refusal(ledger.set_pin, ana, None).code == "no_pin"
    first = ledger.set_pin(ana, HASH)
    assert first.event["payload"] == {"has_pin": True}
    ledger.set_pin(ana, HASH_2)
    removed = ledger.set_pin(ana, None)
    assert removed.event["payload"] == {"has_pin": False}
    assert [e["payload"]["pin_hash"] for e in own_events(ready)[1:]] == [None, None, None]
    with ready.read() as conn:
        assert not queries.get_account(conn, ana).has_pin


def test_nothing_is_written_before_the_first_sync(db: Database, config, clock):
    ledger = Ledger(db, config.device_id, config.ui, clock)
    not_ready = refusal(ledger.sale, "cash", None, [Line(None, 1, "Custom", 100)], 100)
    assert (not_ready.code, not_ready.status) == ("setting_up", 503)
    assert event_count(db) == 0


def test_device_seq_has_no_gap_or_repeat_after_refusals(ledger: Ledger, ready: Database):
    ana = new_account(ledger, "ana")
    for n in range(10):
        ledger.sale("cash", None, [COLA], 500)
        refusal(ledger.sale, "cash", None, [COLA], 1)
        ledger.topup(ana, "cash", 100 + n)
    assert [e["device_seq"] for e in own_events(ready)] == list(range(1, 22))
    assert read_state_of(ready).next_device_seq == 22


# --- queries -----------------------------------------------------------------------


def test_search_shows_recently_used_first_and_hides_inactive(ledger: Ledger, ready: Database):
    names = ["cene", "ana", "bor", "anja", "gone"]
    ids = {name: new_account(ledger, name) for name in names}
    ghost = uuid7()
    syncstore.apply_pulled_page(ready, [
        foreign_event("account_updated", ids["gone"], payload={"active": False}),
        foreign_event("topup", ghost, 100, {"method": "cash", "amount_cents": 100}),
        foreign_event("account_created", uuid7(), payload={"name": "zala"}),
    ])
    ledger.topup(ids["ana"], "cash", 100)
    ledger.topup(ids["cene"], "cash", 100)

    def search(q: str) -> list[str]:
        with ready.read() as conn:
            return [a.shown_name for a in queries.search_accounts(conn, "till-test", q)]

    # Used on this till, newest first; then the one this till never touched.
    assert search("") == ["cene", "ana", "anja", "bor", "zala"]
    assert search(" AN ") == ["ana", "anja"]
    assert search("zzz") == []
    assert search("%") == [] and search("_") == []  # no wildcards


def test_search_finds_clashing_names_by_their_shown_name(ready: Database):
    first, second = sorted([uuid7(), uuid7()])
    syncstore.apply_pulled_page(ready, [
        foreign_event("account_created", second, payload={"name": "ana"}),
        foreign_event("account_created", first, payload={"name": "ana"}),
    ])
    with ready.read() as conn:
        found = queries.search_accounts(conn, "till-test", "ana")
        assert [(a.account_id, a.shown_name) for a in found] == [(first, "ana"), (second, "ana#2")]
        assert queries.find_account_by_shown_name(conn, "ana#2").account_id == second
        assert queries.find_account_by_shown_name(conn, "ana#3") is None


def test_account_events_are_the_newest_twenty_with_voided_flags(ledger: Ledger, ready: Database, clock: FakeClock):
    ana = new_account(ledger, "ana", HASH)
    written = []
    for n in range(25):
        clock.advance(1)
        written.append(ledger.topup(ana, "cash", 100 + n).event)
    ledger.void(written[24]["id"], ana)
    with ready.read() as conn:
        events = queries.account_events(conn, ana)
        everything = queries.account_events(conn, ana, limit=100)
    assert len(events) == 20
    assert events[0]["type"] == "void" and not events[0]["voided"]
    assert events[1]["id"] == written[24]["id"] and events[1]["voided"]
    assert [e["id"] for e in events[2:]] == [e["id"] for e in reversed(written[6:24])]
    assert not any(e["voided"] for e in events[2:])
    assert everything[-2]["payload"] == {"has_pin": True}  # the pin_set, without its hash
    assert HASH not in str(everything)


def test_recent_cash_sales_are_this_tills_last_twenty(ledger: Ledger, ready: Database):
    ana = new_account(ledger, "ana")
    ledger.sale("balance", ana, [COLA], 500)
    sales = [ledger.sale("cash", None, [Line(None, 1, "Custom", n)], n).event for n in range(1, 24)]
    ledger.void(sales[-2]["id"], None)
    elsewhere = foreign_event(
        "sale", None, 0,
        {"payment": "cash", "total_cents": 1, "items": [{"product_id": None, "name": "x", "qty": 1, "unit_price_cents": 1}]},
    )
    syncstore.apply_pulled_page(ready, [elsewhere])
    with ready.read() as conn:
        recent = queries.recent_cash_sales(conn, "till-test")
    assert [e["id"] for e in recent] == [e["id"] for e in reversed(sales[3:])]
    assert [e["voided"] for e in recent] == [False, True] + [False] * 18


def test_products_for_sale_at_this_location(ready: Database):
    with ready.read() as conn:
        products = queries.products_for_sale(conn)
    # Active only; "solder" is sold in the workshop only; by category, sort, name.
    assert [(p["category"], p["id"]) for p in products] == [
        ("Drinks", "mate-05"), ("Drinks", "cola-05"), ("Snacks", "bar"),
    ]
    assert products[2] == {
        "id": "bar", "name": "Chocolate bar", "price_cents": 120, "category": "Snacks",
        "sort": 10, "barcodes": ["012345678905", "ana.banana"],
    }


def test_find_barcode_retries_with_and_without_a_leading_zero(ready: Database):
    with ready.read() as conn:
        assert queries.find_barcode(conn, "5901234123457") == "cola-05"
        assert queries.find_barcode(conn, "0012345678905") == "bar"  # 13 digits, stored as 12
        assert queries.find_barcode(conn, "12345678905") is None
        assert queries.find_barcode(conn, "2000000000022") == "old"  # inactive ones still match
        assert queries.find_barcode(conn, "nothing") is None


def test_pending_count_follows_the_acknowledged_seq(ledger: Ledger, ready: Database):
    for _ in range(3):
        ledger.sale("cash", None, [COLA], 500)
    syncstore.apply_pulled_page(ready, [foreign_event("account_created", uuid7(), payload={"name": "zala"})])
    with ready.read() as conn:
        assert queries.pending_count(conn, "till-test") == 3
    syncstore.set_acked(ready, 2)
    with ready.read() as conn:
        assert queries.pending_count(conn, "till-test") == 1
