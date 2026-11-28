/** The status bar: location, online dot, pending count, clock. Five presses on the clock open Diagnostics. */

import { clockTime, t } from './i18n.js'
import { currentScreen } from './router.js'
import { showDiagnostics } from './screens/diagnostics.js'
import { app, seconds } from './state.js'

const DIAGNOSTICS_PRESSES = 5

const part = (name) => document.getElementById(`status-${name}`)

export function initStatusBar() {
  // A pause between two presses starts the count again, so stray touches never add up.
  let presses = 0
  let pause
  part('clock').addEventListener('pointerdown', () => {
    clearTimeout(pause)
    presses += 1
    if (presses < DIAGNOSTICS_PRESSES) {
      pause = setTimeout(() => (presses = 0), seconds('diagnostics_press_gap_seconds') * 1000)
      return
    }
    presses = 0
    openDiagnostics()
  })
  setInterval(renderClock, 1000)
  renderClock()
}

/** Diagnostics opens only from the base screens, so it never cuts into a payment. */
function openDiagnostics() {
  if (['home', 'setup'].includes(currentScreen()?.name)) showDiagnostics()
}

function renderClock() {
  part('clock').textContent = clockTime(new Date())
}

export function renderStatusBar() {
  const status = app.status
  const state = !app.connected ? 'disconnected' : status?.online ? 'online' : 'offline'
  part('location').textContent = status?.location.name ?? app.config.device.device_id
  part('dot').dataset.state = state
  part('state').textContent = t(`status.${state}`)
  const pending = status?.pending ?? 0
  part('pending').hidden = pending === 0
  part('pending').textContent = t('status.pending', { count: pending })
}
