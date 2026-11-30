"""The application factory: builds the parts and wires them together."""

import asyncio
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from functools import partial
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from till import api
from till.clock import Clock
from till.config import Config
from till.db import Database
from till.errors import Refused
from till.hub import Hub
from till.ledger import Ledger
from till.pin import PinChecker
from till.readers import Reader, build_readers
from till.readers.lookup import Lookup, make_lookup
from till.scans import ScanPipeline
from till.sessions import CardTickets, Sessions
from till.sync import SyncWorker, build_sync_worker

UI_DIR = Path(__file__).parent / "ui"


def create_app(
    config: Config,
    *,
    sync: SyncWorker | None = None,
    readers: list[Reader] | None = None,
    lookup: Lookup | None = None,
    clock: Clock = time.time,
) -> FastAPI:
    """The till backend. Tests pass their own sync worker, readers, lookup and clock."""
    db = Database(config.db_path)
    db.migrate()
    hub = Hub()
    tickets = CardTickets(clock)
    # With the pcsc card backend a member opens an account by tapping a card, so a
    # username scanned as a barcode must not open it (spec 4.3).
    scans = ScanPipeline(
        db, hub, lookup or make_lookup(usernames=config.card.backend != "pcsc"),
        config.username_repeat_seconds, clock, tickets,
    )
    readers = build_readers(config) if readers is None else readers
    # The PC/SC card reader hands over account ids, not strings, and can write cards.
    tags = next((reader for reader in readers if hasattr(reader, "on_tag")), None)
    if tags is not None:
        tags.on_tag(scans.handle_tag)
        if hasattr(tags, "fido_credentials"):
            tags.fido_credentials(scans.fido_credentials)
    services = api.Services(
        config=config,
        db=db,
        ledger=Ledger(db, config.device_id, config.ui, clock),
        pins=PinChecker(db, config.pin, config.pepper, clock),
        sessions=Sessions(clock),
        hub=hub,
        scans=scans,
        sync=sync or build_sync_worker(config, db),
        readers=readers,
        tickets=tickets,
        tags=tags,
    )
    status_changed = partial(api.publish_status, services)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        hub.bind(asyncio.get_running_loop())
        await services.sync.start(status_changed)
        for reader in services.readers:
            await reader.start(partial(services.scans.handle, source=reader.source), status_changed)
        try:
            yield
        finally:
            for reader in services.readers:
                await reader.stop()
            await services.sync.stop()
            hub.bind(None)

    app = FastAPI(title="Hackspace Till", lifespan=lifespan, docs_url=None, redoc_url=None)
    app.state.services = services
    app.add_exception_handler(Refused, _refused)
    app.add_exception_handler(RequestValidationError, _invalid_request)
    app.include_router(api.router)
    app.mount("/", StaticFiles(directory=UI_DIR, html=True), name="ui")
    return app


async def _refused(request: Request, exc: Refused) -> JSONResponse:
    return JSONResponse(
        {"error": exc.code, "detail": exc.detail, **exc.extra}, status_code=exc.status
    )


async def _invalid_request(request: Request, exc: RequestValidationError) -> JSONResponse:
    """Name the first bad field, never its value: the value may be a PIN."""
    error = exc.errors()[0]
    where = ".".join(str(part) for part in error["loc"])
    return JSONResponse(
        {"error": "invalid_request", "detail": f"{where}: {error['msg']}"}, status_code=422
    )
