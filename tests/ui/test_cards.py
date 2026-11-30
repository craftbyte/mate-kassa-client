"""Member cards on a PC/SC reader (spec 4.4): a tap replaces the PIN; Manage writes a card."""

import uuid

import pytest

pytest.importorskip("playwright.sync_api", reason="needs the `ui` dependency group")

from playwright.sync_api import expect

from till.desfire.tag import TagError
from ui.support import COLA, Till, Ui
from ui.test_layout import AUDIT, strings

pytestmark = pytest.mark.till(card="tags")


def card_of(till: Till, account: dict, name: str = "Blue card") -> str:
    """A card of `account` that some till wrote earlier; returns its card id."""
    card_id = str(uuid.uuid4())
    till.pulled("card_added", account["account_id"], {"card_id": card_id, "name": name})
    return card_id


def test_a_card_with_a_filled_cart_pays_without_the_pin(ui: Ui, till: Till):
    ana = till.account("ana", pin="4821", balance_cents=1000)
    ui.scan(COLA["barcode"])
    till.tags.tap(card_of(till, ana))
    ui.on("result")
    ui.see("result-title", "Paid by ana")
    ui.see("result-balance", "€7.50")


def test_a_card_with_an_empty_cart_opens_the_account_without_the_pin(ui: Ui, till: Till):
    ana = till.account("ana", pin="4821", balance_cents=1000)
    till.tags.tap(card_of(till, ana))
    ui.on("account")
    ui.see("account-name", "ana")
    ui.see("account-balance", "€10.00")


def test_an_unknown_card_shows_a_message_and_keeps_the_cart(ui: Ui, till: Till):
    ui.scan(COLA["barcode"])
    till.tags.tap(None)
    ui.see("notice-text", "This card is not known here")
    ui.on("home")
    assert ui.cart() == {COLA["id"]: 1}


def test_a_card_an_admin_removed_no_longer_opens_the_account(ui: Ui, till: Till):
    ana = till.account("ana", pin="4821")
    card_id = card_of(till, ana)
    till.pulled("card_removed", ana["account_id"], {"card_id": card_id}, device_id="server")
    till.tags.tap(card_id)
    ui.see("notice-text", "This card is not known here")
    ui.on("home")


def test_manage_writes_a_card_after_the_current_pin(ui: Ui, till: Till):
    ana = till.account("ana", pin="4821")
    till.tags.hold()
    ui.tap("account", "pick-ana")
    ui.pin("4821")
    ui.tap("account-manage", "manage-card")
    ui.on("cardname")
    ui.see_part("screen-cardname", "Name this card")
    expect(ui.tid("name-ok")).to_be_disabled()
    ui.type("blue card")
    ui.see("name-field", "blue card")
    ui.tap("name-ok")
    ui.on("pin")
    ui.pin("0000")
    ui.see("pin-message", "Wrong PIN")
    ui.pin("4821")
    ui.on("card")
    ui.see_part("card-text", "open ana without the PIN")
    assert till.tags.written == []
    till.tags.release()
    ui.on("account")
    ui.see("notice-text", "Card blue card written")
    (card_id,) = till.tags.written
    (added,) = till.events("card_added")
    assert added["account_id"] == ana["account_id"]
    assert added["payload"] == {"card_id": card_id, "name": "blue card", "card_type": "desfire"}
    ui.tap("account-history")
    ui.see_part("screen-history", "Card added: blue card")


def test_an_account_without_a_pin_writes_its_card_straight_away(ui: Ui, till: Till):
    bob = till.account("bob")
    ui.tap("account", "pick-bob", "account-manage", "manage-card")
    ui.type("k1")
    ui.tap("name-ok")
    ui.on("account")
    ui.see("notice-text", "Card k1 written")
    assert [event["account_id"] for event in till.events("card_added")] == [bob["account_id"]]


def test_cancel_stops_waiting_for_the_card(ui: Ui, till: Till):
    till.account("bob")
    till.tags.hold()
    ui.tap("account", "pick-bob", "account-manage", "manage-card")
    ui.type("k1")
    ui.tap("name-ok")
    ui.on("card")
    ui.tap("card-cancel")
    ui.on("manage")
    ui.settle()
    assert till.tags.cancelled == 1 and till.tags.written == [] and till.events("card_added") == []
    ui.gone("notice-text")


def test_a_write_that_fails_says_why_on_manage(ui: Ui, till: Till):
    till.account("bob")
    till.tags.outcome = TagError("card_timeout", "no card")
    ui.tap("account", "pick-bob", "account-manage", "manage-card")
    ui.type("k1")
    ui.tap("name-ok")
    ui.on("manage")
    ui.see("notice-text", "No card was held to the reader.")


def test_a_fido_key_that_needs_its_pin_asks_then_writes(ui: Ui, till: Till):
    bob = till.account("bob")
    till.tags.needs_key_pin = True  # the first write asks for the key's PIN
    till.tags.fido = ("Y3JlZA", "cHVibGljLWtleQ")
    ui.tap("account", "pick-bob", "account-manage", "manage-card")
    ui.type("k1")
    ui.tap("name-ok")
    ui.on("keypin")
    ui.see_part("screen-keypin", "security key")
    ui.type("abcd")  # the key's own PIN (at least 4 characters)
    ui.see("name-field", "••••")  # a secret: shown masked, not the literal PIN
    ui.tap("name-ok")
    ui.on("account")
    ui.see("notice-text", "Card k1 written")
    assert till.tags.key_pins == [None, "abcd"]  # no PIN first, then the one typed
    assert [event["account_id"] for event in till.events("card_added")] == [bob["account_id"]]


@pytest.mark.till(card="sim")
def test_a_till_without_a_pcsc_reader_shows_no_card_button(ui: Ui, till: Till):
    till.account("bob")
    ui.tap("account", "pick-bob", "account-manage")
    ui.on("manage")
    ui.gone("manage-card")


@pytest.mark.parametrize("language", [
    pytest.param("en", marks=pytest.mark.till(card="tags", language="en")),
    pytest.param("sl", marks=pytest.mark.till(card="tags", language="sl")),
])
def test_manage_with_four_buttons_and_the_card_screen_fit_800x480(ui: Ui, till: Till, language):
    till.account("ana", pin="4821")
    till.tags.hold()
    keys = list(strings("en"))
    ui.tap("account", "pick-ana")
    ui.pin("4821")
    ui.tap("account-manage")
    ui.on("manage")
    ui.settle()
    problems = [f"manage: {problem}" for problem in ui.page.evaluate(AUDIT, keys)]
    ui.tap("manage-card")
    ui.on("cardname")
    ui.settle()
    problems += [f"card name: {problem}" for problem in ui.page.evaluate(AUDIT, keys)]
    ui.type("abcdefghijklmnopqrstuvwxyz")  # more than the 24 that are kept
    ui.see("name-field", "abcdefghijklmnopqrstuvwx")
    ui.tap("name-ok")
    ui.pin("4821")
    ui.on("card")
    ui.settle()
    problems += [f"card: {problem}" for problem in ui.page.evaluate(AUDIT, keys)]
    assert not problems, "\n".join(problems)
