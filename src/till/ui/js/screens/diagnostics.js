/** Diagnostics, behind five presses on the clock: what the till knows about itself. */

import * as api from '../api.js'
import { act } from '../actions.js'
import { button, h, screenRoot } from '../dom.js'
import { t, when } from '../i18n.js'
import { show } from '../router.js'
import { app } from '../state.js'
import { showHome } from './home.js'
import { showSetup } from './setup.js'

const CLOCK_WARNING_SECONDS = 120 // spec 3.4
const SCANS_SHOWN = 4

export function showDiagnostics() {
  const facts = h('dl', { class: 'facts' })
  const scans = h('div', { class: 'column', testid: 'diag-scans', hidden: true })
  let testing = false

  const fact = (name, value, className = '') => [
    h('dt', {}, t(`diag.${name}`)),
    h('dd', { class: className, testid: `diag-${name}` }, value ?? '–'),
  ]

  function update() {
    const { device } = app.config
    const status = app.status
    const diff = status.clock_diff_seconds
    const clockOff = diff !== null && Math.abs(diff) > CLOCK_WARNING_SECONDS
    const reader = (source) => t(`diag.reader_${status.readers[source]}`)
    facts.replaceChildren(
      ...fact('device', `${device.device_id} / ${device.device_no ?? '–'}`),
      ...fact('location', status.location.name && `${status.location.name} (${status.location.id})`),
      ...fact('version', device.version),
      ...fact('online', t(status.online ? 'status.online' : 'status.offline')),
      ...fact('pending', String(status.pending)),
      ...fact('cursor', String(status.pull_cursor)),
      ...fact('last_sync', status.last_sync_at && when(status.last_sync_at)),
      ...fact('last_error', status.last_error, status.last_error ? 'error-text' : ''),
      ...fact('scanner', reader('scanner')),
      ...fact('card', reader('card')),
      ...fact('clock_diff', diff === null ? null : t(clockOff ? 'diag.clock_off' : 'diag.seconds', { seconds: diff.toFixed(1) }), clockOff ? 'error-text' : ''),
    )
  }

  /** Test readers: every scan is listed here instead of acting on the cart. */
  function onScan(message) {
    if (!testing) return
    const text = message.code ?? message.name ?? message.text ?? '–'
    scans.append(h('p', { testid: 'diag-scan' }, `${t(`diag.source_${message.source}`)}: ${text} (${t(`diag.kind_${message.type}`)})`))
    while (scans.childElementCount > SCANS_SHOWN + 1) scans.children[1].remove()
  }

  function testReaders() {
    testing = !testing
    el.querySelector('[data-testid="diag-test-readers"]').classList.toggle('selected', testing)
    facts.hidden = testing
    scans.hidden = !testing
    scans.replaceChildren(h('p', { class: 'muted' }, t('diag.scan_now')))
  }

  const back = () => (app.status.setup_complete ? showHome() : showSetup())
  const el = screenRoot('diagnostics', '',
    h('header', {},
      h('h1', {}, t('diag.title')),
      button('diag-sync', t('diag.sync_now'), act(() => api.post('/api/sync'))),
      button('diag-test-readers', t('diag.test_readers'), testReaders),
      button('diag-back', t('back'), back),
    ),
    h('div', { class: 'scroll grow' }, facts, scans),
  )
  show({ name: 'diagnostics', el, update, onScan })
  update()
}
