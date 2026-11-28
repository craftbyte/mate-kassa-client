"""Language and money (spec 5.4), and what can be measured of the touchscreen rules (spec 4.1)."""

import json
import re
from collections.abc import Iterator

import pytest

pytest.importorskip("playwright.sync_api", reason="needs the `ui` dependency group")

from playwright.sync_api import expect

from till.app import UI_DIR
from ui.support import BAR, COLA, MATE, Till, Ui

LONG_NAME = "abcdefghijklmnopqrstuvwx"  # 24 characters, the longest username


def strings(language: str) -> dict[str, str]:
    return json.loads((UI_DIR / "locales" / f"{language}.json").read_text(encoding="utf-8"))


# --- language and money ----------------------------------------------------------------------


@pytest.mark.till(language="sl")
def test_slovenian_strings_and_money(ui: Ui, till: Till):
    sl = strings("sl")
    till.account("ana")
    expect(ui.page.locator("html")).to_have_attribute("lang", "sl")
    ui.see("pay", "Plačaj")
    ui.see("cash", "Gotovina")
    ui.see("status-state", "brez povezave")
    expect(ui.tid("tile-cola-05")).to_contain_text("2,50 €")

    ui.scan(COLA["barcode"])
    ui.scan(COLA["barcode"])
    ui.see("cart-total", "5,00 €")
    ui.scan("4006381333931")
    ui.see("notice-text", "Neznan izdelek ali uporabniško ime: 4006381333931")
    ui.tap("cash")
    ui.see("dialog-text", "Daj 5,00 € v blagajno")
    ui.tap("dialog-cancel")

    ui.card("ana")
    ui.on("result")
    ui.see("result-title", sl["result.paid"].replace("{name}", "ana"))
    ui.see("result-balance", re.compile(r"^[-−]5,00\s€$"))  # a minus sign, as the locale writes it
    ui.advance(5)

    ui.tap("account", "pick-ana", "account-topup")
    ui.see("topup-limits", sl["topup.limits"].replace("{min}", "1,00 €").replace("{max}", "500,00 €"))
    ui.keys("1234567")
    ui.see("topup-value", "12.345,67 €")


@pytest.mark.till(language="en")
def test_english_strings_and_money(ui: Ui, till: Till):
    till.account("ana")
    expect(ui.page.locator("html")).to_have_attribute("lang", "en")
    ui.see("pay", "Pay")
    ui.see("cash", "Cash")
    ui.see("status-state", "offline")
    expect(ui.tid("tile-cola-05")).to_contain_text("€2.50")

    ui.scan(COLA["barcode"])
    ui.tap("cash")
    ui.see("dialog-text", "Put €2.50 in the cash box")
    ui.tap("dialog-cancel")
    ui.tap("account", "pick-ana", "account-topup")
    ui.keys("1234567")
    ui.see("topup-value", "€12,345.67")


def test_both_locale_files_hold_every_string_the_ui_asks_for():
    en, sl = strings("en"), strings("sl")
    assert sorted(en) == sorted(sl)
    assert all(text.strip() for text in [*en.values(), *sl.values()])
    for key in en:  # the same placeholders in both languages
        assert sorted(re.findall(r"\{\w+\}", en[key])) == sorted(re.findall(r"\{\w+\}", sl[key])), key

    asked = set()
    for script in (UI_DIR / "js").rglob("*.js"):
        asked.update(re.findall(r"""\bt\(\s*['"]([\w.]+)['"]""", script.read_text(encoding="utf-8")))
    assert len(asked) > 50
    assert asked - set(en) == set()


# --- spec 4.1, measured on every screen ---------------------------------------------------------

AUDIT = """(keys) => {
  const problems = []
  const width = innerWidth, height = innerHeight
  const inApp = (el) => !el.closest('#sim, #sim-toggle')  // the debug panel is not part of the till
  const visible = (el) => el.checkVisibility({ visibilityProperty: true }) && el.getBoundingClientRect().width > 0
  const label = (el) => el.dataset.testid ?? `${el.tagName.toLowerCase()}.${el.className}`
  const round = (number) => Math.round(number * 10) / 10

  // Touch targets are at least 64 px (at 800x480; they scale with larger panels), and on the screen.
  const target = 64 * Math.max(1, Math.min(width / 800, height / 480)) - 0.01
  for (const el of document.querySelectorAll('button, [data-testid=picker-search]')) {
    if (!inApp(el) || !visible(el)) continue
    const box = el.getBoundingClientRect()
    if (box.width < target || box.height < target) {
      problems.push(`touch target ${label(el)} is ${round(box.width)} x ${round(box.height)} px`)
    }
    const scrolls = el.closest('.scroll')
    if (!scrolls && (box.top < 0 || box.bottom > height + 0.01)) problems.push(`${label(el)} is cut off vertically`)
  }

  // Body text is at least 20 px, and no string shows as its raw locale key.
  const texts = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT)
  for (let node; (node = texts.nextNode()); ) {
    const el = node.parentElement
    const text = node.textContent.trim()
    if (!text || !inApp(el) || !visible(el) || el.closest('svg, script, style')) continue
    const size = parseFloat(getComputedStyle(el).fontSize)
    if (size < 19.99) problems.push(`text "${text.slice(0, 24)}" in ${label(el)} is ${round(size)} px`)
    if (keys.includes(text)) problems.push(`raw locale key "${text}" in ${label(el)}`)
  }

  // Nothing overflows sideways: not the page, not an element out of the screen, not a text out of its box.
  if (document.documentElement.scrollWidth > width) problems.push('the page is wider than the screen')
  for (const el of document.querySelectorAll('body *')) {
    if (!inApp(el) || !visible(el) || el.closest('svg')) continue
    const box = el.getBoundingClientRect()
    if (box.left < -0.01 || box.right > width + 0.01) problems.push(`${label(el)} reaches out of the screen`)
    const clips = getComputedStyle(el).textOverflow === 'ellipsis'  // cut on purpose, with an ellipsis
    if (el.clientWidth > 0 && el.scrollWidth > el.clientWidth + 1 && !clips) {
      problems.push(`the content of ${label(el)} is ${el.scrollWidth} px wide in a box of ${el.clientWidth} px`)
    }
  }

  // Text entry never relies on an OS keyboard.
  for (const el of document.querySelectorAll('input, textarea, select, [contenteditable]')) {
    if (inApp(el)) problems.push(`${label(el)} would summon the OS keyboard`)
  }
  return problems
}"""


def tour(ui: Ui, till: Till) -> Iterator[str]:
    """Walk through every screen and layer of the till; yields a label at each stop."""
    till.account(LONG_NAME, pin="4821", balance_cents=50000)
    for name in ("ana", "bob", "cene", "dana", "eva", "fran", "gal", "hana", "ivo", "jan", "klara", "lev"):
        till.account(name)
    yield "home, empty cart"
    ui.tap("custom-amount")
    ui.keys("999999")
    yield "custom amount"
    ui.tap("custom-add", "tile-cola-05", "tile-mate-05", "tile-bar", "cart-plus-bar")
    yield "home, full cart"
    ui.card("a.card.with.a.very.long.name.that.nobody.has.registered.here.yet")
    ui.shown("notice-action")
    yield "notice with a button"
    ui.touch("notice-text")
    ui.tap("cash")
    yield "cash dialog"
    ui.tap("dialog-cancel")
    ui.advance(60)
    ui.shown("cart-countdown")
    yield "cart countdown"
    ui.touch("cart-countdown")

    ui.tap("pay")
    ui.shown(f"pick-{LONG_NAME}")
    yield "picker"
    ui.tap("picker-search")
    ui.type("a")
    yield "picker with keyboard"
    ui.tap("picker-new")
    ui.type("bcdefghijklmnopqrstuvwž")
    yield "new account"
    ui.tap("name-ok")
    ui.on("pin")
    yield "new PIN"
    ui.tap("pin-cancel", "name-cancel", f"pick-{LONG_NAME}")
    ui.on("pin")
    ui.keys("123456789012")
    yield "PIN with 12 digits"
    ui.tap("key-ok")
    expect(ui.tid("pin-message")).not_to_be_empty()
    yield "PIN refused"
    ui.pin("4821")
    ui.on("result")
    yield "result of a sale"
    ui.tap("result-undo")
    ui.gone("result-undo")
    yield "result of an undo"
    ui.advance(5)

    ui.tap("tile-cola-05", "tile-mate-05", "tile-bar", "cash", "dialog-ok")
    ui.on("result")
    yield "result of a cash sale"
    ui.advance(5)
    ui.tap("recent")
    ui.on("recent")
    yield "recent"
    ui.page.locator("[data-testid^='void-']").first.click()
    yield "void dialog"
    ui.tap("dialog-ok")
    expect(ui.page.locator(".event.voided")).to_have_count(1)
    yield "recent with a voided sale"
    ui.tap("recent-back")

    ui.tap("account", f"pick-{LONG_NAME}")
    ui.pin("4821")
    ui.on("account")
    yield "account"
    ui.tap("account-history")
    ui.on("history")
    yield "history"
    ui.tap("history-back", "account-manage")
    yield "manage"
    ui.tap("manage-rename")
    yield "rename"
    ui.tap("name-cancel", "manage-back", "account-topup", "preset-5000")
    yield "top-up"
    ui.tap("topup-bank")
    yield "bank dialog"
    ui.tap("dialog-ok")
    ui.on("qr")
    yield "QR, UPN"
    ui.tap("qr-show-epc")
    yield "QR, EPC"
    ui.tap("qr-done")

    ui.press_clock()
    ui.on("diagnostics")
    yield "diagnostics"
    ui.tap("diag-test-readers")
    ui.scan(COLA["barcode"])
    yield "diagnostics, test readers"
    ui.tap("diag-back")
    ui.on("home")


@pytest.mark.parametrize(
    "size",
    [
        pytest.param((800, 480), id="en-800x480"),
        pytest.param((800, 480), id="sl-800x480", marks=pytest.mark.till(language="sl")),
        pytest.param((1280, 800), id="en-1280x800"),
        pytest.param((1280, 800), id="sl-1280x800", marks=pytest.mark.till(language="sl")),
    ],
)
def test_every_screen_has_64_px_touch_targets_20_px_text_and_no_sideways_overflow(ui: Ui, till: Till, size):
    ui.page.set_viewport_size({"width": size[0], "height": size[1]})
    keys = list(strings("en"))
    problems = []
    stops = []
    for stop in tour(ui, till):
        ui.settle()
        stops.append(stop)
        problems += [f"{stop}: {problem}" for problem in ui.page.evaluate(AUDIT, keys)]
    assert len(stops) == 28
    assert not problems, "\n".join(problems)


@pytest.mark.till(language="sl")
def test_text_is_set_in_the_bundled_font_not_one_of_the_os(ui: Ui, till: Till):
    # A till's OS font can be much wider than a laptop's: "Gotovina" did not fit its button on the Pi.
    ui.on("home")
    ui.page.evaluate("document.fonts.ready")
    loaded = ui.page.evaluate("[...document.fonts].filter((f) => f.status === 'loaded').map((f) => f.family)")
    assert loaded and all("Inter" in family for family in loaded)
    assert ui.page.evaluate("document.fonts.check('700 20px Inter', 'Gotovina čšž €')")


@pytest.mark.till(ready=False)
@pytest.mark.screen("setup")
def test_setting_up_screen_fits_too(ui: Ui, till: Till):
    assert ui.page.evaluate(AUDIT, list(strings("en"))) == []


def test_in_app_keyboard_has_letters_with_č_š_ž_digits_space_and_backspace(ui: Ui, till: Till):
    ui.tap("account", "picker-new")
    ui.on("new-account")
    for char in "abcdefghijklmnopqrstuvwxyzčšž0123456789":
        ui.shown(f"kb-{char}")
    ui.shown("kb-space")
    ui.shown("kb-back")

    ui.type("čšž 09")
    ui.see("name-field", "čšž 09")
    ui.tap("kb-back", "kb-back", "kb-back")
    ui.see("name-field", "čšž")
    # Typing goes into a plain element, so no OS keyboard can come up.
    assert ui.page.locator("#screen input, #screen textarea, #screen [contenteditable]").count() == 0


def test_no_text_selection_context_menu_pinch_zoom_or_hover_states(ui: Ui, till: Till):
    ui.tap("tile-cola-05")
    facts = ui.page.evaluate(
        """() => {
          const style = (el) => getComputedStyle(el)
          const rules = [...document.styleSheets].flatMap((sheet) => [...sheet.cssRules])
          const menu = new MouseEvent('contextmenu', { bubbles: true, cancelable: true })
          return {
            select: [...document.querySelectorAll('#screen *, #statusbar *')].filter((el) => style(el).userSelect !== 'none').length,
            menuPrevented: !document.querySelector('[data-testid=cart-total]').dispatchEvent(menu),
            viewport: document.querySelector('meta[name=viewport]').content,
            touchAction: style(document.documentElement).touchAction,
            hoverRules: rules.filter((rule) => rule.cssText.includes(':hover')).length,
          }
        }"""
    )
    assert facts["select"] == 0
    assert facts["menuPrevented"]
    assert "user-scalable=no" in facts["viewport"] and "maximum-scale=1" in facts["viewport"]
    assert "pinch-zoom" not in facts["touchAction"] and facts["touchAction"] != "auto"
    assert facts["hoverRules"] == 0


def test_scanned_products_keep_every_cart_line_reachable_at_800x480(ui: Ui, till: Till):
    """A long cart scrolls inside its panel; Pay and Cash stay where they are."""
    for product in (COLA, MATE, BAR):
        ui.scan(product["barcode"])
    for cents in ("100", "200", "300"):
        ui.tap("custom-amount")
        ui.keys(cents)
        ui.tap("custom-add")

    ui.shown("cart-line-custom-300")  # the newest line is scrolled into view
    expect(ui.tid("cart-line-custom-300")).to_be_in_viewport(ratio=0.95)
    expect(ui.tid("pay")).to_be_in_viewport(ratio=1)
    expect(ui.tid("cash")).to_be_in_viewport(ratio=1)
    ui.see("cart-total", "€12.70")
    ui.tid("cart-remove-cola-05").scroll_into_view_if_needed()
    ui.tap("cart-remove-cola-05")
    ui.see("cart-total", "€10.20")
