"""Session tokens: proof that an account's owner was let in (spec 5.3).

A token covers one account and dies after 30 seconds without use. Tokens live
in memory only; a backend restart ends every session.
"""

import secrets
import threading

from till.clock import Clock

IDLE_SECONDS = 30
TICKET_SECONDS = 10


class Sessions:
    def __init__(self, clock: Clock) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._sessions: dict[str, tuple[str, float]] = {}  # token -> (account_id, last use)

    def open(self, account_id: str) -> str:
        token = secrets.token_urlsafe(32)
        with self._lock:
            self._sessions[token] = (account_id, self._clock())
        return token

    def account_for(self, token: str | None) -> str | None:
        """The account a live token covers. Asking counts as use and restarts the 30 seconds."""
        now = self._clock()
        with self._lock:
            for old, (_, last_use) in list(self._sessions.items()):
                # Below 0 the clock was set back: the age is unknown, so the token goes.
                if not 0 <= now - last_use <= IDLE_SECONDS:
                    del self._sessions[old]
            if token not in self._sessions:
                return None
            account_id, _ = self._sessions[token]
            self._sessions[token] = (account_id, now)
            return account_id

    def close(self, token: str | None) -> None:
        """End a session now: the sale is done, or its owner tapped Done."""
        with self._lock:
            self._sessions.pop(token, None)


class CardTickets:
    """What a member's card earns: one session for its account, without the PIN (spec 4.4).

    The reader thread issues a ticket when a card has proved its key, and the
    ticket travels to the UI with the `username` message. `/api/auth` takes it
    in place of the PIN, once, within 10 seconds.
    """

    def __init__(self, clock: Clock) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._tickets: dict[str, tuple[str, float]] = {}  # ticket -> (account_id, issued)

    def issue(self, account_id: str) -> str:
        ticket = secrets.token_urlsafe(32)
        with self._lock:
            self._tickets = {ticket: (account_id, self._clock())}  # one card at a time
        return ticket

    def redeem(self, ticket: str | None, account_id: str) -> bool:
        with self._lock:
            found = self._tickets.pop(ticket, None) if ticket else None
        if found is None:
            return False
        owner, issued = found
        return owner == account_id and 0 <= self._clock() - issued <= TICKET_SECONDS
