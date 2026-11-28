"""Tills syncing through a server: the fake one and the real one (spec 7.2, 7.3).

Every test here runs twice. `fake` is `fake_server.FakeServer`. `real` is the
server project, started once per test run on a free port with a temporary
database; those tests are skipped when the project is not there or does not
start. Its folder is `../mate-kassa-server`, or `TILL_TEST_SERVER_PROJECT`.

The real server is shared by all tests of a run, so each test takes fresh
device ids and usernames from `fresh()` and reads prices from the catalogue.

"Offline" is simply a till whose `sync()` is not called. Local actions go
through the ledger, as the local API does.

One more test at the end does a first sync against a server that is already
running, when `TILL_TEST_SERVER_URL` and `TILL_TEST_SERVER_TOKEN` are set.
"""

import itertools
import os
import shutil
import socket
import subprocess
import time
from collections.abc import Callable, Iterator
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from conftest import PEPPER
from fake_server import FakeServer
from helpers import own_events
from till import queries, syncstore
from till.config import Config, PinConfig, ReaderConfig
from till.db import Database
from till.errors import Refused
from till.events import timestamp, uuid7
from till.ledger import Ledger, Line
from till.pin import PinChecker
from till.sync.client import ServerClient
from till.sync.cycle import Syncer

SERVER_PROJECT = Path(
    os.environ.get("TILL_TEST_SERVER_PROJECT")
    or Path(__file__).parent.parent.parent / "mate-kassa-server"
)
SEED = """
import os, pathlib
from till_server import catalogue
from till_server.db import Database
db = Database(pathlib.Path(os.environ["TILL_DB_PATH"]))
db.migrate()
with db.write() as conn:
    catalogue.create_location(conn, "kitchen", "Kitchen")
    catalogue.create_product(conn, catalogue.Product("cola-05", "Cola 0.5 l", 250))
    catalogue.create_product(conn, catalogue.Product("mate-05", "Mate 0.5 l", 300))
"""
SET_PRICE = """
import dataclasses, os, pathlib, sys
from till_server import catalogue
from till_server.db import Database
with Database(pathlib.Path(os.environ["TILL_DB_PATH"])).write() as conn:
    product = catalogue.get_product(conn, sys.argv[1])
    catalogue.update_product(conn, dataclasses.replace(product, price_cents=int(sys.argv[2])))
"""

_numbers = itertools.count(1)


def fresh(prefix: str) -> str:
    """A device id or username no other test of this run has used."""
    return f"{prefix}{next(_numbers)}"


class RealServer:
    """The server project as a subprocess. Has what the tests use of `FakeServer`."""

    transport = None  # real HTTP

    def __init__(self, workdir: Path) -> None:
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        self.url = f"http://127.0.0.1:{port}"
        self._env = {
            **{key: value for key, value in os.environ.items() if key != "VIRTUAL_ENV"},
            "TILL_ADMIN_PASSWORD": "test-admin",
            "TILL_SESSION_SECRET": "test-session-secret",
            "TILL_DB_PATH": str(workdir / "server.db"),
            "TILL_BIND": f"127.0.0.1:{port}",
        }
        self._tokens: dict[str, str] = {}
        self._run("python", "-c", SEED)
        self._process = subprocess.Popen(
            [*self._uv(), "till-server", "serve"],
            env=self._env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self._wait_until_up()

    @staticmethod
    def _uv() -> list[str]:
        # --frozen --no-sync: use the server project as it is, change nothing in it.
        return ["uv", "run", "--frozen", "--no-sync", "--project", str(SERVER_PROJECT)]

    def _run(self, *command: str) -> str:
        done = subprocess.run(
            [*self._uv(), *command], env=self._env, capture_output=True, text=True, timeout=60
        )
        if done.returncode != 0:
            raise RuntimeError(done.stderr[-500:])
        return done.stdout.strip()

    def _wait_until_up(self) -> None:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            if self._process.poll() is not None:
                raise RuntimeError("the server exited at once")
            try:
                if httpx.get(f"{self.url}/healthz", timeout=1).status_code == 200:
                    return
            except httpx.TransportError:
                time.sleep(0.1)
        self.stop()
        raise RuntimeError("the server did not come up")

    def stop(self) -> None:
        self._process.terminate()
        self._process.wait(timeout=10)

    def add_device(self, device_id: str, location_id: str = "kitchen") -> str:
        token = self._run("till-server", "create-device", device_id, device_id, location_id)
        self._tokens[device_id] = token
        return token

    def set_price(self, product_id: str, price_cents: int) -> None:
        self._run("python", "-c", SET_PRICE, product_id, str(price_cents))

    def last_device_seq(self, device_id: str) -> int:
        with self.client(self._tokens[device_id]) as http:
            return http.get("/v1/device/me").json()["last_device_seq"]

    def client(self, token: str, timeout: float = 10) -> httpx.Client:
        return httpx.Client(
            base_url=self.url, headers={"Authorization": f"Bearer {token}"}, timeout=timeout
        )


@pytest.fixture(scope="session")
def real_server(tmp_path_factory) -> Iterator[RealServer]:
    if shutil.which("uv") is None or not (SERVER_PROJECT / "pyproject.toml").is_file():
        pytest.skip(f"no server project at {SERVER_PROJECT}")
    try:
        server = RealServer(tmp_path_factory.mktemp("real-server"))
    except (RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
        pytest.skip(f"the real server did not start: {exc}")
    yield server
    server.stop()


@pytest.fixture(params=["fake", "real"])
def server(request) -> FakeServer | RealServer:
    if request.param == "fake":
        return FakeServer()
    return request.getfixturevalue("real_server")


class Till:
    """A till without its UI: database, ledger, PIN checker and sync."""

    def __init__(self, server: Any, device_id: str, token: str, folder: Path) -> None:
        """`server` needs a `url` and a `transport` (None for real HTTP)."""
        self.config = Config(
            server_url=server.url,
            device_id=device_id,
            token=token,
            pepper=PEPPER,
            db_path=str(folder / "till.db"),
            barcode=ReaderConfig(backend="sim"),
            card=ReaderConfig(backend="sim"),
            pin=PinConfig(argon2_memory_kib=8, argon2_passes=1),
        )
        self.device_id = device_id
        self.db = Database(self.config.db_path)
        self.db.migrate()
        self.ledger = Ledger(self.db, device_id, self.config.ui, time.time)
        self.pins = PinChecker(self.db, self.config.pin, PEPPER, time.time)
        self._transport = server.transport
        self.syncer = self._syncer(self._transport)

    def _syncer(self, transport: httpx.BaseTransport | None) -> Syncer:
        client = ServerClient(self.config.server_url, self.config.token, 10, transport)
        return Syncer(self.config, self.db, client)

    def sync(self) -> None:
        assert self.syncer.cycle(), self.state.last_sync_error

    def cut_network(self) -> None:
        """From now on this till reaches no server."""

        def refuse(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("network is down", request=request)

        self.syncer = self._syncer(httpx.MockTransport(refuse))

    @property
    def state(self):
        return syncstore.state(self.db)

    def price(self, product_id: str) -> int:
        with self.db.read() as conn:
            return {p["id"]: p["price_cents"] for p in queries.products_for_sale(conn)}[product_id]

    def sell(self, account_id: str | None, product_id: str = "cola-05", qty: int = 1) -> dict:
        payment = "balance" if account_id else "cash"
        line = Line(product_id, qty)
        return self.ledger.sale(payment, account_id, [line], qty * self.price(product_id)).event

    def new_account(self, name: str, pin: str | None = None) -> str:
        account_id = uuid7()
        pin_hash = self.pins.hash_pin(account_id, pin) if pin else None
        self.ledger.create_account(account_id, name, pin_hash)
        return account_id

    def balance(self, account_id: str) -> int:
        with self.db.read() as conn:
            return queries.get_account(conn, account_id).balance_cents

    def account_named(self, shown_name: str) -> str | None:
        with self.db.read() as conn:
            account = queries.find_account_by_shown_name(conn, shown_name)
        return account.account_id if account else None

    def is_voided(self, event_id: str) -> bool:
        with self.db.read() as conn:
            return bool(
                conn.execute("SELECT 1 FROM voided WHERE target_id = ?", (event_id,)).fetchone()
            )

    def events_of_account(self, account_id: str) -> list[dict]:
        with self.db.read() as conn:
            return queries.account_events(conn, account_id)


@pytest.fixture
def make_till(server, tmp_path) -> Callable[..., Till]:
    """`make_till()` registers a new device and returns its till, not yet synced."""

    def make(device_id: str | None = None, token: str | None = None) -> Till:
        device_id = device_id or fresh("till-")
        token = token or server.add_device(device_id)
        return Till(server, device_id, token, tmp_path / fresh("disk"))

    return make


def server_events(server, till: Till) -> list[dict[str, Any]]:
    """Everything the server holds, as a pull returns it."""
    events, after = [], 0
    with server.client(till.config.token) as http:
        while True:
            page = http.get("/v1/events", params={"after": after}).json()
            events += page["events"]
            if not page["has_more"]:
                return events
            after = events[-1]["server_seq"]


# --- acceptance (7.3) -----------------------------------------------------------


def test_1_an_offline_session_arrives_once_and_in_order(make_till, server):
    till = make_till()
    till.sync()  # the one time a new till needs the network

    ana = till.new_account(fresh("ana"))
    till.new_account(fresh("bor"), pin="4821")
    sales = [till.sell(ana if n % 2 else None, qty=1 + n % 3) for n in range(50)]
    topups = [till.ledger.topup(ana, "cash", 500 + n).event for n in range(5)]
    for target in (sales[1], sales[3], topups[0]):
        till.ledger.void(target["id"], ana)
    local = own_events(till.db, till.device_id)
    assert len(local) == 2 + 1 + 50 + 5 + 3  # the account with a PIN also wrote its pin_set
    assert till.state.acked_device_seq == 0 and server.last_device_seq(till.device_id) == 0

    till.sync()

    arrived = [e for e in server_events(server, till) if e["device_id"] == till.device_id]
    assert [e["id"] for e in arrived] == [e["id"] for e in local]
    assert [e["device_seq"] for e in arrived] == list(range(1, 62))
    assert [e["server_seq"] for e in arrived] == sorted(e["server_seq"] for e in arrived)
    assert [e["payload"] for e in arrived] == [e["payload"] for e in local]
    assert syncstore.pending_events(till.db, till.device_id) == []
    assert all(e["server_seq"] is not None for e in own_events(till.db, till.device_id))

    till.sync()  # nothing is sent twice
    assert server.last_device_seq(till.device_id) == 61
    assert len(own_events(till.db, till.device_id)) == 61


def test_4_two_tills_sell_to_one_account_offline(make_till):
    a, b = make_till(), make_till()
    a.sync()
    ana = a.new_account(fresh("ana"))
    a.sync()
    b.sync()

    spent = 0
    for till, product, qty in ((a, "cola-05", 2), (b, "mate-05", 1), (a, "mate-05", 3)):
        spent += till.sell(ana, product, qty)["payload"]["total_cents"]
    b.ledger.topup(ana, "cash", 1000)
    assert a.balance(ana) != b.balance(ana)

    for till in (a, b, a):
        till.sync()
    assert a.balance(ana) == b.balance(ana) == 1000 - spent


def test_5_two_offline_tills_create_the_same_username(make_till):
    a, b = make_till(), make_till()
    a.sync()
    b.sync()
    name = fresh("ana")
    first = a.new_account(name)
    second = b.new_account(name)
    assert first < second  # UUIDv7: the earlier account has the smaller id

    for till in (b, a, b):
        till.sync()
    for till in (a, b):
        assert till.account_named(name) == first
        assert till.account_named(f"{name}#2") == second


def test_6_two_tills_void_the_same_sale(make_till):
    a, b = make_till(), make_till()
    a.sync()
    ana = a.new_account(fresh("ana"))
    sale = a.sell(ana, qty=2)
    a.sync()
    b.sync()
    assert b.balance(ana) == -sale["payload"]["total_cents"]

    a.ledger.void(sale["id"], ana)
    b.ledger.void(sale["id"], ana)
    for till in (a, b, a):
        till.sync()

    for till in (a, b):
        assert till.balance(ana) == 0  # reversed once, not twice
        assert till.is_voided(sale["id"])
        voids = [e for e in till.events_of_account(ana) if e["type"] == "void"]
        assert len(voids) == 2  # both voids are kept; the second changes nothing


def test_7_a_wiped_till_continues_after_the_servers_last_device_seq(make_till, server):
    lost = make_till()
    lost.sync()
    ana = lost.new_account(fresh("ana"))
    lost.ledger.topup(ana, "cash", 1000)
    lost.sell(ana)
    lost.sync()
    lost.sell(ana)  # never pushed: lost with the SD card, as 3.3 accepts
    balance = lost.balance(ana) + lost.price("cola-05")

    till = make_till(lost.device_id, lost.config.token)  # same device, empty database
    with pytest.raises(Refused) as refused:  # no numbering before the server was asked
        till.ledger.sale("cash", None, [Line(None, 1, "Custom", 100)], 100)
    assert refused.value.code == "setting_up"

    till.sync()
    assert till.state.setup_complete
    assert (till.state.next_device_seq, till.state.acked_device_seq) == (4, 3)
    assert [e["device_seq"] for e in own_events(till.db, till.device_id)] == [1, 2, 3]
    assert till.balance(ana) == balance

    assert till.sell(ana)["device_seq"] == 4
    till.sync()
    assert server.last_device_seq(till.device_id) == 4
    assert till.state.last_sync_error is None


def test_8_a_price_change_reaches_the_till_and_old_sales_keep_their_price(make_till, server):
    till = make_till()
    till.sync()
    old_price = till.price("mate-05")
    before = till.sell(None, "mate-05", 2)
    till.sync()

    server.set_price("mate-05", old_price + 15)
    till.sync()

    assert till.price("mate-05") == old_price + 15
    after = till.sell(None, "mate-05", 2)
    assert after["payload"]["items"][0]["unit_price_cents"] == old_price + 15
    till.sync()
    stored = {e["id"]: e["payload"] for e in server_events(server, till)}
    for copy in (stored[before["id"]], own_events(till.db, till.device_id)[0]["payload"]):
        assert copy["items"][0]["unit_price_cents"] == old_price
        assert copy["total_cents"] == 2 * old_price


def test_14_a_pin_set_on_one_till_is_checked_on_another_while_offline(make_till):
    a, b = make_till(), make_till()
    a.sync()
    b.sync()
    ana = a.new_account(fresh("ana"), pin="4821")
    a.sync()
    b.sync()

    b.cut_network()
    assert not b.syncer.cycle()
    assert b.state.last_sync_error.startswith("unreachable")
    assert b.pins.check(ana, "4821").ok
    assert not b.pins.check(ana, "1284").ok
    assert b.pins.check(ana, "4821").ok


def test_14_a_changed_pin_replaces_the_old_one_on_the_other_till(make_till):
    a, b = make_till(), make_till()
    a.sync()
    ana = a.new_account(fresh("ana"), pin="4821")
    a.sync()
    b.sync()
    a.ledger.set_pin(ana, a.pins.hash_pin(ana, "777777"))
    a.sync()
    b.sync()

    b.cut_network()
    assert b.pins.check(ana, "777777").ok
    assert not b.pins.check(ana, "4821").ok


# --- the sync API itself: the fake must answer as the real server does (2.5) -----


def raw_event(device_id: str, device_seq: int, **changes: Any) -> dict[str, Any]:
    event = {
        "id": uuid7(),
        "device_id": device_id,
        "device_seq": device_seq,
        "location_id": "kitchen",
        "created_at": timestamp(time.time()),
        "type": "tick",
        "account_id": None,
        "amount": 0,
        "payload": {},
    }
    return event | changes


class Device:
    """A bare HTTP client of the sync API, for requests a till would never send."""

    def __init__(self, server) -> None:
        self.device_id = fresh("raw-")
        self.token = server.add_device(self.device_id)
        self.http = server.client(self.token)

    def push(self, *events: dict[str, Any]) -> httpx.Response:
        return self.http.post("/v1/events", json={"events": list(events)})

    def pulled_ids(self) -> list[str]:
        head = self.http.get("/v1/device/me").json()["head_server_seq"]
        events = self.http.get("/v1/events", params={"after": max(0, head - 50)}).json()["events"]
        return [event["id"] for event in events]


@pytest.fixture
def device(server) -> Iterator[Device]:
    device = Device(server)
    yield device
    device.http.close()


def test_api_device_me(device):
    me = device.http.get("/v1/device/me").json()
    assert set(me) == {
        "device_id", "device_no", "location_id", "location_name",
        "last_device_seq", "head_server_seq", "server_time",
    }
    assert (me["device_id"], me["location_id"], me["location_name"]) == (
        device.device_id, "kitchen", "Kitchen",
    )
    assert me["last_device_seq"] == 0 and me["device_no"] >= 1
    assert abs(time.time() - datetime.fromisoformat(me["server_time"]).timestamp()) < 60


def test_api_a_bad_token_gives_401(server, device):
    with server.client("no-such-token") as stranger:
        for response in (
            stranger.get("/v1/device/me"),
            stranger.post("/v1/events", json={"events": []}),
            stranger.get("/v1/events"),
            stranger.get("/v1/snapshot"),
        ):
            assert response.status_code == 401
            assert response.json()["error"] == "unauthorized"


def test_api_push_acknowledges_and_skips_known_ids(device):
    first, second, third = (raw_event(device.device_id, n) for n in (1, 2, 3))
    assert device.push(first, second).json()["last_device_seq"] == 2
    again = device.push(first, second, third)  # rule 2: the known ones are skipped
    assert again.status_code == 200 and again.json()["last_device_seq"] == 3
    assert device.pulled_ids()[-3:] == [first["id"], second["id"], third["id"]]
    assert device.push().json()["last_device_seq"] == 3


def test_api_push_refusals_store_nothing(server, device):
    other = Device(server)
    good = raw_event(device.device_id, 1)
    assert device.push(good).status_code == 200
    next_good = raw_event(device.device_id, 2)
    cases = [
        (raw_event(other.device_id, 1), 403, "wrong_device"),  # rule 1
        (raw_event(device.device_id, 1), 409, "seq_reused"),  # rule 3
        (raw_event(device.device_id, 4), 409, "seq_gap"),  # rule 4
        (raw_event(device.device_id, 3, type="topup", payload={"method": "cash"}), 422,
         "invalid_event"),  # rule 5
        (raw_event(device.device_id, 3, server_seq=9), 422, "invalid_event"),
    ]
    for bad, status, code in cases:
        response = device.push(next_good, bad)
        assert (response.status_code, response.json()["error"]) == (status, code), code
        assert isinstance(response.json()["detail"], str)
        if code == "seq_gap":
            assert response.json()["expected"] == 3
    assert device.pulled_ids()[-1] == good["id"]  # rule 7: next_good was never stored
    assert device.http.get("/v1/device/me").json()["last_device_seq"] == 1
    other.http.close()


def test_api_business_problems_are_accepted(device):
    nobody = uuid7()
    sale = raw_event(
        device.device_id, 1, type="sale", account_id=nobody, amount=-398,
        payload={"payment": "balance", "total_cents": 398, "items": [
            {"product_id": "no-such-product", "name": "Mystery", "qty": 2, "unit_price_cents": 199}
        ]},
    )
    assert device.push(sale).status_code == 200  # rule 6


def test_api_pull_pages_in_server_seq_order(device):
    events = [raw_event(device.device_id, n) for n in range(1, 6)]
    assert device.push(*events).status_code == 200
    head = device.http.get("/v1/device/me").json()["head_server_seq"]

    page = device.http.get("/v1/events", params={"after": head - 5, "limit": 2}).json()
    assert [e["id"] for e in page["events"]] == [e["id"] for e in events[:2]]
    assert [e["server_seq"] for e in page["events"]] == [head - 4, head - 3]
    assert page["has_more"] is True and page["head_server_seq"] == head
    assert {k: v for k, v in page["events"][0].items() if k != "server_seq"} == events[0]

    rest = device.http.get("/v1/events", params={"after": head - 3, "limit": 3}).json()
    assert [e["id"] for e in rest["events"]] == [e["id"] for e in events[2:]]
    assert rest["has_more"] is False
    assert device.http.get("/v1/events", params={"after": head}).json()["events"] == []


def test_api_snapshot_and_its_etag(server, device):
    response = device.http.get("/v1/snapshot")
    body = response.json()
    assert set(body) == {"version", "locations", "products", "topup_presets_cents", "bank"}
    assert response.headers["ETag"] == f'"{body["version"]}"'
    assert {"id": "kitchen", "name": "Kitchen"} in body["locations"]
    cola = next(p for p in body["products"] if p["id"] == "cola-05")
    assert set(cola) == {
        "id", "name", "price_cents", "barcodes", "category", "location_ids", "active", "sort",
    }

    same = device.http.get("/v1/snapshot", headers={"If-None-Match": response.headers["ETag"]})
    assert same.status_code == 304 and same.content == b""

    server.set_price("cola-05", cola["price_cents"] + 5)
    changed = device.http.get("/v1/snapshot", headers={"If-None-Match": response.headers["ETag"]})
    assert changed.status_code == 200
    assert changed.json()["version"] > body["version"]


def test_api_the_pin_scrub_reaches_later_pulls(device):
    account = uuid7()
    hashes = [f"$argon2id$v=19$m=8,t=1,p=1$c2FsdHNhbHQ$aGFzaGhhc2g{n}" for n in (1, 2)]
    events = [
        raw_event(device.device_id, 1, type="account_created", account_id=account,
                  payload={"name": fresh("pia")}),
        raw_event(device.device_id, 2, type="pin_set", account_id=account,
                  payload={"pin_hash": hashes[0]}),
        raw_event(device.device_id, 3, type="pin_set", account_id=account,
                  payload={"pin_hash": hashes[1]}),
    ]
    assert device.push(*events).status_code == 200
    head = device.http.get("/v1/device/me").json()["head_server_seq"]
    pulled = device.http.get("/v1/events", params={"after": head - 2}).json()["events"]
    assert [e["payload"]["pin_hash"] for e in pulled] == [None, hashes[1]]


# --- a server that is already running --------------------------------------------


def test_first_sync_against_the_server_at_TILL_TEST_SERVER_URL(tmp_path):
    """Read-only for that server: a till with an empty database pushes nothing."""
    url, token = os.environ.get("TILL_TEST_SERVER_URL"), os.environ.get("TILL_TEST_SERVER_TOKEN")
    if not (url and token):
        pytest.skip("TILL_TEST_SERVER_URL and TILL_TEST_SERVER_TOKEN are not set")
    with httpx.Client(headers={"Authorization": f"Bearer {token}"}, timeout=10) as http:
        me = http.get(f"{url.rstrip('/')}/v1/device/me").json()

    till = Till(SimpleNamespace(url=url, transport=None), me["device_id"], token, tmp_path)
    till.sync()
    assert till.state.setup_complete
    assert till.state.next_device_seq == me["last_device_seq"] + 1
    assert till.state.pull_cursor >= me["head_server_seq"]
