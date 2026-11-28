/** New account: the username, then an optional PIN entered twice (spec 5.4). */

import * as api from '../api.js'
import { errorText } from '../actions.js'
import { openSession } from '../flows.js'
import { t } from '../i18n.js'
import { notice } from '../notice.js'
import { currentScreen } from '../router.js'
import { tone } from '../sound.js'
import { showNameEntry } from './name.js'
import { askNewPin } from './pin.js'

const NAME_REFUSALS = ['name_taken', 'name_is_barcode', 'invalid_name']

/** `onCreated(account)` runs with the new account's session open. `name` is carried over from
    the picker's search or from an unknown card. */
export function showNewAccount({ name = '', error = null, onCreated, onCancel }) {
  const again = (changes) => showNewAccount({ name, onCreated, onCancel, ...changes })

  async function create(name, pin) {
    let body
    try {
      body = await api.post('/api/accounts', { name, pin })
    } catch (refused) {
      if (!NAME_REFUSALS.includes(refused.code)) throw refused
      return again({ name, error: errorText(refused.code) })
    }
    openSession(body)
    tone('ok')
    await onCreated(body.account)
    if (currentScreen().name !== 'result') notice(t('new.created', { name: body.account.name }))
  }

  showNameEntry({
    screen: 'new-account',
    title: t('new.title'),
    initial: name,
    error,
    okLabel: t('next'),
    onCancel,
    onOk: async (name) => {
      // Ask early whether the name is free, so the refusal comes before the PIN, not after.
      const { accounts } = await api.get(`/api/accounts?q=${encodeURIComponent(name)}`)
      if (accounts.some((account) => account.name === name)) return errorText('name_taken')
      askNewPin({
        title: t('new.pin', { name }),
        skipLabel: t('new.no_pin'),
        onDone: (pin) => create(name, pin),
        onCancel: () => again({ name }),
      })
    },
  })
}
