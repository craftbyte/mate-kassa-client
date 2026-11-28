#!/usr/bin/env python3
"""The whole system on this machine: the server and one simulated till.

    ./emulator.py            start both and open the till and the admin UI
    ./emulator.py --reset    throw the emulator's data away first

The first run registers a till on the server and adds a few products. Everything
it writes is under sim/. Ctrl+C stops both processes. Standard library only.
"""

import argparse
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.request
import webbrowser
from pathlib import Path

TILL = Path(__file__).resolve().parent
SERVER = Path(os.environ.get("TILL_SERVER_DIR", TILL.parent / "mate-kassa-server")).resolve()
STATE = TILL / "sim"
SERVER_DB = STATE / "server.db"
CONFIG = STATE / "config.toml"
ADMIN_PASSWORD = "admin"
DEVICE_ID = "till-sim"

# Runs in the server's environment on first start.
SEED = """
import os
from till_server import catalogue
from till_server.catalogue import BankSettings, Product
from till_server.db import Database

db = Database(os.environ["TILL_DB_PATH"])
db.migrate()
with db.write() as conn:
    catalogue.create_location(conn, "kitchen", "Kitchen")
    products = [
        ("mate", "Club-Mate 0,5 l", 250, "Drinks", ["4029764001807"]),
        ("cola", "Cola 0,5 l", 200, "Drinks", ["5449000000996"]),
        ("water", "Water 0,5 l", 100, "Drinks", []),
        ("beer", "Beer 0,5 l", 250, "Drinks", []),
        ("coffee", "Coffee", 80, "Hot", []),
        ("tea", "Tea", 50, "Hot", []),
        ("chocolate", "Chocolate", 150, "Snacks", ["7622210449283"]),
        ("chips", "Chips", 180, "Snacks", []),
    ]
    for sort, (product_id, name, price, category, barcodes) in enumerate(products):
        catalogue.create_product(conn, Product(product_id, name, price, category, sort * 10, True, barcodes, []))
    catalogue.set_bank(conn, BankSettings(
        "Hackspace Emulator", "Trg 1", "1000 Ljubljana",
        "SI56192001234567892", "OTHR", "Top-up {name}",
    ))
    print(catalogue.create_device(conn, "%s", "Simulator", "kitchen"))
""" % DEVICE_ID


def free_port(preferred: int) -> int:
    """The preferred port, or any free one when it is taken."""
    for port in (preferred, 0):
        with socket.socket() as sock:
            try:
                sock.bind(("127.0.0.1", port))
                return sock.getsockname()[1]
            except OSError:
                continue
    raise SystemExit("no free port")


def wait_for(url: str, process: subprocess.Popen, what: str) -> None:
    for _ in range(300):
        if process.poll() is not None:
            raise SystemExit(f"{what} stopped while starting; see its output above")
        try:
            urllib.request.urlopen(url, timeout=1).close()
            return
        except OSError:
            time.sleep(0.2)
    raise SystemExit(f"{what} did not answer at {url}")


def write_config(token: str, server_port: int, till_port: int) -> None:
    CONFIG.write_text(
        f'server_url  = "http://127.0.0.1:{server_port}"\n'
        f'device_id   = "{DEVICE_ID}"\n'
        f'token       = "{token}"\n'
        'language    = "sl"\n'
        f'pepper_file = "{(STATE / "pepper").as_posix()}"\n'
        f'db_path     = "{(STATE / "till.db").as_posix()}"\n'
        f"port        = {till_port}\n\n"
        '[barcode]\nbackend = "sim"\n\n[card]\nbackend = "sim"\n',
        encoding="utf-8",
    )


def open_till(url: str) -> None:
    """A till-sized window where Chrome is installed, else a normal browser tab."""
    chrome = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
    if chrome.exists():
        subprocess.Popen(
            [str(chrome), f"--app={url}", "--window-size=800,508",
             f"--user-data-dir={STATE / 'chrome'}", "--no-first-run", "--no-default-browser-check"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    else:
        webbrowser.open(url)


def start(command: list[str], **options) -> subprocess.Popen:
    # Its own process group, so stopping reaches `uv run` and the Python under it.
    return subprocess.Popen(command, start_new_session=os.name != "nt", **options)


def stop(process: subprocess.Popen) -> None:
    if os.name == "nt":
        process.terminate()
    else:
        os.killpg(process.pid, signal.SIGTERM)


def interrupt(*_: object) -> None:
    raise KeyboardInterrupt


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--reset", action="store_true", help="delete the emulator's data first")
    parser.add_argument("--no-browser", action="store_true", help="do not open any window")
    args = parser.parse_args()

    if not (SERVER / "pyproject.toml").exists():
        raise SystemExit(f"server project not found at {SERVER}; set TILL_SERVER_DIR")
    if args.reset:
        shutil.rmtree(STATE, ignore_errors=True)
    STATE.mkdir(exist_ok=True)

    server_port, till_port = free_port(8000), free_port(8080)
    server_env = {
        **os.environ,
        "TILL_DB_PATH": str(SERVER_DB),
        "TILL_ADMIN_PASSWORD": ADMIN_PASSWORD,
        "TILL_SESSION_SECRET": "emulator-only",
        "TILL_BIND": f"127.0.0.1:{server_port}",
    }
    server_env.pop("VIRTUAL_ENV", None)
    uv_server = ["uv", "run", "--project", str(SERVER)]

    token_file = STATE / "token"
    if not SERVER_DB.exists() or not token_file.exists():
        print("First run: creating the server database, products and the till's device ...")
        for stale in STATE.glob("*.db*"):
            stale.unlink()
        seeded = subprocess.run([*uv_server, "python", "-c", SEED], env=server_env,
                                capture_output=True, text=True)
        if seeded.returncode:
            raise SystemExit(seeded.stderr)
        token_file.write_text(seeded.stdout.strip().splitlines()[-1])
    write_config(token_file.read_text().strip(), server_port, till_port)

    till_env = {key: value for key, value in os.environ.items() if key != "VIRTUAL_ENV"}
    processes: list[subprocess.Popen] = []
    # Closing the terminal or a Zed task ends the emulator like Ctrl+C does.
    for name in ("SIGINT", "SIGTERM", "SIGHUP"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), interrupt)
    try:
        server = start([*uv_server, "till-server", "serve"], env=server_env, cwd=SERVER)
        processes.append(server)
        wait_for(f"http://127.0.0.1:{server_port}/healthz", server, "the server")
        till = start(["uv", "run", "till", "--config", str(CONFIG), "run"], env=till_env, cwd=TILL)
        processes.append(till)
        wait_for(f"http://127.0.0.1:{till_port}/api/status", till, "the till")

        till_url = f"http://127.0.0.1:{till_port}/"
        admin_url = f"http://127.0.0.1:{server_port}/admin/"
        print(f"\n  Till:   {till_url}   (the SIM button injects scans and cards)"
              f"\n  Admin:  {admin_url}   password: {ADMIN_PASSWORD}"
              f"\n  Data:   {STATE}   (--reset starts over)\n  Ctrl+C stops both.\n", flush=True)
        if not args.no_browser:
            webbrowser.open(admin_url)
            open_till(till_url)
        while all(process.poll() is None for process in processes):
            time.sleep(0.5)
        return 1
    except KeyboardInterrupt:
        return 0
    finally:
        for process in processes:
            if process.poll() is None:
                stop(process)
        for process in processes:
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()


if __name__ == "__main__":
    sys.exit(main())
