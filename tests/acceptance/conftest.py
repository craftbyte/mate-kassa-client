"""The till as a real process, with a network that a test can break.

    TillProcess   `till run` as a subprocess with its own folder: config, pepper,
                  database and a log file. Driven over HTTP, like the UI does.
    Link          the network between one till and its server: a TCP relay that
                  can be cut, made to hang or made to answer 500.
    HttpFake      `fake_server.FakeServer` behind a real HTTP port.
    server        fixture: the fake and the real server in turn, see
                  `test_sync_servers.py` for where the real one comes from.

`make_till()` gives a till that reaches its server through its own `Link`.
`seeded_till()` gives one that never needs a server: its database is prepared
as a first sync would leave it (device 12 at `kitchen`, the `SNAPSHOT` catalogue).
"""

import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx
import pytest
from websockets.sync.client import connect

from conftest import PEPPER, SNAPSHOT
from fake_server import FakeServer
from test_sync_servers import SERVER_PROJECT, RealServer, fresh
from till import syncstore
from till.db import Database

# Sync timings for tests that wait for a sync: the loop of spec 3.2, sped up.
FAST_SYNC = {
    "interval_seconds": 0.3,
    "after_event_seconds": 0.05,
    "request_timeout_seconds": 2,
    "backoff_min_seconds": 0.1,
    "backoff_max_seconds": 0.3,
    "online_within_seconds": 2,
}
FAST_PIN = {"argon2_memory_kib": 8, "argon2_passes": 1}


def wait_for(condition: Callable[[], Any], seconds: float = 15, what: str = "") -> Any:
    """Poll until `condition()` is truthy and return that value."""
    deadline = time.monotonic() + seconds
    while True:
        value = condition()
        if value:
            return value
        assert time.monotonic() < deadline, f"timed out waiting {what}".strip()
        time.sleep(0.02)


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


# --- the network ---------------------------------------------------------------------


class Link:
    """A TCP relay in front of a server. `mode` says what the till finds there:

    `up`    the server
    `down`  nothing listens: connection refused
    `hang`  connections are accepted and never answered
    `500`   every request gets HTTP 500
    """

    def __init__(self, server_url: str) -> None:
        target = urlsplit(server_url)
        self._target = (target.hostname, target.port)
        self._port = free_port()
        self.url = f"http://127.0.0.1:{self._port}"
        self._mode = "up"
        self._lock = threading.Lock()
        self._listener: socket.socket | None = None
        self._open: set[socket.socket] = set()
        self._closed = False
        self._listen()
        threading.Thread(target=self._accept, daemon=True).start()

    def set(self, mode: Literal["up", "down", "hang", "500"]) -> None:
        """Change what the till finds; connections of the old mode are dropped."""
        with self._lock:
            self._mode = mode
            for connection in self._open:
                _close(connection)
            self._open.clear()
            if mode == "down" and self._listener:
                self._listener.close()
                self._listener = None
            elif mode != "down" and not self._listener:
                self._listen()

    def close(self) -> None:
        self._closed = True
        self.set("down")

    def _listen(self) -> None:
        self._listener = socket.create_server(("127.0.0.1", self._port))
        self._listener.settimeout(0.05)

    def _accept(self) -> None:
        while not self._closed:
            with self._lock:
                listener = self._listener
            if listener is None:
                time.sleep(0.02)
                continue
            try:
                connection, _ = listener.accept()
            except OSError:  # the timeout, or the listener was closed meanwhile
                continue
            connection.settimeout(None)
            with self._lock:
                mode = self._mode
                if mode == "down":
                    _close(connection)
                    continue
                self._open.add(connection)
            if mode == "up":
                self._relay(connection)
            elif mode == "500":
                threading.Thread(target=self._answer_500, args=(connection,), daemon=True).start()
            # hang: the connection just stays open

    def _relay(self, connection: socket.socket) -> None:
        try:
            upstream = socket.create_connection(self._target, timeout=5)
        except OSError:
            _close(connection)
            return
        upstream.settimeout(None)
        with self._lock:
            self._open.add(upstream)
        for source, sink in ((connection, upstream), (upstream, connection)):
            threading.Thread(target=_pump, args=(source, sink), daemon=True).start()

    @staticmethod
    def _answer_500(connection: socket.socket) -> None:
        try:
            while connection.recv(65536):
                connection.sendall(
                    b"HTTP/1.1 500 Internal Server Error\r\nContent-Length: 21\r\n\r\n"
                    b"Internal Server Error"
                )
        except OSError:
            pass


def _pump(source: socket.socket, sink: socket.socket) -> None:
    try:
        while data := source.recv(65536):
            sink.sendall(data)
    except OSError:
        pass
    _close(source)
    _close(sink)


def _close(connection: socket.socket) -> None:
    try:
        connection.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    connection.close()


# --- the servers ---------------------------------------------------------------------


class HttpFake:
    """The in-process fake server, reachable over real HTTP by a till process."""

    def __init__(self) -> None:
        self.fake = FakeServer()
        self._lock = lock = threading.Lock()  # the fake is not made for threads
        fake = self.fake

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def _serve(self) -> None:
                body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                request = httpx.Request(
                    self.command,
                    f"{FakeServer.url}{self.path}",
                    headers=dict(self.headers),
                    content=body,
                    extensions={"timeout": {"read": None}},
                )
                with lock:
                    response = fake.transport.handle_request(request)
                self.send_response(response.status_code)
                for name in ("Content-Type", "ETag"):
                    if name in response.headers:
                        self.send_header(name, response.headers[name])
                self.send_header("Content-Length", str(len(response.content)))
                self.end_headers()
                self.wfile.write(response.content)

            do_GET = do_POST = _serve

            def log_message(self, *args: Any) -> None:
                pass

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._httpd.daemon_threads = True
        self.url = f"http://127.0.0.1:{self._httpd.server_port}"
        threading.Thread(target=self._httpd.serve_forever, daemon=True).start()

    def stop(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()

    def add_device(self, device_id: str, location_id: str = "kitchen") -> str:
        with self._lock:
            return self.fake.add_device(device_id, location_id)

    def set_price(self, product_id: str, price_cents: int) -> None:
        with self._lock:
            self.fake.set_price(product_id, price_cents)


Server = HttpFake | RealServer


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


@pytest.fixture
def fake_server() -> Iterator[HttpFake]:
    server = HttpFake()
    yield server
    server.stop()


@pytest.fixture(params=["fake", "real"])
def server(request) -> Server:
    return request.getfixturevalue(f"{request.param}_server")


def server_events(server: Server, token: str, device_id: str | None = None) -> list[dict]:
    """Everything the server holds, as a pull returns it; optionally of one device only."""
    events: list[dict] = []
    with httpx.Client(base_url=server.url, headers={"Authorization": f"Bearer {token}"}) as http:
        while True:
            after = events[-1]["server_seq"] if events else 0
            page = http.get("/v1/events", params={"after": after}).json()
            events += page["events"]
            if not page["has_more"]:
                break
    return [e for e in events if device_id in (None, e["device_id"])]


def last_device_seq(server: Server, token: str) -> int:
    with httpx.Client(base_url=server.url, headers={"Authorization": f"Bearer {token}"}) as http:
        return http.get("/v1/device/me").json()["last_device_seq"]


# --- the till ------------------------------------------------------------------------


def _toml(values: dict[str, Any]) -> str:
    return "".join(f"{key} = {json.dumps(value)}\n" for key, value in values.items())


class TillProcess:
    """One till: a folder with config, pepper, database and log, and the process on it."""

    def __init__(
        self,
        folder: Path,
        server_url: str,
        device_id: str,
        token: str,
        *,
        card: str = "sim",
        sync: dict[str, Any] | None = FAST_SYNC,
        pin: dict[str, Any] = FAST_PIN,
        pepper: bytes = PEPPER,
    ) -> None:
        folder.mkdir(parents=True, exist_ok=True)
        self.folder = folder
        self.device_id = device_id
        self.token = token
        self.port = free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self.db = Database(folder / "till.db")
        self._log_path = folder / "till.log"
        self._config_path = folder / "config.toml"
        (folder / "pepper").write_bytes(pepper)
        top = {
            "server_url": server_url, "device_id": device_id, "token": token, "language": "en",
            "pepper_file": str(folder / "pepper"), "db_path": str(self.db.path), "port": self.port,
        }
        sections = {"barcode": {"backend": "sim"}, "card": {"backend": card}, "pin": pin}
        if sync is not None:
            sections["sync"] = sync
        self._config_path.write_text(
            _toml(top) + "".join(f"\n[{name}]\n{_toml(body)}" for name, body in sections.items()),
            encoding="utf-8",
        )
        self._process: subprocess.Popen | None = None
        self.http = httpx.Client(base_url=self.url, timeout=10)

    def command(self, *arguments: str) -> list[str]:
        """The `till` command line for this till's config."""
        main = "import sys; from till.cli import main; sys.exit(main())"
        return [sys.executable, "-c", main, "--config", str(self._config_path), *arguments]

    def start(self) -> "TillProcess":
        with open(self._log_path, "ab") as log:
            self._process = subprocess.Popen(
                self.command("run"),
                stdout=log,
                stderr=subprocess.STDOUT,
                env={**os.environ, "PYTHONUNBUFFERED": "1"},
            )
        deadline = time.monotonic() + 20
        while True:
            assert self._process.poll() is None, f"the till exited at once:\n{self.log}"
            assert time.monotonic() < deadline, f"the till did not come up:\n{self.log}"
            try:
                if self.http.get("/api/status").status_code == 200:
                    return self
            except httpx.TransportError:
                time.sleep(0.05)

    def kill(self) -> None:
        """End the process with no warning: SIGKILL, or TerminateProcess on Windows."""
        if self._process is not None:
            self._process.kill()
            self._process.wait(timeout=10)
            self._process = None

    def stop(self) -> None:
        """End the process the way systemd does."""
        if self._process is not None:
            self._process.send_signal(signal.SIGTERM)
            try:
                self._process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                self._process.kill()
                raise
            self._process = None

    def close(self) -> None:
        self.kill()
        self.http.close()

    @property
    def log(self) -> str:
        """Everything the process has written to stdout and stderr, restarts included."""
        return self._log_path.read_text(encoding="utf-8", errors="replace")

    def disk_bytes(self) -> bytes:
        """The database as it lies on disk: the main file, the WAL and the rest."""
        return b"".join(path.read_bytes() for path in sorted(self.folder.glob("till.db*")))

    def seed(self) -> "TillProcess":
        """Prepare the database as the first sync would leave it; needs no server."""
        self.db.migrate()
        syncstore.store_device_info(self.db, 12, "kitchen", "Kitchen")
        syncstore.replace_snapshot(self.db, SNAPSHOT)
        syncstore.complete_setup(self.db, last_device_seq=0)
        return self

    # --- what the UI does, over the local API ---

    def status(self) -> dict[str, Any]:
        return self.http.get("/api/status").json()

    def sync(self) -> None:
        """Run a full cycle that starts after this call, and wait for it.

        A cycle that is under way may have pulled already, so the wait is for
        the second cycle to finish from now, with nothing left to push.
        """
        finished = {self.status()["last_sync_at"]}

        def done() -> bool:
            now = self.status()
            finished.add(now["last_sync_at"])
            return len(finished) >= 3 and now["pending"] == 0 and now["last_error"] is None

        assert self.http.post("/api/sync").status_code == 202
        wait_for(done, what=f"for {self.device_id} to sync")

    def price(self, product_id: str) -> int:
        products = self.http.get("/api/products").json()["products"]
        return {p["id"]: p["price_cents"] for p in products}[product_id]

    def sell(self, member: "Member | None", product_id: str = "cola-05", qty: int = 1) -> dict:
        """A sale of one product: from the member's balance, or for cash."""
        body = {
            "payment": "balance" if member else "cash",
            "account_id": member.account_id if member else None,
            "items": [{"product_id": product_id, "qty": qty}],
            "total_cents": qty * self.price(product_id),
        }
        response = self.http.post("/api/sales", json=body, headers=member.auth if member else {})
        assert response.status_code == 201, response.text
        return response.json()["event"]

    def new_account(self, name: str, pin: str | None = None) -> "Member":
        response = self.http.post("/api/accounts", json={"name": name, "pin": pin})
        assert response.status_code == 201, response.text
        return Member(self, response.json()["account"]["account_id"], response.json()["token"])

    def find(self, shown_name: str) -> dict | None:
        """The picker's entry with exactly this shown name."""
        found = self.http.get("/api/accounts", params={"q": shown_name}).json()["accounts"]
        return next((account for account in found if account["name"] == shown_name), None)

    def open(self, account_id: str, pin: str | None = None) -> "Member":
        """Let the owner in, as the picker or a card does, and keep the session."""
        response = self.http.post("/api/auth", json={"account_id": account_id, "pin": pin})
        assert response.status_code == 200, response.text
        return Member(self, account_id, response.json()["token"])

    def events(self) -> list[dict[str, Any]]:
        """This till's own events as stored, in `device_seq` order."""
        with self.db.read() as conn:
            rows = conn.execute(
                "SELECT * FROM events WHERE device_id = ? ORDER BY device_seq", (self.device_id,)
            )
            return [dict(row) | {"payload": json.loads(row["payload"])} for row in rows]

    def messages(self):
        """A WebSocket connection like the UI's; `recv()` gives the next message as text."""
        return connect(f"ws://127.0.0.1:{self.port}/ws")

    def scan(self, text: str, source: str = "scanner") -> None:
        response = self.http.post("/api/sim/scan", json={"text": text, "source": source})
        assert response.status_code == 202, response.text


class Member:
    """An account with an open session on one till."""

    def __init__(self, till: TillProcess, account_id: str, token: str) -> None:
        self._till = till
        self.account_id = account_id
        self.auth = {"Authorization": f"Bearer {token}"}

    def view(self) -> dict[str, Any]:
        response = self._till.http.get(f"/api/accounts/{self.account_id}", headers=self.auth)
        assert response.status_code == 200, response.text
        return response.json()

    def balance(self) -> int:
        return self.view()["balance_cents"]

    def topup(self, amount_cents: int, method: str = "cash") -> dict:
        body = {"account_id": self.account_id, "method": method, "amount_cents": amount_cents}
        response = self._till.http.post("/api/topups", json=body, headers=self.auth)
        assert response.status_code == 201, response.text
        return response.json()["event"]

    def void(self, event_id: str) -> dict:
        response = self._till.http.post(
            "/api/voids", json={"target_id": event_id}, headers=self.auth
        )
        assert response.status_code == 201, response.text
        return response.json()["event"]


@pytest.fixture
def tills() -> Iterator[list[Any]]:
    """Everything a test started; stopped and closed afterwards."""
    started: list[Any] = []
    yield started
    for thing in started:
        thing.close()


@pytest.fixture
def make_till(server: Server, tmp_path, tills) -> Callable[..., TillProcess]:
    """`make_till()`: a new device on the server, its till running and set up.

    The till reaches the server through `till.link`. `device` reuses the
    identity of another till, for a replacement with an empty database.
    """

    def make(device: TillProcess | None = None, **options: Any) -> TillProcess:
        device_id = device.device_id if device else fresh("till-")
        token = device.token if device else server.add_device(device_id)
        link = Link(server.url)
        till = TillProcess(tmp_path / fresh("disk"), link.url, device_id, token, **options)
        till.link = link
        tills.extend([till, link])
        till.start()
        wait_for(lambda: till.status()["setup_complete"], what="for the first sync")
        return till

    return make


@pytest.fixture
def seeded_till(tmp_path, tills) -> Callable[..., TillProcess]:
    """`seeded_till()`: a running till that is set up and has no server at all."""

    def make(server_url: str | None = None, **options: Any) -> TillProcess:
        url = server_url or f"http://127.0.0.1:{free_port()}"  # nothing listens there
        till = TillProcess(tmp_path / fresh("disk"), url, "till-test", "device-token-Zx81", **options)
        tills.append(till)
        return till.seed().start()

    return make
