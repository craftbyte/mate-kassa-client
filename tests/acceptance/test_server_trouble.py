"""Acceptance 3: with the server unreachable, slow or returning 500, the local
API answers as fast as with a healthy server.

One till process sells through a healthy fake server first: that is the
baseline. Then its link is broken in each of the three ways and the same
requests are timed again, while the sync worker is failing in the background.
The request timeout stays at 2 seconds here and the backoff short, so a sync
attempt is under way for most of the measurement.
"""

import statistics
import time

import pytest

from .conftest import TillProcess, wait_for

SALE = {"payment": "cash", "items": [{"product_id": "cola-05", "qty": 2}], "total_cents": 500}
ROUNDS = 40
EXPECTED_ERROR = {"down": "unreachable", "hang": "timeout", "500": "http_500"}


def timings(till: TillProcess) -> dict[str, list[float]]:
    """Seconds per request for what a sale at the screen needs, `ROUNDS` times each."""
    requests = {
        "sale": lambda: till.http.post("/api/sales", json=SALE),
        "status": lambda: till.http.get("/api/status"),
        "products": lambda: till.http.get("/api/products"),
        "picker": lambda: till.http.get("/api/accounts", params={"q": "a"}),
        "sync now": lambda: till.http.post("/api/sync"),
    }
    taken: dict[str, list[float]] = {name: [] for name in requests}
    for _ in range(ROUNDS):
        for name, send in requests.items():
            started = time.perf_counter()
            response = send()
            taken[name].append(time.perf_counter() - started)
            assert response.status_code < 300, response.text
        time.sleep(0.02)  # spread the rounds over several sync attempts
    return taken


@pytest.mark.parametrize("server", ["fake"], indirect=True)
def test_3_server_trouble_does_not_change_local_response_times(make_till, server):
    till = make_till()
    till.new_account("ana")
    till.sync()
    assert till.status()["online"]
    timings(till)  # warm-up
    baseline = timings(till)

    for mode, error in EXPECTED_ERROR.items():
        till.link.set(mode)
        wait_for(lambda: (till.status()["last_error"] or "").startswith(error), 20, f"for {error}")
        wait_for(lambda: not till.status()["online"], what="for the till to count as offline")
        pending = till.status()["pending"]

        troubled = timings(till)

        status = till.status()
        assert status["last_error"].startswith(error) and not status["online"]
        assert status["pending"] == pending + ROUNDS  # nothing got through meanwhile
        for name, seconds in troubled.items():
            usual = statistics.median(baseline[name])
            median, worst = statistics.median(seconds), max(seconds)
            report = f"{name} with the server {mode}: median {median * 1000:.1f} ms, " \
                     f"worst {worst * 1000:.1f} ms, usually {usual * 1000:.1f} ms"
            # The same speed: within twice the usual median plus 10 ms of scheduling
            # noise. One hung request would add the 2 s timeout, and no single
            # request may come near the 300 ms of spec 5.4 either.
            assert median < 2 * usual + 0.010, report
            assert worst < 0.300, report

        till.link.set("up")
        till.sync()
        assert till.status()["online"]
