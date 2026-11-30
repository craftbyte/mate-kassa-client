"""The `till` command."""

import argparse
import logging
import statistics
import sys
import time
from typing import Any

import uvicorn

from till.app import create_app
from till.config import Config, ConfigError, config_path, load_config
from till.db import Database
from till.pin import PinChecker
from till.projections import rebuild_projections


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="till", description="Hackspace Till")
    parser.add_argument("--config", help="config file (default: $TILL_CONFIG, /etc/till/config.toml)")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("run", help="start the backend")
    commands.add_parser("rebuild", help="recompute the projections from the events")
    commands.add_parser("bench-pin", help="time a PIN check with the configured Argon2 parameters")
    card = commands.add_parser("card", help="read the id of the member card on the PC/SC reader")
    card.add_argument("--write", metavar="CARD_ID", help="set the card up and give it this id (a UUID)")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

    try:
        config = load_config(config_path(args.config))
        # The app is built here too: a bad reader config is a ConfigError as well.
        app = create_app(config) if args.command == "run" else None
    except ConfigError as exc:
        print(f"till: {exc}", file=sys.stderr)
        return 2

    match args.command:
        case "run":
            # No access log: a query string can hold a username, also one read
            # from a card, and the log must hold no card data (spec 7.3, item 21).
            # httpx would log every sync request, four lines each 15 seconds.
            logging.getLogger("httpx").setLevel(logging.WARNING)
            uvicorn.run(app, host=config.host, port=config.port, access_log=False)
        case "rebuild":
            db = Database(config.db_path)
            db.migrate()
            with db.write() as conn:
                rebuild_projections(conn)
            print("Projections rebuilt.")
        case "bench-pin":
            # Spec 2.7: tune the parameters until one check takes about half a
            # second on the slowest till. Run this on the Pi itself.
            pins = PinChecker(Database(config.db_path), config.pin, config.pepper, time.time)
            seconds = sorted(pins.time_check() for _ in range(3))
            pin = config.pin
            print(
                f"m={pin.argon2_memory_kib} KiB, t={pin.argon2_passes}, p={pin.argon2_lanes}: "
                f"one PIN check takes {statistics.median(seconds):.2f} s "
                f"(3 runs, {seconds[0]:.2f} to {seconds[-1]:.2f} s)"
            )
        case "card":
            return _card(config, args.write)
    return 0


CARD_WAIT_SECONDS = 30


def _card(config: Config, write: str | None) -> int:
    """Check a reader and a card by hand. Stop the till service first: it reads cards too."""
    from till.desfire.card import Desfire
    from till.desfire.tag import TagError, read_card, write_card
    from till.readers import build_readers

    if config.card.backend != "pcsc":
        print("till: the card backend is not pcsc", file=sys.stderr)
        return 2
    try:
        reader: Any = build_readers(config)[-1]
        port = reader._open_port()
    except (ConfigError, OSError) as exc:
        print(f"till: no card reader: {exc}", file=sys.stderr)
        return 1
    try:
        print("Hold a card to the reader.")
        deadline = time.monotonic() + CARD_WAIT_SECONDS
        present = False
        while not present and time.monotonic() < deadline:
            present = port.wait(deadline - time.monotonic())  # blocks until a card or the timeout
        if not present:
            print("No card.")
            return 1
        connection = port.connect()
        try:
            card = Desfire(connection.transceive)
            if write:
                write_card(card, reader._settings, write)
                print("Written.")
            print(f"Card id {read_card(card, reader._settings)}")
        finally:
            connection.close()
    except (TagError, OSError, ValueError) as exc:
        print(f"till: {exc}", file=sys.stderr)
        return 1
    finally:
        port.close()
    return 0
