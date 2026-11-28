"""Acceptance 22: with the card backend set to `none`, every flow still works through the picker."""

import pytest

pytest.importorskip("playwright.sync_api", reason="needs the `ui` dependency group")

from ui.support import COLA, MATE, Till, Ui

pytestmark = pytest.mark.till(card="none")


def test_diagnostics_reports_the_card_reader_as_switched_off(ui: Ui, till: Till):
    ui.press_clock()
    ui.on("diagnostics")
    ui.see("diag-card", "switched off")
    ui.see("diag-scanner", "connected")


def test_pay_through_the_picker_with_and_without_a_pin(ui: Ui, till: Till):
    ana = till.account("ana", pin="4821", balance_cents=1000)
    bob = till.account("bob")

    ui.scan(COLA["barcode"])
    ui.tap("pay", "pick-ana")
    ui.on("pin")
    ui.pin("4821")
    ui.on("result")
    ui.see("result-title", "Paid by ana")
    ui.see("result-balance", "€7.50")
    ui.advance(5)

    ui.tap("tile-mate-05", "pay", "pick-bob")
    ui.on("result")
    ui.see("result-title", "Paid by bob")
    assert [sale["account_id"] for sale in till.events("sale")] == [ana["account_id"], bob["account_id"]]


def test_account_topup_history_void_and_manage_through_the_picker(ui: Ui, till: Till):
    ana = till.account("ana", pin="4821")
    ui.tap("account", "pick-ana")
    ui.pin("4821")
    ui.on("account")

    ui.tap("account-topup", "preset-1000", "topup-cash", "dialog-ok")
    ui.on("result")
    ui.see("result-balance", "€10.00")
    ui.advance(5)

    ui.tap("account", "pick-ana")
    ui.pin("4821")
    ui.tap("account-topup", "preset-2000", "topup-bank", "dialog-ok")
    ui.on("qr")
    ui.tap("qr-done")
    assert till.balance(ana["account_id"]) == 3000

    ui.tap("account", "pick-ana")
    ui.pin("4821")
    ui.tap("account-history")
    cash_topup = till.events("topup")[0]
    ui.tap(f"void-{cash_topup['id']}", "dialog-ok")
    ui.gone(f"void-{cash_topup['id']}")
    ui.tap("history-back")
    ui.see("account-balance", "€20.00")

    ui.tap("account-manage", "manage-rename", "kb-1", "name-ok")
    ui.on("account")
    ui.see("account-name", "ana1")
    ui.tap("account-manage", "manage-remove-pin")
    ui.pin("4821")
    ui.on("account")
    assert not till.has_pin(ana["account_id"])


def test_new_account_through_the_picker_then_pay_as_it(ui: Ui, till: Till):
    ui.scan(MATE["barcode"])
    ui.tap("pay", "picker-new")
    ui.type("miha")
    ui.tap("name-ok")
    ui.pin("4821")
    ui.pin("4821")

    ui.on("result")
    ui.see("result-title", "Paid by miha")
    ui.see("result-balance", "-€3.00")
    assert [event["type"] for event in till.events()] == ["account_created", "pin_set", "sale"]


def test_cash_sale_undo_and_recent_need_no_card(ui: Ui, till: Till):
    ui.scan(COLA["barcode"])
    ui.tap("cash", "dialog-ok")
    ui.on("result")
    ui.advance(5)
    (sale,) = till.events("sale")
    ui.tap("recent", f"void-{sale['id']}", "dialog-ok")
    ui.gone(f"void-{sale['id']}")
    assert till.events("void")[0]["payload"]["target_id"] == sale["id"]


def test_username_scanned_as_a_barcode_still_pays(ui: Ui, till: Till):
    """The scanner is still there, and a printed username code works on it (spec 4.3)."""
    ana = till.account("ana")
    ui.scan(COLA["barcode"])
    ui.scan("ana")
    ui.on("result")
    assert till.events("sale")[0]["account_id"] == ana["account_id"]
