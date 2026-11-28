/** A modal question with two buttons. While one is open, scans are ignored (spec 5.2). */

import { onActivity } from './activity.js'
import { button, h } from './dom.js'
import { t } from './i18n.js'
import { seconds } from './state.js'

const root = document.getElementById('dialog')
let answer = null // resolves the open dialog
let idleTimer

export function dialogOpen() {
  return answer !== null
}

/** Ask once. Resolves true for the OK button, false for Cancel, a screen change or 30 idle seconds. */
export function confirm({ name, text, detail = null, ok, danger = false }) {
  closeDialog()
  root.append(
    h('div', { class: 'dialog', testid: `dialog-${name}` },
      h('p', { class: 'dialog-text', testid: 'dialog-text' }, text),
      detail && h('p', { class: 'muted', testid: 'dialog-detail' }, detail),
      h('footer', {},
        button('dialog-cancel', t('cancel'), () => closeDialog(false)),
        button('dialog-ok', ok, () => closeDialog(true), danger ? 'danger' : 'primary'),
      ),
    ),
  )
  return new Promise((resolve) => {
    answer = resolve
    armIdle()
  })
}

export function closeDialog(result = false) {
  clearTimeout(idleTimer)
  root.replaceChildren()
  answer?.(result)
  answer = null
}

function armIdle() {
  clearTimeout(idleTimer)
  if (answer) idleTimer = setTimeout(closeDialog, seconds('session_idle_seconds') * 1000)
}

onActivity(armIdle)
