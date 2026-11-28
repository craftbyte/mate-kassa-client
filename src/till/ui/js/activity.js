/** "Somebody is here": every touch and every scan. Idle timers hang off this. */

const listeners = new Set()

export function onActivity(listener) {
  listeners.add(listener)
}

export function activity() {
  for (const listener of listeners) listener()
}
