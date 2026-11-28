/** Account: username, balance, "as of" time, and Top up, History, Manage, Done. */

import * as api from '../api.js'
import { act } from '../actions.js'
import { button, h, screenRoot } from '../dom.js'
import { endSession, nameOf } from '../flows.js'
import { clockTime, money, t, when } from '../i18n.js'
import { show } from '../router.js'
import { app, seconds } from '../state.js'
import { showHistory } from './history.js'
import { showHome } from './home.js'
import { showManage } from './manage.js'
import { showTopup } from './topup.js'

/** Account screens close after 30 idle seconds, and the session ends with them. */
export function sessionIdle() {
  return {
    idleSeconds: seconds('session_idle_seconds'),
    onIdle: () => {
      endSession()
      showHome()
    },
  }
}

export function balanceClass(cents) {
  return cents < 0 ? 'balance negative' : 'balance'
}

/** Fetch the session's account and show it. Run through `withSession`. */
export async function showAccount(token) {
  const account = await api.get(`/api/accounts/${app.session.account.account_id}`, token)
  app.session.account = { account_id: account.account_id, name: account.name, has_pin: account.has_pin }
  const fetched = clockTime(new Date())
  const asOf = h('p', { testid: 'account-as-of' })

  function update() {
    // Online, the balance is current. Offline it is as old as the last sync (spec 5.4).
    const { online, last_sync_at } = app.status
    asOf.className = online ? 'muted' : 'error-text'
    asOf.textContent = online
      ? t('account.as_of', { time: fetched })
      : t('account.offline', { time: last_sync_at ? when(last_sync_at) : '–' })
  }

  const done = () => {
    endSession()
    showHome()
  }
  const el = screenRoot('account', '',
    h('div', { class: 'summary' },
      h('h1', { testid: 'account-name' }, nameOf(account)),
      h('p', { class: balanceClass(account.balance_cents), testid: 'account-balance' }, money(account.balance_cents)),
      asOf,
      !account.active && h('p', { class: 'muted', testid: 'account-inactive' }, t('account.inactive')),
    ),
    h('footer', {},
      button('account-topup', t('account.topup'), showTopup),
      button('account-history', t('account.history'), act(showHistory)),
      button('account-manage', t('account.manage'), showManage),
      button('account-done', t('done'), done, 'primary'),
    ),
  )
  show({ name: 'account', el, scans: true, update, ...sessionIdle() })
  update()
}
