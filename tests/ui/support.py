"""The two ends of a browser test: `Till` is the real backend, `Ui` drives the page.

The backend runs in this process on a thread, in simulator mode, on a temp
database that looks like a till after its first sync. Its sync worker is a
fake, so no server is involved, and its clock can be moved forward.

The page's clock is frozen: timers run only when a test calls `ui.advance()`,
so every timeout of spec 5.1 is tested without waiting for it.
"""

import json
import re
import socket
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import uvicorn
from playwright.sync_api import Locator, Page, expect

from helpers import FakeTags
from till import syncstore
from till.app import create_app
from till.config import Config, PinConfig, ReaderConfig, UiConfig
from till.db import Database
from till.events import timestamp, uuid7
from till.readers.sim import SimReader
from till.sync import OnChange, SyncStatus

VIEWPORT = {"width": 800, "height": 480}

COLA = {"id": "cola-05", "name": "Cola 0.5 l", "price_cents": 250, "barcode": "5901234123457"}
MATE = {"id": "mate-05", "name": "Mate 0.5 l", "price_cents": 300, "barcode": "4029764001807"}
BAR = {"id": "bar", "name": "Chocolate bar", "price_cents": 120, "barcode": "012345678905"}
BARCODE_THAT_IS_A_USERNAME = "ana.banana"  # a second barcode of BAR
WORKSHOP_ONLY_BARCODE = "2000000000015"  # in the catalogue, not sold at this till's location

BANK = {
    "recipient_name": "Društvo Hackspace", "recipient_street": "Glavna ulica 1",
    "recipient_city": "1000 Ljubljana", "iban": "SI56 0203 6025 3863 406",
    "purpose_code": "OTHR", "purpose_text": "Top-up {name}",
}

SNAPSHOT: dict[str, Any] = {
    "version": 7,
    "locations": [{"id": "kitchen", "name": "Kitchen"}, {"id": "workshop", "name": "Workshop"}],
    "products": [
        {"id": "cola-05", "name": "Cola 0.5 l", "price_cents": 250, "barcodes": ["5901234123457"],
         "category": "Drinks", "location_ids": [], "active": True, "sort": 20},
        {"id": "mate-05", "name": "Mate 0.5 l", "price_cents": 300, "barcodes": ["4029764001807"],
         "category": "Drinks", "location_ids": ["kitchen"], "active": True, "sort": 10},
        {"id": "bar", "name": "Chocolate bar", "price_cents": 120,
         "barcodes": ["012345678905", BARCODE_THAT_IS_A_USERNAME], "category": "Snacks",
         "location_ids": [], "active": True, "sort": 10},
        {"id": "solder", "name": "Solder", "price_cents": 500, "barcodes": [WORKSHOP_ONLY_BARCODE],
         "category": "Workshop", "location_ids": ["workshop"], "active": True, "sort": 10},
    ],
    "topup_presets_cents": [500, 1000, 2000, 5000],
    "bank": BANK,
}


class BackendClock:
    """The wall clock, plus whatever a test has skipped."""

    def __init__(self) -> None:
        self.skipped = 0.0

    def __call__(self) -> float:
        return time.time() + self.skipped

    def advance(self, seconds: float) -> None:
        self.skipped += seconds


class FakeSync:
    """A sync worker that never talks to a server; a test sets what it reports."""

    def __init__(self, db: Database) -> None:
        self._db = db
        self.online = False
        self.clock_diff_seconds: float | None = 0.5
        self.cycles_requested = 0
        self.on_change: OnChange | None = None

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
            clock_diff_seconds=self.clock_diff_seconds,
        )


class Till:
    """The backend of one test, listening on a free port of 127.0.0.1."""

    def __init__(
        self,
        tmp_path: Path,
        *,
        language: str = "en",
        card: str = "sim",
        bank: dict[str, str] | None = BANK,
        ready: bool = True,
        cart_idle_seconds: int = 60,
    ) -> None:
        self.config = Config(
            server_url="http://server.invalid",
            device_id="till-ui",
            token="device-token",
            pepper=bytes(range(32)),
            language=language,  # type: ignore[arg-type]
            db_path=str(tmp_path / "till.db"),
            barcode=ReaderConfig(backend="sim"),
            card=ReaderConfig(backend="sim" if card == "tags" else card),
            pin=PinConfig(argon2_memory_kib=8, argon2_passes=1),  # fast; the format is the same
            ui=UiConfig(cart_idle_seconds=cart_idle_seconds),
        )
        # card="tags": a PC/SC reader for member cards, stood in for by `FakeTags` (spec 4.4).
        self.tags = FakeTags() if card == "tags" else None
        self.clock = BackendClock()
        self.db = Database(self.config.db_path)
        self.db.migrate()
        if ready:
            syncstore.store_device_info(self.db, 12, "kitchen", "Kitchen")
            syncstore.replace_snapshot(self.db, {**SNAPSHOT, "bank": bank})
            syncstore.complete_setup(self.db, last_device_seq=0)
        self._port = 0
        self._foreign_seq = 0  # device_seq and server_seq of the events of another till
        self.start()

    # --- the process ---------------------------------------------------------------

    def start(self) -> None:
        self.sync = FakeSync(self.db)
        readers = [SimReader("scanner"), self.tags] if self.tags else None
        app = create_app(self.config, sync=self.sync, readers=readers, clock=self.clock)
        listener = socket.socket()
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", self._port))
        self._port = listener.getsockname()[1]
        self.url = f"http://127.0.0.1:{self._port}"
        config = uvicorn.Config(app, log_level="warning", timeout_graceful_shutdown=2)
        self._server = uvicorn.Server(config)
        self._thread = threading.Thread(
            target=self._server.run, kwargs={"sockets": [listener]}, daemon=True
        )
        self._thread.start()
        deadline = time.monotonic() + 10
        while not self._server.started:
            assert self._thread.is_alive() and time.monotonic() < deadline, "backend did not start"
            time.sleep(0.01)
        self._http = httpx.Client(base_url=self.url)

    def stop(self) -> None:
        """Stop the backend; `start()` brings a new one up on the same database and port."""
        self._http.close()
        self._server.should_exit = True
        self._thread.join(timeout=10)

    # --- what a test does to the till ------------------------------------------------

    def scan(self, text: str, source: str = "scanner") -> None:
        """Inject a string as the simulator's debug panel does."""
        response = self._http.post("/api/sim/scan", json={"text": text, "source": source})
        assert response.status_code == 202, response.text

    def account(self, name: str, pin: str | None = None, balance_cents: int = 0) -> dict[str, Any]:
        """Create an account through the API, optionally with a PIN and a cash top-up."""
        response = self._http.post("/api/accounts", json={"name": name, "pin": pin})
        assert response.status_code == 201, response.text
        body = response.json()
        account = body["account"]
        if balance_cents:
            topup = {"account_id": account["account_id"], "method": "cash", "amount_cents": balance_cents}
            headers = {"Authorization": f"Bearer {body['token']}"}
            assert self._http.post("/api/topups", json=topup, headers=headers).status_code == 201
        return account

    def pulled_account(self, name: str, active: bool = True) -> str:
        """An account that arrived from another till in a pull; returns its id."""
        account_id = uuid7()
        events = [self._foreign("account_created", account_id, {"name": name})]
        if not active:
            events.append(self._foreign("account_updated", account_id, {"active": False}))
        syncstore.apply_pulled_page(self.db, events)
        self.publish_status()
        return account_id

    def pulled(self, type_: str, account_id: str, payload: dict[str, Any], device_id: str = "till-other") -> None:
        """An event of another till, or of the server's admin UI, as a pull delivers it."""
        syncstore.apply_pulled_page(self.db, [self._foreign(type_, account_id, payload, device_id)])

    def _foreign(
        self, type_: str, account_id: str, payload: dict[str, Any], device_id: str = "till-other"
    ) -> dict[str, Any]:
        self._foreign_seq += 1
        return {
            "id": uuid7(), "device_id": device_id, "device_seq": self._foreign_seq,
            "location_id": "workshop", "created_at": timestamp(self.clock()), "type": type_,
            "account_id": account_id, "amount": 0, "payload": payload,
            "server_seq": self._foreign_seq,
        }

    def set_online(self, online: bool) -> None:
        if online:
            syncstore.record_sync_result(self.db, timestamp(self.clock()), None)
        self.sync.online = online
        self.publish_status()

    def publish_status(self) -> None:
        assert self.sync.on_change is not None
        self.sync.on_change()

    # --- what a test reads from the till ----------------------------------------------

    def events(self, type_: str | None = None) -> list[dict[str, Any]]:
        """This till's own events in `device_seq` order, optionally of one type."""
        with self.db.read() as conn:
            rows = conn.execute(
                "SELECT * FROM events WHERE device_id = ? ORDER BY device_seq", (self.config.device_id,)
            )
            events = [dict(row) | {"payload": json.loads(row["payload"])} for row in rows]
        return [event for event in events if type_ in (None, event["type"])]

    def balance(self, account_id: str) -> int:
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT balance_cents FROM accounts WHERE account_id = ?", (account_id,)
            ).fetchone()
        return row["balance_cents"]

    def has_pin(self, account_id: str) -> bool:
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT pin_hash FROM accounts WHERE account_id = ?", (account_id,)
            ).fetchone()
        return row["pin_hash"] is not None


class Ui:
    """The till's page in the browser, addressed by `data-testid`."""

    def __init__(self, page: Page, till: Till) -> None:
        self.page = page
        self.till = till
        self.messages: list[dict[str, Any]] = []  # every WebSocket message the page received
        self.errors: list[str] = []  # uncaught exceptions and console.error calls
        page.on("websocket", lambda ws: ws.on("framereceived", self._received))
        page.on("pageerror", lambda error: self.errors.append(str(error)))
        self.requests: list[str] = []  # every URL the page asked for
        page.on("request", lambda request: self.requests.append(request.url))
        page.on("console", self._console)

    def _received(self, payload: str | bytes) -> None:
        self.messages.append(json.loads(payload))

    def _console(self, message: Any) -> None:
        # A refused request (401 before the PIN, 409 for a taken name) is part of normal flows.
        if message.type == "error" and "Failed to load resource" not in message.text:
            self.errors.append(message.text)

    def open(self, screen: str = "home") -> None:
        """Load the page, wait for its first screen, then freeze its clock."""
        self.page.clock.install()
        self.page.goto(self.till.url)
        self.on(screen)
        self.page.clock.pause_at(self.page.evaluate("Date.now() / 1000 + 1"))  # in seconds

    # --- looking -----------------------------------------------------------------------

    def tid(self, name: str) -> Locator:
        return self.page.get_by_test_id(name)

    def on(self, screen: str) -> None:
        """Wait until `screen` is the one shown."""
        expect(self.page.locator("#screen")).to_have_attribute("data-screen", screen)
        expect(self.tid(f"screen-{screen}")).to_be_visible()

    def see(self, testid: str, text: str | re.Pattern[str]) -> None:
        """Wait until the element holds exactly `text` (whitespace is normalised)."""
        expect(self.tid(testid)).to_have_text(text)

    def see_part(self, testid: str, text: str | re.Pattern[str]) -> None:
        expect(self.tid(testid)).to_contain_text(text)

    def shown(self, testid: str) -> None:
        expect(self.tid(testid)).to_be_visible()

    def gone(self, testid: str) -> None:
        expect(self.tid(testid)).to_be_hidden()

    def cart(self) -> dict[str, int]:
        """The cart as shown on Home: line key -> quantity."""
        lines = self.page.locator("[data-testid^='cart-qty-']")
        return {
            line.get_attribute("data-testid").removeprefix("cart-qty-"): int(line.inner_text())
            for line in lines.all()
        }

    # --- touching ----------------------------------------------------------------------

    def tap(self, *testids: str) -> None:
        for testid in testids:
            self.tid(testid).click()

    def touch(self, testid: str) -> None:
        """Touch the screen where an element is, whatever lies on top of it or disables it."""
        box = self.tid(testid).bounding_box()
        assert box is not None
        self.page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
        self.settle()

    def keys(self, digits: str, ok: bool = False) -> None:
        """Tap digits on a keypad, then OK if asked."""
        self.tap(*(f"key-{digit}" for digit in digits))
        if ok:
            self.tap("key-ok")

    def pin(self, digits: str) -> None:
        self.keys(digits, ok=True)

    def type(self, text: str) -> None:
        """Tap a text on the in-app keyboard."""
        self.tap(*("kb-space" if char == " " else f"kb-{char}" for char in text))

    def advance(self, seconds: float) -> None:
        """Let `seconds` pass in the page, running every timer that falls due."""
        self.page.clock.run_for(int(seconds * 1000))

    def press_clock(self, times: int = 5) -> None:
        """Press the status bar's clock; five presses in a row open Diagnostics."""
        for _ in range(times):
            self.tid("status-clock").click()

    def read_qr(self) -> str:
        """Decode the QR code from a screenshot of the screen: what a phone's camera gets."""
        import base64

        import numpy as np
        import zxingcpp

        png = base64.b64encode(self.tid("qr-code").screenshot()).decode("ascii")
        scratch = self.page.context.new_page()  # a page whose clock runs, to unpack the PNG
        image = scratch.evaluate(_GREY_PIXELS, png)
        scratch.close()
        pixels = np.array(image["grey"], dtype=np.uint8).reshape(image["height"], image["width"])
        (code,) = zxingcpp.read_barcodes(pixels, formats=zxingcpp.BarcodeFormat.QRCode)
        return code.text

    # --- scanning ----------------------------------------------------------------------

    def scan(self, text: str, source: str = "scanner", *, delivered: bool = True) -> None:
        """Inject a scan and wait until the page has taken its message in.

        `delivered=False` is for a scan the backend drops, which sends nothing.
        """
        seen = len(self.messages)
        self.till.scan(text, source)
        if delivered:
            self.wait_until(lambda: any(m["type"] != "status" for m in self.messages[seen:]))
        self.settle()

    def card(self, text: str, **more: Any) -> None:
        self.scan(text, "card", **more)

    def settle(self) -> None:
        """Let the page finish what it is doing right now (not its timers)."""
        self.page.evaluate("0")

    def wait_until(self, condition: Any, seconds: float = 5) -> None:
        deadline = time.monotonic() + seconds
        while not condition():
            assert time.monotonic() < deadline, "waited in vain"
            self.page.wait_for_timeout(10)  # also lets Playwright deliver its events


_GREY_PIXELS = """async (png) => {
  const image = new Image()
  image.src = 'data:image/png;base64,' + png
  await image.decode()
  const canvas = new OffscreenCanvas(image.width, image.height)
  const context = canvas.getContext('2d')
  context.drawImage(image, 0, 0)
  const rgba = context.getImageData(0, 0, image.width, image.height).data
  const grey = []
  for (let i = 0; i < rgba.length; i += 4) grey.push(rgba[i])
  return { width: image.width, height: image.height, grey }
}"""
