"""Acceptance 2: kill the process during a burst of sales.

Four clients sell over HTTP as fast as they can while the backend is killed
(SIGKILL, or TerminateProcess on Windows) at an arbitrary moment. A sale
counts as confirmed once its 201 answer has been read in full, which is when
the UI would show Result.
"""

import random
import threading
import time

import httpx

from .conftest import TillProcess

SALE = {"payment": "cash", "items": [{"product_id": "cola-05", "qty": 1}], "total_cents": 250}
ROUNDS = 4
CLIENTS = 4


def sell_until_dead(till: TillProcess, confirmed: list[dict], refused: list[str]) -> None:
    with httpx.Client(base_url=till.url, timeout=10) as http:
        while True:
            try:
                response = http.post("/api/sales", json=SALE)
                body = response.json()
            except (httpx.TransportError, ValueError):
                return  # killed, perhaps in the middle of the answer: not confirmed
            if response.status_code != 201:
                refused.append(response.text)
                return
            confirmed.append(body["event"])  # list.append is atomic


def test_2_a_kill_during_a_burst_of_sales_loses_nothing_confirmed(seeded_till):
    till = seeded_till()
    confirmed: list[dict] = []
    refused: list[str] = []
    for round_ in range(ROUNDS):
        before = len(confirmed)
        clients = [
            threading.Thread(target=sell_until_dead, args=(till, confirmed, refused))
            for _ in range(CLIENTS)
        ]
        for client in clients:
            client.start()
        # Let the burst get going, then kill at a moment no client can foresee.
        while len(confirmed) < before + 20:
            assert any(client.is_alive() for client in clients), refused or till.log
            time.sleep(0.001)
        time.sleep(random.uniform(0, 0.2))
        till.kill()
        for client in clients:
            client.join(timeout=15)
            assert not client.is_alive()
        assert not refused

        till.start()
        stored = till.events()
        seqs = [event["device_seq"] for event in stored]
        assert seqs == list(range(1, len(stored) + 1)), "a gap or a repeat in device_seq"
        ids = {event["id"] for event in stored}
        assert len(ids) == len(stored)
        missing = [event["id"] for event in confirmed if event["id"] not in ids]
        assert not missing, f"round {round_}: {len(missing)} confirmed sales are gone"
        by_id = {event["id"]: event for event in stored}
        assert all(by_id[e["id"]]["device_seq"] == e["device_seq"] for e in confirmed)
        # At most one sale per client was written but not confirmed before the kill.
        assert len(stored) - len(confirmed) <= CLIENTS * (round_ + 1)

        # The restarted till continues numbering where the log ends.
        next_sale = till.http.post("/api/sales", json=SALE).json()["event"]
        confirmed.append(next_sale)
        assert next_sale["device_seq"] == len(stored) + 1
        assert till.status()["pending"] == len(stored) + 1

    assert len(confirmed) >= ROUNDS * 21
    recent = till.http.get("/api/events/recent").json()["events"]
    assert recent[0]["id"] == confirmed[-1]["id"]
