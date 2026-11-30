/** Typing a username with the in-app keyboard: for New account and for Rename. Also a card's name. */

import { act } from '../actions.js'
import { button, h, screenRoot } from '../dom.js'
import { t } from '../i18n.js'
import { keyboard, typed } from '../keys.js'
import { show } from '../router.js'

const USERNAME = /^[a-zčšž0-9._-]{2,24}$/ // spec 2.3; the backend checks again

/** `onOk(name)` may return a text: the reason the name was refused, shown in place of the hint.
    `idle` is the screen's idle timeout, when it has one. `pattern`, `maxLength` and `rule`
    (the hint) are those of a username unless given. With `mask`, the field shows a bullet per
    character instead of the text, for a secret (a FIDO2 key PIN): the text stays in this
    closure and never reaches the page, as the numeric PIN keypad also keeps its digits out. */
export function showNameEntry({
  screen, title, initial = '', error = null, okLabel, onOk, onCancel, idle = {},
  pattern = USERNAME, maxLength = 24, rule = t('name.rule'), mask = false,
}) {
  let name = initial
  const field = h('div', { class: 'field active', testid: 'name-field' })
  const hint = h('span', { testid: 'name-hint' })
  const ok = button('name-ok', okLabel, act(async () => refuse(await onOk(name))), 'primary')
  const el = screenRoot(screen, '',
    h('header', {}, button('name-cancel', t('cancel'), onCancel), field, ok),
    h('p', { class: 'ellipsis' }, h('strong', {}, `${title}. `), hint),
    h('div', { class: 'spacer' }),
    keyboard((key) => {
      name = typed(name, key, maxLength)
      refuse(null)
    }),
  )

  function refuse(reason) {
    field.textContent = mask ? '•'.repeat(name.length) : name
    ok.disabled = !pattern.test(name)
    hint.textContent = reason ?? rule
    hint.className = reason ? 'error-text' : 'muted'
    hint.dataset.testid = reason ? 'name-error' : 'name-hint'
  }

  show({ name: screen, el, ...idle })
  refuse(error)
}
