/** Result: what was just written and the new balance, with Undo. Closes after 5 seconds or
    on any touch, scan or card, and the session ends with it. */

import { act } from '../actions.js'
import { button, h, screenRoot } from '../dom.js'
import { endSession } from '../flows.js'
import { money, t } from '../i18n.js'
import { show } from '../router.js'
import { seconds } from '../state.js'
import { balanceClass } from './account.js'
import { showHome } from './home.js'

/** `balance_cents` is null for cash; `undo` is the handler behind the Undo button, if any. */
export function showResult({ title, amount = null, detail = null, balance_cents = null, undo = null }) {
  const close = () => {
    endSession()
    showHome()
  }
  const undoClicked = (event) => {
    event.stopPropagation() // not the "any touch" that closes
    act(undo)()
  }
  const el = screenRoot('result', '',
    h('h1', { testid: 'result-title' }, title),
    amount && h('p', { class: 'amount', testid: 'result-amount' }, amount),
    detail && h('p', { class: 'lines muted', testid: 'result-detail' }, detail),
    balance_cents !== null && h('p', {}, t('result.balance')),
    balance_cents !== null && h('p', { class: balanceClass(balance_cents), testid: 'result-balance' }, money(balance_cents)),
    undo && button('result-undo', t('undo'), undoClicked),
    h('div', { class: 'timer' }, h('span', { style: `animation-duration: ${seconds('result_seconds')}s` })),
  )
  el.addEventListener('click', close)
  show({ name: 'result', el, scans: true, idleSeconds: seconds('result_seconds'), onIdle: close })
}
