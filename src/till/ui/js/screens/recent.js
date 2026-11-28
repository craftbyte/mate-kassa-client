/** Recent: the last 20 cash sales made on this till, with Void. Needs no account. */

import * as api from '../api.js'
import { act } from '../actions.js'
import { confirm } from '../dialog.js'
import { button, h, screenRoot } from '../dom.js'
import { t } from '../i18n.js'
import { show } from '../router.js'
import { tone } from '../sound.js'
import { eventList } from './events.js'
import { showHome } from './home.js'

export async function showRecent() {
  const { events } = await api.get('/api/events/recent')
  const el = screenRoot('recent', '',
    h('header', {}, h('h1', {}, t('recent.title')), button('recent-back', t('back'), showHome)),
    h('div', { class: 'scroll grow', testid: 'recent-list' }, eventList(events, act(voidSale), t('recent.empty'))),
  )
  show({ name: 'recent', el })
}

async function voidSale(event) {
  if (!(await confirm({ name: 'void', text: t('void.confirm'), ok: t('void'), danger: true }))) return
  await api.post('/api/voids', { target_id: event.id })
  tone('ok')
  await showRecent()
}
