"""The screens of spec 5.1 and the rules of 5.3 and 5.4, as a member meets them at the till."""

import re

import pytest

pytest.importorskip("playwright.sync_api", reason="needs the `ui` dependency group")

from playwright.sync_api import expect

from till import syncstore
from till.events import timestamp
from till.reference import bank_reference
from ui.support import BAR, COLA, MATE, SNAPSHOT, Till, Ui

DANGER = "rgb(229, 72, 77)"  # --danger in style.css
BANK_CARD_WARNING = "Do not reuse the PIN of a bank card"


def open_account(ui: Ui, name: str, pin: str | None = None) -> None:
    """Account button, pick `name`, PIN if it has one: ends on the Account screen."""
    ui.tap("account", f"pick-{name}")
    if pin:
        ui.pin(pin)
    ui.on("account")


def cash_sale(ui: Ui, product: dict = COLA) -> None:
    """Sell one product for cash: ends on Result."""
    ui.scan(product["barcode"])
    ui.tap("cash", "dialog-ok")
    ui.on("result")


# --- Home: tiles, cart, status bar --------------------------------------------------------


def test_home_shows_tiles_by_category_in_sort_order_for_this_location(ui: Ui, till: Till):
    headings = ui.page.locator("[data-testid=tiles] h2")
    expect(headings).to_have_text(["Drinks", "Snacks"])  # nothing of the Workshop category
    tiles = ui.page.locator("[data-testid=tiles] .tile .tile-name")
    expect(tiles).to_have_text(["Mate 0.5 l", "Cola 0.5 l", "Chocolate bar"])  # sort 10, 20; 10
    expect(ui.tid("tile-mate-05")).to_contain_text("€3.00")
    ui.gone("tile-solder")
    for button in ("pay", "cash", "account", "custom-amount", "recent"):
        ui.shown(button)
    ui.shown("cart-empty")
    ui.see("cart-total", "€0.00")
    expect(ui.tid("pay")).to_be_disabled()
    expect(ui.tid("cash")).to_be_disabled()


def test_cart_lines_have_plus_minus_and_remove(ui: Ui, till: Till):
    ui.tap("tile-cola-05", "tile-cola-05", "tile-bar")
    assert ui.cart() == {"cola-05": 2, "bar": 1}
    ui.see("cart-amount-cola-05", "€5.00")
    ui.see("cart-total", "€6.20")

    ui.tap("cart-plus-cola-05")
    assert ui.cart() == {"cola-05": 3, "bar": 1}
    ui.see("cart-total", "€8.70")
    ui.tap("cart-minus-cola-05", "cart-minus-bar")  # a line that reaches 0 goes away
    assert ui.cart() == {"cola-05": 2}
    ui.tap("cart-remove-cola-05")
    assert ui.cart() == {}
    ui.shown("cart-empty")
    assert till.events() == []


def test_accepted_tap_and_scan_flash_the_cart_line(ui: Ui, till: Till):
    ui.tap("tile-cola-05")
    expect(ui.tid("cart-line-cola-05")).to_have_class(re.compile(r"\bflash\b"))
    ui.scan(MATE["barcode"])
    expect(ui.tid("cart-line-mate-05")).to_have_class(re.compile(r"\bflash\b"))


def test_cart_is_cleared_after_60_idle_seconds_and_a_10_second_countdown(ui: Ui, till: Till):
    ui.tap("tile-cola-05")

    ui.advance(59)
    ui.gone("cart-countdown")
    ui.advance(1)
    ui.shown("cart-countdown")
    ui.see("cart-countdown-seconds", "10")
    ui.advance(9)
    ui.see("cart-countdown-seconds", "1")
    assert ui.cart() == {"cola-05": 1}
    ui.advance(1)

    ui.gone("cart-countdown")
    assert ui.cart() == {}
    assert till.events() == []


def test_a_touch_or_a_scan_during_the_countdown_keeps_the_cart(ui: Ui, till: Till):
    ui.tap("tile-cola-05")
    ui.advance(63)
    ui.see("cart-countdown-seconds", "7")

    ui.touch("cart-total")
    ui.gone("cart-countdown")
    ui.advance(59)  # and the 60 seconds start again
    ui.gone("cart-countdown")
    ui.advance(3)
    ui.shown("cart-countdown")

    ui.scan(BAR["barcode"])
    ui.gone("cart-countdown")
    assert ui.cart() == {"cola-05": 1, "bar": 1}


@pytest.mark.till(cart_idle_seconds=20)
def test_cart_idle_time_comes_from_the_config(ui: Ui, till: Till):
    ui.tap("tile-cola-05")
    ui.advance(19)
    ui.gone("cart-countdown")
    ui.advance(1)
    ui.shown("cart-countdown")
    ui.advance(10)
    assert ui.cart() == {}


def test_status_bar_shows_location_online_dot_pending_count_and_clock(ui: Ui, till: Till):
    ui.see("status-location", "Kitchen")
    expect(ui.tid("status-dot")).to_have_attribute("data-state", "offline")
    ui.gone("status-pending")
    ui.see("status-clock", re.compile(r"^\d\d:\d\d$"))

    till.set_online(True)
    expect(ui.tid("status-dot")).to_have_attribute("data-state", "online")

    cash_sale(ui)
    ui.see("status-pending", "1 pending")
    ui.shown("statusbar")  # on every screen


def test_screen_dims_after_10_idle_minutes_and_the_waking_touch_does_nothing_else(ui: Ui, till: Till):
    ui.advance(9 * 60 + 58)
    ui.gone("dim")
    ui.advance(2)
    ui.shown("dim")

    ui.touch("tile-cola-05")  # wakes the screen, and does not add the cola
    ui.gone("dim")
    assert ui.cart() == {}
    ui.tap("tile-cola-05")
    assert ui.cart() == {"cola-05": 1}
    ui.tap("cart-remove-cola-05")

    ui.advance(10 * 60)
    ui.shown("dim")
    ui.scan(COLA["barcode"])  # a scan wakes it, and counts
    ui.gone("dim")
    assert ui.cart() == {"cola-05": 1}
    ui.tap("cart-remove-cola-05")

    ui.advance(10 * 60)
    ui.shown("dim")
    ui.card("nobody-here")  # a card wakes it too
    ui.gone("dim")


# --- closing rules and timeouts of 5.1 ------------------------------------------------------


def test_result_closes_after_5_seconds(ui: Ui, till: Till):
    cash_sale(ui)
    ui.advance(4)
    ui.on("result")
    ui.advance(1)
    ui.on("home")
    assert ui.cart() == {}


def test_result_closes_on_any_touch(ui: Ui, till: Till):
    cash_sale(ui)
    ui.touch("result-amount")
    ui.on("home")


def test_result_closes_on_a_card_which_then_acts(ui: Ui, till: Till):
    till.account("ana")
    cash_sale(ui)
    ui.card("ana")
    ui.on("account")  # Result closed, and with an empty cart the card opens the account
    ui.see("account-name", "ana")


def test_result_ends_the_session(ui: Ui, till: Till):
    till.account("ana")
    ui.scan(COLA["barcode"])
    ui.card("ana")
    ui.on("result")
    ui.advance(5)

    ui.on("home")
    ui.gone("paying-as")
    ui.tap("account")
    ui.on("picker")  # nobody is attached


def test_picker_closes_on_cancel_or_a_pick(ui: Ui, till: Till):
    till.account("ana")
    ui.tap("account")
    ui.on("picker")
    ui.tap("picker-cancel")
    ui.on("home")

    ui.tap("account", "pick-ana")
    ui.on("account")


def test_pin_closes_on_cancel(ui: Ui, till: Till):
    till.account("ana", pin="4821")
    ui.scan(COLA["barcode"])
    ui.card("ana")
    ui.on("pin")
    ui.keys("48")
    ui.tap("pin-cancel")

    ui.on("home")
    ui.gone("paying-as")
    assert ui.cart() == {"cola-05": 1}
    assert till.events("sale") == []


def test_pin_closes_after_30_idle_seconds_counted_from_the_last_touch(ui: Ui, till: Till):
    till.account("ana", pin="4821")
    ui.card("ana")
    ui.on("pin")

    ui.advance(20)
    ui.keys("4")
    ui.advance(20)
    ui.on("pin")
    ui.advance(11)

    ui.on("home")
    ui.tap("account")
    ui.on("picker")  # nobody was let in


def test_account_closes_on_done(ui: Ui, till: Till):
    till.account("ana")
    open_account(ui, "ana")
    ui.tap("account-done")
    ui.on("home")
    ui.gone("paying-as")


def test_account_closes_after_30_idle_seconds_and_the_session_ends(ui: Ui, till: Till):
    till.account("ana", pin="4821")
    open_account(ui, "ana", "4821")

    ui.advance(29)
    ui.on("account")
    ui.advance(2)

    ui.on("home")
    ui.gone("paying-as")
    ui.tap("account", "pick-ana")
    ui.on("pin")  # the PIN is asked again


@pytest.mark.parametrize("screen", ["topup", "history", "manage", "rename"])
def test_screens_inside_an_account_close_after_30_idle_seconds(ui: Ui, till: Till, screen):
    till.account("ana")
    open_account(ui, "ana")
    ui.tap({"topup": "account-topup", "history": "account-history"}.get(screen, "account-manage"))
    if screen == "rename":
        ui.tap("manage-rename")
    ui.on(screen)

    ui.advance(31)

    ui.on("home")
    ui.gone("paying-as")


def test_topup_closes_on_cancel(ui: Ui, till: Till):
    till.account("ana")
    open_account(ui, "ana")
    ui.tap("account-topup")
    ui.on("topup")
    ui.tap("preset-500", "topup-cancel")
    ui.on("account")
    assert till.events("topup") == []


def test_history_manage_and_recent_close_on_back(ui: Ui, till: Till):
    till.account("ana")
    open_account(ui, "ana")
    ui.tap("account-history")
    ui.on("history")
    ui.tap("history-back")
    ui.on("account")
    ui.tap("account-manage")
    ui.on("manage")
    ui.tap("manage-back")
    ui.on("account")
    ui.tap("account-done", "recent")
    ui.on("recent")
    ui.shown("events-empty")
    ui.tap("recent-back")
    ui.on("home")


def test_qr_closes_on_done_and_not_before_3_idle_minutes(ui: Ui, till: Till):
    till.account("ana")
    open_account(ui, "ana")
    ui.tap("account-topup", "preset-1000", "topup-bank", "dialog-ok")
    ui.on("qr")

    ui.advance(179)
    ui.on("qr")
    ui.gone("dim")
    ui.advance(2)

    ui.on("home")
    ui.gone("paying-as")

    open_account(ui, "ana")
    ui.tap("account-topup", "preset-1000", "topup-bank", "dialog-ok")
    ui.on("qr")
    ui.tap("qr-done")
    ui.on("home")
    ui.gone("paying-as")


def test_qr_screen_is_never_dimmed(ui: Ui, till: Till):
    till.account("ana")
    ui.advance(9 * 60)  # nine idle minutes on Home, then a bank top-up
    open_account(ui, "ana")
    ui.tap("account-topup", "preset-1000", "topup-bank", "dialog-ok")
    ui.on("qr")
    ui.advance(170)
    ui.gone("dim")
    ui.on("qr")


def test_a_confirm_dialog_cancels_itself_after_30_idle_seconds(ui: Ui, till: Till):
    ui.tap("tile-cola-05", "cash")
    ui.shown("dialog-cash")
    ui.advance(31)
    ui.gone("dialog-cash")
    assert ui.cart() == {"cola-05": 1}
    assert till.events() == []


# --- account picker ---------------------------------------------------------------------------


def see_picker(ui: Ui, names: list[str]) -> None:
    """Wait until the picker lists exactly these accounts, in this order."""
    listed = ui.page.locator("[data-testid^='pick-']")
    expect(listed).to_have_count(len(names))
    for index, name in enumerate(names):
        expect(listed.nth(index)).to_have_attribute("data-testid", f"pick-{name}")


def test_picker_lists_accounts_used_most_recently_on_this_till_first(ui: Ui, till: Till):
    for name in ("ana", "bob", "cene"):
        till.account(name)
    till.pulled_account("aaron")  # never used on this till: after the others, by name
    ui.scan(COLA["barcode"])
    ui.tap("pay")
    ui.on("picker")
    see_picker(ui, ["cene", "bob", "ana", "aaron"])

    ui.tap("pick-ana")  # ana pays: now the most recent
    ui.on("result")
    ui.advance(5)
    ui.tap("account")
    see_picker(ui, ["ana", "cene", "bob", "aaron"])


def test_picker_search_uses_the_in_app_keyboard_and_knows_č_š_ž(ui: Ui, till: Till):
    for name in ("ana", "čarli", "žana"):
        till.account(name)
    ui.tap("account")
    ui.on("picker")
    ui.gone("keyboard")
    ui.tap("picker-search")
    ui.shown("keyboard")

    ui.type("an")
    ui.see("picker-search", "an")
    see_picker(ui, ["žana", "ana"])
    ui.tap("kb-back", "kb-back", "kb-č")
    see_picker(ui, ["čarli"])
    ui.type("xx")
    ui.shown("picker-empty")

    ui.tap("kb-back", "kb-back", "pick-čarli")
    ui.on("account")
    ui.see("account-name", "čarli")


def test_picker_hides_inactive_accounts_and_marks_those_with_a_pin(ui: Ui, till: Till):
    till.account("ana", pin="4821")
    till.account("bob")
    till.pulled_account("gone", active=False)
    ui.tap("account")
    ui.on("picker")
    expect(ui.tid("pick-ana")).to_contain_text("PIN")
    expect(ui.tid("pick-bob")).not_to_contain_text("PIN")
    expect(ui.page.locator("[data-testid^='pick-']")).to_have_count(2)
    expect(ui.tid("screen-picker")).not_to_contain_text("€")  # no balances here


def test_picker_shows_a_username_clash_as_name_and_name_2(ui: Ui, till: Till):
    first = till.pulled_account("eva")
    second = till.pulled_account("eva")
    ui.tap("account")
    ui.on("picker")
    see_picker(ui, ["eva", "eva#2"])
    assert first < second  # the smaller account id keeps the plain name

    ui.tap("pick-eva#2")
    ui.on("account")
    ui.see("account-name", "eva#2")


# --- PIN ------------------------------------------------------------------------------------


def test_pin_digits_are_masked_and_ok_needs_four(ui: Ui, till: Till):
    till.account("ana", pin="4821")
    ui.card("ana")
    ui.on("pin")
    expect(ui.tid("key-ok")).to_be_disabled()

    ui.keys("482")
    expect(ui.tid("pin-dots")).to_have_attribute("data-count", "3")
    expect(ui.tid("key-ok")).to_be_disabled()
    ui.keys("1")
    expect(ui.tid("key-ok")).to_be_enabled()
    assert "4821" not in ui.page.content()  # the digits never reach the page
    ui.tap("key-back")
    expect(ui.tid("pin-dots")).to_have_attribute("data-count", "3")
    ui.keys("1", ok=True)

    ui.on("account")
    assert "argon2" not in ui.page.content()
    assert "argon2" not in str(ui.messages) and "pin_hash" not in str(ui.messages)


def test_wrong_pin_is_refused_with_a_message(ui: Ui, till: Till):
    till.account("ana", pin="4821", balance_cents=1000)
    ui.card("ana")
    ui.on("pin")
    ui.pin("1111")
    ui.see("pin-message", "Wrong PIN")
    ui.on("pin")
    expect(ui.tid("pin-dots")).to_have_attribute("data-count", "0")
    ui.keys("4")  # typing again clears the message
    ui.see("pin-message", "")
    ui.keys("821", ok=True)
    ui.on("account")


def test_pin_check_shows_progress_and_accepts_no_input_meanwhile(ui: Ui, till: Till):
    till.account("ana", pin="4821")
    held = []

    def hold_the_check(route):
        if route.request.post_data_json.get("pin") is None:
            route.continue_()
        else:
            held.append(route)

    ui.page.route("**/api/auth", hold_the_check)
    ui.card("ana")
    ui.on("pin")
    ui.gone("pin-progress")
    ui.pin("4821")

    expect(ui.tid("screen-pin")).to_have_attribute("data-busy", "")
    ui.shown("pin-progress")
    for key in ("key-1", "key-2", "key-3", "key-4", "key-ok", "pin-cancel"):
        ui.touch(key)
    expect(ui.tid("pin-dots")).to_have_attribute("data-count", "0")
    till.clock.advance(3)  # past the window in which a repeated username is dropped
    ui.card("ana")  # and a scan is ignored on PIN
    ui.on("pin")

    held.pop().continue_()
    ui.on("account")


def test_five_wrong_pins_lock_the_account_and_the_screen_counts_down(ui: Ui, till: Till):
    till.account("ana", pin="4821")
    ui.scan(COLA["barcode"])
    ui.card("ana")
    ui.on("pin")
    for _ in range(4):
        ui.pin("0000")
        ui.see("pin-message", "Wrong PIN")
        expect(ui.tid("screen-pin")).not_to_have_attribute("data-locked", "")

    ui.pin("0000")

    ui.see("pin-message", "Too many wrong PINs. Locked for 1:00")
    expect(ui.tid("screen-pin")).to_have_attribute("data-locked", "")
    ui.touch("key-4")  # the keypad takes nothing while locked
    expect(ui.tid("pin-dots")).to_have_attribute("data-count", "0")
    ui.advance(10)
    ui.see("pin-message", "Too many wrong PINs. Locked for 0:50")

    # Leaving and coming back does not help: the lock is the backend's.
    ui.tap("pin-cancel")
    till.clock.advance(3)  # past the window in which a repeated username is dropped
    ui.card("ana")
    ui.on("pin")
    ui.see("pin-message", re.compile(r"Locked for (1:00|0:5\d)"))
    expect(ui.tid("screen-pin")).to_have_attribute("data-locked", "")

    # After the minute the keypad works again, and one more wrong PIN doubles the lock.
    till.clock.advance(61)
    for _ in range(3):
        ui.advance(20)
        ui.touch("pin-title")  # someone is waiting at the screen, so it does not close
    ui.advance(1)
    ui.see("pin-message", "")
    expect(ui.tid("screen-pin")).not_to_have_attribute("data-locked", "")
    ui.pin("0000")
    ui.see("pin-message", "Too many wrong PINs. Locked for 2:00")

    # A correct PIN after the lock lets ana in and resets the count.
    till.clock.advance(121)
    ui.advance(30)  # nobody waits this time: the PIN screen closes
    ui.on("home")
    ui.card("ana")
    ui.pin("4821")
    ui.on("result")
    ui.advance(5)
    till.clock.advance(3)
    ui.card("ana")
    ui.on("pin")
    ui.pin("0000")
    ui.see("pin-message", "Wrong PIN")
    assert len(till.events("sale")) == 1


@pytest.mark.parametrize("pin", [None, "4821"], ids=["no-pin", "pin"])
def test_expired_session_is_renewed_silently_or_through_the_pin(ui: Ui, till: Till, pin):
    """The backend forgets a session after 30 seconds without a request (spec 5.3)."""
    ana = till.account("ana", pin=pin)
    ui.card("ana")
    if pin:
        ui.pin(pin)
    ui.on("account")
    ui.scan(COLA["barcode"])
    ui.see("paying-as", "Paying as ana")

    till.clock.advance(31)  # no touch in between; touches would have kept the session alive
    ui.tap("pay")
    if pin:
        ui.on("pin")
        assert till.events("sale") == []
        ui.pin(pin)

    ui.on("result")
    (sale,) = till.events("sale")
    assert sale["account_id"] == ana["account_id"]


# --- Account: balance and staleness ------------------------------------------------------------


def test_account_shows_balance_as_of_time_and_says_when_the_till_is_offline(ui: Ui, till: Till):
    till.account("ana", balance_cents=1234)
    till.set_online(True)
    open_account(ui, "ana")
    ui.see("account-balance", "€12.34")
    ui.see("account-as-of", re.compile(r"^Balance as of \d\d:\d\d$"))
    for button in ("account-topup", "account-history", "account-manage", "account-done"):
        ui.shown(button)

    till.set_online(False)

    ui.see("account-as-of", re.compile(r"^Balance as of \d\d:\d\d, this till is offline$"))


def test_negative_balance_is_red_with_a_minus_sign_and_blocks_nothing(ui: Ui, till: Till):
    till.account("ana")
    ui.scan(COLA["barcode"])
    ui.card("ana")
    ui.on("result")
    ui.see("result-balance", "-€2.50")
    expect(ui.tid("result-balance")).to_have_css("color", DANGER)
    ui.advance(5)

    ui.scan(COLA["barcode"])  # still sells
    ui.tap("pay", "pick-ana")
    ui.on("result")
    ui.see("result-balance", "-€5.00")
    ui.advance(5)

    open_account(ui, "ana")
    ui.see("account-balance", "-€5.00")
    expect(ui.tid("account-balance")).to_have_css("color", DANGER)


# --- Undo and Void ---------------------------------------------------------------------------


def test_undo_on_result_voids_the_sale_without_asking(ui: Ui, till: Till):
    ana = till.account("ana", balance_cents=1000)
    ui.scan(COLA["barcode"])
    ui.card("ana")
    ui.on("result")
    ui.see("result-balance", "€7.50")

    ui.tap("result-undo")

    ui.see("result-title", "Undone")
    ui.see("result-balance", "€10.00")
    ui.gone("result-undo")
    ui.gone("dialog-void")
    (sale,) = till.events("sale")
    (void,) = till.events("void")
    assert void["payload"] == {"target_id": sale["id"]}
    assert (void["account_id"], void["amount"]) == (ana["account_id"], 0)
    assert till.balance(ana["account_id"]) == 1000


def test_undo_on_result_voids_a_cash_sale(ui: Ui, till: Till):
    cash_sale(ui)
    ui.tap("result-undo")
    ui.see("result-title", "Undone")
    (sale,) = till.events("sale")
    (void,) = till.events("void")
    assert (void["payload"]["target_id"], void["account_id"]) == (sale["id"], None)

    ui.advance(5)
    ui.tap("recent")
    expect(ui.tid(f"event-{sale['id']}")).to_have_class(re.compile(r"\bvoided\b"))


def test_void_in_history_asks_once_and_strikes_the_event_through(ui: Ui, till: Till):
    ana = till.account("ana", balance_cents=1000)
    ui.scan(COLA["barcode"])
    ui.card("ana")
    ui.on("result")
    ui.advance(5)
    (sale,) = till.events("sale")
    (topup,) = till.events("topup")

    open_account(ui, "ana")
    ui.tap("account-history")
    ui.on("history")
    row = ui.tid(f"event-{sale['id']}")
    expect(row).to_contain_text("Cola 0.5 l")
    expect(row).to_contain_text("-€2.50")
    expect(ui.tid(f"event-{topup['id']}")).to_contain_text("Top-up, cash")
    ui.shown(f"void-{topup['id']}")
    expect(ui.page.locator("[data-type=account_created] button")).to_have_count(0)

    ui.tap(f"void-{sale['id']}")
    ui.see("dialog-text", "Void this entry?")
    ui.tap("dialog-cancel")  # Cancel voids nothing
    ui.gone("dialog-void")
    assert till.events("void") == []

    ui.tap(f"void-{sale['id']}", "dialog-ok")

    expect(row).to_have_class(re.compile(r"\bvoided\b"))
    expect(row.locator(".event-text")).to_have_css("text-decoration-line", "line-through")
    ui.gone(f"void-{sale['id']}")
    (void,) = till.events("void")
    assert void["payload"]["target_id"] == sale["id"]
    ui.tap("history-back")
    ui.see("account-balance", "€10.00")
    assert till.balance(ana["account_id"]) == 1000


def test_void_in_recent_asks_once_and_lists_only_cash_sales(ui: Ui, till: Till):
    till.account("ana")
    ui.scan(MATE["barcode"])
    ui.card("ana")  # a balance sale: not for Recent
    ui.on("result")
    ui.advance(5)
    cash_sale(ui)
    ui.advance(5)
    balance_sale, cash = till.events("sale")

    ui.tap("recent")
    ui.on("recent")
    row = ui.tid(f"event-{cash['id']}")
    expect(row).to_contain_text("Cola 0.5 l")
    expect(row).to_contain_text("€2.50")
    ui.gone(f"event-{balance_sale['id']}")

    ui.tap(f"void-{cash['id']}")
    ui.see("dialog-text", "Void this entry?")
    ui.tap("dialog-ok")

    expect(row).to_have_class(re.compile(r"\bvoided\b"))
    ui.gone(f"void-{cash['id']}")
    (void,) = till.events("void")
    assert (void["payload"]["target_id"], void["account_id"]) == (cash["id"], None)


# --- Top-up and QR ----------------------------------------------------------------------------


def test_topup_cash_with_a_preset_asks_for_the_money_then_writes(ui: Ui, till: Till):
    ana = till.account("ana")
    open_account(ui, "ana")
    ui.tap("account-topup")
    ui.on("topup")
    ui.see("topup-limits", "From €1.00 to €500.00")
    for preset, label in ((500, "€5.00"), (1000, "€10.00"), (2000, "€20.00"), (5000, "€50.00")):
        ui.see(f"preset-{preset}", label)
    expect(ui.tid("topup-cash")).to_be_disabled()
    expect(ui.tid("topup-bank")).to_be_disabled()

    ui.tap("preset-1000")
    ui.see("topup-value", "€10.00")
    ui.tap("topup-cash")
    ui.see("dialog-text", "Put €10.00 in the cash box")
    ui.see("dialog-detail", "Top-up for ana")
    assert till.events("topup") == []
    ui.tap("dialog-ok")

    ui.on("result")
    ui.see("result-title", "Top-up for ana")
    ui.see("result-amount", "€10.00")
    ui.see("result-balance", "€10.00")
    (topup,) = till.events("topup")
    assert (topup["account_id"], topup["amount"]) == (ana["account_id"], 1000)
    assert topup["payload"] == {"method": "cash", "amount_cents": 1000}

    ui.tap("result-undo")  # and Undo takes it back
    ui.see("result-balance", "€0.00")
    assert till.events("void")[0]["payload"]["target_id"] == topup["id"]


def test_topup_keypad_amount_is_held_to_the_limits(ui: Ui, till: Till):
    till.account("ana")
    open_account(ui, "ana")
    ui.tap("account-topup")

    ui.keys("50")  # € 0.50: below € 1
    ui.see("topup-value", "€0.50")
    expect(ui.tid("topup-cash")).to_be_disabled()
    expect(ui.tid("topup-limits")).to_have_css("color", DANGER)
    ui.tap("key-0")  # € 5.00
    expect(ui.tid("topup-cash")).to_be_enabled()
    ui.tap("key-00")  # € 500.00: the top of the range
    ui.see("topup-value", "€500.00")
    expect(ui.tid("topup-bank")).to_be_enabled()
    ui.tap("key-0")  # € 5000.00
    expect(ui.tid("topup-cash")).to_be_disabled()
    expect(ui.tid("topup-bank")).to_be_disabled()
    ui.tap("key-back", "key-back", "key-back", "key-back", "key-1")  # € 5.01
    ui.see("topup-value", "€5.01")

    ui.tap("topup-cash", "dialog-ok")
    ui.on("result")
    assert till.events("topup")[0]["payload"]["amount_cents"] == 501


def test_topup_bank_writes_on_confirm_then_shows_the_qr_screen(ui: Ui, till: Till):
    ana = till.account("ana")
    open_account(ui, "ana")
    ui.tap("account-topup", "preset-2000", "topup-bank")
    ui.see("dialog-text", "Bank transfer of €20.00")
    assert till.events("topup") == []  # nothing before Confirm
    ui.tap("dialog-ok")

    ui.on("qr")
    (topup,) = till.events("topup")
    reference = bank_reference(12, topup["device_seq"])
    assert topup["payload"] == {"method": "bank", "amount_cents": 2000, "reference": reference}
    assert topup["amount"] == 2000
    ui.see("qr-amount", "€20.00")
    ui.see("qr-recipient", "Društvo Hackspace")
    ui.see("qr-iban", "SI56 0203 6025 3863 406")
    ui.see("qr-reference", reference)
    ui.shown("qr-undo")
    ui.shown("qr-done")

    # The UPN QR shows first; the switch to the EPC QR and back writes nothing.
    code = ui.tid("qr-code")
    expect(code).to_have_attribute("data-kind", "upn")
    expect(ui.tid("qr-show-upn")).to_have_class(re.compile("selected"))
    upn = ui.read_qr().split("\n")
    assert upn[0] == "UPNQR" and upn[5] == "ana" and upn[8] == "00000002000"
    assert upn[11:19] == ["OTHR", "Top-up ana", "", "SI56020360253863406", reference,
                          "Društvo Hackspace", "Glavna ulica 1", "1000 Ljubljana"]

    ui.tap("qr-show-epc")
    expect(code).to_have_attribute("data-kind", "epc")
    expect(ui.tid("qr-show-epc")).to_have_class(re.compile("selected"))
    assert ui.read_qr().split("\n") == [
        "BCD", "002", "1", "SCT", "", "Društvo Hackspace", "SI56020360253863406", "EUR20.00",
        "OTHR", "", f"{reference} Top-up ana",
    ]
    ui.see("qr-reference", reference)  # the texts stand beside either code

    ui.tap("qr-show-upn")
    expect(code).to_have_attribute("data-kind", "upn")
    assert len(till.events()) == 2  # account_created and the one topup
    assert till.balance(ana["account_id"]) == 2000


@pytest.mark.parametrize("kind", ["upn", "epc"])
def test_qr_code_is_black_on_white_at_4_px_per_module_or_more_inside_the_screen(ui: Ui, till: Till, kind):
    till.account("ana")
    open_account(ui, "ana")
    ui.tap("account-topup", "preset-500", "topup-bank", "dialog-ok", f"qr-show-{kind}")
    expect(ui.tid("qr-code")).to_have_attribute("data-kind", kind)

    drawn = ui.tid("qr-code").locator("svg").evaluate(
        """(svg) => {
          const box = svg.getBoundingClientRect()
          return {
            modules: svg.viewBox.baseVal.width,
            left: box.left, top: box.top, right: box.right, bottom: box.bottom, width: box.width,
            around: getComputedStyle(svg.parentElement).backgroundColor,
          }
        }"""
    )
    px_per_module = drawn["width"] / drawn["modules"]
    assert px_per_module >= 4 and px_per_module == int(px_per_module)
    if kind == "upn":
        assert drawn["modules"] == 77 + 2 * 4  # version 15 and a quiet zone of 4 modules
    assert drawn["left"] >= 0 and drawn["top"] >= 0 and drawn["right"] <= 800 and drawn["bottom"] <= 480
    assert drawn["around"] == "rgb(255, 255, 255)"


def test_undo_on_qr_voids_the_bank_topup(ui: Ui, till: Till):
    ana = till.account("ana")
    open_account(ui, "ana")
    ui.tap("account-topup", "preset-2000", "topup-bank", "dialog-ok")
    ui.on("qr")

    ui.tap("qr-undo")

    ui.on("result")
    ui.see("result-title", "Undone")
    ui.see("result-balance", "€0.00")
    (topup,) = till.events("topup")
    assert till.events("void")[0]["payload"]["target_id"] == topup["id"]
    assert till.balance(ana["account_id"]) == 0


@pytest.mark.till(bank=None)
def test_bank_transfer_is_hidden_when_the_snapshot_has_no_bank(ui: Ui, till: Till):
    till.account("ana")
    open_account(ui, "ana")
    ui.tap("account-topup")
    ui.on("topup")
    ui.shown("topup-cash")
    ui.gone("topup-bank")


# --- New account --------------------------------------------------------------------------------


def test_new_account_without_a_pin(ui: Ui, till: Till):
    ui.tap("account")
    ui.on("picker")
    ui.tap("picker-search")
    ui.type("mi")
    ui.tap("picker-new")

    ui.on("new-account")
    ui.see("name-field", "mi")  # carried over from the search
    expect(ui.tid("name-ok")).to_be_enabled()
    ui.type("ha")
    ui.tap("name-ok")
    ui.on("pin")
    ui.see("pin-title", "PIN for miha (optional)")
    ui.see_part("pin-note", BANK_CARD_WARNING)
    ui.tap("pin-skip")

    ui.on("account")  # the flow goes on: the Account button was the start
    ui.see("account-name", "miha")
    ui.see("account-balance", "€0.00")
    ui.see("notice-text", "Account miha created")
    (created,) = till.events()
    assert (created["type"], created["payload"], created["amount"]) == ("account_created", {"name": "miha"}, 0)
    assert not till.has_pin(created["account_id"])


def test_new_account_with_a_pin_entered_twice(ui: Ui, till: Till):
    ui.tap("account", "picker-new")
    ui.on("new-account")
    expect(ui.tid("name-ok")).to_be_disabled()
    ui.type("žiga.č_1-š")
    ui.see("name-field", "žiga.č_1-š")
    ui.tap("name-ok")

    expect(ui.tid("screen-pin")).to_have_attribute("data-step", "new")
    ui.pin("4821")
    expect(ui.tid("screen-pin")).to_have_attribute("data-step", "repeat")
    ui.see("pin-title", "Repeat the PIN")
    ui.see_part("pin-note", BANK_CARD_WARNING)
    ui.pin("4822")  # a typo: start over
    expect(ui.tid("screen-pin")).to_have_attribute("data-step", "new")
    ui.see("pin-message", "The two PINs differ. Try again.")
    assert till.events() == []
    ui.pin("4821")
    ui.pin("4821")

    ui.on("account")
    ui.see("account-name", "žiga.č_1-š")
    created, pin_set = till.events()  # written together
    assert (created["type"], pin_set["type"]) == ("account_created", "pin_set")
    assert created["account_id"] == pin_set["account_id"]
    assert pin_set["payload"]["pin_hash"].startswith("$argon2id$")
    assert "argon2" not in ui.page.content() and "argon2" not in str(ui.messages)

    # The PIN is asked from now on, and it is the one typed.
    ui.tap("account-done", "account", "pick-žiga.č_1-š")
    ui.on("pin")
    ui.pin("4822")
    ui.see("pin-message", "Wrong PIN")
    ui.pin("4821")
    ui.on("account")


def test_new_account_refuses_a_known_username_a_barcode_and_a_bad_format(ui: Ui, till: Till):
    till.account("ana")
    ui.tap("account", "picker-new")
    ui.on("new-account")
    ui.see_part("name-hint", "2 to 24 characters")

    ui.type("a")  # too short
    expect(ui.tid("name-ok")).to_be_disabled()
    ui.type("n a")  # a space is not in the format of spec 2.3
    ui.see("name-field", "an a")
    expect(ui.tid("name-ok")).to_be_disabled()
    ui.tap("kb-back", "kb-back", "kb-a")

    ui.tap("name-ok")  # "ana" is taken
    ui.see("name-error", "That username is taken")
    ui.on("new-account")

    ui.type(".banana")  # "ana.banana" is a barcode of the chocolate bar
    ui.gone("name-error")
    ui.tap("name-ok", "pin-skip")
    ui.on("new-account")
    ui.see("name-error", "That username is a product barcode")
    ui.see("name-field", "ana.banana")

    ui.type("abcdefghijklmnopqrstuvwxyz")  # no more than 24 characters go in
    ui.see("name-field", "ana.bananaabcdefghijklmn")
    assert [event["type"] for event in till.events()] == ["account_created"]  # only ana


def test_new_account_cancel_returns_to_the_picker(ui: Ui, till: Till):
    ui.tap("tile-cola-05", "pay", "picker-new")
    ui.on("new-account")
    ui.type("miha")
    ui.tap("name-ok")
    ui.on("pin")
    ui.tap("pin-cancel")  # back to the name, which is kept
    ui.on("new-account")
    ui.see("name-field", "miha")
    ui.tap("name-cancel")
    ui.on("picker")
    ui.see("picker-title", "Who is paying?")
    assert till.events() == []


def test_new_account_from_pay_pays_the_cart_at_once(ui: Ui, till: Till):
    ui.tap("tile-cola-05", "pay", "picker-new")
    ui.type("miha")
    ui.tap("name-ok", "pin-skip")

    ui.on("result")
    ui.see("result-title", "Paid by miha")
    ui.see("result-balance", "-€2.50")
    assert [event["type"] for event in till.events()] == ["account_created", "sale"]


# --- Manage ---------------------------------------------------------------------------------


def test_manage_renames_the_account(ui: Ui, till: Till):
    ana = till.account("ana")
    till.account("anja")
    open_account(ui, "ana")
    ui.tap("account-manage")
    ui.on("manage")
    ui.see_part("manage-warning", BANK_CARD_WARNING)
    ui.tap("manage-rename")

    ui.on("rename")
    ui.see("name-field", "ana")  # starts from the current name
    ui.tap("kb-back", "kb-j", "kb-a")
    ui.tap("name-ok")
    ui.see("name-error", "That username is taken")
    ui.tap("kb-1")
    ui.tap("name-ok")

    ui.on("account")
    ui.see("account-name", "anja1")
    ui.see("notice-text", "Account renamed")
    (updated,) = till.events("account_updated")
    assert (updated["account_id"], updated["payload"]) == (ana["account_id"], {"name": "anja1"})

    ui.tap("account-done", "account")
    ui.shown("pick-anja1")
    ui.gone("pick-ana")


def test_manage_sets_a_pin_entered_twice(ui: Ui, till: Till):
    ana = till.account("ana")
    open_account(ui, "ana")
    ui.tap("account-manage")
    ui.shown("manage-set-pin")
    ui.gone("manage-change-pin")
    ui.gone("manage-remove-pin")

    ui.tap("manage-set-pin")
    expect(ui.tid("screen-pin")).to_have_attribute("data-step", "new")
    ui.see_part("pin-note", BANK_CARD_WARNING)
    ui.pin("123456789012")  # up to 12 digits
    expect(ui.tid("screen-pin")).to_have_attribute("data-step", "repeat")
    ui.pin("123456789012")

    ui.on("account")
    ui.see("notice-text", "PIN saved")
    assert till.has_pin(ana["account_id"])
    ui.tap("account-done", "account", "pick-ana")
    ui.on("pin")
    ui.pin("123456789012")
    ui.on("account")


def test_manage_changes_a_pin_after_asking_for_the_current_one(ui: Ui, till: Till):
    till.account("ana", pin="4821")
    open_account(ui, "ana", "4821")
    ui.tap("account-manage")
    ui.gone("manage-set-pin")

    ui.tap("manage-change-pin")
    expect(ui.tid("screen-pin")).to_have_attribute("data-step", "current")  # even inside the open account
    ui.see("pin-title", "Current PIN")
    ui.pin("0000")
    ui.see("pin-message", "Wrong PIN")
    expect(ui.tid("screen-pin")).to_have_attribute("data-step", "current")
    ui.pin("4821")
    expect(ui.tid("screen-pin")).to_have_attribute("data-step", "new")
    ui.pin("9753")
    expect(ui.tid("screen-pin")).to_have_attribute("data-step", "repeat")
    ui.pin("9753")

    ui.on("account")
    ui.see("notice-text", "PIN saved")
    assert len(till.events("pin_set")) == 2
    ui.tap("account-done", "account", "pick-ana")
    ui.pin("4821")  # the old PIN is gone
    ui.see("pin-message", "Wrong PIN")
    ui.pin("9753")
    ui.on("account")


def test_manage_removes_a_pin_after_asking_for_the_current_one(ui: Ui, till: Till):
    ana = till.account("ana", pin="4821")
    open_account(ui, "ana", "4821")
    ui.tap("account-manage", "manage-remove-pin")
    expect(ui.tid("screen-pin")).to_have_attribute("data-step", "current")
    ui.pin("1111")
    ui.see("pin-message", "Wrong PIN")
    assert till.has_pin(ana["account_id"])
    ui.pin("4821")

    ui.on("account")
    ui.see("notice-text", "PIN removed")
    assert not till.has_pin(ana["account_id"])
    assert till.events("pin_set")[-1]["payload"] == {"pin_hash": None}
    ui.tap("account-done", "account", "pick-ana")
    ui.on("account")  # opens straight away now


# --- Diagnostics, set-up, restart ----------------------------------------------------------------


def test_five_presses_on_the_clock_open_diagnostics(ui: Ui, till: Till):
    ui.press_clock(4)
    ui.on("home")
    ui.advance(3)  # a pause: the four presses no longer count
    ui.press_clock(4)
    ui.on("home")

    ui.press_clock(1)

    ui.on("diagnostics")
    ui.see("diag-device", "till-ui / 12")
    ui.see("diag-location", "Kitchen (kitchen)")
    ui.see("diag-version", "0.1.0")
    ui.see("diag-online", "offline")
    ui.see("diag-pending", "0")
    ui.see("diag-cursor", "0")
    ui.see("diag-last_sync", "–")
    ui.see("diag-last_error", "–")
    ui.see("diag-scanner", "connected")
    ui.see("diag-card", "connected")
    ui.see("diag-clock_diff", "0.5 s")
    ui.tap("diag-back")
    ui.on("home")


def test_diagnostics_follows_the_sync_status_and_warns_about_the_clock(ui: Ui, till: Till):
    cash_sale(ui)
    ui.advance(5)
    ui.press_clock()
    ui.on("diagnostics")
    ui.see("diag-pending", "1")

    syncstore.record_sync_result(till.db, timestamp(till.clock()), "push refused: seq_reused")
    till.sync.clock_diff_seconds = 181.0
    till.publish_status()
    ui.see("diag-last_error", "push refused: seq_reused")
    ui.see_part("diag-clock_diff", "181.0 s. Check this till's clock!")
    expect(ui.tid("diag-clock_diff")).to_have_css("color", DANGER)

    till.set_online(True)
    ui.see("diag-online", "online")
    ui.see("diag-last_sync", re.compile(r"^\d\d:\d\d$"))
    ui.see("diag-last_error", "–")

    before = till.sync.cycles_requested
    ui.tap("diag-sync")
    ui.wait_until(lambda: till.sync.cycles_requested == before + 1)


def test_diagnostics_test_readers_lists_scans_instead_of_acting_on_them(ui: Ui, till: Till):
    till.account("ana")
    ui.press_clock()
    ui.tap("diag-test-readers")

    ui.scan(COLA["barcode"])
    ui.card("ana")
    ui.card("stranger")

    expect(ui.tid("diag-scan")).to_have_text([
        f"Scanner: {COLA['barcode']} (product)", "Card: ana (username)", "Card: stranger (unknown)",
    ])
    ui.on("diagnostics")
    ui.tap("diag-back")
    ui.on("home")
    assert ui.cart() == {}


@pytest.mark.till(ready=False)
@pytest.mark.screen("setup")
def test_setting_up_shows_until_the_first_sync_has_finished(ui: Ui, till: Till):
    expect(ui.tid("screen-setup")).to_contain_text("Setting up")
    syncstore.record_sync_result(till.db, timestamp(till.clock()), "server unreachable")
    till.publish_status()
    ui.see("setup-error", "server unreachable")
    ui.scan(COLA["barcode"])  # nothing to sell yet
    ui.on("setup")

    syncstore.store_device_info(till.db, 12, "kitchen", "Kitchen")
    syncstore.replace_snapshot(till.db, SNAPSHOT)
    syncstore.complete_setup(till.db, last_device_seq=0)
    till.publish_status()

    ui.on("home")
    ui.see("status-location", "Kitchen")
    ui.shown("tile-cola-05")
    ui.tap("tile-cola-05")
    assert ui.cart() == {"cola-05": 1}


def test_backend_restart_reconnects_on_its_own(ui: Ui, till: Till):
    till.account("ana", balance_cents=1000)
    ui.scan(COLA["barcode"])

    till.stop()
    expect(ui.tid("status-dot")).to_have_attribute("data-state", "disconnected")
    till.start()
    ui.advance(2)  # the page retries every second

    expect(ui.tid("status-dot")).to_have_attribute("data-state", "offline")
    ui.on("home")
    ui.card("ana")  # the readers and the ledger are back
    ui.on("result")
    ui.see("result-balance", "€7.50")


def test_pin_lock_survives_a_backend_restart(ui: Ui, till: Till):
    till.account("ana", pin="4821")
    ui.card("ana")
    for _ in range(5):
        ui.pin("0000")
    ui.see_part("pin-message", "Locked for 1:00")
    ui.tap("pin-cancel")

    till.stop()
    till.start()
    ui.advance(2)
    expect(ui.tid("status-dot")).to_have_attribute("data-state", "offline")

    ui.card("ana")
    ui.on("pin")
    ui.see("pin-message", re.compile(r"Locked for (1:00|0:5\d)"))


# --- catalogue changes and double taps -----------------------------------------------------------


def test_price_change_from_the_server_shows_on_the_tiles_and_in_the_cart(ui: Ui, till: Till):
    ui.scan(COLA["barcode"])
    ui.tap("tile-bar")
    ui.see("cart-total", "€3.70")

    products = [
        product | ({"price_cents": 300} if product["id"] == "cola-05" else {})
        for product in SNAPSHOT["products"]
        if product["id"] != "bar"  # and the chocolate bar is no longer sold
    ]
    syncstore.replace_snapshot(till.db, SNAPSHOT | {"version": 8, "products": products})
    till.publish_status()

    expect(ui.tid("tile-cola-05")).to_contain_text("€3.00")
    ui.gone("tile-bar")
    ui.see("notice-text", "Prices have changed. Check the cart.")
    assert ui.cart() == {"cola-05": 1}
    ui.see("cart-total", "€3.00")

    ui.tap("cash")
    ui.see("dialog-text", "Put €3.00 in the cash box")
    ui.tap("dialog-ok")
    ui.on("result")
    (sale,) = till.events("sale")
    assert sale["payload"]["items"][0]["unit_price_cents"] == 300


def sold_and_shown(ui: Ui) -> None:
    """Wait for the Result of a sale, or for Home after it when the second tap has closed Result."""
    ui.wait_until(lambda: ui.till.events("sale"))
    expect(ui.page.locator("[data-testid=screen-result], [data-testid=cart-empty]")).to_be_visible()


def test_double_tap_on_pay_writes_one_sale(ui: Ui, till: Till):
    till.account("ana", balance_cents=1000)
    ui.card("ana")
    ui.on("account")
    ui.scan(COLA["barcode"])
    ui.see("paying-as", "Paying as ana")

    ui.tid("pay").dblclick()

    sold_and_shown(ui)
    ui.advance(5)
    ui.on("home")
    assert len(till.events("sale")) == 1
    assert ui.cart() == {}


def test_double_tap_on_done_in_the_cash_dialog_writes_one_sale(ui: Ui, till: Till):
    ui.tap("tile-cola-05", "cash")

    ui.tid("dialog-ok").dblclick()

    sold_and_shown(ui)
    ui.advance(5)
    ui.on("home")
    assert len(till.events("sale")) == 1
    assert ui.cart() == {}
