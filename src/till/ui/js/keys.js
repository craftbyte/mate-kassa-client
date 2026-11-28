/** The in-app keyboard and keypads (spec 4.1). The OS keyboard is never used:
    text goes into plain elements, not <input>, so nothing can summon it. */

import { button, h } from './dom.js'
import { t } from './i18n.js'

const KEYBOARD_ROWS = ['1234567890', 'qwertzuiopš', 'asdfghjklčž', 'yxcvbnm._-']
const BACKSPACE = '←'

export const PIN_KEYS = ['1', '2', '3', '4', '5', '6', '7', '8', '9', 'back', '0', 'ok']
export const MONEY_KEYS = ['1', '2', '3', '4', '5', '6', '7', '8', '9', '00', '0', 'back']

/** Letters with č, š and ž, digits, `. _ -`, space and backspace: four rows of eleven keys.
    `onKey` gets the character, or 'back'. Keys are data-testid="kb-<char>", kb-space, kb-back. */
export function keyboard(onKey) {
  const key = (name, label, className = '') => button(`kb-${name}`, label, () => onKey(name === 'space' ? ' ' : name), className)
  const [digits, ...letters] = KEYBOARD_ROWS.map((row) => [...row].map((char) => key(char, char)))
  return h('div', { class: 'keyboard', testid: 'keyboard' },
    digits, key('back', BACKSPACE), letters, key('space', t('key.space'), 'wide'),
  )
}

/** A 3x4 keypad. `onKey` gets a digit string ('00' included), 'back' or 'ok'.
    Keys are data-testid="key-<name>". */
export function keypad(keys, onKey) {
  const labels = { back: BACKSPACE, ok: t('ok') }
  return h('div', { class: 'keypad', testid: 'keypad' },
    keys.map((name) => button(`key-${name}`, labels[name] ?? name, () => onKey(name), name === 'ok' ? 'primary' : '')),
  )
}

/** Apply a keyboard key to a text. */
export function typed(text, key, maxLength) {
  if (key === 'back') return text.slice(0, -1)
  return (text + key).slice(0, maxLength)
}

/** Apply a money keypad key to an amount in cents: digits shift in from the right, as on a till. */
export function typedCents(cents, key, maxDigits = 7) {
  if (key === 'back') return Math.floor(cents / 10)
  const digits = String(cents) + key
  return digits.length > maxDigits ? cents : Number(digits)
}
