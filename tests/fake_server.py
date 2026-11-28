"""An in-process fake of the server's sync API (spec section 2).

    server = FakeServer()
    token = server.add_device("till-a", "kitchen")
    sync = HttpSync(config, db, transport=server.transport)     # or:
    http = server.client(token)                                  # a plain httpx.Client

It keeps everything in memory and follows 2.5 to the letter: the token check,
push rules 1 to 7, pull paging, the snapshot ETag, and the PIN scrub of 2.4.
Knobs for the failures a till must survive:

    server.unreachable = True     every request fails to connect
    server.delay_seconds = 30     every request takes this long (a timeout, if longer than the client's)
    server.fail_status = 500      every request gets this status and no JSON
    server.revoke("till-a")       that device's token gives 401
    server.clock                  what `server_time` reports (Unix seconds)

`server.requests` lists every request that reached it, with the status it
got: `"GET /v1/snapshot 304"`.
"""

import copy
import json
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import httpx

from till.events import InvalidEvent, parse_envelope, timestamp, validate_payload

MAX_PUSH_EVENTS = 500
MAX_PULL_EVENTS = 1000

DEFAULT_SNAPSHOT: dict[str, Any] = {
    "version": 1,
    "locations": [{"id": "kitchen", "name": "Kitchen"}, {"id": "workshop", "name": "Workshop"}],
    "products": [
        {"id": "cola-05", "name": "Cola 0.5 l", "price_cents": 250, "barcodes": ["5901234123457"],
         "category": "Drinks", "location_ids": [], "active": True, "sort": 20},
        {"id": "mate-05", "name": "Mate 0.5 l", "price_cents": 300, "barcodes": ["4029764001807"],
         "category": "Drinks", "location_ids": [], "active": True, "sort": 10},
    ],
    "topup_presets_cents": [500, 1000, 2000, 5000],
    "bank": {
        "recipient_name": "Hackspace", "recipient_street": "Main street 1",
        "recipient_city": "1000 Ljubljana", "iban": "SI56 0203 6025 3863 406",
        "purpose_code": "OTHR", "purpose_text": "Top-up {name}",
    },
}


@dataclass
class _Device:
    device_id: str
    device_no: int
    location_id: str
    last_device_seq: int = 0
    revoked: bool = False


class _Refusal(Exception):
    def __init__(self, status: int, code: str, detail: str, **extra: Any) -> None:
        self.status = status
        self.body = {"error": code, "detail": detail, **extra}


class FakeServer:
    url = "http://fake-server"  # never resolved: `transport` answers in its place

    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self.clock = clock
        self.snapshot = copy.deepcopy(DEFAULT_SNAPSHOT)
        self.events: list[dict[str, Any]] = []  # as pulled, in server_seq order
        self.requests: list[str] = []
        self.unreachable = False
        self.delay_seconds = 0.0
        self.fail_status: int | None = None
        self._devices: dict[str, _Device] = {}  # by token
        self.transport = httpx.MockTransport(self._handle)

    # --- what a test does to the server ---------------------------------------

    def add_device(
        self, device_id: str, location_id: str = "kitchen", token: str | None = None
    ) -> str:
        """Register a till and return its token."""
        token = token or f"token-of-{device_id}"
        self._devices[token] = _Device(device_id, len(self._devices) + 1, location_id)
        return token

    def revoke(self, device_id: str) -> None:
        self._device(device_id).revoked = True

    def last_device_seq(self, device_id: str) -> int:
        return self._device(device_id).last_device_seq

    def set_price(self, product_id: str, price_cents: int) -> None:
        """Change a product's price, as an admin would; the snapshot version rises."""
        product = next(p for p in self.snapshot["products"] if p["id"] == product_id)
        product["price_cents"] = price_cents
        self.snapshot["version"] += 1

    def client(self, token: str, timeout: float = 10) -> httpx.Client:
        """A plain HTTP client for the sync API, as that device."""
        return httpx.Client(
            base_url=self.url,
            headers={"Authorization": f"Bearer {token}"},
            transport=self.transport,
            timeout=timeout,
        )

    def _device(self, device_id: str) -> _Device:
        return next(d for d in self._devices.values() if d.device_id == device_id)

    # --- the sync API ----------------------------------------------------------

    def _handle(self, request: httpx.Request) -> httpx.Response:
        if self.unreachable:
            raise httpx.ConnectError("connection refused", request=request)
        patience = request.extensions["timeout"]["read"]
        if patience is not None and self.delay_seconds > patience:
            time.sleep(patience)
            raise httpx.ReadTimeout("timed out", request=request)
        time.sleep(self.delay_seconds)
        if self.fail_status is not None:
            response = httpx.Response(self.fail_status, text="Internal Server Error")
        else:
            try:
                response = self._route(request)
            except _Refusal as refusal:
                response = httpx.Response(refusal.status, json=refusal.body)
        self.requests.append(f"{request.method} {request.url.path} {response.status_code}")
        return response

    def _route(self, request: httpx.Request) -> httpx.Response:
        device = self._authenticate(request)
        match request.method, request.url.path:
            case "GET", "/v1/device/me":
                return httpx.Response(200, json=self._device_me(device))
            case "POST", "/v1/events":
                return httpx.Response(200, json=self._push(device, request))
            case "GET", "/v1/events":
                return httpx.Response(200, json=self._pull(request))
            case "GET", "/v1/snapshot":
                return self._snapshot(request)
        raise _Refusal(404, "not_found", "Not Found")

    def _authenticate(self, request: httpx.Request) -> _Device:
        scheme, _, token = request.headers.get("Authorization", "").partition(" ")
        device = self._devices.get(token.strip()) if scheme.lower() == "bearer" else None
        if device is None or device.revoked:
            raise _Refusal(401, "unauthorized", "missing, unknown or revoked device token")
        return device

    def _head(self) -> int:
        return len(self.events)

    def _device_me(self, device: _Device) -> dict[str, Any]:
        names = {location["id"]: location["name"] for location in self.snapshot["locations"]}
        return {
            "device_id": device.device_id,
            "device_no": device.device_no,
            "location_id": device.location_id,
            "location_name": names.get(device.location_id, device.location_id),
            "last_device_seq": device.last_device_seq,
            "head_server_seq": self._head(),
            "server_time": timestamp(self.clock()),
        }

    def _push(self, device: _Device, request: httpx.Request) -> dict[str, int]:
        try:
            body = json.loads(request.content)
        except ValueError:
            body = None
        batch = body.get("events") if isinstance(body, dict) else None
        if not isinstance(batch, list):
            raise _Refusal(422, "invalid_request", 'body: expected {"events": [...]}')
        if len(batch) > MAX_PUSH_EVENTS:
            raise _Refusal(413, "batch_too_large", f"at most {MAX_PUSH_EVENTS} events per request")

        # Rule 7: work on copies and keep them only when the whole batch passed.
        stored_ids = {event["id"] for event in self.events}
        last_seq = device.last_device_seq
        accepted: list[dict[str, Any]] = []
        for index, raw in enumerate(batch):
            where = f"events[{index}]"
            claimed = raw.get("device_id") if isinstance(raw, dict) else None
            if isinstance(claimed, str) and claimed != device.device_id:  # rule 1
                raise _Refusal(403, "wrong_device", f"{where}: device_id does not match the token")
            try:
                event = parse_envelope(raw)
            except InvalidEvent as exc:
                raise _Refusal(422, "invalid_event", f"{where}: {exc}") from None
            if event.id in stored_ids:  # rule 2
                continue
            if event.device_seq <= last_seq:  # rule 3
                raise _Refusal(409, "seq_reused", f"{where}: device_seq {event.device_seq} is taken")
            if event.device_seq > last_seq + 1:  # rule 4
                raise _Refusal(
                    409, "seq_gap", f"{where}: expected device_seq {last_seq + 1}",
                    expected=last_seq + 1,
                )
            try:
                validate_payload(event)  # rule 5
            except InvalidEvent as exc:
                raise _Refusal(422, "invalid_event", f"{where}: {exc}") from None
            last_seq = event.device_seq
            stored_ids.add(event.id)
            accepted.append(copy.deepcopy(raw))

        for event in accepted:
            self.events.append({**event, "server_seq": self._head() + 1})
            if event["type"] == "pin_set":
                self._scrub_pins(event["account_id"])
        device.last_device_seq = last_seq
        return {"last_device_seq": last_seq, "head_server_seq": self._head()}

    def _scrub_pins(self, account_id: str) -> None:
        """2.4: only the newest `pin_set` of an account keeps its hash."""
        pin_sets = [e for e in self.events if e["type"] == "pin_set" and e["account_id"] == account_id]
        newest = max(pin_sets, key=lambda event: event["id"])
        for event in pin_sets:
            if event is not newest:
                event["payload"]["pin_hash"] = None

    def _pull(self, request: httpx.Request) -> dict[str, Any]:
        try:
            after = int(request.url.params.get("after", "0"))
            limit = int(request.url.params.get("limit", str(MAX_PULL_EVENTS)))
        except ValueError:
            raise _Refusal(422, "invalid_request", "after and limit must be integers") from None
        if after < 0 or not 1 <= limit <= MAX_PULL_EVENTS:
            raise _Refusal(422, "invalid_request", "after or limit out of range")
        page = self.events[after : after + limit]  # server_seq n sits at index n - 1
        return {
            "events": copy.deepcopy(page),
            "head_server_seq": self._head(),
            "has_more": after + limit < self._head(),
        }

    def _snapshot(self, request: httpx.Request) -> httpx.Response:
        etag = f'"{self.snapshot["version"]}"'
        sent = request.headers.get("If-None-Match", "").split(",")
        if etag in [tag.strip().removeprefix("W/") for tag in sent]:
            return httpx.Response(304, headers={"ETag": etag})
        return httpx.Response(200, json=self.snapshot, headers={"ETag": etag})
