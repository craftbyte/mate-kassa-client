"""The barcode scanner and the card reader (spec 4.2 and 4.3).

This file holds the interface the rest of the till uses and `build_readers`,
which picks the backends named in the config. The backends live in their own
modules; evdev and pyserial are imported only when their backend is chosen.

A reader delivers raw strings and knows nothing about products or usernames:
`till.scans.ScanPipeline` sorts each string with `till.readers.lookup.lookup`
and tells the UI. The one exception is the `pcsc` card backend, which reads
and writes member cards itself (`till.readers.pcsc_backend`).
"""

from collections.abc import Awaitable, Callable
from typing import Any, Literal, Protocol

from till.config import Config, ConfigError, ReaderConfig

Source = Literal["scanner", "card"]
ReaderState = Literal["ok", "offline", "disabled"]

# Awaited with each complete string, terminator removed. The reader drops
# strings shorter than 2 characters itself (spec 4.2).
OnScan = Callable[[str], Awaitable[None]]
# Called with no arguments after `state` changed. Safe to call from any thread.
OnState = Callable[[], None]


class Reader(Protocol):
    source: Source

    @property
    def state(self) -> ReaderState:
        """`ok` while the device is open, `offline` while it is missing and being retried."""

    async def start(self, on_scan: OnScan, on_state: OnState) -> None:
        """Start reading in the background. Called once, inside the running event loop."""

    async def stop(self) -> None:
        """Stop reading, release the device and wait until the background task has ended."""


def build_readers(config: Config) -> list[Reader]:
    """The readers `till run` uses: at most one per source.

    A source without a reader (card backend `none`) is reported as `disabled`.
    """
    readers = [_build("scanner", config.barcode, "[barcode]")]
    if config.card.backend == "pcsc":
        readers.append(_build_pcsc(config))
    elif config.card.backend != "none":
        readers.append(_build("card", config.card, "[card]"))
    return readers


def _build_pcsc(config: Config) -> Reader:
    from till.desfire import cmk
    from till.desfire.tag import TagSettings
    from till.readers import pcsc_backend

    desfire = config.desfire
    if desfire is None:  # load_config refuses this; a Config built by hand may not
        raise ConfigError("the pcsc card backend needs a [desfire] table")
    settings = TagSettings(
        aid=desfire.aid_bytes,
        file_no=desfire.file,
        key=desfire.key_bytes,
        cmk_providers=tuple(
            cmk.load_providers(
                desfire.cmk_providers, desfire.emk_master_key_bytes, desfire.aes_cmk_bytes
            )
        ),
    )
    fido, open_ctap = _build_fido(config)
    swisspass = _build_swisspass(config)
    try:
        return pcsc_backend.PcscTagReader(
            pcsc_backend.open_port(config.card.device), settings, fido, open_ctap, swisspass
        )
    except ImportError:
        raise ConfigError(
            "[card] backend pcsc is not installed: run uv sync --extra pcsc"
        ) from None


def _build_fido(config: Config) -> tuple[Any, Any]:
    """FIDO2 member keys, when a [fido] table turned them on; else (None, None)."""
    if config.fido is None:
        return None, None
    from till.fido import pcsc
    from till.fido.tag import FidoSettings

    try:
        pcsc.require()  # fail at config time, not on the reader thread, if fido2 is missing
    except ImportError:
        raise ConfigError("[fido] member keys are not installed: run uv sync --extra fido") from None
    return FidoSettings(rp_id=config.fido.rp_id), pcsc.open_ctap


def _build_swisspass(config: Config) -> Any:
    """SwissPass cards, when a [swisspass] table turned them on; else None."""
    if config.swisspass is None:
        return None
    from till.swisspass import tag

    try:
        tag.require()  # fail at config time if cryptography is missing
    except ImportError:
        raise ConfigError(
            "[swisspass] member cards are not installed: run uv sync --extra swisspass"
        ) from None
    return tag.SwisspassSettings()


def _build(source: Source, config: ReaderConfig, where: str) -> Reader:
    # Imported here because the backends import this module for its types.
    from till.readers import evdev_backend, keymap, serial_backend, sim

    if config.backend == "sim":
        return sim.SimReader(source)
    if config.terminator not in keymap.TERMINATOR_KEYS:
        raise ConfigError(f"{where} terminator must be one of {', '.join(keymap.TERMINATOR_KEYS)}")
    if not config.device:
        raise ConfigError(f"{where} device is required for the {config.backend} backend")
    try:
        if config.backend == "evdev":
            return evdev_backend.evdev_reader(
                source, config.device, config.terminator, evdev_backend.open_input()
            )
        return serial_backend.serial_reader(
            source, config.device, config.terminator, serial_backend.open_port()
        )
    except ImportError:
        raise ConfigError(
            f"{where} backend {config.backend} is not installed: "
            f"run uv sync --extra {config.backend}"
        ) from None
