/** A message bar under the status bar. It goes away by itself, or on a touch. */

import { button, h } from './dom.js'
import { tone } from './sound.js'
import { seconds } from './state.js'

const root = document.getElementById('notice')
let timer

/** Show `text`; `action` is an optional { label, run } button. An error plays the error tone. */
export function notice(text, { error = false, action = null } = {}) {
  clearNotice()
  const run = (event) => {
    event.stopPropagation()
    clearNotice()
    action.run()
  }
  root.append(
    h('div', { class: error ? 'notice error' : 'notice', testid: 'notice', onclick: clearNotice },
      h('span', { testid: 'notice-text' }, text),
      action && button('notice-action', action.label, run),
    ),
  )
  if (error) tone('error')
  timer = setTimeout(clearNotice, seconds('notice_seconds') * 1000)
}

export function clearNotice() {
  clearTimeout(timer)
  root.replaceChildren()
}
