import sqlite3

import pytest

from till.cli import main
from till.config import Config, ConfigError, config_path, load_config
from till.db import Database


def write_config(tmp_path, body: str, pepper: bytes | None = bytes(32)):
    if pepper is not None:
        (tmp_path / "pepper").write_bytes(pepper)
    path = tmp_path / "config.toml"
    path.write_text(
        f'server_url = "http://10.8.0.1:8000"\ndevice_id = "till-kitchen"\ntoken = "tok-secret"\n'
        f'pepper_file = "{(tmp_path / "pepper").as_posix()}"\n{body}',
        encoding="utf-8",
    )
    return path


# A valid pcsc card backend, as member keys require.
CARD = (
    '[card]\nbackend = "pcsc"\n'
    '[desfire]\naid = "F54230"\nfile = 1\nkey = "00112233445566778899aabbccddeeff"\n'
)


def test_fido_config_loads_with_the_pcsc_backend(tmp_path):
    config = load_config(write_config(tmp_path, CARD + '[fido]\nrp_id = "till.example.org"\n'))
    assert config.fido is not None and config.fido.rp_id == "till.example.org"


@pytest.mark.parametrize("body", [
    '[fido]\nrp_id = "till.example.org"\n',    # no pcsc card backend
    CARD + '[fido]\nrp_id = ""\n',             # empty
    CARD + '[fido]\nrp_id = "Till.Example"\n',  # not lowercase
    CARD + '[fido]\nrp_id = "has space"\n',    # not a host name
    CARD + "[fido]\nextra = true\n",           # rp_id missing / unknown key
])
def test_bad_fido_config_is_refused(tmp_path, body):
    with pytest.raises(ConfigError):
        load_config(write_config(tmp_path, body))


def test_swisspass_config_loads_with_the_pcsc_backend(tmp_path):
    config = load_config(write_config(tmp_path, CARD + "[swisspass]\n"))
    assert config.swisspass is not None


@pytest.mark.parametrize("body", [
    "[swisspass]\n",                 # no pcsc card backend
    CARD + "[swisspass]\nextra = true\n",  # unknown key
])
def test_bad_swisspass_config_is_refused(tmp_path, body):
    with pytest.raises(ConfigError):
        load_config(write_config(tmp_path, body))


def test_defaults_are_the_ones_in_the_spec(tmp_path):
    config = load_config(write_config(tmp_path, ""))
    assert (config.language, config.db_path) == ("sl", "/var/lib/till/till.db")
    assert (config.host, config.port, config.username_repeat_seconds) == ("127.0.0.1", 8080, 2)
    assert (config.barcode.backend, config.card.backend) == ("evdev", "evdev")
    assert config.barcode.terminator == "enter"
    assert (config.pin.argon2_memory_kib, config.pin.argon2_passes, config.pin.argon2_lanes) == (65536, 3, 1)
    assert (config.pin.lock_after_wrong, config.pin.lock_first_seconds, config.pin.lock_max_seconds) == (5, 60, 3600)
    assert (config.ui.cart_idle_seconds, config.ui.dim_after_minutes, config.ui.sound) == (60, 10, True)
    assert (config.ui.topup_min_cents, config.ui.topup_max_cents) == (100, 50000)
    assert (config.sync.interval_seconds, config.sync.request_timeout_seconds) == (15, 10)
    assert not config.simulator


def test_sections_override_defaults(tmp_path):
    body = '[barcode]\nbackend = "sim"\n[card]\nbackend = "none"\n[ui]\ntopup_max_cents = 100000\n'
    config = load_config(write_config(tmp_path, 'language = "en"\n' + body))
    assert config.language == "en"
    assert config.simulator
    assert config.ui.topup_max_cents == 100000
    assert config.ui.topup_min_cents == 100


def test_secrets_stay_out_of_the_repr(tmp_path):
    pepper = bytes(range(32))
    config = load_config(write_config(tmp_path, "", pepper))
    assert config.pepper == pepper
    assert "tok-secret" not in repr(config)
    assert repr(pepper) not in repr(config) and "pepper=" not in repr(config)


@pytest.mark.parametrize(
    "body",
    [
        'languge = "en"\n',
        'language = "de"\n',
        "[pin]\npasses = 3\n",
        '[barcode]\nbackend = "none"\n',
        '[card]\nbackend = "serial"\n',
        'pepper = "abc"\n',
        'host = "0.0.0.0"\n',  # the local API is for the kiosk browser only (spec 3.5)
        'host = "10.8.0.5"\n',
        'host = "till.example"\n',
        "host = 2130706433\n",
    ],
)
def test_bad_config_is_refused(tmp_path, body):
    with pytest.raises(ConfigError):
        load_config(write_config(tmp_path, body))


def test_any_loopback_address_is_a_valid_host(tmp_path):
    assert load_config(write_config(tmp_path, 'host = "::1"\n')).host == "::1"


def test_missing_required_key_and_missing_file(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text('device_id = "x"\n')
    with pytest.raises(ConfigError):
        load_config(path)
    with pytest.raises(ConfigError):
        load_config(tmp_path / "nope.toml")


def test_pepper_must_exist_and_hold_32_bytes(tmp_path):
    with pytest.raises(ConfigError, match="32 bytes"):
        load_config(write_config(tmp_path, "", pepper=b"short"))
    (tmp_path / "pepper").unlink()
    with pytest.raises(ConfigError, match="pepper"):
        load_config(write_config(tmp_path, "", pepper=None))


def test_only_the_simulator_creates_a_pepper(tmp_path):
    sim = '[barcode]\nbackend = "sim"\n[card]\nbackend = "sim"\n'
    config = load_config(write_config(tmp_path, sim, pepper=None))
    assert len(config.pepper) == 32
    assert load_config(tmp_path / "config.toml").pepper == config.pepper


def test_config_path_order(monkeypatch):
    monkeypatch.delenv("TILL_CONFIG", raising=False)
    assert config_path(None).as_posix() == "/etc/till/config.toml"
    monkeypatch.setenv("TILL_CONFIG", "/tmp/env.toml")
    assert config_path(None).as_posix() == "/tmp/env.toml"
    assert config_path("/tmp/cli.toml").as_posix() == "/tmp/cli.toml"


def test_the_example_simulator_config_loads(tmp_path, monkeypatch):
    from helpers import CONTRACT

    monkeypatch.chdir(tmp_path)  # its paths are relative
    config = load_config(CONTRACT.parent / "config.sim.toml")
    assert config.simulator
    assert config == Config(
        server_url=config.server_url, device_id=config.device_id, token=config.token,
        pepper=config.pepper, pepper_file="sim/pepper", db_path="sim/till.db",
        barcode=config.barcode, card=config.card,
    )  # every other key in the file is at its default


def test_database_pragmas_and_schema(db: Database):
    with db.read() as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert conn.execute("PRAGMA synchronous").fetchone()[0] == 2  # FULL
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert tables >= {
        "events", "meta", "products", "product_barcodes", "product_locations", "locations",
        "settings", "accounts", "voided", "pin_attempts",
    }
    db.migrate()  # a second run changes nothing


def test_write_rolls_back_on_error_and_commits_otherwise(db: Database):
    with pytest.raises(RuntimeError):
        with db.write() as conn:
            conn.execute("INSERT INTO voided (target_id) VALUES ('x')")
            raise RuntimeError
    with db.write() as conn:
        conn.execute("INSERT INTO voided (target_id) VALUES ('y')")
    with db.read() as conn:
        assert [row[0] for row in conn.execute("SELECT target_id FROM voided")] == ["y"]


def test_event_table_refuses_a_reused_device_seq(db: Database):
    insert = "INSERT INTO events (id, device_id, device_seq, created_at, type, payload) VALUES (?, 'd', 1, 't', 'x', '{}')"
    with pytest.raises(sqlite3.IntegrityError):
        with db.write() as conn:
            conn.execute(insert, ("a",))
            conn.execute(insert, ("b",))


def test_cli_rebuild(tmp_path, capsys):
    path = str(write_config(tmp_path, f'db_path = "{(tmp_path / "t.db").as_posix()}"\n'))
    assert main(["--config", path, "rebuild"]) == 0
    assert main(["--config", str(tmp_path / "missing.toml"), "rebuild"]) == 2
    assert "cannot read config" in capsys.readouterr().err
