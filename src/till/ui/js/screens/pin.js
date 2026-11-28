/** PIN entry: a numeric keypad with masked digits (spec 5.3).

The digits live in a local variable of this screen only. They are never put
into the page, a log or an error message. */

import { act } from '../actions.js'
import { button, h, screenRoot } from '../dom.js'
import { t } from '../i18n.js'
import { PIN_KEYS, keypad, typed } from '../keys.js'
import { show } from '../router.js'
import { tone } from '../sound.js'
import { seconds } from '../state.js'

const MIN_DIGITS = 4
const MAX_DIGITS = 12

/** One PIN entry. `step` is check | current | new | repeat, shown as data-step for tests.

`onSubmit(pin)` is awaited with a progress display and no input accepted. It
returns nothing when the flow has moved on, `{ error }` to ask again, or
`{ lockedSeconds }` when the account is locked. If it throws, the screen
closes through `onCancel`. `skipLabel` adds a button that submits no PIN. */
export function showPin({ step, title, note = null, error = null, lockedSeconds = 0, skipLabel = null, onSubmit, onCancel }) {
  let digits = ''
  let busy = false
  let lockedUntil = 0
  let lockTicker

  const dots = h('div', { class: 'pin-dots', testid: 'pin-dots' })
  const message = h('p', { class: 'error-text', testid: 'pin-message' }, error)
  const submit = act(async (pin) => {
    digits = ''
    busy = true
    render()
    let result
    try {
      result = await onSubmit(pin)
    } catch (failure) {
      onCancel()
      throw failure
    } finally {
      busy = false
    }
    if (!el.isConnected) return
    if (result?.lockedSeconds) lock(result.lockedSeconds)
    else message.textContent = result?.error ?? ''
    if (result) tone('error')
    render()
  })
  const pad = keypad(PIN_KEYS, (key) => {
    if (busy || lockedUntil) return
    if (key === 'ok') {
      if (digits.length >= MIN_DIGITS) submit(digits)
      return
    }
    digits = typed(digits, key, MAX_DIGITS)
    message.textContent = ''
    render()
  })
  const skip = skipLabel && button('pin-skip', skipLabel, () => !busy && submit(null))
  const el = screenRoot('pin', 'split',
    h('div', { class: 'side' },
      h('h1', { testid: 'pin-title' }, title),
      dots,
      message,
      h('div', { class: 'pin-progress', testid: 'pin-progress' }, h('span', { class: 'spinner' }), t('pin.checking')),
      note && h('p', { class: 'muted', testid: 'pin-note' }, note),
      h('footer', {}, button('pin-cancel', t('cancel'), () => !busy && onCancel()), skip),
    ),
    pad,
  )
  el.dataset.step = step

  function render() {
    dots.replaceChildren(...Array.from(digits, () => h('span', { class: 'dot' })))
    dots.dataset.count = digits.length
    el.toggleAttribute('data-busy', busy)
    el.toggleAttribute('data-locked', lockedUntil > 0)
    pad.classList.toggle('disabled', busy || lockedUntil > 0)
    pad.querySelector('[data-testid="key-ok"]').disabled = digits.length < MIN_DIGITS
  }

  function lock(forSeconds) {
    lockedUntil = Date.now() + forSeconds * 1000
    clearInterval(lockTicker)
    lockTicker = setInterval(tick, 250)
    tick()
    render()
  }

  function tick() {
    const left = Math.ceil((lockedUntil - Date.now()) / 1000)
    if (left <= 0 || !el.isConnected) {
      clearInterval(lockTicker)
      lockedUntil = 0
      message.textContent = ''
      render()
      return
    }
    const clock = `${Math.floor(left / 60)}:${String(left % 60).padStart(2, '0')}`
    message.textContent = t('pin.locked', { time: clock })
  }

  show({ name: 'pin', el, idleSeconds: seconds('session_idle_seconds'), onIdle: () => !busy && onCancel() })
  render()
  if (lockedSeconds) lock(lockedSeconds)
}

/** A new PIN, entered twice. `onDone(pin)` gets it; with `skipLabel`, `onDone(null)` means no PIN. */
export function askNewPin({ title, skipLabel = null, onDone, onCancel }) {
  const note = t('pin.bank_warning')
  const first = (error) =>
    showPin({ step: 'new', title, note, error, skipLabel, onCancel, onSubmit: async (pin) => (pin === null ? onDone(null) : repeat(pin)) })
  const repeat = (pin) =>
    showPin({
      step: 'repeat',
      title: t('pin.repeat'),
      note,
      onCancel,
      onSubmit: async (again) => {
        if (again === pin) await onDone(pin)
        else first(t('pin.mismatch'))
      },
    })
  first(null)
}
