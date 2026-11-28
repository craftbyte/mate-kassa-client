/** "Setting up": a till with an empty database needs the network once (spec 3.3). */

import { h, screenRoot } from '../dom.js'
import { t } from '../i18n.js'
import { show } from '../router.js'
import { app } from '../state.js'

export function showSetup() {
  const error = h('p', { class: 'error-text', testid: 'setup-error' })
  const update = () => {
    error.textContent = app.status.last_error ?? ''
  }
  const el = screenRoot('setup', '',
    h('span', { class: 'spinner' }),
    h('h1', {}, t('setup.title')),
    h('p', { class: 'muted' }, t('setup.text')),
    error,
  )
  show({ name: 'setup', el, update })
  update()
}
