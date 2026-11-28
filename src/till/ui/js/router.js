/** One screen at a time inside <main>, with the screen's idle timeout.

A screen is { name, el, scans?, idleSeconds?, onIdle?, update?, onScan? }:
  scans        true when scans act on this screen (Home, Account, Result; spec 5.2)
  idleSeconds  close after that long without a touch or scan, by calling onIdle
  update       re-render from the global state (status, catalogue, cart, session)
  onScan       take every scan message raw instead (Diagnostics "Test readers")
*/

import { onActivity } from './activity.js'
import { closeDialog } from './dialog.js'
import { clearNotice } from './notice.js'

const root = document.getElementById('screen')
let current = null
let idleTimer

export function show(screen) {
  closeDialog()
  clearNotice()
  current = screen
  root.replaceChildren(screen.el)
  root.dataset.screen = screen.name
  armIdle()
}

export function currentScreen() {
  return current
}

export function refresh() {
  current?.update?.()
}

function armIdle() {
  clearTimeout(idleTimer)
  if (current?.idleSeconds) idleTimer = setTimeout(current.onIdle, current.idleSeconds * 1000)
}

onActivity(armIdle)
