"""When cycles run (spec 3.2), and the worker inside the running app."""

import time
from collections.abc import Callable, Iterator

import pytest
from fastapi.testclient import TestClient

from conftest import DEVICE_TOKEN
from fake_server import FakeServer
from till.app import create_app
from till.config import Config, SyncConfig
from till.db import Database
from till.sync import HttpSync, build_sync_worker
from till.sync.worker import Schedule

CASH_SALE = {
    "payment": "cash",
    "items": [{"product_id": "cola-05", "qty": 1}],
    "total_cents": 250,
}


# --- the schedule, on a clock the test moves ---------------------------------------


@pytest.fixture
def schedule() -> Schedule:
    return Schedule(SyncConfig())


def run_cycle(schedule: Schedule, ok: bool, now: float) -> None:
    schedule.started()
    schedule.finished(ok, now)


def test_the_first_cycle_runs_at_start_and_then_every_15_seconds(schedule):
    assert schedule.next_at == 0
    run_cycle(schedule, True, now=100)
    assert schedule.next_at == 115
    run_cycle(schedule, True, now=115.5)
    assert schedule.next_at == 130.5


def test_failures_back_off_from_5_to_60_seconds(schedule):
    now, waits = 100.0, []
    for _ in range(7):
        run_cycle(schedule, False, now)
        waits.append(schedule.next_at - now)
        now = schedule.next_at
    assert waits == [5, 10, 20, 40, 60, 60, 60]

    run_cycle(schedule, True, now)  # one success and the backoff starts over
    assert schedule.next_at == now + 15
    run_cycle(schedule, False, now + 15)
    assert schedule.next_at == now + 20


def test_a_local_event_brings_the_next_cycle_to_one_second(schedule):
    run_cycle(schedule, True, now=100)
    schedule.request(now=103)
    assert schedule.next_at == 104
    schedule.request(now=103.5)  # a burst of sales is still one cycle
    assert schedule.next_at == 104

    run_cycle(schedule, True, now=104)
    schedule.request(now=118.5)  # the regular cycle comes sooner anyway
    assert schedule.next_at == 119


def test_a_request_during_a_cycle_runs_one_more(schedule):
    schedule.started()
    schedule.request(now=100)
    schedule.finished(True, now=102)
    assert schedule.next_at == 103

    run_cycle(schedule, True, now=103)
    assert schedule.next_at == 118  # the request was used up


def test_requests_do_not_hammer_a_failing_server(schedule):
    for now in (100, 105, 115, 135):
        run_cycle(schedule, False, now)
    assert schedule.next_at == 175
    schedule.request(now=136)  # a sale, or "Sync now": not before 5 s after the failure
    assert schedule.next_at == 140
    schedule.request(now=150)
    assert schedule.next_at == 140

    run_cycle(schedule, False, now=140)
    assert schedule.next_at == 200
    schedule.request(now=160)
    assert schedule.next_at == 161


# --- the worker in the app, on real but very short intervals -------------------------

FAST = SyncConfig(
    interval_seconds=0.05,
    after_event_seconds=0.01,
    request_timeout_seconds=0.2,
    backoff_min_seconds=0.02,
    backoff_max_seconds=0.05,
    online_within_seconds=0.5,
)


def wait_for(condition: Callable[[], bool], seconds: float = 5) -> None:
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, "timed out waiting"
        time.sleep(0.01)


@pytest.fixture
def server() -> FakeServer:
    fake = FakeServer()
    fake.add_device("till-test", "kitchen", token=DEVICE_TOKEN)
    return fake


@pytest.fixture
def fast_config(config: Config) -> Config:
    return Config(**{**vars(config), "sync": FAST})


@pytest.fixture
def client(fast_config: Config, db: Database, server: FakeServer) -> Iterator[TestClient]:
    """The whole till with the real sync worker, talking to the fake server."""
    worker = HttpSync(fast_config, db, transport=server.transport)
    with TestClient(create_app(fast_config, sync=worker, readers=[])) as test_client:
        yield test_client


def status(client: TestClient) -> dict:
    return client.get("/api/status").json()


def test_the_app_sets_itself_up_and_pushes_a_sale(client, server):
    wait_for(lambda: status(client)["setup_complete"])
    ready = status(client)
    assert ready["online"] and ready["last_error"] is None and ready["last_sync_at"]
    assert ready["location"] == {"id": "kitchen", "name": "Kitchen"}
    assert abs(ready["clock_diff_seconds"]) < 5

    assert client.post("/api/sales", json=CASH_SALE).status_code == 201
    wait_for(lambda: server.last_device_seq("till-test") == 1)
    wait_for(lambda: status(client)["pending"] == 0)


def test_a_fresh_till_refuses_to_sell_until_the_server_was_reached(client, server):
    server.unreachable = True
    wait_for(lambda: status(client)["last_error"] is not None)
    assert not status(client)["setup_complete"]
    custom = {"product_id": None, "qty": 1, "name": "Custom", "unit_price_cents": 100}
    refused = client.post(
        "/api/sales", json={"payment": "cash", "items": [custom], "total_cents": 100}
    )
    assert (refused.status_code, refused.json()["error"]) == (503, "setting_up")

    server.unreachable = False
    wait_for(lambda: status(client)["setup_complete"])


@pytest.mark.parametrize("trouble", ["unreachable", "slow", "http 500", "revoked"])
def test_server_trouble_never_slows_the_ui(client, server, trouble):
    """Acceptance 3: selling takes as long as ever, and the status says what is wrong."""
    wait_for(lambda: status(client)["setup_complete"])
    match trouble:
        case "unreachable":
            server.unreachable = True
        case "slow":
            server.delay_seconds = 30  # far beyond the request timeout
        case "http 500":
            server.fail_status = 500
        case "revoked":
            server.revoke("till-test")
    expected = {"unreachable": "unreachable", "slow": "timeout", "http 500": "http_500",
                "revoked": "unauthorized"}[trouble]
    wait_for(lambda: (status(client)["last_error"] or "").startswith(expected))
    wait_for(lambda: not status(client)["online"])

    started = time.monotonic()
    for _ in range(5):
        assert client.post("/api/sales", json=CASH_SALE).status_code == 201
    assert client.post("/api/sync").status_code == 202
    assert time.monotonic() - started < 2
    assert status(client)["pending"] == 5
    assert DEVICE_TOKEN not in client.get("/api/status").text

    if trouble != "revoked":
        server.unreachable, server.delay_seconds, server.fail_status = False, 0.0, None
        wait_for(lambda: server.last_device_seq("till-test") == 5)
        wait_for(lambda: status(client)["online"] and status(client)["last_error"] is None)


def test_every_cycle_tells_the_ui_over_the_websocket(client, server):
    with client.websocket_connect("/ws") as ws:
        seen = [ws.receive_json() for _ in range(4)]  # more than the one sent on connecting
        assert {message["type"] for message in seen} == {"status"}
        wait_for(lambda: ws.receive_json()["setup_complete"])
        server.unreachable = True
        wait_for(lambda: ws.receive_json()["last_error"] is not None)


def test_a_price_change_reaches_a_running_till(client, server):
    """Acceptance 8, the timing half: the next regular cycle brings the new catalogue."""
    wait_for(lambda: status(client)["setup_complete"])
    server.set_price("cola-05", 265)
    wait_for(lambda: status(client)["snapshot_version"] == 2)
    products = {p["id"]: p["price_cents"] for p in client.get("/api/products").json()["products"]}
    assert products["cola-05"] == 265


def test_the_worker_can_be_asked_before_start_and_after_stop(fast_config, db, server):
    worker = HttpSync(fast_config, db, transport=server.transport)
    worker.request_cycle()
    assert worker.status().online is False
    with TestClient(create_app(fast_config, sync=worker, readers=[])) as client:
        wait_for(lambda: status(client)["setup_complete"])
    worker.request_cycle()
    cycles = len(server.requests)
    time.sleep(0.15)
    assert len(server.requests) == cycles  # stopped means stopped


def test_till_run_gets_the_real_worker(config, db):
    assert isinstance(build_sync_worker(config, db), HttpSync)
