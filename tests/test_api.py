"""The local HTTP and WebSocket API (spec 3.5)."""

from dataclasses import replace

from fastapi.testclient import TestClient

from conftest import DEVICE_TOKEN, FakeSync
from helpers import FakeClock, event_count, foreign_event, own_events
from till import syncstore
from till.app import create_app
from till.db import Database
from till.epcqr import EpcQr
from till.events import uuid7
from till.readers.lookup import ScanResult
from till.upnqr import UpnQr

COLA = {"product_id": "cola-05", "qty": 2}
CASH_SALE = {"payment": "cash", "items": [COLA], "total_cents": 500}


def error(response) -> tuple[int, str]:
    return response.status_code, response.json()["error"]


# --- status, config, catalogue ---------------------------------------------------------


def test_the_ui_is_served_from_the_package(client: TestClient):
    response = client.get("/")
    assert response.status_code == 200 and "<html" in response.text


def test_status(client: TestClient, sync: FakeSync):
    assert client.get("/api/status").json() == {
        "online": False, "setup_complete": True, "last_sync_at": None, "last_error": None,
        "clock_diff_seconds": 0.5, "pending": 0, "pull_cursor": 0, "snapshot_version": 7,
        "readers": {"scanner": "disabled", "card": "disabled"},
        "location": {"id": "kitchen", "name": "Kitchen"},
    }
    client.post("/api/sales", json=CASH_SALE)
    sync.online = True
    status = client.get("/api/status").json()
    assert (status["online"], status["pending"]) == (True, 1)


def test_a_till_before_its_first_sync_says_so_and_writes_nothing(fresh_client: TestClient, db: Database):
    status = fresh_client.get("/api/status").json()
    assert (status["setup_complete"], status["location"]) == (False, {"id": None, "name": None})
    assert fresh_client.get("/api/products").json() == {"products": []}
    assert error(fresh_client.post("/api/accounts", json={"name": "ana"})) == (503, "setting_up")
    assert event_count(db) == 0


def test_config_for_the_ui(client: TestClient, load_catalogue):
    body = client.get("/api/config").json()
    assert body == {
        "language": "en", "simulator": True,
        "ui": {
            "cart_idle_seconds": 60, "dim_after_minutes": 10, "sound": True,
            "topup_min_cents": 100, "topup_max_cents": 50000, "session_idle_seconds": 30,
        },
        "topup_presets_cents": [500, 1000, 2000, 5000], "bank_enabled": True,
        "card_binding": False,
        "device": {"device_id": "till-test", "device_no": 12, "version": body["device"]["version"]},
    }
    assert DEVICE_TOKEN not in str(body)
    load_catalogue(bank=None)
    assert client.get("/api/config").json()["bank_enabled"] is False


def test_products(client: TestClient):
    products = client.get("/api/products").json()["products"]
    assert [p["id"] for p in products] == ["mate-05", "cola-05", "bar"]
    assert products[1] == {
        "id": "cola-05", "name": "Cola 0.5 l", "price_cents": 250, "category": "Drinks",
        "sort": 20, "barcodes": ["5901234123457"],
    }


def test_sync_now_asks_the_worker(client: TestClient, sync: FakeSync):
    response = client.post("/api/sync")
    assert response.status_code == 202 and response.json()["online"] is False
    assert sync.cycles_requested == 1


# --- accounts and sessions ----------------------------------------------------------------


def test_search_has_no_balances(client: TestClient, make_account):
    make_account("ana", pin="1234", balance_cents=500)
    bor = make_account("bor")
    found = client.get("/api/accounts", params={"q": "a"}).json()
    assert [(a["name"], a["has_pin"]) for a in found["accounts"]] == [("ana", True)]
    assert set(found["accounts"][0]) == {"account_id", "name", "has_pin"}
    everyone = client.get("/api/accounts").json()["accounts"]
    assert [a["name"] for a in everyone] == ["bor", "ana"]  # used most recently first
    assert everyone[0]["account_id"] == bor.account_id


def test_create_account_returns_the_event_a_session_and_no_hash(client: TestClient, ready: Database):
    response = client.post("/api/accounts", json={"name": " Ana ", "pin": "1234"})
    assert response.status_code == 201
    body = response.json()
    assert set(body) == {"event", "balance_cents", "account", "token"}
    assert body["event"]["type"] == "account_created" and body["event"]["payload"] == {"name": "ana"}
    assert body["balance_cents"] == 0
    assert body["account"] == {"account_id": body["event"]["account_id"], "name": "ana", "has_pin": True}
    assert [e["type"] for e in own_events(ready)] == ["account_created", "pin_set"]
    auth = {"Authorization": f"Bearer {body['token']}"}
    assert client.get(f"/api/accounts/{body['account']['account_id']}", headers=auth).status_code == 200


def test_create_account_refusals(client: TestClient, make_account, ready: Database):
    make_account("ana")
    assert error(client.post("/api/accounts", json={"name": "ANA"})) == (409, "name_taken")
    assert error(client.post("/api/accounts", json={"name": "a"})) == (422, "invalid_name")
    assert error(client.post("/api/accounts", json={"name": "ana.banana"})) == (409, "name_is_barcode")
    for pin in ("123", "1234567890123", "12a4", "١٢٣٤", ""):
        assert error(client.post("/api/accounts", json={"name": "bor", "pin": pin})) == (422, "invalid_request")
    assert event_count(ready) == 1


def test_auth_without_a_pin_opens_straight_away(client: TestClient, make_account):
    ana = make_account("ana")
    response = client.post("/api/auth", json={"account_id": ana.account_id})
    assert response.status_code == 200
    body = response.json()
    assert body["expires_in_seconds"] == 30
    assert body["account"] == {"account_id": ana.account_id, "name": "ana", "has_pin": False}
    assert body["token"] != ana.token  # every auth is a new session


def test_auth_with_a_pin(client: TestClient, make_account, ready: Database):
    ana = make_account("ana", pin="1234")
    before = event_count(ready)
    assert error(client.post("/api/auth", json={"account_id": ana.account_id})) == (401, "pin_required")
    assert error(client.post("/api/auth", json={"account_id": ana.account_id, "pin": "9999"})) == (401, "wrong_pin")
    assert error(client.post("/api/auth", json={"account_id": uuid7(), "pin": "1234"})) == (404, "unknown_account")
    good = client.post("/api/auth", json={"account_id": ana.account_id, "pin": "1234"})
    assert good.status_code == 200 and good.json()["account"]["has_pin"] is True
    assert event_count(ready) == before  # auth writes no event


def test_auth_reports_the_lockout_time_left(client: TestClient, make_account, clock: FakeClock):
    ana = make_account("ana", pin="1234")
    wrong = {"account_id": ana.account_id, "pin": "0000"}
    for _ in range(4):
        assert error(client.post("/api/auth", json=wrong)) == (401, "wrong_pin")
    locked = client.post("/api/auth", json=wrong)
    assert error(locked) == (423, "locked") and locked.json()["retry_after_seconds"] == 60
    clock.advance(20)
    for body in ({"account_id": ana.account_id, "pin": "1234"}, {"account_id": ana.account_id}):
        still = client.post("/api/auth", json=body)
        assert error(still) == (423, "locked") and still.json()["retry_after_seconds"] == 40
    clock.advance(40)
    assert client.post("/api/auth", json={"account_id": ana.account_id, "pin": "1234"}).status_code == 200


def test_a_session_expires_after_thirty_idle_seconds(client: TestClient, make_account, clock: FakeClock):
    ana = make_account("ana")
    url = f"/api/accounts/{ana.account_id}"
    for _ in range(3):  # each use restarts the 30 seconds
        clock.advance(29)
        assert client.get(url, headers=ana.auth).status_code == 200
    clock.advance(31)
    assert error(client.get(url, headers=ana.auth)) == (401, "session_required")
    assert error(client.get(url, headers=ana.auth)) == (401, "session_required")  # and stays dead


def test_a_session_is_kept_alive_by_the_ui_and_ended_on_done(client: TestClient, make_account, clock: FakeClock):
    ana = make_account("ana", pin="1234")
    url = f"/api/accounts/{ana.account_id}"
    for _ in range(3):  # touches that make no other request (spec 5.2: still "Paying as")
        clock.advance(29)
        kept = client.get("/api/auth", headers=ana.auth)
        assert kept.json() == {"account_id": ana.account_id, "expires_in_seconds": 30}
    assert client.get(url, headers=ana.auth).status_code == 200
    assert error(client.get("/api/auth")) == (401, "session_required")

    bor = make_account("bor")
    assert client.delete("/api/auth", headers=ana.auth).status_code == 200  # Done, or the sale
    assert error(client.get(url, headers=ana.auth)) == (401, "session_required")
    assert error(client.get("/api/auth", headers=ana.auth)) == (401, "session_required")
    assert client.delete("/api/auth", headers=ana.auth).status_code == 200  # ending twice is fine
    assert client.delete("/api/auth").status_code == 200
    assert client.get(f"/api/accounts/{bor.account_id}", headers=bor.auth).status_code == 200  # untouched


def test_a_session_does_not_outlive_a_clock_set_back(client: TestClient, make_account, clock: FakeClock):
    ana = make_account("ana")
    clock.advance(-3600)
    assert error(client.get(f"/api/accounts/{ana.account_id}", headers=ana.auth)) == (401, "session_required")


def test_the_lockout_ends_when_the_pin_is_cleared_and_set_again(
    client: TestClient, make_account, ready: Database, clock: FakeClock
):
    """The forgotten-PIN path of spec 5.3, through the API."""
    ana = make_account("ana", pin="1234")
    for _ in range(5):
        client.post("/api/auth", json={"account_id": ana.account_id, "pin": "0000"})
    cleared = foreign_event("pin_set", ana.account_id, payload={"pin_hash": None}, device_id="server")
    syncstore.apply_pulled_page(ready, [cleared])

    token = client.post("/api/auth", json={"account_id": ana.account_id}).json()["token"]
    auth = {"Authorization": f"Bearer {token}"}
    assert client.post(f"/api/accounts/{ana.account_id}/pin", json={"pin": "5678"}, headers=auth).status_code == 200
    assert client.post("/api/auth", json={"account_id": ana.account_id, "pin": "5678"}).status_code == 200
    assert error(client.post("/api/auth", json={"account_id": ana.account_id, "pin": "0000"})) == (401, "wrong_pin")


def test_backlight(config, sync, clock, ready: Database, tmp_path, caplog):
    (tmp_path / "max_brightness").write_text("255\n")
    brightness = tmp_path / "brightness"
    lit = replace(config, backlight=str(tmp_path))
    with TestClient(create_app(lit, sync=sync, readers=[], clock=clock)) as client:
        assert client.put("/api/backlight", json={"dimmed": True}).status_code == 200
        assert brightness.read_text() == "25"
        assert client.put("/api/backlight", json={"dimmed": False}).status_code == 200
        assert brightness.read_text() == "255"

    gone = replace(config, backlight=str(tmp_path / "missing"))
    with TestClient(create_app(gone, sync=sync, readers=[], clock=clock)) as client:
        assert client.put("/api/backlight", json={"dimmed": True}).status_code == 200  # only logged
    assert "cannot set the backlight" in caplog.text


def test_backlight_without_one_configured_does_nothing(client: TestClient):
    assert client.put("/api/backlight", json={"dimmed": True}).status_code == 200


def test_account_detail(client: TestClient, make_account):
    ana = make_account("ana", pin="1234", balance_cents=1000)
    sale = client.post(
        "/api/sales", headers=ana.auth,
        json={"payment": "balance", "account_id": ana.account_id, "items": [COLA], "total_cents": 500},
    ).json()
    client.post("/api/voids", json={"target_id": sale["event"]["id"]}, headers=ana.auth)
    body = client.get(f"/api/accounts/{ana.account_id}", headers=ana.auth).json()
    assert {k: v for k, v in body.items() if k != "events"} == {
        "account_id": ana.account_id, "name": "ana", "has_pin": True, "active": True,
        "balance_cents": 1000,
    }
    assert [(e["type"], e["voided"]) for e in body["events"]] == [
        ("void", False), ("sale", True), ("topup", False), ("pin_set", False),
        ("account_created", False),
    ]
    assert body["events"][3]["payload"] == {"has_pin": True}


def test_rename(client: TestClient, make_account):
    ana = make_account("ana")
    url = f"/api/accounts/{ana.account_id}"
    response = client.post(url, json={"name": "Anja"}, headers=ana.auth)
    assert response.status_code == 200
    assert response.json()["event"]["payload"] == {"name": "anja"}
    assert response.json()["balance_cents"] == 0
    assert client.get(url, headers=ana.auth).json()["name"] == "anja"
    assert error(client.post(url, json={"name": "anja"}, headers=ana.auth)) == (409, "name_taken")


def test_pin_set_change_and_remove(client: TestClient, make_account, ready: Database):
    ana = make_account("ana")
    url = f"/api/accounts/{ana.account_id}/pin"
    assert error(client.post(url, json={"pin": None}, headers=ana.auth)) == (409, "no_pin")

    # A first PIN needs only the session.
    first = client.post(url, json={"pin": "1234"}, headers=ana.auth)
    assert first.status_code == 200
    assert first.json()["event"]["type"] == "pin_set"
    assert first.json()["event"]["payload"] == {"has_pin": True}
    assert first.json()["balance_cents"] == 0

    # Changing or removing it needs the current PIN again, inside the session too.
    assert error(client.post(url, json={"pin": "5678"}, headers=ana.auth)) == (401, "pin_required")
    assert error(client.post(url, json={"pin": None}, headers=ana.auth)) == (401, "pin_required")
    assert error(client.post(url, json={"pin": "5678", "current_pin": "0000"}, headers=ana.auth)) == (401, "wrong_pin")
    assert client.post(url, json={"pin": "5678", "current_pin": "1234"}, headers=ana.auth).status_code == 200
    assert error(client.post("/api/auth", json={"account_id": ana.account_id, "pin": "1234"})) == (401, "wrong_pin")
    assert client.post("/api/auth", json={"account_id": ana.account_id, "pin": "5678"}).status_code == 200

    removed = client.post(url, json={"pin": None, "current_pin": "5678"}, headers=ana.auth)
    assert removed.json()["event"]["payload"] == {"has_pin": False}
    assert client.post("/api/auth", json={"account_id": ana.account_id}).status_code == 200
    assert [e["type"] for e in own_events(ready)] == ["account_created"] + ["pin_set"] * 3


def test_wrong_current_pins_count_towards_the_lockout(client: TestClient, make_account):
    ana = make_account("ana", pin="1234")
    url = f"/api/accounts/{ana.account_id}/pin"
    for _ in range(4):
        assert error(client.post(url, json={"pin": None, "current_pin": "0000"}, headers=ana.auth)) == (401, "wrong_pin")
    assert error(client.post(url, json={"pin": None, "current_pin": "0000"}, headers=ana.auth)) == (423, "locked")
    assert error(client.post(url, json={"pin": None, "current_pin": "1234"}, headers=ana.auth)) == (423, "locked")


# --- sales, top-ups, voids ----------------------------------------------------------------


def test_cash_sale_needs_no_session(client: TestClient, sync: FakeSync, ready: Database):
    response = client.post("/api/sales", json=CASH_SALE)
    assert response.status_code == 201
    body = response.json()
    assert set(body) == {"event", "balance_cents"}
    assert body["balance_cents"] is None
    assert body["event"]["payload"]["items"] == [
        {"product_id": "cola-05", "name": "Cola 0.5 l", "qty": 2, "unit_price_cents": 250}
    ]
    assert sync.cycles_requested == 1  # the sync worker is woken after a local event
    assert own_events(ready)[0]["id"] == body["event"]["id"]  # committed before the answer


def test_balance_sale_with_a_custom_amount(client: TestClient, make_account):
    ana = make_account("ana", balance_cents=1000)
    custom = {"product_id": None, "qty": 1, "name": "Custom", "unit_price_cents": 70}
    sale = {"payment": "balance", "account_id": ana.account_id, "items": [COLA, custom], "total_cents": 570}
    response = client.post("/api/sales", json=sale, headers=ana.auth)
    assert response.status_code == 201
    assert response.json()["balance_cents"] == 430
    assert response.json()["event"]["amount"] == -570


def test_sale_refusals(client: TestClient, make_account, ready: Database):
    ana = make_account("ana")
    stale = client.post("/api/sales", json={**CASH_SALE, "total_cents": 400})
    assert error(stale) == (409, "total_mismatch") and stale.json()["total_cents"] == 500
    assert error(client.post("/api/sales", json={**CASH_SALE, "items": []})) == (422, "invalid_request")
    assert error(client.post("/api/sales", json={**CASH_SALE, "items": [{"product_id": "cola-05", "qty": 0}]})) == (422, "invalid_request")
    assert error(client.post("/api/sales", json={**CASH_SALE, "items": [{"product_id": "x", "qty": 1}]})) == (409, "unknown_product")
    assert error(client.post("/api/sales", json={**CASH_SALE, "payment": "balance"})) == (422, "invalid_request")
    with_account = {**CASH_SALE, "account_id": ana.account_id}
    assert error(client.post("/api/sales", json=with_account, headers=ana.auth)) == (422, "invalid_request")
    assert event_count(ready) == 1


def test_cash_topup(client: TestClient, make_account):
    ana = make_account("ana")
    topup = {"account_id": ana.account_id, "method": "cash", "amount_cents": 2000}
    response = client.post("/api/topups", json=topup, headers=ana.auth)
    assert response.status_code == 201
    assert response.json()["balance_cents"] == 2000 and response.json()["qr"] is None
    out_of_range = client.post("/api/topups", json={**topup, "amount_cents": 50}, headers=ana.auth)
    assert error(out_of_range) == (422, "amount_out_of_range")
    assert (out_of_range.json()["min_cents"], out_of_range.json()["max_cents"]) == (100, 50000)


def test_bank_topup_returns_both_qr_codes_and_the_texts(client: TestClient, make_account, monkeypatch):
    seen = []

    def fake_upn(bank, account_name, amount_cents, reference):
        seen.append((bank["iban"], account_name, amount_cents, reference))
        return UpnQr(fields=(), text="", svg="<svg>upn</svg>")

    def fake_epc(bank, account_name, amount_cents, reference):
        seen.append((bank["iban"], account_name, amount_cents, reference))
        return EpcQr(lines=(), text="", svg="<svg>epc</svg>")

    monkeypatch.setattr("till.upnqr.build_upn_qr", fake_upn)
    monkeypatch.setattr("till.epcqr.build_epc_qr", fake_epc)
    ana = make_account("ana")
    topup = {"account_id": ana.account_id, "method": "bank", "amount_cents": 2000}
    response = client.post("/api/topups", json=topup, headers=ana.auth)
    assert response.status_code == 201
    body = response.json()
    assert body["event"]["payload"] == {"method": "bank", "amount_cents": 2000, "reference": "SI11124-27"}
    assert body["balance_cents"] == 2000
    assert body["qr"] == {
        "upn_svg": "<svg>upn</svg>", "epc_svg": "<svg>epc</svg>", "amount_cents": 2000,
        "iban": "SI56 0203 6025 3863 406", "reference": "SI11124-27", "recipient_name": "Hackspace",
    }
    assert seen == [("SI56 0203 6025 3863 406", "ana", 2000, "SI11124-27")] * 2


def test_bank_topup_is_written_even_when_a_code_cannot_be_built(
    client: TestClient, make_account, ready: Database, monkeypatch
):
    def failing(*args):
        raise ValueError("does not fit")

    monkeypatch.setattr("till.upnqr.build_upn_qr", failing)
    monkeypatch.setattr("till.epcqr.build_epc_qr", failing)
    ana = make_account("ana")
    topup = {"account_id": ana.account_id, "method": "bank", "amount_cents": 2000}
    response = client.post("/api/topups", json=topup, headers=ana.auth)
    assert response.status_code == 201
    assert response.json()["qr"]["upn_svg"] is None and response.json()["qr"]["epc_svg"] is None
    assert response.json()["qr"]["reference"] == own_events(ready)[-1]["payload"]["reference"]


def test_bank_topup_is_refused_when_bank_is_off(client: TestClient, make_account, load_catalogue):
    ana = make_account("ana")
    load_catalogue(bank=None)
    topup = {"account_id": ana.account_id, "method": "bank", "amount_cents": 2000}
    assert error(client.post("/api/topups", json=topup, headers=ana.auth)) == (409, "bank_disabled")


def test_void_a_recent_cash_sale_and_list_it(client: TestClient):
    sale = client.post("/api/sales", json=CASH_SALE).json()["event"]
    recent = client.get("/api/events/recent").json()["events"]
    assert [(e["id"], e["voided"]) for e in recent] == [(sale["id"], False)]
    void = client.post("/api/voids", json={"target_id": sale["id"], "reason": "mistake"})
    assert void.status_code == 201
    assert void.json()["event"]["payload"] == {"target_id": sale["id"], "reason": "mistake"}
    assert void.json()["balance_cents"] is None
    assert client.get("/api/events/recent").json()["events"][0]["voided"] is True
    assert error(client.post("/api/voids", json={"target_id": sale["id"]})) == (409, "already_voided")
    assert error(client.post("/api/voids", json={"target_id": uuid7()})) == (404, "unknown_event")


def test_void_an_account_event_with_its_session(client: TestClient, make_account):
    ana = make_account("ana", balance_cents=1000)
    topup = client.get(f"/api/accounts/{ana.account_id}", headers=ana.auth).json()["events"][0]
    void = client.post("/api/voids", json={"target_id": topup["id"]}, headers=ana.auth)
    assert void.status_code == 201 and void.json()["balance_cents"] == 0


def test_errors_have_one_shape(client: TestClient):
    response = client.post("/api/sales", content=b"{not json", headers={"Content-Type": "application/json"})
    assert response.status_code == 422
    assert set(response.json()) == {"error", "detail"} and response.json()["error"] == "invalid_request"


# --- WebSocket and readers -------------------------------------------------------------


def test_websocket_sends_the_status_first_and_after_each_event(client: TestClient):
    with client.websocket_connect("/ws") as ws:
        first = ws.receive_json()
        assert first == {"type": "status", **client.get("/api/status").json()}
        client.post("/api/sales", json=CASH_SALE)
        assert ws.receive_json()["pending"] == 1


def test_websocket_reports_sync_changes(client: TestClient, sync: FakeSync):
    with client.websocket_connect("/ws") as ws, client.websocket_connect("/ws") as second:
        ws.receive_json(), second.receive_json()
        sync.online = True
        sync.on_change()  # what the worker calls after a cycle, from any thread
        for socket in (ws, second):  # a broadcast
            message = socket.receive_json()
            assert (message["type"], message["online"]) == ("status", True)


def test_injected_scans_reach_the_ui_through_the_lookup(config, sync, clock: FakeClock, ready: Database):
    def lookup(db: Database, text: str) -> ScanResult:
        if text == "5901234123457":
            return ScanResult("barcode", text, product_id="cola-05")
        if text.strip().lower() == "ana":
            return ScanResult("username", "ana", account_id="id-of-ana", has_pin=True)
        return ScanResult("unknown", text)

    app = create_app(config, sync=sync, readers=[], lookup=lookup, clock=clock)
    with TestClient(app) as client, client.websocket_connect("/ws") as ws:
        ws.receive_json()

        def scan(text: str, source: str) -> None:
            assert client.post("/api/sim/scan", json={"text": text, "source": source}).status_code == 202

        scan("5901234123457", "scanner")
        assert ws.receive_json() == {
            "type": "barcode", "code": "5901234123457", "product_id": "cola-05", "source": "scanner",
        }
        scan("5901234123457", "scanner")  # repeated product scans are not filtered
        assert ws.receive_json()["type"] == "barcode"

        scan(" Ana ", "card")
        assert ws.receive_json() == {
            "type": "username", "name": "ana", "account_id": "id-of-ana", "has_pin": True, "source": "card",
        }
        scan("ana", "scanner")  # the same username within 2 seconds is ignored
        scan("nobody", "card")
        assert ws.receive_json() == {"type": "unknown", "text": "nobody", "source": "card"}
        clock.advance(2)
        scan("ana", "scanner")
        assert ws.receive_json()["source"] == "scanner"

        assert error(client.post("/api/sim/scan", json={"text": "x", "source": "nfc"})) == (422, "invalid_request")
    assert event_count(ready) == 0  # a scan writes nothing


def test_the_inject_endpoint_exists_in_simulator_mode_only(config, sync, clock, ready: Database):
    from dataclasses import replace

    from till.config import ReaderConfig

    real = replace(config, barcode=ReaderConfig(backend="evdev"), card=ReaderConfig(backend="none"))
    with TestClient(create_app(real, sync=sync, readers=[], clock=clock)) as client:
        assert client.post("/api/sim/scan", json={"text": "x1", "source": "card"}).status_code == 404
        assert client.get("/api/config").json()["simulator"] is False


class FakeReader:
    """A reader the test drives by hand."""

    def __init__(self, source: str) -> None:
        self.source = source
        self.state = "offline"
        self.started = self.stopped = False

    async def start(self, on_scan, on_state) -> None:
        self.on_scan, self.on_state, self.started = on_scan, on_state, True

    async def stop(self) -> None:
        self.stopped = True


def test_readers_are_started_report_their_state_and_deliver_scans(config, sync, clock, ready: Database):
    scanner = FakeReader("scanner")
    app = create_app(config, sync=sync, readers=[scanner], clock=clock)
    with TestClient(app) as client, client.websocket_connect("/ws") as ws:
        assert scanner.started
        assert ws.receive_json()["readers"] == {"scanner": "offline", "card": "disabled"}
        scanner.state = "ok"
        scanner.on_state()
        assert ws.receive_json()["readers"] == {"scanner": "ok", "card": "disabled"}
        client.portal.call(scanner.on_scan, "whatever")
        assert ws.receive_json() == {"type": "unknown", "text": "whatever", "source": "scanner"}
    assert scanner.stopped


def test_pulled_events_show_in_the_account(client: TestClient, make_account, ready: Database):
    ana = make_account("ana")
    syncstore.apply_pulled_page(
        ready, [foreign_event("topup", ana.account_id, 700, {"method": "cash", "amount_cents": 700})]
    )
    body = client.get(f"/api/accounts/{ana.account_id}", headers=ana.auth).json()
    assert body["balance_cents"] == 700 and body["events"][0]["device_id"] == "till-other"
