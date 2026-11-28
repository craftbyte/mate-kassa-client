"""Fixtures: a temp database, a fake clock, a fake sync worker, a ready till and its client.

`client` is a till that has finished its first sync (device 12 at `kitchen`,
with the `SNAPSHOT` catalogue). `fresh_client` is one that has not.
Argon2 runs with tiny parameters, so a PIN check takes no time.
"""

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from helpers import FakeClock
from till import syncstore
from till.app import create_app
from till.config import Config, PinConfig, ReaderConfig
from till.db import Database
from till.ledger import Ledger
from till.pin import PinChecker
from till.sync import OnChange, SyncStatus

PEPPER = bytes(range(100, 132))
DEVICE_TOKEN = "device-token-Zx81-secret"

SNAPSHOT: dict[str, Any] = {
    "version": 7,
    "locations": [{"id": "kitchen", "name": "Kitchen"}, {"id": "workshop", "name": "Workshop"}],
    "products": [
        {"id": "cola-05", "name": "Cola 0.5 l", "price_cents": 250, "barcodes": ["5901234123457"],
         "category": "Drinks", "location_ids": [], "active": True, "sort": 20},
        {"id": "mate-05", "name": "Mate 0.5 l", "price_cents": 300, "barcodes": ["4029764001807"],
         "category": "Drinks", "location_ids": ["kitchen"], "active": True, "sort": 10},
        {"id": "bar", "name": "Chocolate bar", "price_cents": 120,
         "barcodes": ["012345678905", "ana.banana"], "category": "Snacks",
         "location_ids": [], "active": True, "sort": 10},
        {"id": "solder", "name": "Solder", "price_cents": 500, "barcodes": ["2000000000015"],
         "category": "Workshop", "location_ids": ["workshop"], "active": True, "sort": 10},
        {"id": "old", "name": "Old drink", "price_cents": 100, "barcodes": ["2000000000022"],
         "category": "Drinks", "location_ids": [], "active": False, "sort": 5},
    ],
    "topup_presets_cents": [500, 1000, 2000, 5000],
    "bank": {
        "recipient_name": "Hackspace", "recipient_street": "Main street 1",
        "recipient_city": "1000 Ljubljana", "iban": "SI56 0203 6025 3863 406",
        "purpose_code": "OTHR", "purpose_text": "Top-up {name}",
    },
}


class FakeSync:
    """A sync worker that records what the app asks of it."""

    def __init__(self, db: Database) -> None:
        self._db = db
        self.cycles_requested = 0
        self.on_change: OnChange | None = None
        self.online = False

    async def start(self, on_change: OnChange) -> None:
        self.on_change = on_change

    async def stop(self) -> None:
        self.on_change = None

    def request_cycle(self) -> None:
        self.cycles_requested += 1

    def status(self) -> SyncStatus:
        state = syncstore.state(self._db)
        return SyncStatus(
            online=self.online,
            setup_complete=state.setup_complete,
            last_sync_at=state.last_sync_at,
            last_error=state.last_sync_error,
            clock_diff_seconds=0.5,
        )


@dataclass(frozen=True)
class Member:
    """An account made through the API, with an open session."""

    account_id: str
    name: str
    token: str

    @property
    def auth(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}"}


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def config(tmp_path) -> Config:
    return Config(
        server_url="http://server.invalid",
        device_id="till-test",
        token=DEVICE_TOKEN,
        pepper=PEPPER,
        language="en",
        db_path=str(tmp_path / "till.db"),
        barcode=ReaderConfig(backend="sim"),
        card=ReaderConfig(backend="sim"),
        pin=PinConfig(argon2_memory_kib=8, argon2_passes=1),
    )


@pytest.fixture
def db(config: Config) -> Database:
    """The till's database, migrated but empty: a till before its first sync."""
    database = Database(config.db_path)
    database.migrate()
    return database


@pytest.fixture
def load_catalogue(db: Database) -> Callable[..., dict[str, Any]]:
    """Replace the catalogue: `load_catalogue()` for SNAPSHOT, or with changes as keywords."""

    def load(**changes: Any) -> dict[str, Any]:
        snapshot = {**SNAPSHOT, **changes}
        syncstore.replace_snapshot(db, snapshot)
        return snapshot

    return load


@pytest.fixture
def ready(db: Database, load_catalogue) -> Database:
    """The database of a till after its first sync: device 12 at `kitchen`."""
    syncstore.store_device_info(db, device_no=12, location_id="kitchen", location_name="Kitchen")
    load_catalogue()
    syncstore.complete_setup(db, last_device_seq=0)
    return db


@pytest.fixture
def ledger(ready: Database, config: Config, clock: FakeClock) -> Ledger:
    return Ledger(ready, config.device_id, config.ui, clock)


@pytest.fixture
def pins(db: Database, config: Config, clock: FakeClock) -> PinChecker:
    return PinChecker(db, config.pin, config.pepper, clock)


@pytest.fixture
def sync(db: Database) -> FakeSync:
    return FakeSync(db)


@pytest.fixture
def app(config: Config, sync: FakeSync, clock: FakeClock) -> FastAPI:
    return create_app(config, sync=sync, readers=[], clock=clock)


@pytest.fixture
def fresh_client(app: FastAPI) -> Iterator[TestClient]:
    with TestClient(app) as client:
        yield client


@pytest.fixture
def client(ready: Database, fresh_client: TestClient) -> TestClient:
    return fresh_client


@pytest.fixture
def make_account(client: TestClient) -> Callable[..., Member]:
    """`make_account("ana")` or `make_account("ana", pin="1234")`, optionally with a balance."""

    def make(name: str, pin: str | None = None, balance_cents: int = 0) -> Member:
        response = client.post("/api/accounts", json={"name": name, "pin": pin})
        assert response.status_code == 201, response.text
        body = response.json()
        member = Member(body["account"]["account_id"], body["account"]["name"], body["token"])
        if balance_cents:
            topup = {"account_id": member.account_id, "method": "cash", "amount_cents": balance_cents}
            assert client.post("/api/topups", json=topup, headers=member.auth).status_code == 201
        return member

    return make
