"""Member cards in the till (spec 4.4): the PC/SC reader, the ticket that replaces the PIN, writing."""

import asyncio
import logging
import threading
import time
import uuid

import pytest
from fastapi.testclient import TestClient

from desfire_sim import SimCard
from helpers import FakeTags, foreign_event
from till import syncstore
from till.app import create_app
from till.config import Config, ConfigError, DesfireConfig, ReaderConfig, load_config
from till.desfire.card import Desfire
from till.desfire.tag import TagError, TagSettings, read_card, write_card
from till.readers import build_readers
from till.readers.pcsc_backend import PcscTagReader
from till.sessions import TICKET_SECONDS

SETTINGS = TagSettings(aid=bytes.fromhex("3042F5"), file_no=1, key=bytes(range(16)))
ANA = "5f0c2b6e-8a51-4d0e-9b7a-3c1d2e4f6a80"  # a card id
FAST = 0.005


class FakePort:
    """A PC/SC reader with at most one `SimCard` on it."""

    def __init__(self) -> None:
        self.card: SimCard | None = None
        self.gone = False
        self.connections = 0
        self.slip_after: int | None = None  # the connection breaks once, after that many commands
        self._woken = threading.Event()

    def put(self, card: SimCard) -> None:
        self.card = card

    def take(self) -> None:
        card, self.card = self.card, None
        if card is not None:
            card.leave_field()

    def wait(self, timeout_seconds: float) -> bool:
        # Does not truly block: ticks fast so a test's put/take is seen at once.
        if self.gone:
            raise OSError("reader unplugged")
        self._woken.wait(min(timeout_seconds, FAST))
        self._woken.clear()
        if self.gone:
            raise OSError("reader unplugged")
        return self.card is not None

    def cancel(self) -> None:
        self._woken.set()

    def connect(self) -> "FakePort":
        if self.card is None:
            raise OSError("no card")
        self.connections += 1
        return self

    def transceive(self, apdu: bytes) -> bytes:
        if self.card is None:
            raise OSError("card removed")
        if self.slip_after is not None:
            self.slip_after -= 1
            if self.slip_after < 0:
                self.slip_after = None
                self.card.leave_field()
                raise OSError("card slipped")
        return self.card.transceive(apdu)

    def close(self) -> None:
        pass


class Bench:
    """A started `PcscTagReader` on a `FakePort`, with what it reported."""

    def __init__(self) -> None:
        self.port = FakePort()
        self.plugged = True
        self.tags: list[str | None] = []
        self.tag_types: list[str | None] = []
        self.states: list[str] = []
        self.reader = PcscTagReader(self._open, SETTINGS, poll_seconds=FAST, retry_seconds=FAST)
        self.reader.on_tag(self._record)
        self._loop = asyncio.new_event_loop()
        self._loop.run_until_complete(self.reader.start(None, lambda: self.states.append(self.reader.state)))
        wait_for(lambda: self.reader.state == "ok")

    def _record(self, card_id: str | None, card_type: str | None) -> None:
        self.tags.append(card_id)
        self.tag_types.append(card_type)

    def _open(self) -> FakePort:
        if not self.plugged:
            raise OSError("no reader")
        self.port.gone = False
        return self.port

    def stop(self) -> None:
        self._loop.run_until_complete(self.reader.stop())
        self._loop.close()


def wait_for(condition, seconds: float = 3.0) -> None:
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.002)


def written_card(card_id: str = ANA, settings: TagSettings = SETTINGS) -> SimCard:
    card = SimCard()
    write_card(Desfire(card.transceive), settings, card_id)
    card.leave_field()
    return card


@pytest.fixture
def bench():
    bench = Bench()
    yield bench
    bench.stop()


# --- the reader ---------------------------------------------------------------------


def test_a_card_is_read_once_until_it_leaves_the_reader(bench: Bench):
    bench.port.put(written_card())
    wait_for(lambda: bench.tags == [ANA])
    time.sleep(20 * FAST)
    assert bench.tags == [ANA] and bench.port.connections == 1
    bench.port.take()
    time.sleep(5 * FAST)
    bench.port.put(written_card())
    wait_for(lambda: bench.tags == [ANA, ANA])


def test_a_card_that_is_not_ours_is_reported_as_unknown(bench: Bench):
    bench.port.put(SimCard())  # blank
    wait_for(lambda: bench.tags == [None])
    bench.port.take()
    time.sleep(5 * FAST)
    bench.port.put(written_card(settings=TagSettings(aid=SETTINGS.aid, file_no=1, key=bytes(16))))
    wait_for(lambda: bench.tags == [None, None])


def test_a_card_that_slips_is_read_again_without_being_lifted(bench: Bench):
    bench.port.slip_after = 3
    bench.port.put(written_card())
    wait_for(lambda: bench.tags == [ANA])
    assert bench.port.connections == 2


def test_an_unreadable_card_is_given_up_after_three_tries(bench: Bench):
    card = written_card()
    card.fail_after = 0
    bench.port.put(card)
    time.sleep(30 * FAST)
    assert bench.tags == [] and bench.port.connections == 3


def test_acceptance_10_an_unplugged_card_reader_works_again_after_replug(bench: Bench):
    bench.plugged = False
    bench.port.gone = True
    wait_for(lambda: bench.reader.state == "offline")
    bench.plugged = True
    wait_for(lambda: bench.reader.state == "ok")
    bench.port.put(written_card())
    wait_for(lambda: bench.tags == [ANA])
    assert bench.states == ["ok", "offline", "ok"]


def test_writing_waits_for_a_card_and_does_not_read_it_as_a_tap(bench: Bench):
    card = SimCard()
    threading.Timer(10 * FAST, bench.port.put, [card]).start()
    assert bench.reader.write(ANA, timeout_seconds=3).previous is None  # a new card held no id
    assert read_card(Desfire(card.transceive), SETTINGS) == ANA
    time.sleep(10 * FAST)
    assert bench.tags == []  # still on the reader: not a login


def test_writing_takes_the_card_that_already_lies_on_the_reader(bench: Bench):
    card = written_card()
    bench.port.put(card)
    wait_for(lambda: bench.tags == [ANA])
    other = str(uuid.uuid4())
    assert bench.reader.write(other, timeout_seconds=3).previous == ANA  # what the card held before
    assert read_card(Desfire(card.transceive), SETTINGS) == other


@pytest.mark.parametrize(("prepare", "code"), [
    (lambda bench: None, "card_timeout"),
    (lambda bench: bench.port.put(SimCard(master_key=bytes([9] * 16), free_create=False)), "card_foreign"),
    (lambda bench: threading.Timer(10 * FAST, bench.reader.cancel_write).start(), "card_cancelled"),
])
def test_writing_fails_with_a_code_for_the_ui(bench: Bench, prepare, code):
    prepare(bench)
    with pytest.raises(TagError) as refused:
        bench.reader.write(ANA, timeout_seconds=0.3)
    assert refused.value.code == code
    bench.port.put(SimCard()) if bench.port.card is None else None
    time.sleep(10 * FAST)  # the reader is free again and a later card is only read
    assert bench.reader._write is None


def test_writing_is_refused_while_the_reader_is_offline_and_ends_when_it_goes(bench: Bench):
    failures = []

    def write():
        try:
            bench.reader.write(ANA, timeout_seconds=3)
        except TagError as error:
            failures.append(error.code)

    thread = threading.Thread(target=write)
    thread.start()
    wait_for(lambda: bench.reader._write is not None)
    bench.plugged = False
    bench.port.gone = True
    thread.join(3)
    assert failures == ["card_cancelled"]
    wait_for(lambda: bench.reader.state == "offline")
    with pytest.raises(TagError) as refused:
        bench.reader.write(ANA, timeout_seconds=3)
    assert refused.value.code == "card_unavailable"


def test_nothing_from_a_card_is_logged(bench: Bench, caplog):
    caplog.set_level(logging.DEBUG)
    card = written_card()
    bench.port.put(card)
    wait_for(lambda: bench.tags == [ANA])
    bench.reader.write(ANA, timeout_seconds=3)
    text = caplog.text.lower()
    for secret in (ANA, uuid.UUID(ANA).hex, card.uid.hex(), SETTINGS.key.hex()):
        assert secret not in text


# --- the API --------------------------------------------------------------------------


@pytest.fixture
def tags() -> FakeTags:
    return FakeTags()


@pytest.fixture
def app(config: Config, sync, clock, tags: FakeTags):
    return create_app(config, sync=sync, readers=[tags], clock=clock)


@pytest.fixture
def sessions_for(app):
    """Headers of a session opened behind the API's back, for a till that cannot make accounts yet."""
    return lambda account_id: {"Authorization": f"Bearer {app.state.services.sessions.open(account_id)}"}


def tap(client: TestClient, tags: FakeTags, card_id: str | None, card_type: str | None = None) -> dict:
    with client.websocket_connect("/ws") as ws:
        assert ws.receive_json()["type"] == "status"
        tags.tap(card_id, card_type)
        return ws.receive_json()


def bind(client: TestClient, tags: FakeTags, member, name: str = "Blue card", pin: str | None = None) -> str:
    """Write a card for `member` through the API; returns the card id that went onto it."""
    response = client.post(
        f"/api/accounts/{member.account_id}/card", json={"name": name, "current_pin": pin}, headers=member.auth
    )
    assert response.status_code == 200, response.text
    return tags.written[-1]


def cards(db) -> list[tuple]:
    with db.read() as conn:
        return [tuple(row) for row in conn.execute("SELECT account_id, name, removed FROM cards ORDER BY added_at, card_id")]


UNKNOWN = {"type": "card_unknown", "source": "card"}


def test_writing_a_card_gives_it_a_random_id_and_records_it_under_its_name(client, make_account, tags, db, sync):
    ana = make_account("ana")
    response = client.post(f"/api/accounts/{ana.account_id}/card", json={"name": "  Blue   card "}, headers=ana.auth)
    assert response.status_code == 200
    (card_id,) = tags.written
    assert uuid.UUID(card_id).version == 4 and card_id != ana.account_id
    event = response.json()["event"]
    assert (event["type"], event["account_id"], event["amount"]) == ("card_added", ana.account_id, 0)
    assert event["payload"] == {"card_id": card_id, "name": "Blue card", "card_type": "desfire"}
    assert cards(db) == [(ana.account_id, "Blue card", 0)]
    assert sync.cycles_requested >= 2  # the account, then the card: pushed at once


def test_a_card_opens_its_account_without_the_pin(client: TestClient, make_account, tags: FakeTags):
    ana = make_account("ana", pin="4821")
    card_id = bind(client, tags, ana, pin="4821")
    message = tap(client, tags, card_id)
    ticket = message.pop("ticket")
    assert message == {
        "type": "username", "name": "ana", "account_id": ana.account_id, "has_pin": True, "source": "card",
    }
    response = client.post("/api/auth", json={"account_id": ana.account_id, "card_ticket": ticket})
    assert response.status_code == 200
    token = response.json()["token"]
    assert client.get(f"/api/accounts/{ana.account_id}", headers={"Authorization": f"Bearer {token}"}).status_code == 200


def test_a_ticket_works_once_for_its_own_account_for_ten_seconds(client: TestClient, make_account, tags, clock):
    ana, bor = make_account("ana", pin="4821"), make_account("bor", pin="1357")
    card_id = bind(client, tags, ana, pin="4821")
    auth = lambda account, ticket: client.post(  # noqa: E731
        "/api/auth", json={"account_id": account.account_id, "card_ticket": ticket}
    ).status_code

    ticket = tap(client, tags, card_id)["ticket"]
    assert auth(ana, ticket) == 200
    assert auth(ana, ticket) == 401  # used up

    ticket = tap(client, tags, card_id)["ticket"]
    assert auth(bor, ticket) == 401  # another account
    assert auth(ana, ticket) == 401  # and gone with that try

    ticket = tap(client, tags, card_id)["ticket"]
    clock.advance(TICKET_SECONDS + 1)
    assert auth(ana, ticket) == 401

    assert auth(ana, "made-up") == 401
    assert client.post("/api/auth", json={"account_id": ana.account_id}).json()["error"] == "pin_required"


def test_a_card_opens_an_account_that_wrong_pins_have_locked(client: TestClient, make_account, tags):
    ana = make_account("ana", pin="4821")
    card_id = bind(client, tags, ana, pin="4821")
    for _ in range(5):
        client.post("/api/auth", json={"account_id": ana.account_id, "pin": "0000"})
    assert client.post("/api/auth", json={"account_id": ana.account_id, "pin": "4821"}).status_code == 423
    ticket = tap(client, tags, card_id)["ticket"]
    assert client.post("/api/auth", json={"account_id": ana.account_id, "card_ticket": ticket}).status_code == 200


def test_a_foreign_card_an_unknown_id_and_an_account_id_open_nothing(client, make_account, tags: FakeTags):
    ana = make_account("ana")
    assert tap(client, tags, None) == UNKNOWN
    assert tap(client, tags, str(uuid.uuid4())) == UNKNOWN
    assert tap(client, tags, ana.account_id) == UNKNOWN  # a card must be added; knowing an account id is not enough


def test_a_card_removed_by_an_admin_stops_working_after_the_pull(client, make_account, tags, db):
    ana = make_account("ana")
    lost, kept = bind(client, tags, ana, "Lost"), bind(client, tags, ana, "Kept")
    assert tap(client, tags, lost)["type"] == "username"
    removal = foreign_event("card_removed", ana.account_id, payload={"card_id": lost}, device_id="server")
    syncstore.apply_pulled_page(db, [removal])
    assert tap(client, tags, lost) == UNKNOWN
    assert tap(client, tags, kept)["type"] == "username"
    assert sorted(cards(db)) == [(ana.account_id, "Kept", 0), (ana.account_id, "Lost", 1)]


def test_the_newest_of_add_and_remove_decides_whether_a_card_opens(client, make_account, tags, db):
    """Last-writer-wins by id: a card_added newer than a card_removed revives the card."""
    ana = make_account("ana")
    card_id = str(uuid.uuid4())
    # A removal older (smaller id) than the add: the add is the newest event, so the card works.
    removal = foreign_event("card_removed", ana.account_id, payload={"card_id": card_id}, device_id="server")
    added = foreign_event("card_added", ana.account_id, payload={"card_id": card_id, "name": "Late"})
    syncstore.apply_pulled_page(db, [removal, added])
    assert tap(client, tags, card_id)["account_id"] == ana.account_id
    # A newer removal (greater id) then removes it again.
    later = foreign_event("card_removed", ana.account_id, payload={"card_id": card_id}, device_id="server")
    syncstore.apply_pulled_page(db, [later])
    assert tap(client, tags, card_id) == UNKNOWN


def test_a_card_written_at_another_till_works_here_after_the_pull(client, make_account, tags, db):
    ana = make_account("ana", pin="4821")
    card_id = str(uuid.uuid4())
    syncstore.apply_pulled_page(
        db, [foreign_event("card_added", ana.account_id, payload={"card_id": card_id, "name": "Workshop"})]
    )
    assert tap(client, tags, card_id)["account_id"] == ana.account_id


def test_rewriting_a_card_removes_what_it_was_before(client, make_account, tags: FakeTags, db):
    ana, bor = make_account("ana"), make_account("bor")
    first = bind(client, tags, ana, "Shared")
    tags.previous = first  # the same physical card, now given to bor
    second = bind(client, tags, bor, "Mine now")
    assert tap(client, tags, first) == UNKNOWN
    assert tap(client, tags, second)["account_id"] == bor.account_id
    assert sorted(cards(db)) == sorted([(ana.account_id, "Shared", 1), (bor.account_id, "Mine now", 0)])
    with db.read() as conn:
        removed = conn.execute("SELECT account_id, payload FROM events WHERE type = 'card_removed'").fetchall()
    assert [(row["account_id"], row["payload"]) for row in removed] == [(ana.account_id, f'{{"card_id": "{first}"}}')]

    tags.previous = str(uuid.uuid4())  # a card that held an id nobody knows: nothing to remove
    bind(client, tags, bor, "Spare")
    with db.read() as conn:
        assert conn.execute("SELECT count(*) FROM events WHERE type = 'card_removed'").fetchone()[0] == 1


def test_enrolling_a_fido_key_stores_its_verification_material(client, make_account, tags: FakeTags, db):
    ana = make_account("ana")
    tags.fido = ("Y3JlZA", "cHVibGljLWtleQ")  # base64url credential id and public key
    bind(client, tags, ana, "My key")
    with db.read() as conn:
        row = conn.execute(
            "SELECT fido_credential_id, fido_public_key FROM cards WHERE account_id = ?",
            (ana.account_id,),
        ).fetchone()
    assert (row["fido_credential_id"], row["fido_public_key"]) == ("Y3JlZA", "cHVibGljLWtleQ")


def test_enrolling_a_swisspass_binds_its_own_medium_id(client, make_account, tags: FakeTags, db):
    ana = make_account("ana")
    tags.carries_id = "00010203-0405-0607-0809-0a0b0c0d0e0f"  # the MediumID as a UUID
    bind(client, tags, ana, "My SwissPass")
    with db.read() as conn:
        row = conn.execute(
            "SELECT card_id, fido_public_key FROM cards WHERE account_id = ?", (ana.account_id,)
        ).fetchone()
    assert row["card_id"] == tags.carries_id  # not the random id the till offered
    assert row["fido_public_key"] is None  # a plain card_added: nothing stored


def test_a_swisspass_moves_to_the_account_it_was_last_enrolled_to(client, make_account, tags: FakeTags):
    """Its MediumID is fixed, so re-enrolling to another account must move it (last writer wins)."""
    ana, bor = make_account("ana"), make_account("bor")
    tags.carries_id = "00010203-0405-0607-0809-0a0b0c0d0e0f"
    bind(client, tags, ana, "Shared pass")
    assert tap(client, tags, tags.carries_id)["account_id"] == ana.account_id
    bind(client, tags, bor, "Now bor's")  # the same MediumID, a new account
    assert tap(client, tags, tags.carries_id)["account_id"] == bor.account_id


def test_a_cloned_swisspass_id_on_another_carrier_opens_nothing(client, make_account, tags: FakeTags):
    """A SwissPass MediumID is public; a DESFire carrying it must not open the account."""
    ana = make_account("ana")
    medium_id = "00010203-0405-0607-0809-0a0b0c0d0e0f"
    tags.carries_id = medium_id  # enrol a genuine SwissPass under its MediumID
    bind(client, tags, ana, "My SwissPass")
    # The same id read from the genuine SwissPass still opens the account.
    assert tap(client, tags, medium_id)["account_id"] == ana.account_id
    # The same id written onto a DESFire (read as 'desfire') is not honoured.
    assert tap(client, tags, medium_id, card_type="desfire") == UNKNOWN
    # Nor from a FIDO key claiming it.
    assert tap(client, tags, medium_id, card_type="fido") == UNKNOWN


def test_a_non_genuine_swisspass_surfaces_its_code(client, make_account, tags: FakeTags):
    from till.swisspass.tag import SwissPassError

    ana = make_account("ana")
    tags.outcome = SwissPassError("swisspass_not_genuine", "not a genuine SwissPass")
    resp = client.post(f"/api/accounts/{ana.account_id}/card", json={"name": "Pass"}, headers=ana.auth)
    assert resp.json()["error"] == "swisspass_not_genuine"


def test_a_key_pin_is_asked_for_then_forwarded(client, make_account, tags: FakeTags):
    from till.fido.tag import FidoError

    ana = make_account("ana")
    path = f"/api/accounts/{ana.account_id}/card"
    tags.outcome = FidoError("fido_pin_required", "the key needs its PIN")
    assert client.post(path, json={"name": "Key"}, headers=ana.auth).json()["error"] == "fido_pin_required"
    assert tags.key_pins[-1] is None  # the first try carries no key PIN
    tags.outcome = None
    assert client.post(path, json={"name": "Key", "key_pin": "1234"}, headers=ana.auth).status_code == 200
    assert tags.key_pins[-1] == "1234"  # the retry forwards the PIN the member typed


def test_a_fido_key_is_read_when_the_token_is_not_a_desfire_card():
    from fido_sim import FakeCtap2
    from till.fido.tag import FidoSettings, stored_credential, write_fido

    fido = FidoSettings(rp_id="till.test")
    card_id = "0190a8c0-7e2b-7c3d-9f10-2a5b6c7d8e9f"
    ctap = FakeCtap2()
    write = write_fido(ctap, fido, card_id)
    credential = stored_credential(write.fido_credential_id, write.fido_public_key)
    tags: list = []
    reader, loop = _fido_reader(
        ctap, fido, lambda cid: credential, tags=lambda cid, kind: tags.append((cid, kind))
    )
    try:
        wait_for(lambda: tags == [(card_id, "fido")])  # DESFire declines, FIDO reads and verifies
    finally:
        loop.run_until_complete(reader.stop())
        loop.close()


def test_a_fido_key_is_enrolled_when_the_token_is_not_a_desfire_card():
    from fido_sim import FakeCtap2
    from till.fido.tag import FidoSettings

    fido = FidoSettings(rp_id="till.test")
    ctap = FakeCtap2()
    reader, loop = _fido_reader(ctap, fido, lambda cid: None)
    try:
        wait_for(lambda: reader.state == "ok")
        written = reader.write("0190a8c0-7e2b-7c3d-9f10-2a5b6c7d8e9f", timeout_seconds=3)
        assert written.fido_credential_id and written.fido_public_key
    finally:
        loop.run_until_complete(reader.stop())
        loop.close()


def test_a_dual_interface_token_is_enrolled_as_a_key_not_a_card():
    """A token that also answers as a DESFire card is still used as a FIDO2 key."""
    from fido_sim import FakeCtap2
    from till.fido.tag import FidoSettings

    fido = FidoSettings(rp_id="till.test")
    ctap = FakeCtap2()
    port = FakePort()
    port.put(SimCard())  # a real DESFire card: is_desfire() would say yes
    reader = PcscTagReader(
        lambda: port, SETTINGS, fido=fido, open_ctap=lambda _conn: ctap,
        poll_seconds=FAST, retry_seconds=FAST,
    )
    reader.on_tag(lambda _c, _t: None)
    reader.fido_credentials(lambda cid: None)
    loop = asyncio.new_event_loop()
    loop.run_until_complete(reader.start(None, lambda: None))
    try:
        wait_for(lambda: reader.state == "ok")
        written = reader.write("0190a8c0-7e2b-7c3d-9f10-2a5b6c7d8e9f", timeout_seconds=3)
        assert written.fido_public_key is not None  # the FIDO path ran, not write_card
        # the DESFire side was left alone: it still has no application of ours
        with pytest.raises(TagError):
            read_card(Desfire(port.card.transceive), SETTINGS)
    finally:
        loop.run_until_complete(reader.stop())
        loop.close()


class _NotDesfirePort:
    """A reader with a token that is not a DESFire card (every answer is 6A82)."""

    gone = False

    def wait(self, timeout_seconds: float) -> bool:
        time.sleep(min(timeout_seconds, FAST))
        return not self.gone

    def cancel(self) -> None:
        pass

    def connect(self) -> "_NotDesfirePort":
        return self

    def transceive(self, apdu: bytes) -> bytes:
        return b"\x6a\x82"  # not a DESFire answer (does not end in 91 SW)

    def close(self) -> None:
        pass


def _fido_reader(ctap, fido, lookup, tags=lambda _c, _t: None):
    port = _NotDesfirePort()
    reader = PcscTagReader(
        lambda: port, SETTINGS, fido=fido, open_ctap=lambda _conn: ctap,
        poll_seconds=FAST, retry_seconds=FAST,
    )
    reader.on_tag(tags)
    reader.fido_credentials(lookup)
    loop = asyncio.new_event_loop()
    loop.run_until_complete(reader.start(None, lambda: None))
    wait_for(lambda: reader.state == "ok")
    return reader, loop


def _swisspass_reader(connection, fido=None, open_ctap=None, tags=lambda _c, _t: None):
    from swisspass_sim import FakePort
    from till.swisspass.tag import SwisspassSettings

    reader = PcscTagReader(
        lambda: FakePort(connection), SETTINGS, fido=fido, open_ctap=open_ctap,
        swisspass=SwisspassSettings(), poll_seconds=FAST, retry_seconds=FAST,
    )
    reader.on_tag(tags)
    loop = asyncio.new_event_loop()
    loop.run_until_complete(reader.start(None, lambda: None))
    wait_for(lambda: reader.state == "ok")
    return reader, loop


def test_a_swisspass_is_read_as_its_medium_id(monkeypatch):
    import swisspass_sim as ss
    from cryptography.hazmat.primitives.asymmetric import ec
    from till.swisspass import tag as sp

    ca = ec.generate_private_key(ec.SECP256R1())
    monkeypatch.setattr(sp, "RECOVERED_CA_KEY", ss.compressed(ca))
    seen: list = []
    reader, loop = _swisspass_reader(ss.genuine(ca), tags=lambda cid, kind: seen.append((cid, kind)))
    try:
        wait_for(lambda: seen)
        assert seen[0] == (str(uuid.UUID(bytes=ss.MID)), "swisspass")  # read as a SwissPass
    finally:
        loop.run_until_complete(reader.stop())
        loop.close()


def test_a_swisspass_is_enrolled_before_fido_with_its_own_id(monkeypatch):
    """A SwissPass also has a FIDO applet, so it must be detected before FIDO."""
    import swisspass_sim as ss
    from cryptography.hazmat.primitives.asymmetric import ec
    from fido_sim import FakeCtap2
    from till.fido.tag import FidoSettings
    from till.swisspass import tag as sp

    ca = ec.generate_private_key(ec.SECP256R1())
    monkeypatch.setattr(sp, "RECOVERED_CA_KEY", ss.compressed(ca))
    reader, loop = _swisspass_reader(
        ss.genuine(ca), fido=FidoSettings(rp_id="till.test"), open_ctap=lambda _c: FakeCtap2()
    )
    reader.fido_credentials(lambda cid: None)
    try:
        wait_for(lambda: reader.state == "ok")
        written = reader.write("0190a8c0-7e2b-7c3d-9f10-2a5b6c7d8e9f", timeout_seconds=3)
        assert written.card_id == str(uuid.UUID(bytes=ss.MID))
        assert written.fido_public_key is None  # the SwissPass path ran, not FIDO enrollment
    finally:
        loop.run_until_complete(reader.stop())
        loop.close()


def test_the_ui_learns_that_this_till_writes_cards(client: TestClient):
    assert client.get("/api/config").json()["card_binding"] is True


def test_writing_a_card_needs_the_session_the_current_pin_and_a_name(client, make_account, tags: FakeTags):
    ana, bor = make_account("ana", pin="4821"), make_account("bor")
    path = f"/api/accounts/{ana.account_id}/card"
    named = {"name": "Blue"}
    assert client.post(path, json=named).status_code == 401
    assert client.post(path, json=named, headers=bor.auth).status_code == 401
    assert client.post(path, json=named, headers=ana.auth).json()["error"] == "pin_required"
    assert client.post(path, json={**named, "current_pin": "0000"}, headers=ana.auth).json()["error"] == "wrong_pin"
    assert client.post(path, json={"current_pin": "4821"}, headers=ana.auth).status_code == 422
    for bad in ("   ", "x" * 41):
        refused = client.post(path, json={"name": bad, "current_pin": "4821"}, headers=ana.auth)
        assert (refused.status_code, refused.json()["error"]) == (422, "invalid_card_name")
    assert tags.written == []
    assert client.post(path, json={**named, "current_pin": "4821"}, headers=ana.auth).status_code == 200
    assert client.post(f"/api/accounts/{bor.account_id}/card", json=named, headers=bor.auth).status_code == 200
    assert len(tags.written) == 2


def test_a_failed_write_answers_with_its_code_records_nothing_and_cancel_reaches_the_reader(
    client, make_account, tags: FakeTags, db
):
    bor = make_account("bor")
    path = f"/api/accounts/{bor.account_id}/card"
    tags.outcome = TagError("card_timeout", "no card")
    response = client.post(path, json={"name": "Blue"}, headers=bor.auth)
    assert (response.status_code, response.json()["error"]) == (409, "card_timeout")
    assert cards(db) == []
    assert client.delete(path).status_code == 401
    assert client.delete(path, headers=bor.auth).status_code == 200
    assert tags.cancelled == 1


def test_a_till_that_is_still_setting_up_touches_no_card(fresh_client, tags: FakeTags, sessions_for):
    account_id = str(uuid.uuid4())
    response = fresh_client.post(
        f"/api/accounts/{account_id}/card", json={"name": "Blue"}, headers=sessions_for(account_id)
    )
    assert (response.status_code, response.json()["error"]) == (503, "setting_up")
    assert tags.written == []


def test_a_till_without_a_pcsc_reader_writes_no_cards(config: Config, sync, clock, ready):
    with TestClient(create_app(config, sync=sync, readers=[], clock=clock)) as client:
        assert client.get("/api/config").json()["card_binding"] is False
        created = client.post("/api/accounts", json={"name": "ana"}).json()
        headers = {"Authorization": f"Bearer {created['token']}"}
        response = client.post(
            f"/api/accounts/{created['account']['account_id']}/card", json={"name": "Blue"}, headers=headers
        )
        assert (response.status_code, response.json()["error"]) == (404, "card_unavailable")


def test_the_database_holds_the_card_id_and_name_but_no_ticket(client, make_account, tags: FakeTags, db):
    ana = make_account("ana")
    card_id = bind(client, tags, ana)
    ticket = tap(client, tags, card_id)["ticket"]
    client.post("/api/auth", json={"account_id": ana.account_id, "card_ticket": ticket})
    with db.read() as conn:
        dump = "\n".join(conn.iterdump())
    assert card_id in dump and ticket not in dump


# --- the config -------------------------------------------------------------------------

DESFIRE = DesfireConfig(aid="F54230", file=1, key="00112233445566778899aabbccddeeff")


def write_config(tmp_path, desfire: str, backend: str = "pcsc") -> str:
    (tmp_path / "pepper").write_bytes(bytes(32))
    path = tmp_path / "config.toml"
    path.write_text(
        f'server_url = "http://s"\ndevice_id = "t"\ntoken = "x"\npepper_file = "{tmp_path / "pepper"}"\n'
        f'[barcode]\nbackend = "sim"\n[card]\nbackend = "{backend}"\n{desfire}'
    )
    return str(path)


def test_the_aid_is_written_as_a_number_and_sent_low_byte_first():
    assert DESFIRE.aid_bytes == bytes.fromhex("3042F5")
    assert DESFIRE.key_bytes == bytes.fromhex("00112233445566778899AABBCCDDEEFF")
    assert "0011" not in repr(DESFIRE)


def test_the_desfire_table_is_read_and_checked(tmp_path):
    good = '[desfire]\naid = "F54230"\nfile = 1\nkey = "00112233445566778899aabbccddeeff"\n'
    config = load_config(write_config(tmp_path, good))
    assert config.desfire == DESFIRE and config.desfire.cmk_providers == ["zeros"]
    assert not config.simulator

    bad = {
        "": "needs a .desfire. table",
        good.replace("F54230", "F5423"): "aid",
        good.replace("F54230", "000000"): "aid",
        good.replace("file = 1", "file = 32"): "file",
        good.replace("ddeeff", "ddee"): "key",
        good.replace("ddeeff", "ddeexx"): "key",
        good + 'cmk_providers = ["nope"]\n': "unknown CMK provider",
        good + "cmk_providers = []\n": "cmk_providers",
        good + 'colour = "red"\n': "unknown key",
        good + 'cmk_providers = ["emk"]\n': "emk_master_keys",
        good + 'cmk_providers = ["emk"]\nemk_master_keys = ["0011"]\n': "emk_master_keys",
        good + 'emk_master_keys = "' + "ab" * 24 + '"\n': "emk_master_keys",
        good + 'cmk_providers = ["aes"]\n': "aes_cmks",
        good + 'cmk_providers = ["aes"]\naes_cmks = ["' + "ab" * 24 + '"]\n': "aes_cmks",
        good + 'aes_cmks = ["0011"]\n': "aes_cmks",
    }
    static = good + 'cmk_providers = ["aes", "zeros"]\naes_cmks = ["' + "ab" * 16 + '", "' + "cd" * 16 + '"]\n'
    config = load_config(write_config(tmp_path, static))
    assert config.desfire.aes_cmk_bytes == [bytes([0xAB] * 16), bytes([0xCD] * 16)]
    assert "abab" not in repr(config.desfire)
    emk = good + 'cmk_providers = ["emk", "zeros"]\nemk_master_keys = ["' + "ab" * 24 + '", "' + "cd" * 24 + '"]\n'
    config = load_config(write_config(tmp_path, emk))
    assert config.desfire.emk_master_key_bytes == [bytes([0xAB] * 24), bytes([0xCD] * 24)]
    assert "abab" not in repr(config.desfire)
    for text, message in bad.items():
        with pytest.raises(ConfigError, match=message) as refused:
            load_config(write_config(tmp_path, text))
        assert "00112233" not in str(refused.value) and "abab" not in str(refused.value)


def test_the_pcsc_backend_builds_a_tag_reader_or_says_what_to_install(config: Config):
    from dataclasses import replace

    config = replace(config, card=ReaderConfig(backend="pcsc"), desfire=DESFIRE)
    try:
        import smartcard  # noqa: F401
    except ImportError:
        with pytest.raises(ConfigError, match="uv sync --extra pcsc"):
            build_readers(config)
    else:
        reader = build_readers(config)[1]
        assert isinstance(reader, PcscTagReader) and reader.source == "card"
    with pytest.raises(ConfigError, match="desfire"):
        build_readers(replace(config, desfire=None))
