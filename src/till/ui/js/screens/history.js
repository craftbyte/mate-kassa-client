/** History: the account's last 20 events, with Void on each sale and top-up. */

import * as api from '../api.js'
import { act } from '../actions.js'
import { confirm } from '../dialog.js'
import { button, h, screenRoot } from '../dom.js'
import { nameOf, openAccount, withSession } from '../flows.js'
import { t } from '../i18n.js'
import { show } from '../router.js'
import { tone } from '../sound.js'
import { app } from '../state.js'
import { sessionIdle } from './account.js'
import { eventList } from './events.js'

/** Fetch and show the history of the session's account. */
export function showHistory() {
  const account = app.session.account
  return withSession(account, async (token) => {
    const { events } = await api.get(`/api/accounts/${account.account_id}`, token)
    const el = screenRoot('history', '',
      h('header', {},
        h('h1', { class: 'ellipsis' }, t('history.title', { name: nameOf(account) })),
        button('history-back', t('back'), act(() => openAccount(account))),
      ),
      h('div', { class: 'scroll grow', testid: 'history-list' }, eventList(events, act(voidEvent), t('history.empty'))),
    )
    show({ name: 'history', el, ...sessionIdle() })
  })
}

/** Void asks once, unlike Undo on Result (spec 5.4). */
async function voidEvent(event) {
  if (!(await confirm({ name: 'void', text: t('void.confirm'), ok: t('void'), danger: true }))) return
  await withSession(app.session.account, async (token) => {
    await api.post('/api/voids', { target_id: event.id }, token)
    tone('ok')
    await showHistory()
  })
}
