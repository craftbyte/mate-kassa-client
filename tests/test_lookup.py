"""The lookup of spec 4.3 and what a scan does to the till (acceptance 9, 21 and 22)."""

import logging
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from conftest import SNAPSHOT, FakeSync
from helpers import FakeClock, event_count, foreign_event
from till import syncstore
from till.app import create_app
from till.config import Config, ReaderConfig
from till.db import Database
from till.events import uuid7
from till.readers.lookup import ScanResult, lookup, make_lookup


def add_account(db: Database, name: str, account_id: str | None = None) -> str:
    """An account that arrived by sync, which is how a clash or a barcode name gets in."""
    account_id = account_id or uuid7()
    syncstore.apply_pulled_page(db, [foreign_event("account_created", account_id, 0, {"name": name})])
    return account_id


def product(product_id: str, *barcodes: str) -> dict:
    return {"id": product_id, "name": product_id, "price_cents": 100, "barcodes": list(barcodes),
            "category": "Test", "location_ids": [], "active": True, "sort": 1}


# --- lookup order ----------------------------------------------------------------------


def test_a_barcode_resolves_to_its_product(ready: Database):
    assert lookup(ready, "5901234123457") == ScanResult("barcode", "5901234123457", product_id="cola-05")


def test_products_resolve_whatever_their_state(ready: Database):
    """Another location's product and an inactive one are still products, not unknown strings."""
    assert lookup(ready, "2000000000015").product_id == "solder"
    assert lookup(ready, "2000000000022").product_id == "old"


def test_a_username_is_trimmed_and_lowercased(ready: Database):
    miha = add_account(ready, "miha")
    for text in ("miha", "MIHA", "  Miha "):
        assert lookup(ready, text) == ScanResult("username", "miha", account_id=miha, has_pin=False)


def test_without_usernames_a_username_scan_is_unknown_but_products_still_resolve(ready: Database):
    """The pcsc card backend opens accounts by a tap, so a scanned username must not."""
    add_account(ready, "miha")
    no_usernames = make_lookup(usernames=False)
    assert no_usernames(ready, "miha") == ScanResult("unknown", "miha")
    assert no_usernames(ready, "5901234123457").product_id == "cola-05"  # a product still scans


def test_the_pcsc_card_backend_wires_a_lookup_that_refuses_usernames(config, sync, clock, ready):
    add_account(ready, "miha")
    pcsc = replace(config, card=ReaderConfig(backend="pcsc"))
    app = create_app(pcsc, sync=sync, readers=[], clock=clock)
    lookup = app.state.services.scans._lookup
    assert lookup(ready, "miha").kind == "unknown"  # a username barcode opens nothing
    assert lookup(ready, "5901234123457").kind == "barcode"  # products still scan


def test_a_barcode_is_matched_exactly(ready: Database, load_catalogue):
    load_catalogue(products=[product("code39", "ABC-123")])
    assert lookup(ready, "ABC-123").kind == "barcode"
    assert lookup(ready, "abc-123").kind == "unknown"
    assert lookup(ready, " ABC-123").kind == "unknown"


def test_usernames_match_the_shown_names_of_a_clash(ready: Database):
    first, second = sorted([uuid7(), uuid7()])
    add_account(ready, "ana", second)
    add_account(ready, "ana", first)
    assert lookup(ready, "ana").account_id == first
    assert lookup(ready, "Ana#2") == ScanResult("username", "ana#2", account_id=second, has_pin=False)
    assert lookup(ready, "ana#3").kind == "unknown"


def test_the_result_says_whether_the_account_has_a_pin(client: TestClient, make_account, ready: Database):
    make_account("ana", pin="1234")
    make_account("bor")
    assert lookup(ready, "ana").has_pin is True
    assert lookup(ready, "bor").has_pin is False


def test_anything_else_is_unknown_with_the_text_as_read(ready: Database):
    assert lookup(ready, " Nobody ") == ScanResult("unknown", " Nobody ")
    assert lookup(ready, "4006381333931") == ScanResult("unknown", "4006381333931")


def test_before_the_first_sync_everything_is_unknown(db: Database):
    assert lookup(db, "5901234123457").kind == "unknown"


# --- the 12 and 13 digit retries -------------------------------------------------------


def test_a_12_digit_miss_is_retried_with_a_leading_zero(ready: Database, load_catalogue):
    load_catalogue(products=[product("ean13", "0036000291452")])
    assert lookup(ready, "036000291452") == ScanResult("barcode", "036000291452", product_id="ean13")


def test_a_13_digit_miss_starting_with_zero_is_retried_without_it(ready: Database):
    assert "012345678905" in SNAPSHOT["products"][2]["barcodes"]
    assert lookup(ready, "0012345678905") == ScanResult("barcode", "0012345678905", product_id="bar")


def test_an_exact_match_comes_before_a_retry(ready: Database, load_catalogue):
    load_catalogue(products=[product("upc", "036000291452"), product("ean", "0036000291452")])
    assert lookup(ready, "036000291452").product_id == "upc"
    assert lookup(ready, "0036000291452").product_id == "ean"


@pytest.mark.parametrize("text", ["5036000291452", "36000291452", "00036000291452", "03600029145x"])
def test_no_other_string_is_retried(ready: Database, load_catalogue, text: str):
    load_catalogue(products=[product("upc", "036000291452"), product("ean", "0036000291453")])
    assert lookup(ready, text).kind == "unknown"


def test_a_retry_still_comes_before_the_username(ready: Database, load_catalogue):
    """A 12-digit username is legal; the product found by the retry wins all the same."""
    load_catalogue(products=[product("ean13", "0036000291452")])
    add_account(ready, "036000291452")
    assert lookup(ready, "036000291452").kind == "barcode"


# --- acceptance 9, through the till ----------------------------------------------------


@pytest.fixture
def till(config: Config, sync: FakeSync, clock: FakeClock, ready: Database) -> Iterator[TestClient]:
    """A ready till with the readers its config names and the real lookup."""
    with TestClient(create_app(config, sync=sync, clock=clock)) as client:
        yield client


def scan(client: TestClient, text: str, source: str = "scanner") -> None:
    assert client.post("/api/sim/scan", json={"text": text, "source": source}).status_code == 202


def test_acceptance_9_a_string_that_is_both_resolves_to_the_product(till: TestClient, ready: Database):
    assert "ana.banana" in SNAPSHOT["products"][2]["barcodes"]
    add_account(ready, "ana.banana")
    assert lookup(ready, "ana.banana") == ScanResult("barcode", "ana.banana", product_id="bar")
    with till.websocket_connect("/ws") as ws:
        ws.receive_json()
        for source in ("scanner", "card"):
            scan(till, "ana.banana", source)
            assert ws.receive_json() == {
                "type": "barcode", "code": "ana.banana", "product_id": "bar", "source": source,
            }


def test_acceptance_9_an_unknown_scan_shows_its_message_and_writes_nothing(till: TestClient, ready: Database):
    events_before = event_count(ready)
    with till.websocket_connect("/ws") as ws:
        ws.receive_json()
        scan(till, "4006381333931", "scanner")
        assert ws.receive_json() == {"type": "unknown", "text": "4006381333931", "source": "scanner"}
        scan(till, "Nobody", "card")  # the UI offers New account with this name
        assert ws.receive_json() == {"type": "unknown", "text": "Nobody", "source": "card"}
    assert event_count(ready) == events_before
    assert till.get("/api/status").json()["pending"] == 0
    assert till.get("/api/accounts", params={"q": ""}).json() == {"accounts": []}


def test_known_scans_write_nothing_either(till: TestClient, ready: Database):
    """A scan only tells the UI; the sale is the UI's request."""
    ana = make_account_on(till, "ana", pin="4321")
    events_before = event_count(ready)
    with till.websocket_connect("/ws") as ws:
        ws.receive_json()
        scan(till, "5901234123457")
        assert ws.receive_json()["product_id"] == "cola-05"
        scan(till, " ANA ", "card")
        assert ws.receive_json() == {
            "type": "username", "name": "ana", "account_id": ana, "has_pin": True, "source": "card",
        }
    assert event_count(ready) == events_before


def make_account_on(client: TestClient, name: str, pin: str | None = None) -> str:
    response = client.post("/api/accounts", json={"name": name, "pin": pin})
    assert response.status_code == 201, response.text
    return response.json()["account"]["account_id"]


# --- repeats ---------------------------------------------------------------------------


def test_a_repeated_username_is_ignored_for_two_seconds(till: TestClient, clock: FakeClock):
    make_account_on(till, "ana")
    make_account_on(till, "bor")
    with till.websocket_connect("/ws") as ws:
        ws.receive_json()

        def scans(*texts_and_sources: tuple[str, str]) -> list[tuple[str, str]]:
            """Scan, then a marker; return (name, source) of the usernames that came through."""
            for text, source in texts_and_sources:
                scan(till, text, source)
            scan(till, "end-marker")
            seen = []
            while (message := ws.receive_json())["type"] != "unknown":
                seen.append((message["name"], message["source"]))
            return seen

        assert scans(("ana", "card"), ("ana", "card"), ("Ana ", "scanner")) == [("ana", "card")]
        clock.advance(1.9)
        assert scans(("ana", "card")) == []  # a card left on the reader keeps the window open
        clock.advance(1.9)
        assert scans(("ana", "card")) == []
        clock.advance(2)
        assert scans(("ana", "card")) == [("ana", "card")]
        # Another username is not a repeat, and going back to the first is not one either.
        assert scans(("bor", "card"), ("ana", "card")) == [("bor", "card"), ("ana", "card")]


def test_repeated_product_scans_are_never_filtered(till: TestClient):
    with till.websocket_connect("/ws") as ws:
        ws.receive_json()
        for _ in range(3):
            scan(till, "5901234123457")
        assert [ws.receive_json()["product_id"] for _ in range(3)] == ["cola-05"] * 3


# --- acceptance 22: no card reader -----------------------------------------------------


def test_acceptance_22_without_a_card_reader_everything_works_through_the_picker(
    config: Config, sync: FakeSync, clock: FakeClock, ready: Database
):
    config = replace(config, card=ReaderConfig(backend="none"))
    with TestClient(create_app(config, sync=sync, clock=clock)) as till:
        assert till.get("/api/status").json()["readers"] == {"scanner": "ok", "card": "disabled"}

        account_id = make_account_on(till, "ana", pin="4321")
        picked = till.get("/api/accounts", params={"q": "an"}).json()["accounts"]
        assert [(a["account_id"], a["has_pin"]) for a in picked] == [(account_id, True)]
        token = till.post("/api/auth", json={"account_id": account_id, "pin": "4321"}).json()["token"]
        auth = {"Authorization": f"Bearer {token}"}

        topup = {"account_id": account_id, "method": "cash", "amount_cents": 1000}
        assert till.post("/api/topups", json=topup, headers=auth).status_code == 201
        sale = {"payment": "balance", "account_id": account_id, "total_cents": 250,
                "items": [{"product_id": "cola-05", "qty": 1}]}
        sold = till.post("/api/sales", json=sale, headers=auth)
        assert (sold.status_code, sold.json()["balance_cents"]) == (201, 750)
        undone = till.post("/api/voids", json={"target_id": sold.json()["event"]["id"]}, headers=auth)
        assert (undone.status_code, undone.json()["balance_cents"]) == (201, 1000)

        with till.websocket_connect("/ws") as ws:  # the scanner still delivers both kinds
            ws.receive_json()
            scan(till, "5901234123457")
            assert ws.receive_json()["type"] == "barcode"
            scan(till, "ana")
            assert ws.receive_json()["account_id"] == account_id


def test_the_status_reports_the_states_of_the_configured_readers(till: TestClient):
    assert till.get("/api/status").json()["readers"] == {"scanner": "ok", "card": "ok"}
    with till.websocket_connect("/ws") as ws:
        assert ws.receive_json()["readers"] == {"scanner": "ok", "card": "ok"}


# --- acceptance 21: nothing from a card is kept ----------------------------------------


def test_acceptance_21_database_events_and_logs_hold_no_card_data(
    till: TestClient, config: Config, ready: Database, caplog
):
    caplog.set_level(logging.DEBUG)
    uid = "04A1B2C3D4E5F6"  # a reader set up wrongly types the card's UID
    stranger = "Card-Holder-Zz"  # a card whose username this till does not know
    account_id = make_account_on(till, "miha")
    events_before = event_count(ready)

    with till.websocket_connect("/ws") as ws:
        ws.receive_json()
        for text in (uid, stranger, "  MiHa", uid):
            scan(till, text, "card")
        kinds = [ws.receive_json()["type"] for _ in range(4)]
    assert kinds == ["unknown", "unknown", "username", "unknown"]

    # The card of a known member is used for a sale: the event names the account, not the card.
    token = till.post("/api/auth", json={"account_id": account_id}).json()["token"]
    sale = {"payment": "balance", "account_id": account_id, "total_cents": 250,
            "items": [{"product_id": "cola-05", "qty": 1}]}
    assert till.post("/api/sales", json=sale, headers={"Authorization": f"Bearer {token}"}).status_code == 201
    assert event_count(ready) == events_before + 1

    ready.checkpoint()
    files = [path for path in Path(config.db_path).parent.iterdir() if path.name.startswith("till.db")]
    stored = b"".join(path.read_bytes() for path in files).lower()
    logs = (caplog.text + "\n".join(record.getMessage() for record in caplog.records)).lower()
    assert b"miha" in stored  # the search works: an account name is there
    for card_data in (uid, stranger):
        assert card_data.lower().encode() not in stored
        assert card_data.lower() not in logs

    with ready.read() as conn:
        tables = [row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
        columns = {column[1] for table in tables for column in conn.execute(f"PRAGMA table_info({table})")}
    # A keyboard-mode card leaves nothing. The `cards` table belongs to the member cards of
    # spec 4.4 and holds the ids the till itself wrote to them, never a UID.
    assert tables.count("cards") == 1
    assert not {name for name in columns if "uid" in name}
    with ready.read() as conn:
        assert conn.execute("SELECT count(*) FROM cards").fetchone()[0] == 0
