"""PIN hashing (spec 2.7) and the lockout (spec 5.3, acceptance 15)."""

import base64
import hashlib
import hmac
import re

from argon2.low_level import Type, hash_secret_raw

from conftest import PEPPER
from helpers import FakeClock, foreign_event
from till import syncstore
from till.config import Config, PinConfig
from till.db import Database
from till.events import PIN_HASH_PATTERN, uuid7
from till.pin import PinChecker
from till.projections import rebuild_projections


def give_pin(db: Database, pins: PinChecker, pin: str = "4711") -> str:
    """An account with a PIN, arriving as a pull from another till would bring it."""
    account_id = uuid7()
    pin_hash = pins.hash_pin(account_id, pin)
    syncstore.apply_pulled_page(db, [foreign_event("pin_set", account_id, payload={"pin_hash": pin_hash})])
    return account_id


def b64decode(text: str) -> bytes:
    return base64.b64decode(text + "=" * (-len(text) % 4))


def test_hash_is_argon2id_over_the_peppered_hmac(pins: PinChecker):
    account_id = uuid7()
    phc = pins.hash_pin(account_id, "4711")
    assert re.fullmatch(PIN_HASH_PATTERN, phc)
    _, variant, version, params, salt, digest = phc.split("$")
    assert (variant, version, params) == ("argon2id", "v=19", "m=8,t=1,p=1")
    assert len(b64decode(salt)) == 16 and len(b64decode(digest)) == 32

    password = hmac.new(PEPPER, f"{account_id}:4711".encode(), hashlib.sha256).hexdigest()
    expected = hash_secret_raw(
        password.encode(), b64decode(salt), time_cost=1, memory_cost=8, parallelism=1,
        hash_len=32, type=Type.ID,
    )
    assert b64decode(digest) == expected
    assert pins.hash_pin(account_id, "4711") != phc  # a fresh salt every time


def test_correct_and_wrong_pin(db: Database, pins: PinChecker):
    account_id = give_pin(db, pins)
    assert pins.check(account_id, "4711").ok
    assert not pins.check(account_id, "4712").ok
    assert pins.check(uuid7(), "4711").ok  # no PIN set: anything opens it


def test_the_hash_is_bound_to_the_account_and_the_pepper(db: Database, pins: PinChecker, config: Config, clock):
    account_id = give_pin(db, pins)
    other = uuid7()
    with db.read() as conn:
        pin_hash = conn.execute("SELECT pin_hash FROM accounts").fetchone()[0]
    syncstore.apply_pulled_page(db, [foreign_event("pin_set", other, payload={"pin_hash": pin_hash})])
    assert not pins.check(other, "4711").ok
    assert not PinChecker(db, config.pin, bytes(32), clock).check(account_id, "4711").ok


def test_parameters_are_read_from_the_phc_string(db: Database, pins: PinChecker, config: Config, clock):
    account_id = give_pin(db, pins)
    stronger = PinChecker(db, PinConfig(argon2_memory_kib=64, argon2_passes=2), PEPPER, clock)
    assert stronger.check(account_id, "4711").ok
    assert "m=64,t=2,p=1" in stronger.hash_pin(account_id, "4711")


def test_a_broken_hash_never_matches(db: Database, pins: PinChecker):
    account_id = uuid7()
    broken = "$argon2id$v=19$m=8,t=1,p=1$AAAA$AAAA"
    syncstore.apply_pulled_page(db, [foreign_event("pin_set", account_id, payload={"pin_hash": broken})])
    assert not pins.check(account_id, "4711").ok


def test_lockout_after_five_wrong_then_doubling_up_to_an_hour(db: Database, pins: PinChecker, clock: FakeClock):
    account_id = give_pin(db, pins)
    for _ in range(4):
        result = pins.check(account_id, "0000")
        assert not result.ok and result.locked_seconds == 0
    assert pins.check(account_id, "0000").locked_seconds == 60

    # While locked even the right PIN is refused, and does not count as a guess.
    assert pins.check(account_id, "4711") == pins.check(account_id, "0000")
    assert pins.locked_seconds(account_id) == 60
    clock.advance(59.5)
    assert pins.locked_seconds(account_id) == 1
    clock.advance(0.5)
    assert pins.locked_seconds(account_id) == 0

    locks = []
    for _ in range(8):
        lock = pins.check(account_id, "0000").locked_seconds
        locks.append(lock)
        clock.advance(lock)
    assert locks == [120, 240, 480, 960, 1920, 3600, 3600, 3600]


def test_a_correct_pin_resets_the_count(db: Database, pins: PinChecker, clock: FakeClock):
    account_id = give_pin(db, pins)
    for _ in range(4):
        pins.check(account_id, "0000")
    assert pins.check(account_id, "4711").ok
    for _ in range(4):
        assert pins.check(account_id, "0000").locked_seconds == 0
    assert pins.check(account_id, "0000").locked_seconds == 60
    clock.advance(60)
    assert pins.check(account_id, "4711").ok
    assert pins.check(account_id, "0000").locked_seconds == 0  # back to the first wrong one


def test_count_and_lock_survive_a_restart(db: Database, pins: PinChecker, config: Config, clock: FakeClock):
    account_id = give_pin(db, pins)
    for _ in range(3):
        pins.check(account_id, "0000")
    restarted = PinChecker(Database(config.db_path), config.pin, PEPPER, clock)
    restarted.check(account_id, "0000")
    assert restarted.check(account_id, "0000").locked_seconds == 60
    again = PinChecker(Database(config.db_path), config.pin, PEPPER, clock)
    assert again.locked_seconds(account_id) == 60
    assert not again.check(account_id, "4711").ok


def test_each_account_counts_on_its_own(db: Database, pins: PinChecker):
    locked, free = give_pin(db, pins), give_pin(db, pins)
    for _ in range(5):
        pins.check(locked, "0000")
    assert pins.locked_seconds(locked) == 60
    assert pins.check(free, "4711").ok


def locked_account(db: Database, pins: PinChecker, clock: FakeClock) -> str:
    """An account that is locked for the third time: 7 wrong PINs, then one more."""
    account_id = give_pin(db, pins)
    for _ in range(7):
        pins.check(account_id, "0000")
        clock.advance(pins.locked_seconds(account_id))
    pins.check(account_id, "0000")
    assert pins.locked_seconds(account_id) > 0
    return account_id


def attempts(db: Database, account_id: str) -> int:
    with db.read() as conn:
        (count,) = conn.execute(
            "SELECT count(*) FROM pin_attempts WHERE account_id = ?", (account_id,)
        ).fetchone()
    return count


def test_a_pin_cleared_on_the_server_ends_the_lock_and_the_count(db: Database, pins: PinChecker, clock: FakeClock):
    """Spec 5.3: an admin clears a forgotten PIN; the member's next PIN must work at once."""
    account_id = locked_account(db, pins, clock)
    cleared = foreign_event("pin_set", account_id, payload={"pin_hash": None}, device_id="server")
    syncstore.apply_pulled_page(db, [cleared])
    assert (pins.locked_seconds(account_id), attempts(db, account_id)) == (0, 0)

    new_hash = pins.hash_pin(account_id, "5678")
    syncstore.apply_pulled_page(db, [foreign_event("pin_set", account_id, payload={"pin_hash": new_hash})])
    assert pins.check(account_id, "5678").ok
    for _ in range(4):  # and the count starts at 0 again
        assert pins.check(account_id, "0000").locked_seconds == 0
    assert pins.check(account_id, "0000").locked_seconds == 60


def test_a_pin_changed_on_another_till_ends_the_lock(db: Database, pins: PinChecker, clock: FakeClock):
    account_id = locked_account(db, pins, clock)
    new_hash = pins.hash_pin(account_id, "5678")
    syncstore.apply_pulled_page(db, [foreign_event("pin_set", account_id, payload={"pin_hash": new_hash})])
    assert pins.check(account_id, "5678").ok


def test_other_events_and_a_rebuild_keep_the_lock(db: Database, pins: PinChecker, clock: FakeClock):
    account_id = locked_account(db, pins, clock)
    locked = pins.locked_seconds(account_id)
    topup = {"method": "cash", "amount_cents": 500}
    syncstore.apply_pulled_page(db, [foreign_event("topup", account_id, 500, topup)])
    with db.write() as conn:
        rebuild_projections(conn)
    assert pins.locked_seconds(account_id) == locked
    assert not pins.check(account_id, "4711").ok


def test_a_clock_set_back_never_makes_a_lock_longer_than_it_was(db: Database, pins: PinChecker, clock: FakeClock):
    """A Pi without RTC that reboots offline starts with an old clock (spec 3.4)."""
    account_id = give_pin(db, pins)
    for _ in range(5):
        pins.check(account_id, "0000")
    clock.advance(-90 * 24 * 3600)
    assert pins.locked_seconds(account_id) == 60
    clock.advance(59)
    assert pins.check(account_id, "4711").locked_seconds == 1  # the 60 seconds run from the step
    clock.advance(1)
    assert pins.check(account_id, "4711").ok
