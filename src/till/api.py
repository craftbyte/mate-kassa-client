"""The local API (spec 3.5): HTTP and WebSocket on 127.0.0.1, used only by the UI.

The UI holds the cart; the backend holds no state for it. Handlers are plain
functions, so FastAPI runs them on worker threads and neither SQLite nor the
half-second PIN check ever blocks the event loop.

Access (spec 5.3), enforced here and not only in the UI:

* Any request that reads or changes an account needs that account's session
  token as `Authorization: Bearer <token>`. `POST /api/auth` hands one out,
  after the PIN when the account has one.
* A cash sale, voiding a recent cash sale, the username search and creating an
  account need none.
* The token dies after 30 seconds without a request, or at once with
  `DELETE /api/auth`.
* Changing or removing a PIN needs the current PIN again, inside a session too.
  So does writing a member card, because the card opens the account without the PIN.
* A member card that proved its key earns a ticket (spec 4.4), which
  `POST /api/auth` takes once in place of the PIN.

Errors are `{"error": "<code>", "detail": "<text>"}`, sometimes with more keys.
No response, WebSocket message or log line carries a PIN or a PIN hash.
"""

import asyncio
import logging
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass
from typing import Annotated, Any, Literal, Protocol

from fastapi import APIRouter, Depends, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, Field
from starlette.requests import HTTPConnection

from till import __version__, backlight, epcqr, queries, sessions, upnqr
from till.config import Config
from till.db import Database
from till.cards import CardWrite
from till.desfire.tag import TagError
from till.fido.tag import FidoError
from till.swisspass.tag import SwissPassError
from till.errors import Refused
from till.events import uuid7
from till.hub import Hub
from till.ledger import Ledger, Line, Written, card_name
from till.meta import read_state
from till.pin import PinChecker
from till.readers import Reader
from till.scans import ScanPipeline
from till.sessions import CardTickets, Sessions
from till.sync import SyncWorker

log = logging.getLogger(__name__)
router = APIRouter()

CARD_WAIT_SECONDS = 20  # how long Manage waits for a card to be held to the reader


class TagWriter(Protocol):
    """The part of the PC/SC card reader the API uses (`till.readers.pcsc_backend`)."""

    def write(self, card_id: str, timeout_seconds: float, key_pin: str | None = None) -> CardWrite:
        """Write a card id to the next card or key; returns what was written."""

    def cancel_write(self) -> None: ...


@dataclass(frozen=True)
class Services:
    """Everything the handlers work with; built once in `create_app`."""

    config: Config
    db: Database
    ledger: Ledger
    pins: PinChecker
    sessions: Sessions
    hub: Hub
    scans: ScanPipeline
    sync: SyncWorker
    readers: list[Reader]
    tickets: CardTickets
    tags: TagWriter | None = None  # None: this till cannot write member cards


def _services(connection: HTTPConnection) -> Services:
    return connection.app.state.services


def _token(connection: HTTPConnection) -> str | None:
    scheme, _, token = connection.headers.get("authorization", "").partition(" ")
    return token if scheme.lower() == "bearer" and token else None


S = Annotated[Services, Depends(_services)]
Token = Annotated[str | None, Depends(_token)]

Pin = Annotated[str, Field(pattern=r"^[0-9]{4,12}$")]


class AuthIn(BaseModel):
    account_id: str
    pin: Pin | None = None
    card_ticket: str | None = Field(default=None, max_length=100)


class CardIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)  # what the member calls this card
    current_pin: Pin | None = None
    # A FIDO2 key's own PIN, sent on a retry after `fido_pin_required` (spec 4.4).
    key_pin: str | None = Field(default=None, min_length=4, max_length=63)


class LineIn(BaseModel):
    product_id: str | None
    qty: int = Field(ge=1, le=9999)
    # Only for a custom amount (product_id null); ignored for a catalogue product.
    name: str | None = Field(default=None, min_length=1, max_length=40)
    unit_price_cents: int | None = Field(default=None, ge=1, le=1_000_000)


class SaleIn(BaseModel):
    payment: Literal["balance", "cash"]
    account_id: str | None = None
    items: list[LineIn] = Field(min_length=1, max_length=200)
    total_cents: int


class TopupIn(BaseModel):
    account_id: str
    method: Literal["cash", "bank"]
    amount_cents: int


class VoidIn(BaseModel):
    target_id: str
    reason: str | None = Field(default=None, max_length=200)


class NewAccountIn(BaseModel):
    name: str
    pin: Pin | None = None


class RenameIn(BaseModel):
    name: str


class PinIn(BaseModel):
    pin: Pin | None  # null removes the PIN
    current_pin: Pin | None = None


class BacklightIn(BaseModel):
    dimmed: bool


class ScanIn(BaseModel):
    text: str = Field(min_length=1, max_length=200)
    source: Literal["scanner", "card"]


# --- status, config, catalogue -------------------------------------------------


def status(s: Services) -> dict[str, Any]:
    """What the status bar and Diagnostics show. Holds no PIN, pepper, hash or token."""
    states = {reader.source: reader.state for reader in s.readers}
    with s.db.read() as conn:
        state = read_state(conn)
        pending = queries.pending_count(conn, s.config.device_id)
    return {
        **asdict(s.sync.status()),
        "pending": pending,
        "pull_cursor": state.pull_cursor,
        "snapshot_version": state.snapshot_version,
        "readers": {source: states.get(source, "disabled") for source in ("scanner", "card")},
        "location": {"id": state.location_id, "name": state.location_name},
    }


def publish_status(s: Services) -> None:
    s.hub.publish({"type": "status", **status(s)})


@router.get("/api/status")
def get_status(s: S) -> dict[str, Any]:
    return status(s)


@router.get("/api/config")
def get_config(s: S) -> dict[str, Any]:
    """Settings for the UI. The snapshot part changes when `snapshot_version` in the status does."""
    with s.db.read() as conn:
        state = read_state(conn)
        settings = queries.settings(conn)
    return {
        "language": s.config.language,
        "simulator": s.config.simulator,
        "ui": {**asdict(s.config.ui), "session_idle_seconds": sessions.IDLE_SECONDS},
        "topup_presets_cents": settings["topup_presets_cents"],
        "bank_enabled": settings["bank"] is not None,
        "card_binding": s.tags is not None,
        "device": {
            "device_id": s.config.device_id,
            "device_no": state.device_no,
            "version": __version__,
        },
    }


@router.get("/api/products")
def get_products(s: S) -> dict[str, Any]:
    with s.db.read() as conn:
        return {"products": queries.products_for_sale(conn)}


@router.get("/api/events/recent")
def get_recent_cash_sales(s: S) -> dict[str, Any]:
    with s.db.read() as conn:
        return {"events": queries.recent_cash_sales(conn, s.config.device_id)}


@router.put("/api/backlight")
def put_backlight(body: BacklightIn, s: S) -> dict[str, Any]:
    """The UI dims after `dim_after_minutes` idle and wakes on a touch, a scan or a card."""
    backlight.set_dimmed(s.config.backlight, body.dimmed)
    return {}


@router.post("/api/sync", status_code=202)
def post_sync(s: S) -> dict[str, Any]:
    """Ask for a sync cycle now. The outcome arrives as a `status` message."""
    s.sync.request_cycle()
    return status(s)


# --- accounts and sessions -----------------------------------------------------


def _summary(account: queries.Account) -> dict[str, Any]:
    """An account without its balance: what anyone at the till may see."""
    return {
        "account_id": account.account_id,
        "name": account.shown_name,
        "has_pin": account.has_pin,
    }


def _require_session(s: Services, token: str | None, account_id: str) -> None:
    if s.sessions.account_for(token) != account_id:
        raise Refused("session_required", "no valid session for that account", 401)


def _check_pin(s: Services, account_id: str, pin: str) -> None:
    result = s.pins.check(account_id, pin)
    if result.locked_seconds:
        _raise_locked(result.locked_seconds)
    if not result.ok:
        raise Refused("wrong_pin", "that is not the PIN", 401)


def _raise_locked(seconds: int) -> None:
    raise Refused(
        "locked", "too many wrong PINs; the account is locked", 423, retry_after_seconds=seconds
    )


def _wrote(s: Services, written: Written, **more: Any) -> dict[str, Any]:
    """The answer to a POST that wrote an event; also wakes the sync worker and the status bar."""
    s.sync.request_cycle()
    publish_status(s)
    return {"event": written.event, "balance_cents": written.balance_cents, **more}


@router.get("/api/accounts")
def search_accounts(s: S, q: str = "") -> dict[str, Any]:
    with s.db.read() as conn:
        found = queries.search_accounts(conn, s.config.device_id, q)
    return {"accounts": [_summary(account) for account in found]}


@router.post("/api/auth")
def post_auth(body: AuthIn, s: S) -> dict[str, Any]:
    """Open a session for one account: straight away without a PIN or with the ticket of
    its card, else after the PIN."""
    with s.db.read() as conn:
        account = queries.get_account(conn, body.account_id)
    if account is None:
        raise Refused("unknown_account", "no such account on this till", 404)
    by_card = s.tickets.redeem(body.card_ticket, account.account_id)
    if account.has_pin and not by_card:
        if body.pin is None:
            locked = s.pins.locked_seconds(account.account_id)
            if locked:
                _raise_locked(locked)
            raise Refused("pin_required", "that account has a PIN", 401)
        _check_pin(s, account.account_id, body.pin)
    return {
        "token": s.sessions.open(account.account_id),
        "expires_in_seconds": sessions.IDLE_SECONDS,
        "account": _summary(account),
    }


@router.get("/api/auth")
def get_auth(s: S, token: Token) -> dict[str, Any]:
    """Keep a session alive: the UI asks on every touch while the account is attached.

    Without this the token would die during 30 seconds of tapping tiles, which
    make no request, while Home still shows "Paying as NAME" (spec 5.2).
    """
    account_id = s.sessions.account_for(token)
    if account_id is None:
        raise Refused("session_required", "no valid session", 401)
    return {"account_id": account_id, "expires_in_seconds": sessions.IDLE_SECONDS}


@router.delete("/api/auth")
def delete_auth(s: S, token: Token) -> dict[str, Any]:
    """End the session: after the sale, on Done or on the UI's idle timeout (spec 5.2)."""
    s.sessions.close(token)
    return {}


@router.post("/api/accounts", status_code=201)
def post_account(body: NewAccountIn, s: S) -> dict[str, Any]:
    """Create an account, with a PIN if one is given, and open a session for it."""
    account_id = uuid7()
    pin_hash = s.pins.hash_pin(account_id, body.pin) if body.pin else None
    written = s.ledger.create_account(account_id, body.name, pin_hash)
    account = {
        "account_id": account_id,
        "name": written.event["payload"]["name"],
        "has_pin": pin_hash is not None,
    }
    return _wrote(s, written, account=account, token=s.sessions.open(account_id))


@router.get("/api/accounts/{account_id}")
def get_account(account_id: str, s: S, token: Token) -> dict[str, Any]:
    _require_session(s, token, account_id)
    with s.db.read() as conn:
        account = queries.get_account(conn, account_id)
        events = queries.account_events(conn, account_id)
    if account is None:  # cannot happen with a session, which needs the account
        raise Refused("unknown_account", "no such account on this till", 404)
    return {
        **_summary(account),
        "active": account.active,
        "balance_cents": account.balance_cents,
        "events": events,
    }


@router.post("/api/accounts/{account_id}")
def post_rename(account_id: str, body: RenameIn, s: S, token: Token) -> dict[str, Any]:
    _require_session(s, token, account_id)
    return _wrote(s, s.ledger.rename(account_id, body.name))


@router.post("/api/accounts/{account_id}/pin")
def post_pin(account_id: str, body: PinIn, s: S, token: Token) -> dict[str, Any]:
    """Set a first PIN with the session alone; change or remove one with the current PIN."""
    _require_session(s, token, account_id)
    with s.db.read() as conn:
        account = queries.get_account(conn, account_id)
    if account is not None and account.has_pin:
        if body.current_pin is None:
            raise Refused("pin_required", "changing or removing a PIN needs the current PIN", 401)
        _check_pin(s, account_id, body.current_pin)
    pin_hash = s.pins.hash_pin(account_id, body.pin) if body.pin else None
    return _wrote(s, s.ledger.set_pin(account_id, pin_hash))


@router.post("/api/accounts/{account_id}/card")
def post_card(account_id: str, body: CardIn, s: S, token: Token) -> dict[str, Any]:
    """Make the next card held to the reader a card of this account (spec 4.4).

    The card gets a new random id, and a `card_added` event ties that id to
    the account under the given name. Answers once both are done, or with an
    error after `CARD_WAIT_SECONDS`. The card opens the account without the
    PIN from then on, so an account with a PIN asks for it here, as changing
    the PIN does.
    """
    _require_session(s, token, account_id)
    if s.tags is None:
        raise Refused("card_unavailable", "this till has no reader that writes cards", 404)
    name = card_name(body.name)
    with s.db.read() as conn:
        account = queries.get_account(conn, account_id)
        ready = read_state(conn).setup_complete
    if not ready:  # before a card is touched: its event could not be written
        raise Refused("setting_up", "the till has not finished its first sync", 503)
    if account is not None and account.has_pin:
        if body.current_pin is None:
            raise Refused("pin_required", "writing a card needs the current PIN", 401)
        _check_pin(s, account_id, body.current_pin)
    card_id = str(uuid.uuid4())
    try:
        write = s.tags.write(card_id, CARD_WAIT_SECONDS, body.key_pin)
    except (TagError, FidoError, SwissPassError) as error:
        log.info("card: not written (%s)", error.code)
        raise Refused(error.code, "the card was not written") from None
    # A SwissPass carries its own id (its MediumID); a DESFire card or FIDO key
    # was given the random one above. Should this fail, a written token holds an
    # id nobody knows and opens nothing.
    written = s.ledger.add_card(
        account_id, write.card_id or card_id, name, card_type=write.card_type,
        replaces=write.previous,
        fido_credential_id=write.fido_credential_id, fido_public_key=write.fido_public_key,
    )
    return _wrote(s, written)


@router.delete("/api/accounts/{account_id}/card")
def delete_card(account_id: str, s: S, token: Token) -> dict[str, Any]:
    """Stop waiting for a card: the member tapped Cancel."""
    _require_session(s, token, account_id)
    if s.tags is not None:
        s.tags.cancel_write()
    return {}


# --- sales, top-ups, voids -----------------------------------------------------


@router.post("/api/sales", status_code=201)
def post_sale(body: SaleIn, s: S, token: Token) -> dict[str, Any]:
    if body.account_id is not None:
        _require_session(s, token, body.account_id)
    lines = [Line(**item.model_dump()) for item in body.items]
    return _wrote(s, s.ledger.sale(body.payment, body.account_id, lines, body.total_cents))


@router.post("/api/topups", status_code=201)
def post_topup(body: TopupIn, s: S, token: Token) -> dict[str, Any]:
    _require_session(s, token, body.account_id)
    written = s.ledger.topup(body.account_id, body.method, body.amount_cents)
    qr = _bank_qr(s, written) if body.method == "bank" else None
    return _wrote(s, written, qr=qr)


def _bank_qr(s: Services, written: Written) -> dict[str, Any]:
    """Both payment QR codes for a bank top-up that is already written (spec 2.6: event first)."""
    event = written.event
    with s.db.read() as conn:
        bank = queries.settings(conn)["bank"]
        account = queries.get_account(conn, event["account_id"])
    name = (account.name if account else None) or ""
    amount, reference = event["payload"]["amount_cents"], event["payload"]["reference"]
    return {
        "upn_svg": _svg(upnqr.build_upn_qr, bank, name, amount, reference),
        "epc_svg": _svg(epcqr.build_epc_qr, bank, name, amount, reference),
        "amount_cents": amount,
        "iban": bank["iban"],
        "reference": reference,
        "recipient_name": bank["recipient_name"],
    }


def _svg(build: Callable[..., Any], *args: Any) -> str | None:
    """One code as SVG, or None when it cannot be built.

    The top-up is in the ledger by now, so a failure here must not turn the
    answer into an error: the member can still type the texts in.
    """
    try:
        return build(*args).svg
    except Exception:
        log.exception("could not build a payment QR code")
        return None


@router.post("/api/voids", status_code=201)
def post_void(body: VoidIn, s: S, token: Token) -> dict[str, Any]:
    """Void an event of the session's account, or a recent cash sale of this till."""
    authorised = s.sessions.account_for(token)
    return _wrote(s, s.ledger.void(body.target_id, authorised, body.reason))


# --- readers ---------------------------------------------------------------------


@router.post("/api/sim/scan", status_code=202)
async def post_sim_scan(body: ScanIn, s: S) -> dict[str, Any]:
    """Simulator only: feed a string into the pipeline as if a reader had delivered it."""
    if not s.config.simulator:
        raise Refused("not_found", "only in simulator mode", 404)
    await s.scans.handle(body.text, body.source)
    return {}


@router.websocket("/ws")
async def websocket(ws: WebSocket) -> None:
    """Messages to the UI: the status first, then scans and status changes as they happen."""
    s = _services(ws)
    await ws.accept()
    queue = s.hub.connect()
    try:
        await ws.send_json({"type": "status", **await asyncio.to_thread(status, s)})
        sender = asyncio.create_task(_send_all(ws, queue))
        try:
            while True:  # the UI sends nothing; this only notices the close
                await ws.receive_text()
        except WebSocketDisconnect:
            pass
        finally:
            sender.cancel()
    finally:
        s.hub.disconnect(queue)


async def _send_all(ws: WebSocket, queue: asyncio.Queue[dict[str, Any]]) -> None:
    while True:
        await ws.send_json(await queue.get())
