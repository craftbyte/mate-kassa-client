/** Top-up: presets, a keypad for other amounts, then Cash or Bank transfer (spec 5.4). */

import * as api from '../api.js'
import { act } from '../actions.js'
import { confirm } from '../dialog.js'
import { button, h, screenRoot } from '../dom.js'
import { nameOf, openAccount, undo, withSession } from '../flows.js'
import { money, t } from '../i18n.js'
import { MONEY_KEYS, keypad, typedCents } from '../keys.js'
import { show } from '../router.js'
import { tone } from '../sound.js'
import { app } from '../state.js'
import { sessionIdle } from './account.js'
import { showQr } from './qr.js'
import { showResult } from './result.js'

export function showTopup() {
  const account = app.session.account
  const { topup_min_cents: min, topup_max_cents: max } = app.config.ui
  let cents = 0

  const amount = h('p', { class: 'amount', testid: 'topup-value' })
  const limits = h('p', { testid: 'topup-limits' }, t('topup.limits', { min: money(min), max: money(max) }))
  const cash = button('topup-cash', t('topup.cash'), act(() => topUp('cash')), 'cash')
  // Bank transfer is hidden when the snapshot's `bank` is null.
  const bank = app.config.bank_enabled && button('topup-bank', t('topup.bank'), act(() => topUp('bank')), 'primary')

  function set(value) {
    cents = value
    const inRange = cents >= min && cents <= max
    amount.textContent = money(cents)
    limits.className = cents > 0 && !inRange ? 'error-text' : 'muted'
    cash.disabled = !inRange
    if (bank) bank.disabled = !inRange
  }

  /** Cash asks before writing. Bank transfer writes on Confirm and then shows the QR code. */
  async function topUp(method) {
    const name = nameOf(account)
    const question = method === 'cash'
      ? { name: 'cash', text: t('cash.put', { amount: money(cents) }), detail: t('topup.for', { name }), ok: t('done') }
      : { name: 'bank', text: t('topup.bank_confirm', { amount: money(cents) }), detail: t('topup.for', { name }), ok: t('confirm') }
    if (!(await confirm(question))) return
    await withSession(account, async (token) => {
      const body = { account_id: account.account_id, method, amount_cents: cents }
      const { event, balance_cents, qr } = await api.post('/api/topups', body, token)
      tone('ok')
      if (qr) return showQr({ qr, event, account })
      showResult({
        title: t('result.topup', { name }),
        amount: money(event.payload.amount_cents),
        balance_cents,
        undo: () => undo(event, account),
      })
    })
  }

  const el = screenRoot('topup', 'split',
    h('div', { class: 'side' },
      h('h1', { class: 'ellipsis' }, t('topup.title', { name: nameOf(account) })),
      amount,
      limits,
      h('div', { class: 'presets' },
        app.config.topup_presets_cents.map((preset) => button(`preset-${preset}`, money(preset), () => set(preset))),
      ),
      h('footer', {}, button('topup-cancel', t('cancel'), act(() => openAccount(account))), cash, bank),
    ),
    keypad(MONEY_KEYS, (key) => set(typedCents(cents, key))),
  )
  show({ name: 'topup', el, ...sessionIdle() })
  set(0)
}
