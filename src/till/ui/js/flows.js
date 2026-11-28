/** What the inputs of spec 5.2 do: sessions, paying, opening an account, scans. */

import * as api from './api.js'
import { activity, onActivity } from './activity.js'
import { afterAct } from './actions.js'
import { cart } from './cart.js'
import { loadCatalogue } from './catalogue.js'
import { dialogOpen } from './dialog.js'
import { wake } from './dim.js'
import { money, t } from './i18n.js'
import { notice } from './notice.js'
import { currentScreen } from './router.js'
import { showAccount } from './screens/account.js'
import { addToCart, showHome } from './screens/home.js'
import { showNewAccount } from './screens/newaccount.js'
import { showPin } from './screens/pin.js'
import { showResult } from './screens/result.js'
import { tone } from './sound.js'
import { app, productById } from './state.js'

// --- sessions ---------------------------------------------------------------------

/** Take the answer of /api/auth or of account creation as the attached account. */
export function openSession({ account, token }) {
  app.session = { account, token }
}

/** Let go of the attached account, in the backend too: its token is dead from here on. */
export function endSession() {
  if (app.session) api.del('/api/auth', app.session.token).catch(() => {}) // else it dies idle
  app.session = null
}

// Touches on tiles, the cart and keypads make no request of their own. Each one tells the
// backend, so its 30 idle seconds and the UI's count from the same last touch.
onActivity(() => {
  if (app.session) api.get('/api/auth', app.session.token).catch(() => {}) // a dead token shows on its next use
})

/** The name to show for an account; a missing account (spec 2.4) has none. */
export function nameOf(account) {
  return account.name ?? t('account.unknown')
}

/** Turn a refused PIN into what the PIN screen shows; anything else is thrown on. */
export function pinRefusal(error) {
  if (error.code === 'wrong_pin') return { error: t('pin.wrong') }
  if (error.code === 'locked') return { lockedSeconds: error.body.retry_after_seconds }
  throw error
}

/** Run `action(token)` with a session for `account`, letting the owner in first when needed:
    at once without a PIN, else through the PIN screen. A token the backend no longer
    knows (it restarted) is replaced the same way. */
export async function withSession(account, action) {
  if (app.session?.account.account_id === account.account_id) {
    try {
      return await action(app.session.token)
    } catch (error) {
      if (error.code !== 'session_required') throw error
    }
  }
  endSession() // also: a username for another account replaces the attached one
  // `ticket` is what a member card earned (spec 4.4): it opens the account once without the PIN.
  const auth = (pin) => api.post('/api/auth', { account_id: account.account_id, pin, card_ticket: account.ticket })
  try {
    openSession(await auth())
  } catch (error) {
    if (error.code !== 'pin_required' && error.code !== 'locked') throw error
    showPin({
      step: 'check',
      title: t('pin.for', { name: nameOf(account) }),
      lockedSeconds: error.body.retry_after_seconds ?? 0,
      onCancel: showHome,
      onSubmit: async (pin) => {
        try {
          openSession(await auth(pin))
        } catch (refused) {
          return pinRefusal(refused)
        }
        await action(app.session.token)
      },
    })
    return
  }
  return action(app.session.token)
}

// --- paying -------------------------------------------------------------------------

/** Pay the cart from `account`'s balance: PIN if it has one, then the sale and Result. */
export function payAs(account) {
  return withSession(account, (token) => sell('balance', account, token))
}

/** Write the cart as a sale. `account` is null for cash. */
export async function sell(payment, account, token) {
  let written
  try {
    written = await api.post('/api/sales', {
      payment,
      account_id: account?.account_id ?? null,
      items: cart.items(),
      total_cents: cart.total(),
    }, token)
  } catch (error) {
    if (error.code !== 'total_mismatch' && error.code !== 'unknown_product') throw error
    await loadCatalogue() // a price changed under the cart: show the new total, write nothing
    showHome()
    notice(t('cart.updated'), { error: true })
    return
  }
  cart.clear()
  tone('ok')
  const { event, balance_cents } = written
  showResult({
    title: t(payment === 'cash' ? 'result.cash_sale' : 'result.paid', { name: account && nameOf(account) }),
    amount: money(event.payload.total_cents),
    detail: describeItems(event.payload.items),
    balance_cents,
    undo: () => undo(event, account),
  })
}

export function describeItems(items) {
  return items.map((item) => (item.qty > 1 ? `${item.qty} × ${item.name}` : item.name)).join(', ')
}

/** Void `event` and show that as the Result. An account's event needs its session. */
export async function undo(event, account) {
  const write = async (token) => {
    const { balance_cents } = await api.post('/api/voids', { target_id: event.id }, token)
    tone('ok')
    showResult({ title: t('result.undone'), balance_cents })
  }
  if (account) await withSession(account, write)
  else await write()
}

/** Open the Account screen for `account`: PIN first if it has one. */
export function openAccount(account) {
  return withSession(account, showAccount)
}

// --- scans ---------------------------------------------------------------------------

/** A `barcode`, `username`, `unknown` or `card_unknown` message from the backend (spec 5.2). */
export async function handleScan(message) {
  activity()
  wake()
  const screen = currentScreen()
  if (!screen) return // still starting
  if (screen.onScan) return screen.onScan(message)
  const ignored = () => dialogOpen() || !currentScreen().scans
  if (ignored()) return
  await afterAct(async () => {
    if (ignored()) return
    if (currentScreen().name === 'result') {
      endSession() // Result closes on any scan, and the sale has ended the session
      showHome()
    }
    await scanned[message.type](message)
  })
}

const scanned = {
  async barcode({ code, product_id }) {
    const product = productById(product_id)
    if (!product) return unknownItem(code) // in the catalogue, but not sold here
    tone('ok')
    addToCart(product)
  },

  async username({ account_id, name, has_pin, ticket }) {
    tone('ok')
    const account = { account_id, name, has_pin, ticket }
    if (cart.isEmpty()) await openAccount(account)
    else await payAs(account)
  },

  /** A card on the PC/SC reader that is not a member card, or whose account this till does not know. */
  async card_unknown() {
    tone('error')
    notice(t('card.unknown'), { error: true })
  },

  async unknown({ text, source }) {
    if (source === 'scanner') return unknownItem(text)
    const name = text.trim().toLowerCase()
    notice(t('scan.no_account', { name }), {
      error: true,
      action: { label: t('picker.new'), run: () => showNewAccount({ name, onCreated: created, onCancel: showHome }) },
    })
  },
}

function unknownItem(text) {
  notice(t('scan.unknown', { text }), { error: true })
}

/** After New account from a card: the cart is kept, so pay from Home; without one, show the account. */
async function created(account) {
  if (cart.isEmpty()) await openAccount(account)
  else showHome()
}
