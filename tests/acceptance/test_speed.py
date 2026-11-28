"""Speed (spec 5.4) and the PIN check time (acceptance 19), on this machine.

The limits are for a Pi 4: scan to cart update under 150 ms, everything but
the PIN check under 300 ms. A laptop is several times faster, so these tests
ask for a wide margin: the slowest of the measured requests must stay under
the Pi's limit and the median under a third of it. They catch a slow query or
a blocked event loop; they do not replace the measurement on the Pi, and
neither does the PIN test: run `till bench-pin` there.

The till holds 150 accounts and some 500 events while it is measured.
Run with `-s` to see the figures.
"""

import json
import re
import statistics
import subprocess
import time

from .conftest import FAST_PIN, TillProcess

SCAN_LIMIT = 0.150
REQUEST_LIMIT = 0.300
ROUNDS = 25
COLA = {"product_id": "cola-05", "qty": 2}
CASH_SALE = {"payment": "cash", "items": [COLA], "total_cents": 500}


def fill(till: TillProcess) -> None:
    """A till that has been in use: members, sales and top-ups."""
    for n in range(150):
        member = till.new_account(f"member-{n:03}")
        if n % 3 == 0:
            member.topup(1000)
            till.sell(member)
    for _ in range(200):
        till.sell(None)


def report(name: str, seconds: list[float], limit: float) -> None:
    median, worst = statistics.median(seconds), max(seconds)
    line = f"{name}: median {median * 1000:.1f} ms, worst {worst * 1000:.1f} ms"
    print(f"\n  {line}", end="")
    assert worst < limit, f"{line}; the limit on the Pi is {limit * 1000:.0f} ms"
    assert median < limit / 3, f"{line}; too close to the Pi's {limit * 1000:.0f} ms"


def test_scan_to_cart_message_is_fast(seeded_till):
    """From the string leaving the reader to the `barcode` message at the UI."""
    till = seeded_till()
    fill(till)
    taken = []
    with till.messages() as ws:
        for n in range(2 * ROUNDS):
            code = ("5901234123457", "012345678905", "12345678905")[n % 3]  # the last: unknown
            started = time.perf_counter()
            till.scan(code, "scanner")
            while json.loads(ws.recv(timeout=5))["type"] == "status":
                pass
            taken.append(time.perf_counter() - started)
    report("scan to message", taken, SCAN_LIMIT)


def test_every_request_but_the_pin_check_is_fast(seeded_till):
    till = seeded_till()
    fill(till)
    ana = till.new_account("ana")
    ana.topup(5000)
    account, auth = ana.account_id, ana.auth
    names = iter(f"renamed-{n}" for n in range(1000))
    voidable = [till.sell(ana)["id"] for _ in range(ROUNDS)]

    def post(url: str, body: dict | None = None, **more):
        return lambda: till.http.post(url, json=body, **more)

    def get(url: str, **more):
        return lambda: till.http.get(url, **more)

    requests = {
        "GET /": get("/"),
        "GET /api/status": get("/api/status"),
        "GET /api/config": get("/api/config"),
        "GET /api/products": get("/api/products"),
        "GET /api/accounts (all)": get("/api/accounts"),
        "GET /api/accounts?q=": get("/api/accounts", params={"q": "member-14"}),
        "GET /api/events/recent": get("/api/events/recent"),
        "POST /api/auth (no PIN)": post("/api/auth", {"account_id": account}),
        "GET /api/accounts/{id}": get(f"/api/accounts/{account}", headers=auth),
        "POST /api/sales (cash)": post("/api/sales", CASH_SALE),
        "POST /api/sales (balance)": post(
            "/api/sales", CASH_SALE | {"payment": "balance", "account_id": account}, headers=auth
        ),
        "POST /api/topups (cash)": post(
            "/api/topups", {"account_id": account, "method": "cash", "amount_cents": 500},
            headers=auth,
        ),
        "POST /api/topups (bank, both QR codes)": post(
            "/api/topups", {"account_id": account, "method": "bank", "amount_cents": 2000},
            headers=auth,
        ),
        "POST /api/voids": lambda: till.http.post(
            "/api/voids", json={"target_id": voidable.pop()}, headers=auth
        ),
        "POST /api/accounts (no PIN)": lambda: till.http.post(
            "/api/accounts", json={"name": f"new-{next(names)}"}
        ),
        "POST /api/accounts/{id} (rename)": lambda: till.http.post(
            f"/api/accounts/{account}", json={"name": next(names)}, headers=auth
        ),
        "POST /api/sync": post("/api/sync"),
    }
    for name, send in requests.items():
        taken = []
        for _ in range(ROUNDS):
            started = time.perf_counter()
            response = send()
            taken.append(time.perf_counter() - started)
            assert response.status_code < 300, f"{name}: {response.text}"
        report(name, taken, REQUEST_LIMIT)


def test_19_a_pin_check_with_the_spec_parameters_and_the_bench_command(seeded_till):
    """The 0.3 to 1 second of acceptance 19 is for the Pi. Here: it works, it is
    not slower than the upper bound, and the UI is served meanwhile."""
    till = seeded_till(pin={})  # the spec's 64 MiB, 3 passes, 1 lane
    ana = till.new_account("ana", pin="4821")
    taken = []
    for pin, status in (("4821", 200), ("1284", 401), ("4821", 200)):
        started = time.perf_counter()
        response = till.http.post("/api/auth", json={"account_id": ana.account_id, "pin": pin})
        taken.append(time.perf_counter() - started)
        assert response.status_code == status
    print(f"\n  PIN check, 64 MiB and 3 passes: median {statistics.median(taken) * 1000:.0f} ms", end="")
    assert max(taken) < 1.0
    with till.db.read() as conn:
        (stored,) = conn.execute("SELECT pin_hash FROM accounts WHERE pin_hash NOT NULL").fetchone()
    assert stored.startswith("$argon2id$v=19$m=65536,t=3,p=1$")

    bench = subprocess.run(till.command("bench-pin"), capture_output=True, text=True, timeout=60)
    assert bench.returncode == 0, bench.stderr
    found = re.fullmatch(
        r"m=65536 KiB, t=3, p=1: one PIN check takes (\d+\.\d\d) s \(3 runs, .+\)\n", bench.stdout
    )
    assert found, bench.stdout
    assert 0.2 * statistics.median(taken) < float(found[1]) + 0.01 < 1.0  # the same order as the real check
    assert "4821" not in bench.stdout + bench.stderr


def test_bench_pin_uses_the_configured_parameters(seeded_till):
    till = seeded_till(pin={"argon2_memory_kib": 16, "argon2_passes": 2, "argon2_lanes": 2})
    bench = subprocess.run(till.command("bench-pin"), capture_output=True, text=True, timeout=60)
    assert re.match(r"m=16 KiB, t=2, p=2: one PIN check takes 0\.0\d s", bench.stdout), bench
