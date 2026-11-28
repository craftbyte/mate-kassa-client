/** Simulator mode only (spec 7.2): a debug panel that injects barcodes and card usernames.

It stands in for the hardware, so it is outside the app proper: touches in it
do not count as activity, and it is the one place with a real <input>. */

import * as api from './api.js'
import { button, h } from './dom.js'
import { t } from './i18n.js'
import { app } from './state.js'

const panel = document.getElementById('sim')
const toggle = document.getElementById('sim-toggle')

const send = (text, source) => api.post('/api/sim/scan', { text, source })

export function initSim() {
  toggle.hidden = false
  toggle.addEventListener('click', async () => {
    panel.hidden = !panel.hidden
    if (!panel.hidden) panel.replaceChildren(...(await content()))
  })
}

async function content() {
  const { accounts } = await api.get('/api/accounts?q=')
  const input = h('input', { testid: 'sim-text', placeholder: t('sim.text'), autocomplete: 'off' })
  const typed = (source) => () => input.value && send(input.value, source)
  const barcodes = app.products.flatMap((product) => product.barcodes.slice(0, 1).map((code) => [product.name, code]))
  return [
    h('div', { class: 'row' }, input),
    h('div', { class: 'row' },
      button('sim-send-scanner', t('sim.scanner'), typed('scanner')),
      button('sim-send-card', t('sim.card'), typed('card')),
    ),
    h('strong', {}, t('sim.barcodes')),
    h('div', { class: 'chips scroll' }, barcodes.map(([name, code]) => button(`sim-barcode-${code}`, name, () => send(code, 'scanner')))),
    h('strong', {}, t('sim.cards')),
    h('div', { class: 'chips scroll' }, accounts.map(({ name }) => button(`sim-card-${name}`, name, () => send(name, 'card')))),
  ]
}
