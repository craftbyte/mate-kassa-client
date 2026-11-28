"""PIN hashing (spec 2.7) and the lockout (spec 5.3).

Nothing in this module logs, and no exception it raises carries a PIN, the
pepper or a hash.

`PinChecker.check` takes about half a second with the production parameters.
It blocks; call it from a worker thread, never from the event loop.
"""

import hashlib
import hmac
import os
import threading
import time
from dataclasses import dataclass

from argon2.exceptions import InvalidHashError, VerificationError
from argon2.low_level import Type, hash_secret, verify_secret

from till.clock import Clock
from till.config import PinConfig
from till.db import Database

SALT_BYTES = 16
HASH_BYTES = 32


@dataclass(frozen=True)
class PinCheck:
    ok: bool
    locked_seconds: int = 0  # above 0: the account is locked for this long


class PinChecker:
    def __init__(self, db: Database, config: PinConfig, pepper: bytes, clock: Clock) -> None:
        self._db = db
        self._config = config
        self._pepper = pepper
        self._clock = clock
        # One check at a time: Argon2 takes 64 MiB, and two parallel wrong
        # guesses must not be counted as one.
        self._lock = threading.Lock()

    def hash_pin(self, account_id: str, pin: str) -> str:
        """The PHC string for `pin_set.pin_hash`, with the parameters from the config."""
        return hash_secret(
            self._secret(account_id, pin),
            os.urandom(SALT_BYTES),
            time_cost=self._config.argon2_passes,
            memory_cost=self._config.argon2_memory_kib,
            parallelism=self._config.argon2_lanes,
            hash_len=HASH_BYTES,
            type=Type.ID,
        ).decode("ascii")

    def check(self, account_id: str, pin: str) -> PinCheck:
        """Check a PIN against the account's hash and keep the lockout counters.

        While the account is locked the PIN is not even looked at. An account
        without a PIN accepts anything.
        """
        with self._lock:
            locked = self.locked_seconds(account_id)
            if locked:
                return PinCheck(ok=False, locked_seconds=locked)
            with self._db.read() as conn:
                row = conn.execute(
                    "SELECT pin_hash FROM accounts WHERE account_id = ?", (account_id,)
                ).fetchone()
            pin_hash = row["pin_hash"] if row else None
            if pin_hash is None or self._matches(pin_hash, account_id, pin):
                self._reset(account_id)
                return PinCheck(ok=True)
            return PinCheck(ok=False, locked_seconds=self._count_wrong(account_id))

    def time_check(self) -> float:
        """Seconds one check takes with the configured parameters; touches no database."""
        pin_hash = self.hash_pin("bench", "0000")
        started = time.perf_counter()
        self._matches(pin_hash, "bench", "0000")
        return time.perf_counter() - started

    def locked_seconds(self, account_id: str) -> int:
        """Whole seconds until the account's lock ends; 0 when it is not locked.

        Never more than the lock the wrong guesses earned: when the clock was
        set back since (a Pi without RTC that boots offline), the lock starts
        again from now instead of lasting for the size of that step.
        """
        with self._db.read() as conn:
            row = conn.execute(
                "SELECT failed_count, locked_until FROM pin_attempts WHERE account_id = ?",
                (account_id,),
            ).fetchone()
        if row is None:
            return 0
        now, lock = self._clock(), self._lock_for(row["failed_count"])
        remaining = row["locked_until"] - now
        if remaining > lock:
            remaining = lock
            with self._db.write() as conn:
                conn.execute(
                    "UPDATE pin_attempts SET locked_until = ? WHERE account_id = ?",
                    (now + lock, account_id),
                )
        return max(0, int(remaining + 0.999))

    def _lock_for(self, failed_count: int) -> int:
        """Seconds of lock after that many wrong PINs in a row (spec 5.3)."""
        config = self._config
        if failed_count < config.lock_after_wrong:
            return 0
        doublings = failed_count - config.lock_after_wrong
        return min(config.lock_first_seconds * 2**doublings, config.lock_max_seconds)

    def _secret(self, account_id: str, pin: str) -> bytes:
        """The Argon2 password: hex of HMAC-SHA-256(pepper, account_id ":" pin)."""
        message = f"{account_id}:{pin}".encode()
        return hmac.new(self._pepper, message, hashlib.sha256).hexdigest().encode("ascii")

    def _matches(self, pin_hash: str, account_id: str, pin: str) -> bool:
        # The Argon2 parameters are read from the PHC string, not from the
        # config, so hashes made with other parameters keep working.
        try:
            return verify_secret(pin_hash.encode("ascii"), self._secret(account_id, pin), Type.ID)
        except (VerificationError, InvalidHashError):
            return False

    def _reset(self, account_id: str) -> None:
        with self._db.write() as conn:
            conn.execute("DELETE FROM pin_attempts WHERE account_id = ?", (account_id,))

    def _count_wrong(self, account_id: str) -> int:
        """Record one wrong PIN; return the lock it caused in seconds, or 0."""
        with self._db.write() as conn:
            row = conn.execute(
                "SELECT failed_count FROM pin_attempts WHERE account_id = ?", (account_id,)
            ).fetchone()
            failed = (row["failed_count"] if row else 0) + 1
            lock = self._lock_for(failed)
            conn.execute(
                "INSERT OR REPLACE INTO pin_attempts (account_id, failed_count, locked_until) "
                "VALUES (?, ?, ?)",
                (account_id, failed, self._clock() + lock if lock else 0),
            )
        return lock
