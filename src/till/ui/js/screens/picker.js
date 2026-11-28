/** Account picker: the accounts used most recently on this till first, a search with the
    in-app keyboard, and New account. The backend leaves inactive accounts out. */

import * as api from '../api.js'
import { act } from '../actions.js'
import { button, h, screenRoot } from '../dom.js'
import { t } from '../i18n.js'
import { keyboard, typed } from '../keys.js'
import { show } from '../router.js'
import { showHome } from './home.js'
import { showNewAccount } from './newaccount.js'

/** `onPick(account)` continues the flow (pay, or open the account); it may be async. */
export function showPicker({ title, onPick }) {
  let query = ''
  let latest = 0
  const again = () => showPicker({ title, onPick })
  const field = h('div', { class: 'field', testid: 'picker-search', onclick: () => toggleKeyboard() })
  const list = h('div', { class: 'account-grid scroll grow', testid: 'picker-list' })
  const keys = keyboard((key) => {
    query = typed(query, key, 24)
    search()
  })
  keys.hidden = true
  const heading = h('h2', { testid: 'picker-title' }, title)
  const el = screenRoot('picker', '',
    h('header', {},
      field,
      button('picker-new', t('picker.new'), () => showNewAccount({ name: query.trim(), onCreated: onPick, onCancel: again })),
      button('picker-cancel', t('cancel'), showHome),
    ),
    heading,
    list,
    keys,
  )

  function toggleKeyboard() {
    keys.hidden = !keys.hidden
    heading.hidden = !keys.hidden // the keyboard needs the room on a small screen
    renderField()
  }

  function renderField() {
    field.classList.toggle('active', !keys.hidden)
    field.replaceChildren(query || h('span', { class: 'placeholder' }, keys.hidden ? t('picker.search') : ''))
  }

  async function search() {
    renderField()
    const request = ++latest
    const { accounts } = await api.get(`/api/accounts?q=${encodeURIComponent(query)}`)
    if (request !== latest) return // a newer search is on its way
    list.replaceChildren(
      ...accounts.map((account) =>
        h('button', { type: 'button', testid: `pick-${account.name}`, onclick: act(() => onPick(account)) },
          h('span', { class: 'ellipsis grow' }, account.name),
          account.has_pin && h('span', { class: 'badge' }, 'PIN'),
        ),
      ),
    )
    if (!accounts.length) list.append(h('p', { class: 'muted', testid: 'picker-empty' }, t('picker.none')))
  }

  show({ name: 'picker', el })
  search()
}
