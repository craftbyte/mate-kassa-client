/** An abandoned cart: after `cart_idle_seconds` idle a 10-second countdown on Home, then it is cleared. */

import { onActivity } from './activity.js'
import { cart } from './cart.js'
import { dialogOpen } from './dialog.js'
import { h } from './dom.js'
import { endSession } from './flows.js'
import { t } from './i18n.js'
import { currentScreen, refresh } from './router.js'
import { showHome } from './screens/home.js'
import { seconds } from './state.js'

const root = document.getElementById('countdown')
let timer

export function initCartIdle() {
  onActivity(arm) // any touch or scan also stops a running countdown
  arm()
}

function arm() {
  clearTimeout(timer)
  root.replaceChildren()
  timer = setTimeout(due, seconds('cart_idle_seconds') * 1000)
}

function due() {
  if (cart.isEmpty()) return // the next item arrives with a touch or a scan, which arms again
  const screen = currentScreen()
  // The picker and the other screens without a timeout of their own would keep the cart for
  // the next person. Screens with one, and dialogs, close by themselves: wait for that.
  if (screen.name !== 'home' && !screen.idleSeconds) showHome()
  if (currentScreen().name !== 'home' || dialogOpen()) {
    timer = setTimeout(due, 1000)
    return
  }
  countDown(seconds('cart_countdown_seconds'))
}

function countDown(left) {
  if (left <= 0) {
    root.replaceChildren()
    cart.clear()
    endSession()
    refresh()
    return
  }
  root.replaceChildren(
    h('div', { class: 'countdown', testid: 'cart-countdown' },
      h('p', {}, t('cart.clearing')),
      h('p', { class: 'seconds', testid: 'cart-countdown-seconds' }, String(left)),
      h('p', { class: 'muted' }, t('cart.keep')),
    ),
  )
  timer = setTimeout(() => countDown(left - 1), 1000)
}
