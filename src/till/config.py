"""The till's TOML config file (spec 7.1).

The path comes from `--config`, else `TILL_CONFIG`, else `/etc/till/config.toml`.
Every key of the spec has its documented default. Unknown keys are an error,
because a typo that silently falls back to a default is hard to find on a till
with a read-only root filesystem.
"""

import ipaddress
import os
import secrets
import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any, Literal

DEFAULT_CONFIG_PATH = "/etc/till/config.toml"
PEPPER_BYTES = 32


class ConfigError(ValueError):
    """The config file is missing, malformed or holds a value that cannot work."""


@dataclass(frozen=True)
class ReaderConfig:
    backend: str  # barcode: evdev | serial | sim; card: pcsc | evdev | sim | none
    device: str = ""  # pcsc: part of the reader's name, or empty for the first reader
    terminator: str = "enter"


@dataclass(frozen=True)
class DesfireConfig:
    """The member cards the `pcsc` card backend reads and writes (spec 4.4)."""

    aid: str  # application id: 6 hex digits, written as a number (F54230 goes out as 30 42 F5)
    file: int  # file number, 0 to 31
    key: str = field(repr=False)  # AES-128 key, 32 hex digits; each card's keys are derived from it
    cmk_providers: list[str] = field(default_factory=lambda: ["zeros"])  # see till.desfire.cmk
    # Site master keys of the `emk` CMK provider: 3K3DES, 48 hex digits each.
    emk_master_keys: list[str] = field(default_factory=list, repr=False)
    # Static AES-128 master keys of the `aes` CMK provider: 32 hex digits each.
    aes_cmks: list[str] = field(default_factory=list, repr=False)

    @property
    def aid_bytes(self) -> bytes:
        """The 3 bytes in the order they go to the card: least significant first."""
        return bytes.fromhex(self.aid)[::-1]

    @property
    def key_bytes(self) -> bytes:
        return bytes.fromhex(self.key)

    @property
    def emk_master_key_bytes(self) -> list[bytes]:
        return [bytes.fromhex(key) for key in self.emk_master_keys]

    @property
    def aes_cmk_bytes(self) -> list[bytes]:
        return [bytes.fromhex(key) for key in self.aes_cmks]


@dataclass(frozen=True)
class FidoConfig:
    """Member keys the `pcsc` card backend reads and enrolls over FIDO2 (spec 4.4)."""

    rp_id: str  # the relying-party id whose resident credential carries the card id


@dataclass(frozen=True)
class SwisspassConfig:
    """SwissPass member cards for the `pcsc` card backend (spec 4.4).

    An empty `[swisspass]` table turns the carrier on; there is nothing to set,
    as the SwissPass CA is pinned in `till.swisspass.tag`.
    """


@dataclass(frozen=True)
class PinConfig:
    argon2_memory_kib: int = 65536
    argon2_passes: int = 3
    argon2_lanes: int = 1
    lock_after_wrong: int = 5
    lock_first_seconds: int = 60
    lock_max_seconds: int = 3600


@dataclass(frozen=True)
class UiConfig:
    cart_idle_seconds: int = 60
    dim_after_minutes: int = 10
    sound: bool = True
    topup_min_cents: int = 100
    topup_max_cents: int = 50000


@dataclass(frozen=True)
class SyncConfig:
    """Timings of the sync loop (spec 3.2), in seconds."""

    interval_seconds: float = 15
    after_event_seconds: float = 1
    device_check_seconds: float = 300
    request_timeout_seconds: float = 10
    backoff_min_seconds: float = 5
    backoff_max_seconds: float = 60
    online_within_seconds: float = 60


@dataclass(frozen=True)
class Config:
    server_url: str
    device_id: str
    token: str = field(repr=False)
    pepper: bytes = field(repr=False)  # read from pepper_file; never logged or stored
    language: Literal["sl", "en"] = "sl"
    pepper_file: str = "/etc/till/pepper"
    db_path: str = "/var/lib/till/till.db"
    host: str = "127.0.0.1"  # a loopback address; the local API has no other protection
    port: int = 8080
    username_repeat_seconds: float = 2
    backlight: str = ""  # a directory under /sys/class/backlight; empty: no backlight to dim
    barcode: ReaderConfig = ReaderConfig(backend="evdev")
    card: ReaderConfig = ReaderConfig(backend="evdev")
    desfire: DesfireConfig | None = None  # required by the pcsc card backend
    fido: FidoConfig | None = None  # member keys, only with the pcsc card backend
    swisspass: SwisspassConfig | None = None  # SwissPass cards, only with the pcsc card backend
    pin: PinConfig = PinConfig()
    ui: UiConfig = UiConfig()
    sync: SyncConfig = SyncConfig()

    @property
    def simulator(self) -> bool:
        """Simulator mode (spec 7.2): no reader hardware at all."""
        return self.barcode.backend == "sim" and self.card.backend in ("sim", "none")


_SECTIONS = {
    "barcode": (ReaderConfig, ("evdev", "serial", "sim")),
    "card": (ReaderConfig, ("pcsc", "evdev", "sim", "none")),
    "desfire": (DesfireConfig, None),
    "fido": (FidoConfig, None),
    "swisspass": (SwisspassConfig, None),
    "pin": (PinConfig, None),
    "ui": (UiConfig, None),
    "sync": (SyncConfig, None),
}


def config_path(cli_value: str | None) -> Path:
    return Path(cli_value or os.environ.get("TILL_CONFIG") or DEFAULT_CONFIG_PATH)


def load_config(path: Path | str) -> Config:
    """Read the config file and the pepper file it names."""
    try:
        with open(path, "rb") as file:
            raw = tomllib.load(file)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"cannot read config {path}: {exc}") from None

    values: dict[str, Any] = {}
    for key, value in raw.items():
        if key in _SECTIONS:
            section, backends = _SECTIONS[key]
            values[key] = _build(section, value, where=f"[{key}]")
            if backends and values[key].backend not in backends:
                raise ConfigError(f"[{key}] backend must be one of {', '.join(backends)}")
        else:
            values[key] = value
    if "pepper" in values:
        raise ConfigError("the pepper belongs in pepper_file, not in the config")

    pepper_file = values.get("pepper_file", Config.pepper_file)
    simulator = _is_simulator(values)
    config = _build(Config, {**values, "pepper": _load_pepper(Path(pepper_file), simulator)})
    if config.language not in ("sl", "en"):
        raise ConfigError("language must be sl or en")
    _check_desfire(config)
    _check_fido(config)
    _check_swisspass(config)
    if not _is_loopback(config.host):
        raise ConfigError("host must be a loopback address such as 127.0.0.1 (spec 3.5)")
    return config


def _check_desfire(config: Config) -> None:
    """Never quotes the key: this message ends up in the journal."""
    desfire = config.desfire
    if desfire is None:
        if config.card.backend == "pcsc":
            raise ConfigError("the pcsc card backend needs a [desfire] table with aid, file and key")
        return
    if not _is_hex(desfire.aid, 3) or desfire.aid_bytes == bytes(3):
        raise ConfigError("[desfire] aid must be 6 hex digits and not 000000")
    if type(desfire.file) is not int or not 0 <= desfire.file <= 31:
        raise ConfigError("[desfire] file must be a number from 0 to 31")
    if not _is_hex(desfire.key, 16):
        raise ConfigError("[desfire] key must be 32 hex digits")
    from till.desfire import cmk

    try:
        if not isinstance(desfire.cmk_providers, list) or not desfire.cmk_providers:
            raise ValueError("cmk_providers must be a list with at least one name")
        keys = desfire.emk_master_keys
        if not isinstance(keys, list) or not all(_is_hex(key, 24) for key in keys):
            raise ValueError("emk_master_keys must be a list of keys of 48 hex digits")
        cmks = desfire.aes_cmks
        if not isinstance(cmks, list) or not all(_is_hex(key, 16) for key in cmks):
            raise ValueError("aes_cmks must be a list of keys of 32 hex digits")
        cmk.load_providers(
            desfire.cmk_providers, desfire.emk_master_key_bytes, desfire.aes_cmk_bytes
        )
    except (ValueError, TypeError) as exc:
        raise ConfigError(f"[desfire] {exc}") from None


def _check_fido(config: Config) -> None:
    fido = config.fido
    if fido is None:
        return
    if config.card.backend != "pcsc":
        raise ConfigError("[fido] member keys need the pcsc card backend")
    rp_id = fido.rp_id
    if not isinstance(rp_id, str) or not _is_rp_id(rp_id):
        raise ConfigError("[fido] rp_id must be a host name such as till.example.org")


def _check_swisspass(config: Config) -> None:
    if config.swisspass is None:
        return
    if config.card.backend != "pcsc":
        raise ConfigError("[swisspass] member cards need the pcsc card backend")


def _is_rp_id(value: str) -> bool:
    """A relying-party id: a host name, as WebAuthn requires (lowercase, 1 to 253 chars)."""
    if not 1 <= len(value) <= 253 or value != value.lower():
        return False
    return all(part and all(c.isalnum() or c == "-" for c in part) for part in value.split("."))


def _is_hex(value: object, size: int) -> bool:
    try:
        return isinstance(value, str) and len(value) == 2 * size and len(bytes.fromhex(value)) == size
    except ValueError:
        return False


def _is_loopback(host: object) -> bool:
    """The local API lets anyone who reaches it sell and open accounts without a PIN."""
    try:
        return isinstance(host, str) and ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _build(cls: type, values: Any, where: str = "config") -> Any:
    if not isinstance(values, dict):
        raise ConfigError(f"{where} must be a table")
    known = {f.name for f in fields(cls)}
    unknown = sorted(set(values) - known)
    if unknown:
        raise ConfigError(f"{where}: unknown key {unknown[0]}")
    try:
        return cls(**values)
    except TypeError as exc:  # a required key is missing
        raise ConfigError(f"{where}: {exc}") from None


def _is_simulator(values: dict[str, Any]) -> bool:
    barcode = values.get("barcode", Config.barcode)
    card = values.get("card", Config.card)
    return barcode.backend == "sim" and card.backend in ("sim", "none")


def _load_pepper(path: Path, simulator: bool) -> bytes:
    """The 32 secret bytes shared by all tills. Only the simulator makes its own."""
    if simulator and not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch(mode=0o600)
        path.write_bytes(secrets.token_bytes(PEPPER_BYTES))
    try:
        pepper = path.read_bytes()
    except OSError as exc:
        raise ConfigError(f"cannot read pepper file {path}: {exc.strerror}") from None
    if len(pepper) != PEPPER_BYTES:
        raise ConfigError(f"pepper file {path} must hold exactly {PEPPER_BYTES} bytes")
    return pepper
