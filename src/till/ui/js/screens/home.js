/** Home: product tiles by category, the cart, and Pay, Cash, Account, Custom amount, Recent. */

import { act } from '../actions.js'
import { cart } from '../cart.js'
import { confirm } from '../dialog.js'
import { button, flash, h, screenRoot } from '../dom.js'
import { endSession, nameOf, openAccount, payAs, sell } from '../flows.js'
import { money, t } from '../i18n.js'
import { currentScreen, refresh, show } from '../router.js'
import { app, seconds } from '../state.js'
import { showCustomAmount } from './custom.js'
import { showPicker } from './picker.js'
import { showRecent } from './recent.js'

export function showHome() {
  const tiles = h('div', { class: 'tiles scroll', testid: 'tiles' })
  const payingAs = h('p', { class: 'paying-as ellipsis', testid: 'paying-as' })
  const lines = h('div', { class: 'cart-lines scroll', testid: 'cart' })
  const total = h('span', { testid: 'cart-total' })
  const cash = button('cash', t('home.cash'), act(payCash), 'cash')
  const pay = button('pay', t('home.pay'), act(payFromBalance), 'primary')
  const el = screenRoot('home', '',
    h('div', { class: 'catalogue' },
      tiles,
      h('div', { class: 'actions' },
        button('account', t('home.account'), act(account)),
        button('custom-amount', t('home.custom'), showCustomAmount),
        button('recent', t('home.recent'), act(showRecent)),
      ),
    ),
    h('div', { class: 'cart-panel' },
      payingAs,
      lines,
      h('div', { class: 'cart-total' }, h('span', {}, t('home.total')), total),
      h('div', { class: 'cart-buttons' }, cash, pay),
    ),
  )

  let shownProducts = null
  function update() {
    if (shownProducts !== app.products) {
      shownProducts = app.products
      tiles.replaceChildren(...categories(app.products))
    }
    payingAs.hidden = !app.session
    if (app.session) payingAs.textContent = t('home.paying_as', { name: nameOf(app.session.account) })
    lines.replaceChildren(
      ...(cart.isEmpty() ? [h('p', { class: 'cart-empty', testid: 'cart-empty' }, t('home.empty'))] : cart.lines.map(cartLine)),
    )
    total.textContent = money(cart.total())
    cash.disabled = pay.disabled = cart.isEmpty()
  }

  show({
    name: 'home',
    el,
    scans: true,
    update,
    // The attached account lets go after 30 idle seconds; the cart has its own, longer timeout.
    idleSeconds: seconds('session_idle_seconds'),
    onIdle: () => {
      endSession()
      update()
    },
  })
  update()
}

/** Put a product into the cart from a tile or a scan, go Home and flash its line. */
export function addToCart(product) {
  flashLine(cart.addProduct(product))
}

/** Show the cart on Home with one line flashing, scrolled into view. */
export function flashLine(key) {
  if (currentScreen().name === 'home') refresh()
  else showHome()
  const line = document.querySelector(`[data-testid="cart-line-${CSS.escape(key)}"]`)
  line.scrollIntoView({ block: 'nearest' })
  flash(line)
}

function categories(products) {
  const groups = Map.groupBy(products, (product) => product.category) // already in category, sort, name order
  return [...groups].flatMap(([category, group]) => [
    h('h2', {}, category),
    h('div', { class: 'tile-grid' }, group.map(tile)),
  ])
}

function tile(product) {
  return h('button', { type: 'button', class: 'tile', testid: `tile-${product.id}`, onclick: () => addToCart(product) },
    h('span', { class: 'tile-name' }, product.name),
    h('span', { class: 'tile-price' }, money(product.price_cents)),
  )
}

function cartLine(line) {
  const change = (delta) => () => {
    cart.change(line.key, delta)
    refresh()
  }
  const remove = () => {
    cart.remove(line.key)
    refresh()
  }
  return h('div', { class: 'cart-line', testid: `cart-line-${line.key}` },
    h('div', { class: 'line-top' },
      h('span', { class: 'line-name ellipsis', testid: `cart-name-${line.key}` }, line.name),
      h('span', { testid: `cart-amount-${line.key}` }, money(line.qty * line.unit_price_cents)),
    ),
    h('div', { class: 'line-buttons' },
      button(`cart-minus-${line.key}`, '−', change(-1)),
      h('span', { class: 'line-qty', testid: `cart-qty-${line.key}` }, String(line.qty)),
      button(`cart-plus-${line.key}`, '+', change(+1)),
      h('span', { class: 'spacer' }),
      button(`cart-remove-${line.key}`, '×', remove),
    ),
  )
}

/** Pay button: with an account attached it asks nothing more, else the picker comes first. */
async function payFromBalance() {
  if (app.session) await payAs(app.session.account)
  else showPicker({ title: t('picker.pay'), onPick: payAs })
}

/** Cash button: "Put € X in the cash box", and Done writes the cash sale. */
async function payCash() {
  const text = t('cash.put', { amount: money(cart.total()) })
  if (await confirm({ name: 'cash', text, ok: t('done') })) await sell('cash', null)
}

async function account() {
  if (app.session) await openAccount(app.session.account)
  else showPicker({ title: t('picker.account'), onPick: openAccount })
}
