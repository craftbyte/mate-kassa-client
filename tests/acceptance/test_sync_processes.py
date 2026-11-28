"""Acceptance 1, 4, 5, 6, 7, 8 and 14: till processes syncing through a server.

Every till is a real `till run` process with its own database, driven over
its local API. Each test runs against the fake server and against the real
one. A till is "offline" while its `link` is down.
"""

import time

import pytest

from .conftest import TillProcess, last_device_seq, server_events, wait_for
from test_sync_servers import fresh


def offline(*tills: TillProcess) -> None:
    for till in tills:
        till.link.set("down")


def online(*tills: TillProcess) -> None:
    """Reconnect the tills and let each see what the others pushed."""
    for till in tills:
        till.link.set("up")
    for till in (*tills, *tills[:-1]):
        till.sync()


def test_1_an_offline_session_arrives_once_and_in_order(make_till, server):
    till = make_till()
    offline(till)

    ana = till.new_account(fresh("ana"))
    till.new_account(fresh("bor"), pin="4821")
    sales = [till.sell(ana if n % 2 else None, qty=1 + n % 3) for n in range(50)]
    topups = [ana.topup(500 + n) for n in range(5)]
    for target in (sales[1], sales[3], topups[0]):
        ana.void(target["id"])
    local = till.events()
    assert [e["type"] for e in local].count("sale") == 50
    assert len(local) == 2 + 1 + 50 + 5 + 3  # the account with a PIN also wrote its pin_set
    assert till.status()["pending"] == 61
    assert last_device_seq(server, till.token) == 0

    till.link.set("up")
    till.sync()

    arrived = server_events(server, till.token, till.device_id)
    assert [e["id"] for e in arrived] == [e["id"] for e in local]
    assert [e["device_seq"] for e in arrived] == list(range(1, 62))
    assert [e["server_seq"] for e in arrived] == sorted({e["server_seq"] for e in arrived})
    assert [e["payload"] for e in arrived] == [e["payload"] for e in local]

    till.sync()  # nothing is sent twice
    assert len(server_events(server, till.token, till.device_id)) == 61
    assert len(till.events()) == 61 and all(e["server_seq"] for e in till.events())


def test_4_two_tills_sell_to_one_account_offline(make_till):
    a, b = make_till(), make_till()
    name = fresh("ana")
    on_a = a.new_account(name)
    online(a, b)
    on_b = b.open(b.find(name)["account_id"])

    offline(a, b)
    spent = 0
    for till, member, product, qty in ((a, on_a, "cola-05", 2), (b, on_b, "mate-05", 1),
                                       (a, a.open(on_a.account_id), "mate-05", 3)):
        spent += till.sell(member, product, qty)["payload"]["total_cents"]
    b.open(on_b.account_id).topup(1000)
    balances = a.open(on_a.account_id).balance(), b.open(on_b.account_id).balance()
    assert balances[0] != balances[1]

    online(a, b)
    assert a.open(on_a.account_id).balance() == b.open(on_b.account_id).balance() == 1000 - spent


def test_5_two_offline_tills_create_the_same_username(make_till):
    a, b = make_till(), make_till()
    offline(a, b)
    name = fresh("ana")
    first = a.new_account(name).account_id
    second = b.new_account(name).account_id
    assert first < second  # UUIDv7: the earlier account has the smaller id
    assert b.find(name)["account_id"] == second  # until the tills have met

    online(b, a)
    for till in (a, b):
        assert till.find(name)["account_id"] == first
        assert till.find(f"{name}#2")["account_id"] == second


def test_6_two_tills_void_the_same_sale(make_till):
    a, b = make_till(), make_till()
    name = fresh("ana")
    on_a = a.new_account(name)
    sale = a.sell(on_a, qty=2)
    online(a, b)
    on_b = b.open(b.find(name)["account_id"])
    assert on_b.balance() == -sale["payload"]["total_cents"]

    offline(a, b)
    a.open(on_a.account_id).void(sale["id"])
    on_b.void(sale["id"])
    online(a, b)

    for till in (a, b):
        account = till.open(on_a.account_id).view()
        assert account["balance_cents"] == 0  # reversed once, not twice
        by_type = {}
        for event in account["events"]:
            by_type.setdefault(event["type"], []).append(event)
        assert len(by_type["void"]) == 2  # both voids are kept; the second changes nothing
        assert by_type["sale"][0]["voided"] is True


def test_7_a_wiped_till_continues_after_the_servers_last_device_seq(make_till, server):
    lost = make_till()
    name = fresh("ana")
    ana = lost.new_account(name)
    ana.topup(1000)
    lost.sell(ana)
    lost.sync()
    balance = ana.balance()
    offline(lost)
    lost.sell(lost.open(ana.account_id))  # never pushed: lost with the SD card, as 3.3 accepts
    lost.close()

    till = make_till(device=lost)  # same device_id and token, empty database
    assert [e["device_seq"] for e in till.events()] == [1, 2, 3]
    member = till.open(till.find(name)["account_id"])
    assert member.balance() == balance

    assert till.sell(member)["device_seq"] == 4
    till.sync()
    assert last_device_seq(server, till.token) == 4
    seqs = [e["device_seq"] for e in server_events(server, till.token, till.device_id)]
    assert seqs == [1, 2, 3, 4]


@pytest.mark.parametrize("server", ["real"], indirect=True)
def test_8_a_price_change_reaches_an_online_till_within_30_seconds(make_till, server):
    """The real server and the real 15-second loop; nothing here asks for a sync."""
    till = make_till(sync=None)
    old_price = till.price("mate-05")
    before = till.sell(None, "mate-05", 2)
    wait_for(lambda: till.status()["pending"] == 0, what="for the sale to be pushed")
    assert till.status()["online"]

    server.set_price("mate-05", old_price + 15)
    changed = time.monotonic()
    wait_for(lambda: till.price("mate-05") == old_price + 15, 30, "for the new price")
    assert time.monotonic() - changed < 30

    after = till.sell(None, "mate-05", 2)
    assert after["payload"]["items"][0]["unit_price_cents"] == old_price + 15
    wait_for(lambda: till.status()["pending"] == 0, what="for the second sale to be pushed")
    recent = {e["id"]: e for e in till.http.get("/api/events/recent").json()["events"]}
    on_server = {e["id"]: e for e in server_events(server, till.token, till.device_id)}
    for stored in (recent[before["id"]], on_server[before["id"]], till.events()[0]):
        assert stored["payload"]["items"][0]["unit_price_cents"] == old_price
        assert stored["payload"]["total_cents"] == 2 * old_price


def test_14_a_pin_set_on_one_till_is_checked_on_another_while_offline(make_till):
    a, b = make_till(), make_till()
    name = fresh("ana")
    ana = a.new_account(name, pin="4821")
    ana.topup(1000)
    online(a, b)
    found = b.find(name)
    assert found["has_pin"] is True

    offline(a, b)
    auth = {"account_id": found["account_id"]}
    refused = b.http.post("/api/auth", json=auth | {"pin": "1284"})
    assert (refused.status_code, refused.json()["error"]) == (401, "wrong_pin")
    missing = b.http.post("/api/auth", json=auth)
    assert (missing.status_code, missing.json()["error"]) == (401, "pin_required")
    assert b.open(found["account_id"], pin="4821").balance() == 1000

    # A PIN changed on one till replaces the old one on the other.
    changed = a.http.post(
        f"/api/accounts/{ana.account_id}/pin",
        json={"pin": "777777", "current_pin": "4821"},
        headers=a.open(ana.account_id, pin="4821").auth,
    )
    assert changed.status_code == 200, changed.text
    online(a, b)
    offline(a, b)
    assert b.http.post("/api/auth", json=auth | {"pin": "4821"}).status_code == 401
    assert b.open(found["account_id"], pin="777777").balance() == 1000
