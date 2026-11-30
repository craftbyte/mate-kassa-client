"""Member cards on a PC/SC reader: MIFARE DESFire EV3, read and written (spec 4.4).

Unlike the keyboard-mode readers this one talks to the card itself. A card on
the reader is handled once: it is read and its card id handed on, or, while
the Manage screen waits for one, written with a new card id. Nothing
happens again until the card has left the reader.

PC/SC is blocking, so the reader runs on its own thread. Rather than poll, the
thread blocks in `SCardGetStatusChange` until a card is inserted or removed; a
write or a stop wakes it with `SCardCancel`. pyscard is imported only by
`open_port`, and nothing read from a card is logged.
"""

import asyncio
import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

from till.cards import CardWrite
from till.desfire.card import Desfire
from till.desfire.tag import TagError, TagSettings, is_desfire, read_card, write_card
from till.fido.tag import CredentialLookup, FidoError, FidoSettings, read_fido, write_fido
from till.swisspass.tag import (
    SwissPassError,
    SwisspassSettings,
    read_swisspass,
    select_swisspass,
    write_swisspass,
)
from till.readers import OnScan, OnState, ReaderState, Source

log = logging.getLogger(__name__)

RETRY_READ_SECONDS = 0.2  # backoff between read attempts on a card whose connection broke
RETRY_SECONDS = 2.0  # backoff before reopening a reader that went away
# A card insert or removal wakes the blocking wait at once; a write or stop wakes
# it through SCardCancel. This timeout is only a safety net: SCardCancel on
# pcsc-lite does not latch, so a write that lands while the thread is mid-read
# (not yet blocked) would otherwise wait here. Kept well under CARD_WAIT_SECONDS
# so such a write is still served within its own timeout.
IDLE_SECONDS = 1.0
ATTEMPTS = 3  # per card on the reader, when the connection breaks while it is handled

# Called on the reader's thread with the card id a card holds and the carrier it
# was read from ('desfire', 'fido' or 'swisspass'), or (None, None) for a card
# that is not one of ours. The carrier matters: an id is honoured only from the
# carrier it was enrolled on (a SwissPass MediumID is public).
OnTag = Callable[[str | None, str | None], None]
# Given the open connection, a fido2 Ctap2 for a FIDO2 key on it, or None when
# the token is not a FIDO2 key. Reuses the connection the reader already holds.
OpenCtap = Callable[["Connection"], Any]


class Connection(Protocol):
    def transceive(self, apdu: bytes) -> bytes:
        """One APDU to the card and its answer. OSError when the card has gone."""

    def close(self) -> None:
        """Let go of the card without resetting it. Must not raise."""


class Port(Protocol):
    """One PC/SC reader. Every method raises OSError once the reader has gone."""

    def wait(self, timeout_seconds: float) -> bool:
        """Block until the card state changes, `cancel` wakes us, or the timeout.

        Returns whether a card is present now. This is the subscription that
        replaces polling: while a card sits still, or none is there, the thread
        sleeps inside here instead of asking again and again.
        """

    def cancel(self) -> None:
        """Wake a thread blocked in `wait`, to serve a write or to stop. Must not raise."""

    def connect(self) -> Connection: ...

    def close(self) -> None:
        """Release the reader. Must not raise."""


OpenPort = Callable[[], Port]  # raises OSError while there is no reader


@dataclass
class _Write:
    card_id: str
    key_pin: str | None = None  # a FIDO2 key's PIN, when one is needed to enroll
    done: threading.Event = field(default_factory=threading.Event)
    error: TagError | FidoError | SwissPassError | None = None
    result: CardWrite | None = None


class PcscTagReader:
    source: Source = "card"

    def __init__(
        self,
        open_port: OpenPort,
        settings: TagSettings,
        fido: FidoSettings | None = None,
        open_ctap: OpenCtap | None = None,
        swisspass: SwisspassSettings | None = None,
        poll_seconds: float = RETRY_READ_SECONDS,
        retry_seconds: float = RETRY_SECONDS,
        idle_seconds: float = IDLE_SECONDS,
    ) -> None:
        self._open_port = open_port
        self._settings = settings
        self._fido = fido  # None: this reader does not do FIDO2 keys
        self._open_ctap = open_ctap
        self._swisspass = swisspass  # None: this reader does not do SwissPass cards
        self._poll_seconds = poll_seconds  # backoff between retries of a broken read
        self._retry_seconds = retry_seconds
        self._idle_seconds = idle_seconds
        self._state: ReaderState = "offline"
        self._on_state: OnState | None = None
        self._on_tag: OnTag | None = None
        self._fido_lookup: CredentialLookup | None = None
        self._stopping = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._write: _Write | None = None
        self._port: Port | None = None  # the open reader, so a write or stop can wake its wait

    @property
    def state(self) -> ReaderState:
        return self._state

    def on_tag(self, callback: OnTag) -> None:
        """Where card reads go. Set before `start`."""
        self._on_tag = callback

    def fido_credentials(self, lookup: CredentialLookup) -> None:
        """How a FIDO2 read finds a card's stored public key to verify it. Set before `start`."""
        self._fido_lookup = lookup

    async def start(self, on_scan: OnScan, on_state: OnState) -> None:
        # `on_scan` takes strings from a keyboard-mode reader; a card goes to `on_tag`.
        self._on_state = on_state
        self._stopping.clear()
        self._thread = threading.Thread(target=self._run, name="reader-card", daemon=True)
        self._thread.start()

    async def stop(self) -> None:
        self._stopping.set()
        self.cancel_write()
        self._wake()  # break the blocking wait so the thread sees it must stop
        if self._thread is not None:
            await asyncio.to_thread(self._thread.join)
            self._thread = None

    def _wake(self) -> None:
        """Interrupt the reader thread's blocking wait, if it is in one."""
        with self._lock:
            port = self._port
        if port is not None:
            port.cancel()

    # --- writing, called from a request's thread ----------------------------------------

    def write(self, card_id: str, timeout_seconds: float, key_pin: str | None = None) -> CardWrite:
        """Write `card_id` to the next card or key on the reader, or to the one lying on it.

        Blocks until that is done and returns what was written (the id the token
        held before, and a key's verification material). `key_pin` is a FIDO2
        key's PIN, needed only when a key will not store a credential without it.
        TagError or FidoError with a stable `code` (`card_unavailable`,
        `card_busy`, `card_timeout`, `card_cancelled`, `card_foreign`,
        `card_failed`, or a `fido_*` code).
        """
        if self._state != "ok":
            raise TagError("card_unavailable", "the card reader is offline")
        request = _Write(card_id, key_pin)
        with self._lock:
            if self._write is not None:
                raise TagError("card_busy", "another card is being written")
            self._write = request
        self._wake()  # a card may already be lying on the reader: serve it now, do not wait
        if not request.done.wait(timeout_seconds):
            with self._lock:
                if self._write is request:  # else the reader took it this instant: wait it out
                    self._write = None
                    raise TagError("card_timeout", "no card was held to the reader")
            request.done.wait()
        if request.error is not None:
            raise request.error
        assert request.result is not None
        return request.result

    def cancel_write(self) -> None:
        """Give up a `write` that still waits for its card."""
        with self._lock:
            request, self._write = self._write, None
        if request is not None:
            request.error = TagError("card_cancelled", "cancelled")
            request.done.set()

    # --- the reader's thread --------------------------------------------------------------

    def _run(self) -> None:
        while not self._stopping.is_set():
            try:
                port = self._open_port()
            except OSError as error:
                self._set_state("offline", error)
            else:
                self._set_state("ok")
                with self._lock:
                    self._port = port
                try:
                    self._watch(port)
                except OSError as error:  # unplugged, or the PC/SC service restarted
                    self._set_state("offline", error)
                finally:
                    with self._lock:
                        self._port = None
                    port.close()
            self.cancel_write()  # nobody is left to serve it
            self._stopping.wait(self._retry_seconds)

    def _watch(self, port: Port) -> None:
        # The thread sleeps inside `port.wait`, which returns the moment a card is
        # inserted or removed, or when a write (or stop) cancels it -- no polling.
        # `attempts_left` lets a card whose connection breaks be retried a few
        # times without leaving the reader; it is refreshed once the card is gone.
        attempts_left = ATTEMPTS
        present = False
        while not self._stopping.is_set():
            if not present:
                attempts_left = ATTEMPTS
            else:
                request = self._take_write()
                if request is not None:
                    self._do_write(port, request)
                    attempts_left = 0  # written, not also read as a tap
                elif attempts_left:
                    attempts_left = 0 if self._do_read(port) else attempts_left - 1
            if self._stopping.is_set():
                break
            # A broken read waits a short backoff before retrying; otherwise block
            # until the card state changes (or a write wakes us).
            retrying = present and attempts_left and attempts_left < ATTEMPTS
            present = port.wait(self._poll_seconds if retrying else self._idle_seconds)

    def _take_write(self) -> "_Write | None":
        with self._lock:
            request, self._write = self._write, None
        return request

    def _do_read(self, port: Port) -> bool:
        """Read the token and report it. False: the connection broke, try again."""
        try:
            connection = port.connect()
        except OSError:
            return False
        card_id: str | None = None
        card_type: str | None = None
        try:
            # SwissPass before FIDO2 before DESFire: a SwissPass also has a FIDO
            # applet, and a FIDO key may also emulate DESFire, so try the most
            # specific first. Each probe leaves a non-matching card untouched. The
            # carrier that answers is reported with the id: a read honours an id
            # only from the carrier it was enrolled on.
            if self._swisspass is not None:
                card_id = self._read_swisspass(connection)
                if card_id is not None:
                    card_type = "swisspass"
            if card_id is None and self._fido is not None:
                card_id = self._read_fido(connection)  # the same card handle, not a new one
                if card_id is not None:
                    card_type = "fido"
            if card_id is None:
                try:
                    card_id = read_card(Desfire(connection.transceive), self._settings)
                    card_type = "desfire"
                except TagError:
                    card_id = None
        except OSError:
            return False
        finally:
            connection.close()
        log.debug("card: read a token, %s", "ours" if card_id else "not ours")
        if self._on_tag is not None:
            try:
                self._on_tag(card_id, card_type)
            except Exception as error:  # the thread must survive; the message could quote the card
                log.error("card: could not handle a read (%s)", type(error).__name__)
        return True

    def _read_swisspass(self, connection: Connection) -> str | None:
        if self._swisspass is None:
            return None
        try:
            return read_swisspass(connection, self._swisspass)  # the same card handle
        except OSError:
            raise  # the card has gone: let _do_read try again
        except Exception as error:  # a card we cannot read or verify is simply not ours
            log.debug("card: swisspass read gave nothing (%s)", type(error).__name__)
            return None

    def _read_fido(self, connection: Connection) -> str | None:
        if self._open_ctap is None or self._fido is None or self._fido_lookup is None:
            return None
        try:
            ctap = self._open_ctap(connection)
            if ctap is None:
                return None
            return read_fido(ctap, self._fido, self._fido_lookup)
        except OSError:
            raise  # the card has gone: let _do_read try again
        except Exception as error:  # a key we cannot read or verify is simply not ours
            log.debug("card: fido read gave nothing (%s)", type(error).__name__)
            return None

    def _do_write(self, port: Port, request: _Write) -> None:
        try:
            connection = port.connect()
            try:
                # SwissPass before FIDO2 before DESFire: a SwissPass also has a
                # FIDO applet, and a FIDO key may also emulate DESFire, so detect
                # the most specific first.
                if self._swisspass is not None and select_swisspass(connection):
                    request.result = write_swisspass(connection, self._swisspass)
                else:
                    ctap = self._open_ctap(connection) if self._open_ctap and self._fido else None
                    card = Desfire(connection.transceive)
                    if ctap is not None:
                        request.result = write_fido(ctap, self._fido, request.card_id, request.key_pin)
                    elif is_desfire(card):
                        request.result = write_card(card, self._settings, request.card_id)
                    else:
                        raise TagError("card_foreign", "the token is neither a card this till reads nor a key")
            finally:
                connection.close()
        except (TagError, FidoError, SwissPassError) as error:
            request.error = error
        except OSError as error:
            request.error = TagError("card_failed", "the card left the reader too early")
            log.warning("card: write failed, the token went away (%r)", error)
        except Exception as error:
            # An unexpected failure from the card or the fido2 stack: the type and
            # message help tell a flaky token from a real bug. No card id is read
            # here (we are writing one), so logging the exception is safe.
            request.error = TagError("card_failed", type(error).__name__)
            log.warning("card: write failed unexpectedly (%r)", error)
        log.info("card: wrote a token: %s", request.error.code if request.error else "ok")
        request.done.set()

    def _set_state(self, state: ReaderState, error: OSError | None = None) -> None:
        if state == self._state:
            return
        self._state = state
        if error is None:
            log.info("card: connected")
        else:
            log.warning(
                "card: offline (%s), retrying every %g s",
                error.strerror or str(error) or type(error).__name__, self._retry_seconds,
            )
        if self._on_state is not None:
            self._on_state()


# --- pyscard ------------------------------------------------------------------------


class _ScardConnection:
    def __init__(self, scard: Any, card: Any, protocol: Any) -> None:
        self._scard, self._card, self._protocol = scard, card, protocol

    def transceive(self, apdu: bytes) -> bytes:
        scard = self._scard
        pci = scard.SCARD_PCI_T0 if self._protocol == scard.SCARD_PROTOCOL_T0 else scard.SCARD_PCI_T1
        result, answer = scard.SCardTransmit(self._card, pci, list(apdu))
        _check(scard, result)
        return bytes(answer)

    def close(self) -> None:
        # Leave the card as it is: resetting it would make it look like a new card.
        self._scard.SCardDisconnect(self._card, self._scard.SCARD_LEAVE_CARD)


class _ScardPort:
    def __init__(self, scard: Any, context: Any, reader: str) -> None:
        self._scard, self._context, self._reader = scard, context, reader
        # The last reader state we saw. UNAWARE makes the first wait return at once.
        self._known = scard.SCARD_STATE_UNAWARE

    def wait(self, timeout_seconds: float) -> bool:
        scard = self._scard
        result, states = scard.SCardGetStatusChange(
            self._context, int(timeout_seconds * 1000), [(self._reader, self._known)]
        )
        if result in (scard.SCARD_E_TIMEOUT, scard.SCARD_E_CANCELLED):
            return self._present(self._known)  # nothing changed, or woken to serve a write
        _check(scard, result)
        # Feed the new state back next time, without CHANGED, so the next call
        # blocks until the state changes again rather than returning at once.
        self._known = states[0][1] & ~scard.SCARD_STATE_CHANGED
        if self._known & (scard.SCARD_STATE_UNKNOWN | scard.SCARD_STATE_UNAVAILABLE):
            raise OSError("the reader has gone")
        return self._present(self._known)

    def _present(self, state: int) -> bool:
        scard = self._scard
        return bool(state & scard.SCARD_STATE_PRESENT) and not state & scard.SCARD_STATE_MUTE

    def cancel(self) -> None:
        # Interrupts a blocking SCardGetStatusChange on this context (SCARD_E_CANCELLED).
        self._scard.SCardCancel(self._context)

    def connect(self) -> Connection:
        scard = self._scard
        result, card, protocol = scard.SCardConnect(
            self._context, self._reader, scard.SCARD_SHARE_SHARED,
            scard.SCARD_PROTOCOL_T0 | scard.SCARD_PROTOCOL_T1,
        )
        _check(scard, result)
        return _ScardConnection(scard, card, protocol)

    def close(self) -> None:
        self._scard.SCardReleaseContext(self._context)


def _check(scard: Any, result: int) -> None:
    if result != scard.SCARD_S_SUCCESS:
        raise OSError(scard.SCardGetErrorMessage(result))


def open_port(name: str) -> OpenPort:
    """The real opener: the first PC/SC reader whose name contains `name`.

    Raises ImportError when pyscard is not installed.
    """
    from smartcard import scard

    def open_reader() -> Port:
        result, context = scard.SCardEstablishContext(scard.SCARD_SCOPE_USER)
        _check(scard, result)
        try:
            result, readers = scard.SCardListReaders(context, [])
            _check(scard, result)
            for reader in readers:
                if name.lower() in reader.lower():
                    return _ScardPort(scard, context, reader)
            raise OSError("no such PC/SC reader")
        except OSError:
            scard.SCardReleaseContext(context)
            raise

    return open_reader
