"""Acceptance 13: one test per row of the table in spec 5.2, in simulator mode.

Then the rules below that table (the attached account), and acceptance 9 and 20
as seen at the screen.
"""

import pytest

pytest.importorskip("playwright.sync_api", reason="needs the `ui` dependency group")

from ui.support import BAR, BARCODE_THAT_IS_A_USERNAME, COLA, MATE, WORKSHOP_ONLY_BARCODE, Till, Ui


def sale_of(till: Till) -> dict:
    """The one sale the till has written."""
    (sale,) = till.events("sale")
    return sale


# --- the table of 5.2, row by row -----------------------------------------------------


def test_row_01_scan_product_on_home_account_or_result_adds_to_cart_and_goes_home(ui: Ui, till: Till):
    till.account("ana")

    # On Home: add it, then raise its quantity.
    ui.scan(COLA["barcode"])
    assert ui.cart() == {"cola-05": 1}
    ui.scan(COLA["barcode"])
    assert ui.cart() == {"cola-05": 2}
    ui.see("cart-name-cola-05", "Cola 0.5 l")
    ui.see("cart-total", "€5.00")
    ui.tap("cart-remove-cola-05")

    # On Account: add it and go Home.
    ui.scan("ana")
    ui.on("account")
    ui.scan(MATE["barcode"])
    ui.on("home")
    assert ui.cart() == {"mate-05": 1}

    # On Result: add it and go Home.
    ui.tap("cash", "dialog-ok")
    ui.on("result")
    ui.scan(BAR["barcode"])
    ui.on("home")
    assert ui.cart() == {"bar": 1}
    assert len(till.events("sale")) == 1  # the scans themselves wrote nothing


@pytest.mark.parametrize("pin", [None, "4821"], ids=["no-pin", "pin"])
def test_row_02_scan_username_with_filled_cart_pays_as_that_account(ui: Ui, till: Till, pin):
    ana = till.account("ana", pin=pin, balance_cents=1000)
    ui.scan(COLA["barcode"])
    ui.scan(COLA["barcode"])

    ui.scan("ana")
    if pin:
        ui.on("pin")
        ui.see("pin-title", "PIN for ana")
        assert till.events("sale") == []
        ui.pin(pin)

    ui.on("result")
    ui.see("result-title", "Paid by ana")
    ui.see("result-amount", "€5.00")
    ui.see("result-detail", "2 × Cola 0.5 l")
    ui.see("result-balance", "€5.00")
    sale = sale_of(till)
    assert (sale["account_id"], sale["amount"]) == (ana["account_id"], -500)
    assert sale["payload"]["payment"] == "balance"
    assert sale["payload"]["items"] == [
        {"product_id": "cola-05", "name": "Cola 0.5 l", "qty": 2, "unit_price_cents": 250}
    ]


@pytest.mark.parametrize("pin", [None, "4821"], ids=["no-pin", "pin"])
def test_row_03_scan_username_with_empty_cart_opens_that_account(ui: Ui, till: Till, pin):
    till.account("ana", pin=pin, balance_cents=1000)

    ui.scan("ana")
    if pin:
        ui.on("pin")
        ui.see("pin-title", "PIN for ana")
        ui.pin(pin)

    ui.on("account")
    ui.see("account-name", "ana")
    ui.see("account-balance", "€10.00")
    assert till.events("sale") == []


def test_row_04_unknown_scan_from_the_scanner_shows_a_message_and_leaves_the_cart(ui: Ui, till: Till):
    ui.scan(COLA["barcode"])

    ui.scan("4006381333931")

    ui.see("notice-text", "Unknown item or username: 4006381333931")
    ui.gone("notice-action")
    ui.on("home")
    assert ui.cart() == {"cola-05": 1}
    assert till.events() == []


def test_row_05_unknown_scan_from_the_card_reader_offers_new_account_with_the_name(ui: Ui, till: Till):
    ui.scan(COLA["barcode"])

    ui.card("Newbie")

    ui.see("notice-text", "No account named newbie")
    ui.see("notice-action", "New account")
    assert ui.cart() == {"cola-05": 1}
    assert till.events() == []

    # The button carries the name over, and the cart is kept through the creation.
    ui.tap("notice-action")
    ui.on("new-account")
    ui.see("name-field", "newbie")
    ui.tap("name-ok")
    ui.on("pin")
    ui.tap("pin-skip")
    ui.on("home")
    assert ui.cart() == {"cola-05": 1}
    ui.see("paying-as", "Paying as newbie")
    assert [event["payload"] for event in till.events("account_created")] == [{"name": "newbie"}]


def test_row_06_any_scan_is_ignored_on_pin_topup_qr_dialog_and_keyboard_screens(ui: Ui, till: Till):
    till.account("ana", pin="4821")
    till.account("bob")

    def scans_are_ignored(screen: str, dialog: str | None = None) -> None:
        for text, source in [(COLA["barcode"], "scanner"), ("bob", "card"), ("bob", "scanner"),
                             ("no-such-thing", "scanner"), ("no-such-card", "card")]:
            ui.till.clock.advance(3)  # past the window in which a repeated username is dropped
            ui.scan(text, source)
            ui.on(screen)
            ui.gone("notice")
            if dialog:
                ui.shown(dialog)

    # A filled cart, so that a username would pay and a product would show.
    ui.scan(MATE["barcode"])

    # A dialog.
    ui.tap("cash")
    ui.shown("dialog-cash")
    scans_are_ignored("home", dialog="dialog-cash")
    ui.tap("dialog-cancel")

    # The keyboard screens: the picker, New account, and Rename further down.
    ui.tap("account")
    ui.on("picker")
    scans_are_ignored("picker")
    ui.tap("picker-new")
    scans_are_ignored("new-account")
    ui.tap("name-cancel")

    # PIN.
    ui.tap("pick-ana")
    ui.on("pin")
    scans_are_ignored("pin")
    ui.tap("pin-cancel")

    # Top-up, then QR.
    ui.tap("account", "pick-bob")
    ui.on("account")
    ui.tap("account-manage", "manage-rename")
    scans_are_ignored("rename")
    ui.tap("name-cancel", "manage-back", "account-topup")
    scans_are_ignored("topup")
    ui.tap("preset-500", "topup-bank")
    scans_are_ignored("topup", dialog="dialog-bank")
    ui.tap("dialog-ok")
    ui.on("qr")
    scans_are_ignored("qr")
    ui.tap("qr-done")

    ui.on("home")
    assert ui.cart() == {"mate-05": 1}
    assert till.events("sale") == []


@pytest.mark.parametrize("pin", [None, "4821"], ids=["no-pin", "pin"])
def test_row_07_pay_button_without_attached_account_asks_picker_then_pin(ui: Ui, till: Till, pin):
    ana = till.account("ana", pin=pin)
    ui.scan(COLA["barcode"])
    ui.gone("paying-as")

    ui.tap("pay")
    ui.on("picker")
    ui.see("picker-title", "Who is paying?")
    assert till.events("sale") == []
    ui.tap("pick-ana")
    if pin:
        ui.on("pin")
        assert till.events("sale") == []
        ui.pin(pin)

    ui.on("result")
    ui.see("result-title", "Paid by ana")
    ui.see("result-balance", "-€2.50")  # a negative balance blocks nothing
    sale = sale_of(till)
    assert (sale["account_id"], sale["amount"]) == (ana["account_id"], -250)


def test_row_08_pay_button_with_attached_account_writes_the_sale_at_once(ui: Ui, till: Till):
    ana = till.account("ana", pin="4821", balance_cents=1000)
    ui.card("ana")
    ui.pin("4821")
    ui.on("account")  # ana is let in: attached from here on
    ui.scan(COLA["barcode"])
    ui.on("home")
    ui.see("paying-as", "Paying as ana")

    ui.tap("pay")

    ui.on("result")  # no picker and no second PIN
    ui.see("result-title", "Paid by ana")
    ui.see("result-balance", "€7.50")
    assert sale_of(till)["account_id"] == ana["account_id"]


@pytest.mark.parametrize("cart", ["empty-cart", "filled-cart"])
@pytest.mark.parametrize("pin", [None, "4821"], ids=["no-pin", "pin"])
def test_row_09_account_button_asks_picker_then_pin_then_opens_account(ui: Ui, till: Till, pin, cart):
    till.account("ana", pin=pin, balance_cents=2000)
    if cart == "filled-cart":
        ui.scan(COLA["barcode"])

    ui.tap("account")
    ui.on("picker")
    ui.see("picker-title", "Which account?")
    ui.tap("pick-ana")
    if pin:
        ui.on("pin")
        ui.pin(pin)

    ui.on("account")
    ui.see("account-name", "ana")
    ui.see("account-balance", "€20.00")
    ui.tap("account-done")
    ui.on("home")
    assert ui.cart() == ({"cola-05": 1} if cart == "filled-cart" else {})
    assert till.events("sale") == []


def test_row_10_cash_button_asks_for_the_money_and_done_writes_a_cash_sale(ui: Ui, till: Till):
    ui.scan(COLA["barcode"])
    ui.tap("tile-bar")

    ui.tap("cash")
    ui.see("dialog-text", "Put €3.70 in the cash box")
    assert till.events() == []
    ui.tap("dialog-cancel")  # Cancel writes nothing and keeps the cart
    ui.gone("dialog-cash")
    assert ui.cart() == {"cola-05": 1, "bar": 1}
    assert till.events() == []

    ui.tap("cash", "dialog-ok")

    ui.on("result")
    ui.see("result-title", "Cash sale")
    ui.see("result-amount", "€3.70")
    ui.gone("result-balance")
    sale = sale_of(till)
    assert (sale["account_id"], sale["amount"]) == (None, 0)
    assert (sale["payload"]["payment"], sale["payload"]["total_cents"]) == ("cash", 370)


def test_row_11_custom_amount_on_home_adds_a_cart_line_named_custom(ui: Ui, till: Till):
    ui.tap("custom-amount")
    ui.on("custom")
    expect_disabled(ui, "custom-add")
    ui.keys("150")
    ui.see("custom-value", "€1.50")
    ui.tap("custom-add")

    ui.on("home")
    ui.see("cart-name-custom-150", "Custom")
    ui.see("cart-amount-custom-150", "€1.50")
    ui.see("cart-total", "€1.50")

    ui.tap("cash", "dialog-ok")
    ui.on("result")
    assert sale_of(till)["payload"]["items"] == [
        {"product_id": None, "name": "Custom", "qty": 1, "unit_price_cents": 150}
    ]


def expect_disabled(ui: Ui, testid: str) -> None:
    from playwright.sync_api import expect

    expect(ui.tid(testid)).to_be_disabled()


# --- the rules below the table: the attached account -----------------------------------


def attach(ui: Ui, name: str) -> None:
    """Let `name` (no PIN) in and come back to Home with one cola in the cart."""
    ui.card(name)
    ui.on("account")
    ui.scan(COLA["barcode"])
    ui.on("home")


def test_attached_account_shows_paying_as_until_the_sale(ui: Ui, till: Till):
    till.account("ana")
    ui.gone("paying-as")
    attach(ui, "ana")
    ui.see("paying-as", "Paying as ana")

    ui.tap("pay")
    ui.on("result")
    ui.tap("result-title")  # any touch closes Result

    ui.on("home")
    ui.gone("paying-as")
    # Nobody is attached any more: Pay asks who is paying.
    ui.tap("tile-bar", "pay")
    ui.on("picker")


def test_attached_account_is_released_by_done(ui: Ui, till: Till):
    till.account("ana")
    attach(ui, "ana")

    ui.tap("account")  # attached: no picker
    ui.on("account")
    ui.see("account-name", "ana")
    ui.tap("account-done")

    ui.on("home")
    ui.gone("paying-as")
    assert ui.cart() == {"cola-05": 1}
    ui.tap("pay")
    ui.on("picker")


def test_attached_account_is_released_by_the_idle_timeout(ui: Ui, till: Till):
    till.account("ana")
    attach(ui, "ana")

    ui.advance(29)
    ui.see("paying-as", "Paying as ana")
    ui.advance(2)

    ui.gone("paying-as")
    assert ui.cart() == {"cola-05": 1}  # the cart has its own, longer timeout
    ui.tap("pay")
    ui.on("picker")
    assert till.events("sale") == []


def test_scanned_username_for_another_account_replaces_the_attached_one(ui: Ui, till: Till):
    till.account("ana")
    bob = till.account("bob")
    ui.card("ana")
    ui.on("account")
    ui.see("account-name", "ana")

    ui.card("bob")  # cart empty: as Account with bob picked
    ui.see("account-name", "bob")
    ui.scan(COLA["barcode"])
    ui.on("home")
    ui.see("paying-as", "Paying as bob")

    ui.tap("pay")
    ui.on("result")
    ui.see("result-title", "Paid by bob")
    assert sale_of(till)["account_id"] == bob["account_id"]


def test_scanned_username_with_a_pin_replaces_the_attached_account_only_after_the_pin(ui: Ui, till: Till):
    till.account("ana")
    bob = till.account("bob", pin="4821")
    attach(ui, "ana")

    ui.card("bob")  # cart filled: as Pay with bob picked
    ui.on("pin")
    ui.see("pin-title", "PIN for bob")
    assert till.events("sale") == []
    ui.pin("4821")

    ui.on("result")
    ui.see("result-title", "Paid by bob")
    assert sale_of(till)["account_id"] == bob["account_id"]


def test_scanned_username_without_pin_and_a_filled_cart_writes_the_sale_at_once(ui: Ui, till: Till):
    till.account("ana")
    bob = till.account("bob")
    attach(ui, "ana")

    ui.card("bob")

    ui.on("result")  # no picker, no PIN, no confirmation
    ui.see("result-title", "Paid by bob")
    sale = sale_of(till)
    assert (sale["account_id"], sale["amount"]) == (bob["account_id"], -250)


# --- acceptance 20 and 9 at the screen ---------------------------------------------------


@pytest.mark.parametrize("source", ["card", "scanner"])
@pytest.mark.parametrize("pin", [None, "4821"], ids=["no-pin", "pin"])
def test_acceptance_20_username_from_card_or_barcode_with_filled_cart_charges_the_account(
    ui: Ui, till: Till, source, pin
):
    ana = till.account("ana", pin=pin, balance_cents=500)
    ui.tap("tile-mate-05")
    ui.scan(BAR["barcode"])

    ui.scan("ana", source)
    if pin:
        ui.on("pin")
        ui.pin("0000")  # a wrong PIN charges nothing
        ui.see("pin-message", "Wrong PIN")
        assert till.events("sale") == []
        ui.pin(pin)

    ui.on("result")
    ui.see("result-amount", "€4.20")
    ui.see("result-balance", "€0.80")
    assert sale_of(till)["account_id"] == ana["account_id"]
    assert till.balance(ana["account_id"]) == 80


@pytest.mark.parametrize("source", ["card", "scanner"])
def test_acceptance_09_scan_matching_nothing_shows_its_message_and_writes_nothing(ui: Ui, till: Till, source):
    ui.scan("zzz-unknown", source)

    ui.shown("notice")
    ui.see_part("notice-text", "zzz-unknown")
    ui.on("home")
    assert ui.cart() == {}
    assert till.events() == []


def test_acceptance_09_string_that_is_barcode_and_username_resolves_to_the_product(ui: Ui, till: Till):
    # The till refuses to create such a username, but another till's catalogue may have differed.
    till.pulled_account(BARCODE_THAT_IS_A_USERNAME)

    ui.card(BARCODE_THAT_IS_A_USERNAME)

    ui.on("home")
    assert ui.cart() == {"bar": 1}


def test_barcode_of_a_product_not_sold_at_this_location_is_an_unknown_item(ui: Ui, till: Till):
    ui.scan(WORKSHOP_ONLY_BARCODE)

    ui.see("notice-text", f"Unknown item or username: {WORKSHOP_ONLY_BARCODE}")
    assert ui.cart() == {}


def test_username_repeated_within_two_seconds_is_dropped(ui: Ui, till: Till):
    """A card left on the reader types its name again and must not pay twice (spec 4.3)."""
    till.account("ana")
    ui.scan(COLA["barcode"])
    ui.card("ana")
    ui.on("result")

    ui.scan(COLA["barcode"])  # the next member's item
    ui.card("ana", delivered=False)  # the card is still on the reader

    ui.on("home")
    assert ui.cart() == {"cola-05": 1}
    assert len(till.events("sale")) == 1


def test_scans_come_through_the_simulator_debug_panel(ui: Ui, till: Till):
    till.account("ana")
    ui.gone("sim-panel")
    ui.tap("sim-toggle")
    ui.shown("sim-panel")

    ui.tap(f"sim-barcode-{COLA['barcode']}")  # a product chip
    ui.see("cart-qty-cola-05", "1")
    ui.tid("sim-text").fill(MATE["barcode"])  # typed, sent as the scanner
    ui.tap("sim-send-scanner")
    ui.see("cart-qty-mate-05", "1")

    ui.tap("sim-card-ana")  # a card chip
    ui.on("result")
    ui.see("result-title", "Paid by ana")
    assert sale_of(till)["payload"]["total_cents"] == 550
