/** Runs the handlers that talk to the backend: one at a time, with errors shown to the user. */

import { ApiError } from './api.js'
import { hasText, t } from './i18n.js'
import { notice } from './notice.js'

let running = null // the handler in flight

/** Wrap a click handler: taps during a running handler are dropped, so nothing is written twice. */
export function act(handler) {
  return (...args) => {
    if (!running) run(() => handler(...args))
  }
}

/** Run `handler` once the handler in flight has finished: for scans, which must not get lost. */
export async function afterAct(handler) {
  while (running) await running
  await run(handler)
}

function run(handler) {
  running = (async () => {
    try {
      await handler()
    } catch (error) {
      report(error)
    } finally {
      running = null
    }
  })()
  return running
}

/** The user's text for a backend error code. */
export function errorText(code) {
  return hasText(`error.${code}`) ? t(`error.${code}`) : t('error.unknown')
}

function report(error) {
  if (!(error instanceof ApiError)) console.error(error)
  notice(errorText(error.code), { error: true })
}
