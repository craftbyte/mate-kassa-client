"""Member cards on a PC/SC reader: MIFARE DESFire EV3, read and written (spec 4.4).

Unlike the keyboard-mode readers this one talks to the card itself. A card on
the reader is handled once: it is read and its card id handed on, or, while
the Manage screen waits for one, written with a new card id. Nothing
happens again until the card has left the reader.

PC/SC is blocking, so the reader runs on its own thread. pyscard is imported
only by `open_port`, and nothing read from a card is logged.
"""

import asyncio
import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

from till.desfire.card import Desfire
from till.desfire.tag import TagError, TagSettings, read_card, write_card
from till.readers import OnScan, OnState, ReaderState, Source

log = logging.getLogger(__name__)

POLL_SECONDS = 0.2
RETRY_SECONDS = 2.0
ATTEMPTS = 3  # per card on the reader, when the connection breaks while it is handled

# Called on the reader's thread with the card id a card holds, or None for a
# card that is not one of ours.
OnTag = Callable[[str | None], None]


class Connection(Protocol):
    def transceive(self, apdu: bytes) -> bytes:
        """One APDU to the card and its answer. OSError when the card has gone."""

    def close(self) -> None:
        """Let go of the card without resetting it. Must not raise."""


class Port(Protocol):
    """One PC/SC reader. Every method raises OSError once the reader has gone."""

    def card_present(self) -> bool: ...

    def connect(self) -> Connection: ...

    def close(self) -> None:
        """Release the reader. Must not raise."""


OpenPort = Callable[[], Port]  # raises OSError while there is no reader


@dataclass
class _Write:
    card_id: str
    done: threading.Event = field(default_factory=threading.Event)
    error: TagError | None = None
    previous: str | None = None  # the card id the card held before


class PcscTagReader:
    source: Source = "card"

    def __init__(
        self,
        open_port: OpenPort,
        settings: TagSettings,
        poll_seconds: float = POLL_SECONDS,
        retry_seconds: float = RETRY_SECONDS,
    ) -> None:
        self._open_port = open_port
        self._settings = settings
        self._poll_seconds = poll_seconds
        self._retry_seconds = retry_seconds
        self._state: ReaderState = "offline"
        self._on_state: OnState | None = None
        self._on_tag: OnTag | None = None
        self._stopping = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._write: _Write | None = None

    @property
    def state(self) -> ReaderState:
        return self._state

    def on_tag(self, callback: OnTag) -> None:
        """Where card reads go. Set before `start`."""
        self._on_tag = callback

    async def start(self, on_scan: OnScan, on_state: OnState) -> None:
        # `on_scan` takes strings from a keyboard-mode reader; a card goes to `on_tag`.
        self._on_state = on_state
        self._stopping.clear()
        self._thread = threading.Thread(target=self._run, name="reader-card", daemon=True)
        self._thread.start()

    async def stop(self) -> None:
        self._stopping.set()
        self.cancel_write()
        if self._thread is not None:
            await asyncio.to_thread(self._thread.join)
            self._thread = None

    # --- writing, called from a request's thread ----------------------------------------

    def write(self, card_id: str, timeout_seconds: float) -> str | None:
        """Write `card_id` to the next card on the reader, or to the one lying on it.

        Blocks until that is done and returns the id the card held before. TagError with code `card_unavailable`,
        `card_busy`, `card_timeout`, `card_cancelled`, `card_foreign` or `card_failed`.
        """
        if self._state != "ok":
            raise TagError("card_unavailable", "the card reader is offline")
        request = _Write(card_id)
        with self._lock:
            if self._write is not None:
                raise TagError("card_busy", "another card is being written")
            self._write = request
        if not request.done.wait(timeout_seconds):
            with self._lock:
                if self._write is request:  # else the reader took it this instant: wait it out
                    self._write = None
                    raise TagError("card_timeout", "no card was held to the reader")
            request.done.wait()
        if request.error is not None:
            raise request.error
        return request.previous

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
                try:
                    self._watch(port)
                except OSError as error:  # unplugged, or the PC/SC service restarted
                    self._set_state("offline", error)
                finally:
                    port.close()
            self.cancel_write()  # nobody is left to serve it
            self._stopping.wait(self._retry_seconds)

    def _watch(self, port: Port) -> None:
        attempts_left = ATTEMPTS  # 0: this card is dealt with until it leaves
        while not self._stopping.is_set():
            if not port.card_present():
                attempts_left = ATTEMPTS
            else:
                with self._lock:
                    request, self._write = self._write, None
                if request is not None:
                    self._do_write(port, request)
                    attempts_left = 0
                elif attempts_left:
                    attempts_left = 0 if self._do_read(port) else attempts_left - 1
            self._stopping.wait(self._poll_seconds)

    def _do_read(self, port: Port) -> bool:
        """Read the card and report it. False: the connection broke, try again."""
        try:
            connection = port.connect()
        except OSError:
            return False
        try:
            card_id: str | None = read_card(Desfire(connection.transceive), self._settings)
        except TagError:
            card_id = None
        except OSError:
            return False
        finally:
            connection.close()
        log.debug("card: read a card, %s", "ours" if card_id else "not ours")
        if self._on_tag is not None:
            try:
                self._on_tag(card_id)
            except Exception as error:  # the thread must survive; the message could quote the card
                log.error("card: could not handle a read (%s)", type(error).__name__)
        return True

    def _do_write(self, port: Port, request: _Write) -> None:
        try:
            connection = port.connect()
            try:
                request.previous = write_card(Desfire(connection.transceive), self._settings, request.card_id)
            finally:
                connection.close()
        except TagError as error:
            request.error = error
        except OSError:
            request.error = TagError("card_failed", "the card left the reader too early")
        except Exception as error:
            request.error = TagError("card_failed", type(error).__name__)
        log.info("card: wrote a card: %s", request.error.code if request.error else "ok")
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

    def card_present(self) -> bool:
        scard = self._scard
        result, states = scard.SCardGetStatusChange(
            self._context, 0, [(self._reader, scard.SCARD_STATE_UNAWARE)]
        )
        _check(scard, result)
        state = states[0][1]
        if state & (scard.SCARD_STATE_UNKNOWN | scard.SCARD_STATE_UNAVAILABLE):
            raise OSError("the reader has gone")
        return bool(state & scard.SCARD_STATE_PRESENT) and not state & scard.SCARD_STATE_MUTE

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
