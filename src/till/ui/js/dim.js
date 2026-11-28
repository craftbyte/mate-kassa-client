/** Dim after `dim_after_minutes` idle (spec 4.1): the backend turns the backlight down, and a
    black layer covers the page, so the touch that wakes the screen lands on the layer and does
    nothing else. Never dims the QR screen, whose code needs the backlight at full (spec 6). */

import * as api from './api.js'
import { onActivity } from './activity.js'
import { currentScreen } from './router.js'
import { app } from './state.js'

const layer = document.getElementById('dim')
let timer

export function initDim() {
  layer.addEventListener('click', wake)
  onActivity(arm)
  arm()
  setDimmed(false) // the page may have reloaded while the backlight was down
}

/** Undim: for the layer's own touch, and for a scan or a card. */
export function wake() {
  if (!layer.hidden) setDimmed(false)
}

function setDimmed(dimmed) {
  layer.hidden = !dimmed
  api.put('/api/backlight', { dimmed }).catch(() => {}) // the layer alone still dims
}

function arm() {
  clearTimeout(timer)
  timer = setTimeout(dim, app.config.ui.dim_after_minutes * 60_000)
}

function dim() {
  if (currentScreen()?.name === 'qr') arm()
  else setDimmed(true)
}
