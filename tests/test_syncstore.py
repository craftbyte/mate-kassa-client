"""The storage functions the sync worker calls (till/syncstore.py)."""

import pytest

from conftest import SNAPSHOT
from helpers import event_count, foreign_event, own_events
from till import queries, syncstore
from till.db import Database
from till.events import InvalidEvent, uuid7
from till.ledger import Ledger, Line

COLA = Line("cola-05", 1)


def without_server_seq(event: dict) -> dict:
    return {key: value for key, value in event.items() if key != "server_seq"}


def test_pending_events_are_own_events_after_the_acked_seq_in_order(ledger: Ledger, ready: Database):
    for _ in range(5):
        ledger.sale("cash", None, [COLA], 250)
    syncstore.apply_pulled_page(ready, [foreign_event("account_created", uuid7(), payload={"name": "zala"})])
    pending = syncstore.pending_events(ready, "till-test")
    assert [e["device_seq"] for e in pending] == [1, 2, 3, 4, 5]
    assert all("server_seq" not in e and "voided" not in e for e in pending)
    assert [e["device_seq"] for e in syncstore.pending_events(ready, "till-test", limit=2)] == [1, 2]

    syncstore.set_acked(ready, 3)
    assert [e["device_seq"] for e in syncstore.pending_events(ready, "till-test")] == [4, 5]
    syncstore.set_acked(ready, 1)  # seq_gap with expected=2: resend from there
    assert [e["device_seq"] for e in syncstore.pending_events(ready, "till-test")] == [2, 3, 4, 5]


def test_a_pushed_pin_set_carries_its_hash(ledger: Ledger, ready: Database):
    pin_hash = "$argon2id$v=19$m=8,t=1,p=1$c2FsdHNhbHQ$aGFzaGhhc2gx"
    ledger.create_account(uuid7(), "ana", pin_hash)
    assert syncstore.pending_events(ready, "till-test")[1]["payload"] == {"pin_hash": pin_hash}


def test_pulled_page_inserts_new_ids_and_only_numbers_known_ones(ledger: Ledger, ready: Database):
    ana = ledger.create_account(uuid7(), "ana").event["account_id"]
    ledger.topup(ana, "cash", 1000)
    own = syncstore.pending_events(ready, "till-test")
    other = foreign_event("topup", ana, 500, {"method": "cash", "amount_cents": 500, "note": "kept"})
    page = [
        {**own[0], "server_seq": 40},
        {**other, "server_seq": 41},
        # A known id whose content differs is still only numbered, never rewritten.
        {**own[1], "amount": 1, "payload": {"method": "cash", "amount_cents": 1}, "server_seq": 42},
    ]
    assert syncstore.apply_pulled_page(ready, page) == 42
    assert syncstore.state(ready).pull_cursor == 42
    assert event_count(ready) == 3
    assert [e["server_seq"] for e in own_events(ready)] == [40, 42]
    assert syncstore.pending_events(ready, "till-other") == [without_server_seq(other)]
    with ready.read() as conn:
        assert queries.get_account(conn, ana).balance_cents == 1500

    assert syncstore.apply_pulled_page(ready, page) == 42  # the same page again changes nothing
    assert syncstore.apply_pulled_page(ready, []) == 42
    with ready.read() as conn:
        assert queries.get_account(conn, ana).balance_cents == 1500


def test_an_invalid_event_stores_nothing_of_its_page(ready: Database):
    good = foreign_event("account_created", uuid7(), payload={"name": "zala"})
    bad = foreign_event("topup", uuid7(), 5, {"method": "cheque", "amount_cents": 5})
    with pytest.raises(InvalidEvent):
        syncstore.apply_pulled_page(ready, [good, bad])
    assert event_count(ready) == 0
    assert syncstore.state(ready).pull_cursor == 0


def test_snapshot_replaces_the_catalogue_as_a_whole(ready: Database, load_catalogue):
    assert syncstore.state(ready).snapshot_version == 7
    load_catalogue(
        version=8,
        locations=[{"id": "kitchen", "name": "Kitchen"}],
        products=[{"id": "tea", "name": "Tea", "price_cents": 90, "barcodes": ["111"],
                   "category": "Drinks", "location_ids": ["kitchen"], "active": True, "sort": 1}],
        topup_presets_cents=[1000],
        bank=None,
    )
    with ready.read() as conn:
        assert [p["id"] for p in queries.products_for_sale(conn)] == ["tea"]
        assert queries.find_barcode(conn, "5901234123457") is None
        assert queries.settings(conn) == {"topup_presets_cents": [1000], "bank": None}
        counts = [conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
                  for t in ("locations", "products", "product_barcodes", "product_locations")]
    assert counts == [1, 1, 1, 1]
    assert syncstore.state(ready).snapshot_version == 8


def test_a_broken_snapshot_leaves_the_old_catalogue(ready: Database):
    broken = {**SNAPSHOT, "version": 9, "products": [{"id": "half"}]}
    with pytest.raises(Exception):
        syncstore.replace_snapshot(ready, broken)
    with ready.read() as conn:
        assert len(queries.products_for_sale(conn)) == 3
    assert syncstore.state(ready).snapshot_version == 7


def test_first_run_starts_numbering_at_one(db: Database, config, clock):
    state = syncstore.state(db)
    assert (state.setup_complete, state.next_device_seq, state.device_no) == (False, 1, None)
    syncstore.store_device_info(db, 12, "kitchen", "Kitchen")
    syncstore.replace_snapshot(db, SNAPSHOT)
    syncstore.complete_setup(db, last_device_seq=0)
    state = syncstore.state(db)
    assert (state.setup_complete, state.next_device_seq, state.acked_device_seq) == (True, 1, 0)
    assert (state.device_no, state.location_id, state.location_name) == (12, "kitchen", "Kitchen")


def test_a_wiped_till_continues_after_the_servers_last_device_seq(db: Database, config, clock):
    """Acceptance 7: the lost till's events come back in the pull; numbering goes on after them."""
    earlier = [
        foreign_event("account_created", uuid7(), payload={"name": f"m{n}"}, device_id="till-test")
        for n in range(3)
    ]
    for seq, event in enumerate(earlier, start=1):
        event["device_seq"] = seq
    syncstore.store_device_info(db, 12, "kitchen", "Kitchen")
    syncstore.apply_pulled_page(db, earlier)
    syncstore.replace_snapshot(db, SNAPSHOT)
    syncstore.complete_setup(db, last_device_seq=3)

    assert syncstore.pending_events(db, "till-test") == []
    ledger = Ledger(db, "till-test", config.ui, clock)
    assert ledger.sale("cash", None, [COLA], 250).event["device_seq"] == 4
    assert [e["device_seq"] for e in syncstore.pending_events(db, "till-test")] == [4]

    syncstore.complete_setup(db, last_device_seq=0)  # a later call changes nothing
    assert syncstore.state(db).next_device_seq == 5


def test_sync_result_keeps_the_last_success_time_through_an_error(db: Database):
    syncstore.record_sync_result(db, "2026-11-25T10:00:00.000Z", None)
    syncstore.record_sync_result(db, "2026-11-25T10:00:15.000Z", "seq_reused: device_seq 4")
    state = syncstore.state(db)
    assert state.last_sync_at == "2026-11-25T10:00:00.000Z"
    assert state.last_sync_error == "seq_reused: device_seq 4"
    syncstore.record_sync_result(db, "2026-11-25T10:00:30.000Z", None)
    assert syncstore.state(db).last_sync_error is None
