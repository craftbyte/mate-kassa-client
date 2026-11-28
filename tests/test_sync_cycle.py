"""One till's sync cycle against the fake server (spec 3.2 to 3.4), step by step.

Each test calls `Syncer.cycle()` itself, so nothing waits and nothing races.
"""

import json
import logging

import httpx
import pytest

from conftest import DEVICE_TOKEN
from fake_server import FakeServer
from helpers import FakeClock, event_count, foreign_event, own_events
from till import queries, syncstore
from till.config import Config, SyncConfig
from till.db import Database
from till.errors import Refused
from till.events import timestamp, uuid7
from till.ledger import Ledger, Line
from till.sync.client import ServerClient
from till.sync.cycle import Syncer

COLA = Line("cola-05", 1)
CYCLE = ["GET /v1/events 200", "GET /v1/snapshot 304"]  # a quiet cycle after the first


@pytest.fixture
def server(clock: FakeClock) -> FakeServer:
    fake = FakeServer(clock)
    fake.add_device("till-test", "kitchen", token=DEVICE_TOKEN)
    return fake


@pytest.fixture
def steady() -> FakeClock:
    """The monotonic clock behind `online` and the five-minute device check."""
    return FakeClock(now=1000.0)


def make_syncer(config: Config, db: Database, server: FakeServer, clock, steady) -> Syncer:
    client = ServerClient(
        config.server_url, config.token, config.sync.request_timeout_seconds, server.transport
    )
    return Syncer(config, db, client, clock, steady)


@pytest.fixture
def syncer(config, db, server, clock, steady) -> Syncer:
    return make_syncer(config, db, server, clock, steady)


@pytest.fixture
def ledger(db: Database, config: Config, clock: FakeClock) -> Ledger:
    return Ledger(db, config.device_id, config.ui, clock)


@pytest.fixture
def synced(syncer: Syncer, server: FakeServer) -> Syncer:
    """A till after its first sync, with the request log emptied."""
    assert syncer.cycle()
    server.requests.clear()
    return syncer


def last_error(db: Database) -> str | None:
    return syncstore.state(db).last_sync_error


def pushed(server: FakeServer) -> list[int]:
    return [e["device_seq"] for e in server.events if e["device_id"] == "till-test"]


# --- first run (3.3) -----------------------------------------------------------


def test_the_first_cycle_sets_the_till_up(syncer, server, db, ledger, clock):
    assert not syncstore.state(db).setup_complete and not syncer.online
    with pytest.raises(Refused) as refused:  # no event is numbered before the first sync
        ledger.sale("cash", None, [Line(None, 1, "Custom", 100)], 100)
    assert refused.value.code == "setting_up"

    assert syncer.cycle()

    assert server.requests == ["GET /v1/device/me 200", "GET /v1/events 200", "GET /v1/snapshot 200"]
    state = syncstore.state(db)
    assert state.setup_complete and syncer.online
    assert (state.device_no, state.location_id, state.location_name) == (1, "kitchen", "Kitchen")
    assert state.snapshot_version == 1
    assert (state.last_sync_at, state.last_sync_error) == (timestamp(clock.now), None)
    assert ledger.sale("cash", None, [COLA], 250).event["device_seq"] == 1


def test_setup_waits_for_the_snapshot(syncer, server, db):
    good, server.snapshot = server.snapshot, {"version": 3}  # a body the till cannot use
    assert not syncer.cycle()
    assert not syncstore.state(db).setup_complete
    assert last_error(db) == "internal: KeyError"

    server.snapshot = good
    assert syncer.cycle()
    assert syncstore.state(db).setup_complete


def test_setup_waits_for_the_whole_pull(syncer, server, db):
    account = uuid7()
    server.events = [
        foreign_event("account_created", account, payload={"name": "ana"}) | {"server_seq": 1},
        foreign_event("topup", account, 500, {"method": "cheque", "amount_cents": 500})
        | {"server_seq": 2},
    ]
    assert not syncer.cycle()  # the second event is invalid, so its page is not stored
    assert not syncstore.state(db).setup_complete
    assert "GET /v1/snapshot 200" not in server.requests

    server.events[1]["payload"]["method"] = "cash"
    assert syncer.cycle()
    assert syncstore.state(db).setup_complete
    with db.read() as conn:
        assert queries.get_account(conn, account).balance_cents == 500


# --- device check and clock (3.2 step 1, 3.4) -----------------------------------


def test_the_device_is_checked_at_start_and_every_five_minutes(synced, server, steady):
    assert synced.cycle()
    assert server.requests == CYCLE
    steady.advance(299)
    assert synced.cycle()
    assert "GET /v1/device/me 200" not in server.requests
    steady.advance(1)
    assert synced.cycle()
    assert server.requests[-3:] == ["GET /v1/device/me 200", *CYCLE]


def test_a_clock_difference_is_noted_and_never_blocks(config, db, server, steady, caplog):
    till_clock = FakeClock(server.clock() + 300)
    syncer = make_syncer(config, db, server, till_clock, steady)
    with caplog.at_level(logging.WARNING, logger="till.sync"):
        assert syncer.cycle()
    assert syncer.clock_diff_seconds == 300
    assert "clock differs" in caplog.text
    assert syncstore.state(db).setup_complete


def test_a_small_clock_difference_gives_no_warning(config, db, server, steady, caplog):
    syncer = make_syncer(config, db, server, FakeClock(server.clock() - 119), steady)
    with caplog.at_level(logging.WARNING, logger="till.sync"):
        assert syncer.cycle()
    assert syncer.clock_diff_seconds == -119
    assert caplog.text == ""


def test_a_token_of_another_device_is_reported(config, db, clock, steady):
    server = FakeServer(clock)
    server.add_device("till-elsewhere", token=DEVICE_TOKEN)
    syncer = make_syncer(config, db, server, clock, steady)
    assert not syncer.cycle()
    assert last_error(db).startswith("wrong_device")
    assert not syncstore.state(db).setup_complete


# --- push (3.2 step 2, 2.5) -----------------------------------------------------


def test_pending_events_are_pushed_once_and_in_order(synced, server, ledger, db):
    for _ in range(3):
        ledger.sale("cash", None, [COLA], 250)
    assert synced.cycle()
    assert server.requests == ["POST /v1/events 200", *CYCLE]
    assert pushed(server) == [1, 2, 3]
    assert syncstore.state(db).acked_device_seq == 3
    assert [e["server_seq"] for e in own_events(db)] == [1, 2, 3]  # seen again in the pull

    server.requests.clear()
    assert synced.cycle()
    assert server.requests == CYCLE
    assert event_count(db) == 3


def test_more_than_500_pending_events_go_in_batches(synced, server, ledger, db):
    for _ in range(501):
        ledger.sale("cash", None, [COLA], 250)
    assert synced.cycle()
    assert server.requests[:3] == ["POST /v1/events 200", "POST /v1/events 200", "GET /v1/events 200"]
    assert pushed(server) == list(range(1, 502))
    assert syncstore.pending_events(db, "till-test") == []


def test_events_written_during_the_push_wait_for_the_next_cycle(config, db, server, clock, steady, ledger):
    """A sale during every push round trip must not keep the cycle from pulling and finishing."""

    def busy(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            ledger.sale("cash", None, [COLA], 250)
        return server.transport.handle_request(request)

    client = ServerClient(config.server_url, config.token, 10, httpx.MockTransport(busy))
    syncer = Syncer(config, db, client, clock, steady)
    assert syncer.cycle()
    server.requests.clear()
    ledger.sale("cash", None, [COLA], 250)

    assert syncer.cycle() and syncer.online
    assert server.requests == ["POST /v1/events 200", *CYCLE]
    assert pushed(server) == [1]
    assert [e["device_seq"] for e in syncstore.pending_events(db, "till-test")] == [2]
    assert syncer.cycle()
    assert pushed(server) == [1, 2]


def test_seq_gap_resends_from_the_expected_seq(synced, server, ledger, db):
    for _ in range(3):
        ledger.sale("cash", None, [COLA], 250)
    syncstore.set_acked(db, 2)  # the till believes 1 and 2 arrived; the server has neither
    assert synced.cycle()
    assert server.requests[:2] == ["POST /v1/events 409", "POST /v1/events 200"]
    assert pushed(server) == [1, 2, 3]
    assert syncstore.state(db).acked_device_seq == 3
    assert last_error(db) is None


def other_event_at_seq_1(server: FakeServer) -> None:
    """Another till with the same device_id got to device_seq 1 first."""
    clash = foreign_event("tick", device_id="till-test") | {"device_seq": 1}
    del clash["server_seq"]
    with server.client(DEVICE_TOKEN) as http:
        assert http.post("/v1/events", json={"events": [clash]}).status_code == 200


def test_seq_reused_stops_the_push_and_the_till_keeps_selling(synced, server, ledger, db, steady):
    ledger.sale("cash", None, [COLA], 250)
    other_event_at_seq_1(server)
    server.requests.clear()

    # The push is refused. The pull then meets the other event, which cannot be
    # stored beside this till's own event with the same number (3.1).
    assert not synced.cycle()
    assert server.requests == ["POST /v1/events 409", "GET /v1/events 200"]
    assert last_error(db).startswith("seq_clash: the server holds another event")
    state = syncstore.state(db)
    assert (state.acked_device_seq, state.pull_cursor) == (0, 0)
    assert event_count(db) == 1 and pushed(server) == [1]

    assert ledger.sale("cash", None, [COLA], 250).event["device_seq"] == 2  # keeps selling
    server.requests.clear()
    assert not synced.cycle()
    assert server.requests == ["GET /v1/events 200"]  # no push is tried again for now

    steady.advance(300)  # with the next device check the push gets another try
    server.requests.clear()
    assert not synced.cycle()
    assert server.requests == ["GET /v1/device/me 200", "POST /v1/events 409", "GET /v1/events 200"]


def test_invalid_event_stops_the_push_but_not_the_pull_or_the_snapshot(
    synced, server, ledger, db, steady
):
    ledger.sale("cash", None, [COLA], 250)
    bad = ledger.sale("cash", None, [COLA], 250).event
    with db.write() as conn:  # break the second event the way a till bug might
        conn.execute("UPDATE events SET payload = '{}' WHERE id = ?", (bad["id"],))
    server.events.append(foreign_event("tick") | {"server_seq": 1})
    server.set_price("cola-05", 260)

    assert synced.cycle()  # the server is reachable: still a good cycle
    assert server.requests == ["POST /v1/events 422", "GET /v1/events 200", "GET /v1/snapshot 200"]
    assert synced.online
    assert pushed(server) == []  # rule 7: not even the good first event
    assert last_error(db).startswith("push stopped: invalid_event: events[1]")
    state = syncstore.state(db)
    assert (state.acked_device_seq, state.pull_cursor, state.snapshot_version) == (0, 1, 2)
    assert len(syncstore.pending_events(db, "till-test")) == 2

    assert ledger.sale("cash", None, [COLA], 260).event["device_seq"] == 3  # keeps selling
    server.requests.clear()
    assert synced.cycle()
    assert server.requests == CYCLE  # no push is tried again for now
    assert last_error(db).startswith("push stopped: invalid_event")

    steady.advance(300)  # with the next device check the push gets another try
    assert synced.cycle()
    assert "POST /v1/events 422" in server.requests


def test_a_push_error_clears_once_the_push_works(synced, server, ledger, db, steady):
    bad = ledger.sale("cash", None, [COLA], 250).event
    good_payload = own_events(db)[0]["payload"]
    with db.write() as conn:
        conn.execute("UPDATE events SET payload = '{}' WHERE id = ?", (bad["id"],))
    assert synced.cycle() and last_error(db).startswith("push stopped")

    with db.write() as conn:
        conn.execute(
            "UPDATE events SET payload = ? WHERE id = ?", (json.dumps(good_payload), bad["id"])
        )
    steady.advance(300)
    assert synced.cycle()
    assert last_error(db) is None
    assert pushed(server) == [1]


# --- pull (3.2 step 3) ----------------------------------------------------------


def test_the_pull_follows_has_more_to_the_end(synced, server, db):
    server.events = [foreign_event("tick") | {"server_seq": n} for n in range(1, 1203)]
    assert synced.cycle()
    assert server.requests == ["GET /v1/events 200", "GET /v1/events 200", "GET /v1/snapshot 304"]
    assert event_count(db) == 1202
    assert syncstore.state(db).pull_cursor == 1202


def test_an_invalid_pulled_event_fails_the_cycle_and_keeps_the_cursor(synced, server, db):
    secret_hash = "$argon2id$v=19$m=8,t=1,p=1$c2FsdHNhbHQ$aGFzaGhhc2gx"
    server.events = [
        foreign_event("tick") | {"server_seq": 1},
        foreign_event("pin_set", "not-an-account-id", payload={"pin_hash": secret_hash})
        | {"server_seq": 2},
    ]
    assert not synced.cycle()
    assert last_error(db).startswith("invalid_event from the server: account_id")
    assert secret_hash not in last_error(db)
    assert syncstore.state(db).pull_cursor == 0
    assert event_count(db) == 0


# --- snapshot (3.2 step 4) ------------------------------------------------------


def test_an_unchanged_snapshot_gives_304_and_a_changed_one_is_replaced(synced, server, db):
    assert synced.cycle()
    assert server.requests[-1] == "GET /v1/snapshot 304"

    server.set_price("cola-05", 275)
    assert synced.cycle()
    assert server.requests[-1] == "GET /v1/snapshot 200"
    assert syncstore.state(db).snapshot_version == 2
    with db.read() as conn:
        prices = {p["id"]: p["price_cents"] for p in queries.products_for_sale(conn)}
    assert prices["cola-05"] == 275


# --- failures (3.2) -------------------------------------------------------------


def test_http_500_fails_the_cycle_and_the_till_goes_offline_after_a_minute(
    synced, server, ledger, db, clock, steady
):
    synced_at = syncstore.state(db).last_sync_at
    ledger.sale("cash", None, [COLA], 250)
    server.fail_status = 500
    clock.advance(20)
    steady.advance(20)

    assert not synced.cycle()
    assert last_error(db) == "http_500: the server answered with an error"
    assert syncstore.state(db).last_sync_at == synced_at
    assert synced.online  # the last good cycle is 20 seconds old
    steady.advance(40)
    assert not synced.online
    assert ledger.sale("cash", None, [COLA], 250).event["device_seq"] == 2  # selling goes on

    server.fail_status = None
    clock.advance(40)
    assert synced.cycle()
    assert synced.online and last_error(db) is None
    assert syncstore.state(db).last_sync_at == timestamp(clock.now)
    assert pushed(server) == [1, 2]


def test_an_unreachable_server_is_reported(syncer, server, db):
    server.unreachable = True
    assert not syncer.cycle()
    assert last_error(db) == "unreachable: no connection (ConnectError)"
    assert not syncer.online and not syncstore.state(db).setup_complete


def test_a_slow_server_times_out(config, db, server, clock, steady):
    fast = Config(**{**vars(config), "sync": SyncConfig(request_timeout_seconds=0.05)})
    syncer = make_syncer(fast, db, server, clock, steady)
    server.delay_seconds = 30
    assert not syncer.cycle()
    assert last_error(db) == "timeout: no answer within 0.05 s"


def test_a_revoked_token_is_reported_clearly_and_without_the_token(synced, server, db):
    server.revoke("till-test")
    assert not synced.cycle()
    error = last_error(db)
    assert error == "unauthorized: the server refused this till's token (wrong or revoked)"
    assert server.requests == ["GET /v1/events 401"]


def test_no_error_text_ever_holds_the_token(config, db, clock, steady):
    echo = httpx.MockTransport(
        lambda request: httpx.Response(
            500, json={"error": "oops", "detail": f"got {request.headers['Authorization']}"}
        )
    )
    client = ServerClient(config.server_url, config.token, 1, echo)
    assert not Syncer(config, db, client, clock, steady).cycle()
    assert last_error(db) == "oops: got Bearer ***"


def test_a_cancelled_syncer_makes_no_request(syncer, server, db):
    syncer.cancel()
    assert not syncer.cycle()
    assert server.requests == []
    assert last_error(db) is None
