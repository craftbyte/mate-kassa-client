"""The reader backends: key decoding, terminators, short reads, reconnecting (spec 4.2, 4.3)."""

import asyncio
import errno
import logging
from dataclasses import dataclass, replace

import pytest

from till.config import Config, ConfigError, ReaderConfig
from till.readers import build_readers
from till.readers.device import RETRY_SECONDS, DeviceReader
from till.readers.evdev_backend import EvdevDevice, evdev_reader
from till.readers.keymap import EV_KEY, US_LAYOUT, KeyDecoder
from till.readers.serial_backend import LineSplitter, SerialDevice
from till.readers.sim import SimReader

PATH = "/dev/input/by-id/usb-scanner-event-kbd"
SHIFT, RIGHT_SHIFT, ENTER, KP_ENTER, TAB, LEFT_CTRL = 42, 54, 28, 96, 15, 29
DOWN, UP, REPEAT = 1, 0, 2


def keys(text: str, end: int | None = ENTER) -> list[tuple[int, int]]:
    """The (code, value) key events a US keyboard produces when typing `text`."""
    plain = {chars[0]: code for code, chars in sorted(US_LAYOUT.items(), reverse=True)}
    shifted = {chars[1]: code for code, chars in sorted(US_LAYOUT.items(), reverse=True)}
    events: list[tuple[int, int]] = []
    for char in text:
        if char in plain:
            events += [(plain[char], DOWN), (plain[char], UP)]
        else:
            events += [(SHIFT, DOWN), (shifted[char], DOWN), (shifted[char], UP), (SHIFT, UP)]
    if end is not None:
        events += [(end, DOWN), (end, UP)]
    return events


def decode(events: list[tuple[int, int]], terminator: str = "enter") -> list[str]:
    decoder = KeyDecoder(terminator)
    return [text for text in (decoder.feed(code, value) for code, value in events) if text is not None]


# --- key decoding ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("code", "plain", "shifted"),
    [
        (2, "1", "!"), (3, "2", "@"), (4, "3", "#"), (5, "4", "$"), (6, "5", "%"), (7, "6", "^"),
        (8, "7", "&"), (9, "8", "*"), (10, "9", "("), (11, "0", ")"), (12, "-", "_"), (13, "=", "+"),
        (16, "q", "Q"), (17, "w", "W"), (18, "e", "E"), (19, "r", "R"), (20, "t", "T"),
        (21, "y", "Y"), (22, "u", "U"), (23, "i", "I"), (24, "o", "O"), (25, "p", "P"),
        (26, "[", "{"), (27, "]", "}"),
        (30, "a", "A"), (31, "s", "S"), (32, "d", "D"), (33, "f", "F"), (34, "g", "G"),
        (35, "h", "H"), (36, "j", "J"), (37, "k", "K"), (38, "l", "L"),
        (39, ";", ":"), (40, "'", '"'), (41, "`", "~"), (43, "\\", "|"),
        (44, "z", "Z"), (45, "x", "X"), (46, "c", "C"), (47, "v", "V"), (48, "b", "B"),
        (49, "n", "N"), (50, "m", "M"), (51, ",", "<"), (52, ".", ">"), (53, "/", "?"),
        (57, " ", " "),
        (71, "7", "7"), (72, "8", "8"), (73, "9", "9"), (75, "4", "4"), (76, "5", "5"),
        (77, "6", "6"), (79, "1", "1"), (80, "2", "2"), (81, "3", "3"), (82, "0", "0"),
    ],
)
def test_us_layout(code: int, plain: str, shifted: str):
    assert decode([(code, DOWN), (code, UP), (ENTER, DOWN)]) == [plain]
    assert decode([(SHIFT, DOWN), (code, DOWN), (code, UP), (SHIFT, UP), (ENTER, DOWN)]) == [shifted]


def test_a_typed_string_decodes_to_itself():
    for text in ("5901234123457", "ana.banana", "Miha_K-7", "ana#2", "A b~C|d"):
        assert decode(keys(text)) == [text]


def test_shift_holds_until_released_and_either_shift_key_works():
    events = [(RIGHT_SHIFT, DOWN), (30, DOWN), (30, UP), (48, DOWN), (48, UP), (RIGHT_SHIFT, UP),
              (46, DOWN), (46, UP), (ENTER, DOWN)]
    assert decode(events) == ["ABc"]
    both = [(SHIFT, DOWN), (RIGHT_SHIFT, DOWN), (SHIFT, UP), (30, DOWN), (RIGHT_SHIFT, UP),
            (30, DOWN), (ENTER, DOWN)]
    assert decode(both) == ["Aa"]


def test_releases_repeats_and_unknown_keys_add_nothing():
    events = [(30, DOWN), (30, REPEAT), (30, REPEAT), (30, UP), (LEFT_CTRL, DOWN), (LEFT_CTRL, UP),
              (103, DOWN), (48, DOWN), (ENTER, DOWN), (ENTER, REPEAT), (ENTER, UP)]
    assert decode(events) == ["ab"]


# --- terminators -----------------------------------------------------------------------


def test_enter_and_keypad_enter_end_a_read_and_the_next_one_starts_empty():
    events = keys("first") + keys("second", end=KP_ENTER) + keys("unfinished", end=None)
    assert decode(events) == ["first", "second"]


def test_tab_as_the_configured_terminator():
    assert decode(keys("one", end=TAB) + keys("two", end=ENTER) + keys("", end=TAB), "tab") == ["one", "two"]
    assert decode(keys("one", end=TAB) + keys("two"), "enter") == ["onetwo"]  # Tab is no character


def test_the_decoder_returns_short_strings_for_the_reader_to_drop():
    assert decode([(ENTER, DOWN), (30, DOWN), (ENTER, DOWN)]) == ["", "a"]


def test_serial_lines():
    splitter = LineSplitter()
    assert splitter.feed(b"59012") == []
    assert splitter.feed(b"34123457\r\nan") == ["5901234123457", ""]
    assert splitter.feed(b"a\n\xff\xfe\r") == ["ana", "��"]
    assert LineSplitter("tab").feed(b"a\rb\tc") == ["a\rb"]


# --- the device loop, with fake devices -------------------------------------------------


@dataclass
class KeyEvent:
    type: int
    code: int
    value: int


class FakeInput:
    """Shaped like `evdev.InputDevice`: types its keys, then is unplugged or stays silent."""

    def __init__(self, key_events: list[tuple[int, int]], then_unplug: bool = False) -> None:
        self._events = key_events
        self._then_unplug = then_unplug
        self.grabbed = self.closed = False

    def grab(self) -> None:
        self.grabbed = True

    async def async_read_loop(self):
        yield KeyEvent(type=4, code=4, value=458756)  # EV_MSC scan codes come along; not keys
        for code, value in self._events:
            yield KeyEvent(EV_KEY, code, value)
        if self._then_unplug:
            raise OSError(errno.ENODEV, "No such device")
        await asyncio.Event().wait()

    def close(self) -> None:
        self.closed = True


class Plug:
    """An opener that plays a script: a device to hand out, or an error to raise."""

    def __init__(self, *script: object) -> None:
        self._script = list(script)
        self.paths: list[str] = []

    def __call__(self, path: str):
        self.paths.append(path)
        step = self._script.pop(0) if self._script else FileNotFoundError(errno.ENOENT, "No such file")
        if isinstance(step, Exception):
            raise step
        return step


def run_reader(reader: DeviceReader, expect: int) -> tuple[list[str], list[str]]:
    """Run the reader until it delivered `expect` strings; return them and its state changes."""

    async def run() -> tuple[list[str], list[str]]:
        scans: list[str] = []
        states: list[str] = [reader.state]
        done = asyncio.Event()

        async def on_scan(text: str) -> None:
            scans.append(text)
            if len(scans) == expect:
                done.set()

        await reader.start(on_scan, lambda: states.append(reader.state))
        try:
            await asyncio.wait_for(done.wait(), timeout=5)
            await asyncio.sleep(0.01)  # anything that should not have come
        finally:
            await reader.stop()
        return scans, states

    return asyncio.run(run())


def test_evdev_reader_grabs_the_device_and_emits_strings():
    device = FakeInput(keys("5901234123457") + keys("Ana") + keys("half", end=None))
    plug = Plug(device)
    reader = evdev_reader("scanner", "/dev/input/by-id/usb-scanner-event-kbd", "enter", plug)
    assert (reader.source, reader.state) == ("scanner", "offline")
    scans, states = run_reader(reader, expect=2)
    assert scans == ["5901234123457", "Ana"]
    assert states == ["offline", "ok"]
    assert plug.paths == ["/dev/input/by-id/usb-scanner-event-kbd"]
    assert device.grabbed and device.closed  # stop releases it


def test_reads_shorter_than_two_characters_are_ignored():
    device = FakeInput(keys("") + keys("x") + keys("ok") + keys("") + keys("7") + keys("abc"))
    scans, _ = run_reader(evdev_reader("card", "/dev/x", "enter", Plug(device)), expect=2)
    assert scans == ["ok", "abc"]


def test_acceptance_10_an_unplugged_reader_works_again_after_replug():
    first = FakeInput(keys("before") + keys("lost", end=None), then_unplug=True)
    second = FakeInput(keys("after"))
    missing = FileNotFoundError(errno.ENOENT, "No such file or directory")
    plug = Plug(missing, first, missing, missing, second)
    reader = DeviceReader("scanner", lambda: EvdevDevice(plug(PATH), "enter"), retry_seconds=0.001)

    scans, states = run_reader(reader, expect=2)

    assert scans == ["before", "after"]  # the half-read string died with the unplug
    assert states == ["offline", "ok", "offline", "ok"]  # one report per change, not per retry
    assert len(plug.paths) == 5
    assert first.closed and second.closed


def test_the_retry_interval_is_two_seconds():
    assert RETRY_SECONDS == 2
    assert evdev_reader("card", PATH, "enter", Plug())._retry_seconds == 2


def test_a_device_that_cannot_be_grabbed_is_closed_and_retried():
    class Busy(FakeInput):
        def grab(self) -> None:
            raise OSError(errno.EBUSY, "Device or resource busy")

    busy, free = Busy([]), FakeInput(keys("works"))
    plug = Plug(busy, free)
    reader = DeviceReader("card", lambda: EvdevDevice(plug(PATH), "enter"), retry_seconds=0.001)
    scans, states = run_reader(reader, expect=1)
    assert scans == ["works"] and states == ["offline", "ok"]
    assert busy.closed


def test_a_failing_scan_handler_does_not_stop_the_reader_or_log_the_read(caplog):
    caplog.set_level(logging.DEBUG)
    reader = evdev_reader("card", "/dev/x", "enter", Plug(FakeInput(keys("secret-one") + keys("two"))))

    async def run() -> list[str]:
        seen: list[str] = []
        done = asyncio.Event()

        async def on_scan(text: str) -> None:
            seen.append(text)
            if text == "two":
                done.set()
            raise RuntimeError(f"cannot handle {text}")

        await reader.start(on_scan, lambda: None)
        await asyncio.wait_for(done.wait(), timeout=5)
        await reader.stop()
        return seen

    assert asyncio.run(run()) == ["secret-one", "two"]
    assert "could not handle a read (RuntimeError)" in caplog.text
    assert "read of 10 characters" in caplog.text  # what "Test readers" can show: source and length
    assert "secret-one" not in caplog.text


class FakePort:
    """Shaped like `serial.Serial`: hands out its chunks, then is unplugged or times out."""

    def __init__(self, chunks: list[bytes], then_unplug: bool = False) -> None:
        self._chunks = chunks
        self._then_unplug = then_unplug
        self.in_waiting = 0
        self.closed = False

    def read(self, size: int) -> bytes:
        if self._chunks:
            return self._chunks.pop(0)
        if self._then_unplug:
            raise OSError(errno.EIO, "device disconnected")
        return b""  # the read timeout

    def close(self) -> None:
        self.closed = True


def test_serial_reader_reads_lines_and_reconnects():
    first = FakePort([b"59012341", b"23457\r\n", b"x\r", b"gone"], then_unplug=True)
    second = FakePort([b"ana\n"])
    plug = Plug(first, FileNotFoundError(errno.ENOENT, "No such file"), second)
    reader = DeviceReader(
        "scanner", lambda: SerialDevice(plug("/dev/ttyACM0"), "enter"), retry_seconds=0.001
    )
    scans, states = run_reader(reader, expect=2)
    assert scans == ["5901234123457", "ana"]
    assert states == ["offline", "ok", "offline", "ok"]
    assert first.closed and second.closed


# --- choosing the backends -------------------------------------------------------------


def test_sim_backends_are_always_ok(config: Config):
    readers = build_readers(config)
    assert [(type(r), r.source, r.state) for r in readers] == [
        (SimReader, "scanner", "ok"), (SimReader, "card", "ok"),
    ]


def test_card_backend_none_builds_no_card_reader(config: Config):
    readers = build_readers(replace(config, card=ReaderConfig(backend="none")))
    assert [r.source for r in readers] == ["scanner"]


def test_hardware_backends_need_a_device_and_a_known_terminator(config: Config):
    with pytest.raises(ConfigError, match=r"\[barcode\] device is required"):
        build_readers(replace(config, barcode=ReaderConfig(backend="evdev")))
    with pytest.raises(ConfigError, match=r"\[card\] terminator must be one of enter, tab"):
        build_readers(replace(config, card=ReaderConfig(backend="evdev", device="/dev/x", terminator="cr")))


def test_a_missing_optional_dependency_is_a_config_error(config: Config, monkeypatch):
    import sys

    monkeypatch.setitem(sys.modules, "evdev", None)  # makes `import evdev` fail, also on a Pi
    monkeypatch.setitem(sys.modules, "serial", None)
    for backend in ("evdev", "serial"):
        with pytest.raises(ConfigError, match=f"uv sync --extra {backend}"):
            build_readers(replace(config, barcode=ReaderConfig(backend=backend, device="/dev/x")))


def test_hardware_backends_are_built_when_their_library_is_there(config: Config, monkeypatch):
    import sys
    from types import SimpleNamespace

    monkeypatch.setitem(sys.modules, "evdev", SimpleNamespace(InputDevice=Plug()))
    monkeypatch.setitem(sys.modules, "serial", SimpleNamespace(Serial=lambda path, timeout: FakePort([])))
    hardware = replace(
        config,
        barcode=ReaderConfig(backend="serial", device="/dev/ttyACM0"),
        card=ReaderConfig(backend="evdev", device="/dev/input/by-id/usb-card"),
    )
    scanner, card = build_readers(hardware)
    assert (scanner.source, scanner.state, card.source, card.state) == ("scanner", "offline", "card", "offline")
    assert not hardware.simulator
