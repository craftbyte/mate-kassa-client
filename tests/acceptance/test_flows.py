"""Acceptance 9, 16, 20 and 22 at the level of the local API.

The till is a real process; scans go in through the simulator endpoint and
come out as WebSocket messages, exactly as the UI receives them. What the UI
then does with a message is covered by the browser tests.
"""

import json
import subprocess

from helpers import foreign_event
from till import syncstore

from .conftest import TillProcess

COLA = {"product_id": "cola-05", "qty": 2}


def scan(till: TillProcess, ws, text: str, source: str) -> dict:
    """Deliver one string as that reader and return the message the UI gets for it."""
    till.scan(text, source)
    while True:
        message = json.loads(ws.recv(timeout=5))
        if message["type"] != "status":
            return message


def error(response) -> tuple[int, str]:
    return response.status_code, response.json()["error"]


def test_9_unknown_scans_write_nothing_and_a_product_wins_over_a_username(seeded_till):
    till = seeded_till()
    # A username that is also a barcode of the chocolate bar can only come from
    # elsewhere: this till refuses to create it.
    assert error(till.http.post("/api/accounts", json={"name": "ana.banana"})) == (
        409, "name_is_barcode",
    )
    till.kill()
    twin = foreign_event("account_created", "0192f0c1-0000-7000-8000-00000000000a",
                         payload={"name": "ana.banana"})
    syncstore.apply_pulled_page(till.db, [twin])
    till.start()
    assert till.find("ana.banana") is not None
    events = till.db.path.stat().st_size, len(till.events())

    with till.messages() as ws:
        for source in ("scanner", "card"):
            assert scan(till, ws, "ana.banana", source) == {
                "type": "barcode", "code": "ana.banana", "product_id": "bar", "source": source,
            }
            assert scan(till, ws, "No Such Thing 42", source) == {
                "type": "unknown", "text": "No Such Thing 42", "source": source,
            }
    assert (till.db.path.stat().st_size, len(till.events())) == events
    assert till.status()["pending"] == 0
    assert b"No Such Thing 42" not in till.disk_bytes()


def test_16_20_a_scanned_username_charges_the_account_only_after_its_pin(seeded_till):
    till = seeded_till()
    eva = till.new_account("eva", pin="4821").account_id
    bor = till.new_account("bor").account_id
    sale = {"payment": "balance", "items": [COLA], "total_cents": 500}

    with till.messages() as ws:
        from_card = scan(till, ws, "eva", "card")
        from_code = scan(till, ws, " BOR ", "scanner")  # a printed username code
    assert from_card == {
        "type": "username", "name": "eva", "account_id": eva, "has_pin": True, "source": "card",
    }
    assert from_code == {
        "type": "username", "name": "bor", "account_id": bor, "has_pin": False,
        "source": "scanner",
    }

    # The card names the account and nothing more: without the PIN, no session,
    # and without a session nothing of the account can be read or charged.
    assert error(till.http.post("/api/auth", json={"account_id": eva})) == (401, "pin_required")
    wrong = till.http.post("/api/auth", json={"account_id": eva, "pin": "1284"})
    assert error(wrong) == (401, "wrong_pin")
    for headers in ({}, {"Authorization": "Bearer made-up"}, till.open(bor).auth):
        assert error(till.http.get(f"/api/accounts/{eva}", headers=headers)) == (
            401, "session_required",
        )
        refused = till.http.post("/api/sales", json=sale | {"account_id": eva}, headers=headers)
        assert error(refused) == (401, "session_required")
        topup = {"account_id": eva, "method": "cash", "amount_cents": 500}
        assert error(till.http.post("/api/topups", json=topup, headers=headers)) == (
            401, "session_required",
        )
    assert [e["type"] for e in till.events()] == ["account_created", "pin_set", "account_created"]

    member = till.open(eva, pin="4821")
    charged = till.http.post("/api/sales", json=sale | {"account_id": eva}, headers=member.auth)
    assert charged.status_code == 201
    assert charged.json()["event"]["amount"] == -500 and charged.json()["balance_cents"] == -500

    # No PIN: the scan alone opens the account, and the sale is written at once.
    paid = till.http.post(
        "/api/sales", json=sale | {"account_id": bor}, headers=till.open(bor).auth
    )
    assert paid.status_code == 201 and paid.json()["balance_cents"] == -500


def test_22_without_a_card_reader_every_flow_works_through_the_picker(seeded_till):
    till = seeded_till(card="none")
    assert till.status()["readers"] == {"scanner": "ok", "card": "disabled"}
    assert till.http.get("/api/config").json()["simulator"] is True

    till.new_account("eva", pin="4821")
    till.new_account("bor")
    picked = {account["name"]: account for account in
              till.http.get("/api/accounts", params={"q": ""}).json()["accounts"]}
    assert set(picked) == {"eva", "bor"} and picked["eva"]["has_pin"] and not picked["bor"]["has_pin"]

    eva = till.open(picked["eva"]["account_id"], pin="4821")
    eva.topup(2000)
    bank = eva.topup(1000, method="bank")
    assert bank["payload"]["reference"].startswith("SI11")
    sale = till.sell(eva, qty=2)
    assert eva.balance() == 3000 - 500
    eva.void(sale["id"])
    assert eva.balance() == 3000

    bor = till.open(picked["bor"]["account_id"])
    till.sell(bor)
    renamed = till.http.post(f"/api/accounts/{bor.account_id}", json={"name": "boris"},
                             headers=bor.auth)
    assert renamed.status_code == 200 and till.find("boris") is not None
    set_pin = till.http.post(f"/api/accounts/{bor.account_id}/pin", json={"pin": "135790"},
                             headers=bor.auth)
    assert set_pin.status_code == 200 and till.find("boris")["has_pin"] is True

    cash = till.sell(None)
    recent = till.http.get("/api/events/recent").json()["events"]
    assert recent[0]["id"] == cash["id"]
    assert till.http.post("/api/voids", json={"target_id": cash["id"]}).status_code == 201

    with till.messages() as ws:  # the scanner still reads products and username codes
        assert scan(till, ws, "5901234123457", "scanner")["product_id"] == "cola-05"
        assert scan(till, ws, "eva", "scanner")["type"] == "username"


def test_a_reader_config_that_cannot_work_ends_with_a_message(tmp_path):
    till = TillProcess(tmp_path, "http://127.0.0.1:9", "till-test", "token", card="evdev")
    run = subprocess.run(till.command("run"), capture_output=True, text=True, timeout=30)
    till.close()
    assert run.returncode == 2
    assert run.stderr.startswith("till: ") and "Traceback" not in run.stderr
    assert "[card]" in run.stderr and "device" in run.stderr
