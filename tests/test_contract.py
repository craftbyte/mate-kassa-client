"""The shared contract fixtures (contract/), copied unchanged from the server project."""

import tempfile
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from helpers import contract, projection_state
from till import syncstore
from till.db import Database
from till.events import InvalidEvent, validate_event
from till.projections import rebuild_projections

VALID = contract("valid_events.json")["cases"]
INVALID = contract("invalid_events.json")["cases"]
PROJECTION = contract("projection.json")
EXPECTED = {
    key: [{k: v for k, v in entry.items() if k != "why"} for entry in value]
    if key in ("accounts", "cards") else value
    for key, value in PROJECTION["expected"].items()
    if key != "cards_note"
}


def pulled(events: list[dict]) -> list[dict]:
    """Events as a pull would deliver them in this order."""
    return [{**event, "server_seq": n} for n, event in enumerate(events, start=1)]


@pytest.mark.parametrize("case", VALID, ids=lambda case: case["name"])
def test_valid_events_are_accepted_and_stored_as_received(case, db: Database):
    validate_event(case["event"])
    syncstore.apply_pulled_page(db, pulled([case["event"]]))
    assert syncstore.pending_events(db, case["event"]["device_id"]) == [case["event"]]


@pytest.mark.parametrize("case", INVALID, ids=lambda case: case["name"])
def test_invalid_events_are_rejected(case, db: Database):
    with pytest.raises(InvalidEvent):
        validate_event(case["event"])
    if "server_seq" not in case["event"]:  # a pull always carries one; nothing to test there
        with pytest.raises(InvalidEvent):
            syncstore.apply_pulled_page(db, pulled([case["event"]]))
        assert syncstore.state(db).pull_cursor == 0


def test_projection_in_the_listed_order(db: Database):
    syncstore.apply_pulled_page(db, pulled(PROJECTION["events"]))
    assert projection_state(db) == EXPECTED


@settings(max_examples=75, deadline=None)
@given(order=st.permutations(PROJECTION["events"]), page_size=st.integers(1, 30))
def test_projection_in_any_order_and_any_paging(order, page_size):
    """Acceptance 11: any shuffled order of the fixture events gives the expected state."""
    with tempfile.TemporaryDirectory() as folder:
        db = Database(Path(folder) / "till.db")
        db.migrate()
        events = pulled(order)
        for start in range(0, len(events), page_size):
            syncstore.apply_pulled_page(db, events[start : start + page_size])
        assert projection_state(db) == EXPECTED

        with db.read() as conn:
            before = [tuple(r) for t in ("accounts", "voided") for r in conn.execute(f"SELECT * FROM {t} ORDER BY 1")]
        with db.write() as conn:
            rebuild_projections(conn)
        with db.read() as conn:
            after = [tuple(r) for t in ("accounts", "voided") for r in conn.execute(f"SELECT * FROM {t} ORDER BY 1")]
        assert after == before
