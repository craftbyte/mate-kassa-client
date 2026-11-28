"""Acceptance 15 to 18 of the spec: lockout, sessions, PIN hashes and secrets."""

import base64
import hashlib
import hmac
import json
import logging
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from conftest import DEVICE_TOKEN, PEPPER, FakeSync, Member
from helpers import FakeClock, event_count, foreign_event
from till import api, syncstore
from till.app import create_app
from till.config import Config
from till.db import Database
from till.readers.lookup import ScanResult

COLA = {"product_id": "cola-05", "qty": 1}


def error(response) -> tuple[int, str]:
    return response.status_code, response.json()["error"]


def pin_hashes(db: Database) -> set[str]:
    """Every PIN hash the database holds right now, in events and in the projection."""
    with db.read() as conn:
        found = {row[0] for row in conn.execute("SELECT pin_hash FROM accounts")}
        for (payload,) in conn.execute("SELECT payload FROM events WHERE type = 'pin_set'"):
            found.add(json.loads(payload)["pin_hash"])
    return found - {None}


# --- 15: lockout -------------------------------------------------------------------------


def test_15_lockout_doubles_survives_a_restart_and_clears_on_a_correct_pin(
    client: TestClient, make_account, config: Config, clock: FakeClock
):
    ana = make_account("ana", pin="4711")
    wrong = {"account_id": ana.account_id, "pin": "0000"}
    right = {"account_id": ana.account_id, "pin": "4711"}
    for _ in range(4):
        assert error(client.post("/api/auth", json=wrong)) == (401, "wrong_pin")
    assert client.post("/api/auth", json=wrong).json()["retry_after_seconds"] == 60
    assert error(client.post("/api/auth", json=right)) == (423, "locked")
    clock.advance(60)
    assert client.post("/api/auth", json=wrong).json()["retry_after_seconds"] == 120

    # A restart: a new process on the same database.
    restarted = create_app(config, sync=FakeSync(Database(config.db_path)), readers=[], clock=clock)
    with TestClient(restarted) as again:
        locked = again.post("/api/auth", json=right)
        assert error(locked) == (423, "locked") and locked.json()["retry_after_seconds"] == 120
        clock.advance(120)
        assert again.post("/api/auth", json=wrong).json()["retry_after_seconds"] == 240
        clock.advance(240)
        assert again.post("/api/auth", json=right).status_code == 200  # clears the count
        for _ in range(4):
            assert error(again.post("/api/auth", json=wrong)) == (401, "wrong_pin")
        assert again.post("/api/auth", json=wrong).json()["retry_after_seconds"] == 60


# --- 16: sessions --------------------------------------------------------------------------


def account_requests(account_id: str, event_id: str) -> list[tuple[str, str, dict | None]]:
    """Every request that reads or changes an account."""
    sale = {"payment": "balance", "account_id": account_id, "items": [COLA], "total_cents": 250}
    return [
        ("GET", f"/api/accounts/{account_id}", None),
        ("POST", f"/api/accounts/{account_id}", {"name": "stolen"}),
        ("POST", f"/api/accounts/{account_id}/pin", {"pin": "0000", "current_pin": "4711"}),
        ("POST", f"/api/accounts/{account_id}/pin", {"pin": None}),
        ("POST", "/api/sales", sale),
        ("POST", "/api/topups", {"account_id": account_id, "method": "cash", "amount_cents": 500}),
        ("POST", "/api/topups", {"account_id": account_id, "method": "bank", "amount_cents": 500}),
        ("POST", "/api/voids", {"target_id": event_id}),
    ]


def test_16_every_account_request_needs_that_accounts_live_session(
    client: TestClient, make_account, ready: Database, clock: FakeClock
):
    ana = make_account("ana", pin="4711", balance_cents=1000)
    bor = make_account("bor")
    topup_id = client.get(f"/api/accounts/{ana.account_id}", headers=ana.auth).json()["events"][0]["id"]
    clock.advance(31)
    expired = ana.auth
    bor_auth = client.post("/api/auth", json={"account_id": bor.account_id}).json()["token"]
    before = event_count(ready)

    credentials = {
        "none": {},
        "garbage": {"Authorization": "Bearer nonsense"},
        "the account id": {"Authorization": f"Bearer {ana.account_id}"},
        "no scheme": {"Authorization": ana.token},
        "another account": {"Authorization": f"Bearer {bor_auth}"},
        "expired": expired,
    }
    for method, url, body in account_requests(ana.account_id, topup_id):
        for label, headers in credentials.items():
            response = client.request(method, url, json=body, headers=headers)
            assert error(response) == (401, "session_required"), (method, url, label)
            assert "balance_cents" not in response.json() and "events" not in response.json()
    assert event_count(ready) == before
    assert error(client.post("/api/auth", json={"account_id": ana.account_id})) == (401, "pin_required")

    # With the PIN, the same requests go through (the PIN change needs the PIN once more).
    fresh = client.post("/api/auth", json={"account_id": ana.account_id, "pin": "4711"}).json()["token"]
    auth = {"Authorization": f"Bearer {fresh}"}
    statuses = [
        client.request(method, url, json=body, headers=auth).status_code
        for method, url, body in account_requests(ana.account_id, topup_id)
    ]
    assert statuses == [200, 200, 200, 401, 201, 201, 201, 201]


def test_16_the_route_list_is_the_one_this_test_knows():
    """A new route must be sorted into "needs a session" or "public" here, on purpose."""
    need_session = {
        ("GET", "/api/accounts/{account_id}"), ("POST", "/api/accounts/{account_id}"),
        ("POST", "/api/accounts/{account_id}/pin"), ("POST", "/api/topups"),
        ("POST", "/api/sales"), ("POST", "/api/voids"),  # the last two unless it is a cash sale
        ("GET", "/api/auth"),  # the keep-alive: answers only to a live token
        # Writing a member card, and giving that up (tests/test_cards.py checks both).
        ("POST", "/api/accounts/{account_id}/card"), ("DELETE", "/api/accounts/{account_id}/card"),
    }
    public = {
        ("GET", "/api/status"), ("GET", "/api/config"), ("GET", "/api/products"),
        ("GET", "/api/accounts"), ("GET", "/api/events/recent"), ("POST", "/api/auth"),
        ("POST", "/api/accounts"), ("POST", "/api/sync"), ("POST", "/api/sim/scan"),
        ("DELETE", "/api/auth"), ("PUT", "/api/backlight"),  # end a session; dim the screen
    }
    routes = {
        (method, route.path)
        for route in api.router.routes
        for method in getattr(route, "methods", None) or ()
    }
    assert len(routes) == len(api.router.routes) - 1  # all but the WebSocket
    assert routes == need_session | public


def numbers(value) -> set[int]:
    """Every number anywhere in a JSON value."""
    if isinstance(value, dict | list):
        children = value.values() if isinstance(value, dict) else value
        return set().union(*(numbers(child) for child in children))
    return {value} if isinstance(value, int) else set()


def test_16_public_requests_reveal_no_balance(client: TestClient, make_account):
    ana = make_account("ana", pin="4711", balance_cents=45678)
    client.post("/api/sales", json={"payment": "cash", "items": [COLA], "total_cents": 250})
    public = [
        client.get("/api/status"), client.get("/api/config"), client.get("/api/products"),
        client.get("/api/accounts", params={"q": "ana"}), client.get("/api/events/recent"),
        client.post("/api/auth", json={"account_id": ana.account_id, "pin": "0000"}),
        client.post("/api/sync"),
    ]
    for response in public:
        assert "balance_cents" not in response.text
        assert 45678 not in numbers(response.json())
    assert all(e["account_id"] is None for e in public[4].json()["events"])


def test_16_a_session_covers_one_account_only(client: TestClient, make_account):
    ana, bor = make_account("ana", pin="4711"), make_account("bor", balance_cents=500)
    sale = {"payment": "balance", "account_id": bor.account_id, "items": [COLA], "total_cents": 250}
    assert error(client.post("/api/sales", json=sale, headers=ana.auth)) == (401, "session_required")
    topup_id = client.get(f"/api/accounts/{bor.account_id}", headers=bor.auth).json()["events"][0]["id"]
    assert error(client.post("/api/voids", json={"target_id": topup_id}, headers=ana.auth)) == (401, "session_required")


# --- 17: the old hash is gone ---------------------------------------------------------------


def database_bytes(config: Config) -> bytes:
    folder = Path(config.db_path).parent
    return b"".join(path.read_bytes() for path in sorted(folder.glob("till.db*")))


def test_17_after_a_pin_change_the_old_hash_is_gone_from_the_database(
    client: TestClient, make_account, ready: Database, config: Config
):
    ana = make_account("ana", pin="4711")
    (old,) = pin_hashes(ready)
    assert old.encode() in database_bytes(config)

    url = f"/api/accounts/{ana.account_id}/pin"
    assert client.post(url, json={"pin": "1357", "current_pin": "4711"}, headers=ana.auth).status_code == 200
    (new,) = pin_hashes(ready)
    assert new != old
    raw = database_bytes(config)
    assert new.encode() in raw
    digest = old.rsplit("$", 1)[1].encode()
    assert old.encode() not in raw and digest not in raw

    assert client.post(url, json={"pin": None, "current_pin": "1357"}, headers=ana.auth).status_code == 200
    assert pin_hashes(ready) == set()
    assert new.rsplit("$", 1)[1].encode() not in database_bytes(config)


def test_17_a_pulled_pin_change_scrubs_the_old_hash_too(
    client: TestClient, make_account, ready: Database, config: Config
):
    ana = make_account("ana", pin="4711")
    (old,) = pin_hashes(ready)
    elsewhere = "$argon2id$v=19$m=8,t=1,p=1$c2FsdHNhbHQ$ZnJvbWFub3RoZXJ0aWxs"
    syncstore.apply_pulled_page(ready, [foreign_event("pin_set", ana.account_id, payload={"pin_hash": elsewhere})])
    assert pin_hashes(ready) == {elsewhere}
    assert old.rsplit("$", 1)[1].encode() not in database_bytes(config)
    assert error(client.post("/api/auth", json={"account_id": ana.account_id, "pin": "4711"})) == (401, "wrong_pin")


# --- 18: secrets stay out of logs, WebSocket messages and the status ---------------------------


def test_18_pin_pepper_and_hashes_appear_nowhere(
    config: Config, sync: FakeSync, clock: FakeClock, ready: Database, caplog, monkeypatch
):
    def failing(*args):  # a logged exception, to prove below that the log capture works
        raise ValueError("does not fit")

    monkeypatch.setattr("till.upnqr.build_upn_qr", failing)
    pins = ["918273", "645546", "777111"]  # set, changed to, tried wrongly
    seen_hashes: set[str] = set()
    outputs: list[str] = []  # every HTTP response and WebSocket message

    def lookup(db: Database, text: str) -> ScanResult:
        return ScanResult("username", "ana", account_id="x", has_pin=True)

    caplog.set_level(logging.DEBUG)
    app = create_app(config, sync=sync, readers=[], lookup=lookup, clock=clock)
    with TestClient(app, raise_server_exceptions=False) as client, client.websocket_connect("/ws") as ws:

        def call(method: str, url: str, body: dict | None = None, token: str | None = None):
            headers = {"Authorization": f"Bearer {token}"} if token else {}
            response = client.request(method, url, json=body, headers=headers)
            outputs.append(response.text)
            seen_hashes.update(pin_hashes(ready))
            return response

        created = call("POST", "/api/accounts", {"name": "ana", "pin": pins[0]}).json()
        account_id, token = created["account"]["account_id"], created["token"]
        call("POST", "/api/auth", {"account_id": account_id, "pin": pins[2]})
        token = call("POST", "/api/auth", {"account_id": account_id, "pin": pins[0]}).json()["token"]
        call("GET", f"/api/accounts/{account_id}", token=token)
        call("POST", "/api/topups", {"account_id": account_id, "method": "bank", "amount_cents": 500}, token)
        call("POST", f"/api/accounts/{account_id}/pin", {"pin": pins[1], "current_pin": pins[2]}, token)
        call("POST", f"/api/accounts/{account_id}/pin", {"pin": pins[1], "current_pin": pins[0]}, token)
        call("GET", f"/api/accounts/{account_id}", token=token)
        # Malformed requests that carry a PIN: the error must not echo it.
        call("POST", "/api/auth", {"account_id": account_id, "pin": pins[2] + "x"})
        call("POST", "/api/auth", {"account_id": 5, "pin": [pins[2]]})
        call("POST", "/api/accounts", {"name": "a", "pin": pins[2]})
        call("POST", f"/api/accounts/{account_id}/pin", {"pin": pins[2] + "9999999", "current_pin": pins[1]}, token)
        for _ in range(6):  # into the lockout
            call("POST", "/api/auth", {"account_id": account_id, "pin": pins[2]})
        call("POST", "/api/sim/scan", {"text": "ana", "source": "card"})
        call("GET", "/api/status")
        call("GET", "/api/config")
        call("POST", "/api/sync")
        sync.on_change()
        status = client.get("/api/status").text

        ws.send_text("done")  # nothing to answer; then drain what the hub has sent
        client.post("/api/sim/scan", json={"text": "marker", "source": "scanner"})
        while True:
            message = ws.receive_text()
            outputs.append(message)
            if '"scanner"' in message:
                break

    assert len(seen_hashes) == 2 and len(outputs) > 20
    logs = "\n".join(record.getMessage() + str(record.exc_text or "") for record in caplog.records)
    logs += caplog.text
    assert "could not build a payment QR code" in logs  # the capture works

    secrets = set(pins) | seen_hashes | {DEVICE_TOKEN}
    secrets |= {part for phc in seen_hashes for part in phc.split("$")[4:]}  # salt and digest
    secrets |= {PEPPER.hex(), base64.b64encode(PEPPER).decode(), repr(PEPPER), PEPPER.decode("latin-1")}
    for pin in pins:
        secrets.add(hmac.new(PEPPER, f"{account_id}:{pin}".encode(), hashlib.sha256).hexdigest())
    for where, text in [("logs", logs), ("status", status), ("responses and messages", "\n".join(outputs))]:
        for secret in secrets:
            assert secret not in text, f"a secret shows in the {where}"
    assert "pin_hash" not in "\n".join(outputs) + status


def test_18_refusals_and_reprs_carry_no_secret(pins, config: Config):
    from till.errors import Refused
    from till.events import InvalidEvent, uuid7, validate_event

    assert DEVICE_TOKEN not in repr(config) and "pepper=" not in repr(config)
    pin_hash = pins.hash_pin(uuid7(), "918273")
    event = {
        "id": uuid7(), "device_id": "t", "device_seq": 1, "location_id": None,
        "created_at": "2026-11-25T10:00:00.000Z", "type": "pin_set", "account_id": uuid7(),
        "amount": 0, "payload": {"pin_hash": pin_hash},
    }
    assert pin_hash not in repr(validate_event(event))
    with pytest.raises(InvalidEvent) as caught:
        validate_event({**event, "payload": {"pin_hash": pin_hash + "!"}})
    assert pin_hash not in str(caught.value)
    with pytest.raises(InvalidEvent) as caught:
        validate_event({**event, "amount": 1})
    assert pin_hash not in str(caught.value)
    assert issubclass(Refused, Exception)
