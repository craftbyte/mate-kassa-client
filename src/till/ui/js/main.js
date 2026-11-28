/** Start-up: config, language, the layers around the screens, then the WebSocket drives the rest. */

import * as api from './api.js'
import { activity } from './activity.js'
import { initCartIdle } from './cartidle.js'
import { loadCatalogue } from './catalogue.js'
import { initDim } from './dim.js'
import { flash } from './dom.js'
import { handleScan } from './flows.js'
import { loadLocale } from './i18n.js'
import { currentScreen, refresh } from './router.js'
import { showHome } from './screens/home.js'
import { showSetup } from './screens/setup.js'
import { initSim } from './sim.js'
import { app } from './state.js'
import { initStatusBar, renderStatusBar } from './statusbar.js'
import { connect } from './ws.js'

const RETRY_MS = 1000

// The kiosk opens the page as /?kiosk: a touchscreen needs no pointer. A laptop keeps its own.
if (new URLSearchParams(location.search).has('kiosk')) document.documentElement.classList.add('kiosk')
const inSimPanel = (event) => event.target.closest?.('#sim, #sim-toggle')

async function start() {
  try {
    app.config = await api.get('/api/config')
    await loadLocale(app.config.language)
  } catch {
    setTimeout(start, RETRY_MS) // the backend is still starting
    return
  }
  document.addEventListener('contextmenu', (event) => event.preventDefault())
  document.addEventListener('pointerdown', (event) => {
    if (inSimPanel(event)) return
    activity()
    flash(event.target.closest('button:not(:disabled)'))
  }, true)
  initStatusBar()
  initDim()
  initCartIdle()
  if (app.config.simulator) initSim()

  let queue = Promise.resolve() // messages are handled one after another, in order
  connect(
    (message) => {
      queue = queue.then(() => (message.type === 'status' ? onStatus(message) : handleScan(message))).catch(console.error)
    },
    (connected) => {
      const reconnected = connected && app.status !== null
      app.connected = connected
      renderStatusBar()
      if (reconnected) loadCatalogue().catch(console.error) // the backend may have restarted
    },
  )
}

/** A `status` message: the first one after connecting, then after every change. */
async function onStatus(status) {
  const previous = app.status
  app.status = status
  renderStatusBar()
  if (previous?.snapshot_version !== status.snapshot_version || previous?.setup_complete !== status.setup_complete) {
    await loadCatalogue()
  }
  const screen = currentScreen()?.name
  if (!status.setup_complete) {
    if (screen !== 'setup' && screen !== 'diagnostics') showSetup()
  } else if (!screen || screen === 'setup') {
    showHome()
  }
  refresh()
}

start()
