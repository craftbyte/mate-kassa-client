/** Manage: rename the account; set, change or remove its PIN (spec 5.3); write its card (spec 4.4).

Changing or removing a PIN asks for the current one first, even though the
account is open. Setting one asks for it twice. Writing a card asks for the
current PIN too, because the card opens the account without it. */

import * as api from '../api.js'
import { act, errorText } from '../actions.js'
import { button, h, screenRoot } from '../dom.js'
import { nameOf, openAccount, openSession, pinRefusal, withSession } from '../flows.js'
import { t } from '../i18n.js'
import { notice } from '../notice.js'
import { show } from '../router.js'
import { tone } from '../sound.js'
import { app } from '../state.js'
import { sessionIdle } from './account.js'
import { showNameEntry } from './name.js'
import { askNewPin, showPin } from './pin.js'

const NAME_REFUSALS = ['name_taken', 'name_is_barcode', 'invalid_name']

export function showManage() {
  const account = app.session.account
  const pinButtons = account.has_pin
    ? [button('manage-change-pin', t('manage.change_pin'), changePin), button('manage-remove-pin', t('manage.remove_pin'), removePin)]
    : [button('manage-set-pin', t('manage.set_pin'), () => newPin(null))]
  const el = screenRoot('manage', '',
    h('header', {},
      h('h1', { class: 'ellipsis' }, t('manage.title', { name: nameOf(account) })),
      button('manage-back', t('back'), act(() => openAccount(account))),
    ),
    h('p', { class: 'muted', testid: 'manage-pin-state' }, t(account.has_pin ? 'manage.has_pin' : 'manage.no_pin')),
    h('p', { class: 'muted', testid: 'manage-warning' }, t('pin.bank_warning')),
    h('div', { class: 'spacer' }),
    h('footer', {},
      button('manage-rename', t('manage.rename'), () => rename()),
      pinButtons,
      app.config.card_binding && button('manage-card', t('manage.card'), writeCard),
    ),
  )
  show({ name: 'manage', el, ...sessionIdle() })
}

/** Back to the account, saying what was done. */
async function finished(account, text) {
  tone('ok')
  await openAccount(account)
  notice(text)
}

function rename(typed = null, error = null) {
  const account = app.session.account
  const shown = account.name ?? ''
  showNameEntry({
    screen: 'rename',
    title: t('manage.rename'),
    initial: typed ?? (shown.includes('#') ? '' : shown), // a clash name like ana#2 is not a username
    error,
    okLabel: t('save'),
    onCancel: showManage,
    idle: sessionIdle(),
    onOk: (name) =>
      withSession(account, async (token) => {
        try {
          await api.post(`/api/accounts/${account.account_id}`, { name }, token)
        } catch (refused) {
          if (!NAME_REFUSALS.includes(refused.code)) throw refused
          return rename(name, errorText(refused.code))
        }
        await finished(account, t('manage.renamed'))
      }),
  })
}

/** Ask for the new PIN twice and store it; `currentPin` is null for an account without one. */
function newPin(currentPin) {
  const account = app.session.account
  askNewPin({
    title: t('manage.new_pin'),
    onCancel: showManage,
    onDone: (pin) =>
      withSession(account, async (token) => {
        const body = { pin, current_pin: currentPin ?? undefined }
        await api.post(`/api/accounts/${account.account_id}/pin`, body, token)
        await finished(account, t('manage.pin_saved'))
      }),
  })
}

/** Ask for the current PIN, then run `onSubmit(pin)`; a wrong one counts towards the lockout. */
function askCurrentPin(onSubmit) {
  showPin({
    step: 'current',
    title: t('manage.current_pin'),
    onCancel: showManage,
    onSubmit: async (pin) => {
      try {
        await onSubmit(pin)
      } catch (refused) {
        return pinRefusal(refused)
      }
    },
  })
}

function changePin() {
  const account = app.session.account
  askCurrentPin(async (pin) => {
    // /api/auth checks the current PIN now, before the new one is typed twice.
    openSession(await api.post('/api/auth', { account_id: account.account_id, pin }))
    newPin(pin)
  })
}

function removePin() {
  const account = app.session.account
  askCurrentPin((pin) =>
    withSession(account, async (token) => {
      await api.post(`/api/accounts/${account.account_id}/pin`, { pin: null, current_pin: pin }, token)
      await finished(account, t('manage.pin_removed'))
    }),
  )
}

// --- member card ---------------------------------------------------------------------

const CARD_NAME = /\S/ // anything but blank; the backend trims it
const CARD_NAME_MAX = 24 // what fits a table row; the contract allows 40

/** Ask what the card is called, then for the current PIN if there is one, then for the card. */
function writeCard() {
  const account = app.session.account
  showNameEntry({
    screen: 'cardname',
    title: t('card.name'),
    rule: t('card.name_rule'),
    pattern: CARD_NAME,
    maxLength: CARD_NAME_MAX,
    okLabel: t('next'),
    onCancel: showManage,
    idle: sessionIdle(),
    onOk: (name) => {
      if (!account.has_pin) return waitForCard(account, name.trim(), null)
      askCurrentPin(async (pin) => {
        // /api/auth checks the PIN now, before the member is asked to hold the card.
        openSession(await api.post('/api/auth', { account_id: account.account_id, pin }))
        waitForCard(account, name.trim(), pin)
      })
    },
  })
}

const KEY_PIN = /^.{4,}$/ // a FIDO2 key PIN is at least 4 characters

/** "Hold the card to the reader": the backend answers when the card is written, or after 20 seconds. */
function waitForCard(account, name, pin, keyPin = null) {
  const token = app.session.token
  const path = `/api/accounts/${account.account_id}/card`
  let open = true
  const cancel = () => {
    open = false
    api.del(path, token).catch(() => {})
    showManage()
  }
  const el = screenRoot('card', '',
    h('span', { class: 'spinner' }),
    h('h1', {}, t('card.hold')),
    h('p', { class: 'muted', testid: 'card-text' }, t('card.hold_text', { name: nameOf(account) })),
    h('div', { class: 'spacer' }),
    h('footer', {}, button('card-cancel', t('cancel'), cancel)),
  )
  show({ name: 'card', el })
  api.post(path, { name, current_pin: pin ?? undefined, key_pin: keyPin ?? undefined }, token).then(
    () => open && finished(account, t('card.written', { card: name })),
    (refused) => {
      if (!open) return
      // A security key that needs its own PIN to store a credential: ask, then try again.
      if (refused.code === 'fido_pin_required' || refused.code === 'fido_pin_wrong') {
        return askKeyPin(account, name, pin, refused.code === 'fido_pin_wrong')
      }
      tone('error')
      showManage()
      notice(errorText(refused.code), { error: true })
    },
  )
}

/** Ask for the security key's own PIN, then hold the key again to store the credential. */
function askKeyPin(account, name, pin, wasWrong) {
  showNameEntry({
    screen: 'keypin',
    title: t('card.key_pin'),
    rule: t('card.key_pin_rule'),
    error: wasWrong ? errorText('fido_pin_wrong') : null,
    pattern: KEY_PIN,
    maxLength: 63,
    mask: true, // a key PIN is a secret: show bullets, keep it out of the page
    okLabel: t('next'),
    onCancel: showManage,
    idle: sessionIdle(),
    onOk: (keyPin) => waitForCard(account, name, pin, keyPin), // not trimmed: a PIN is literal
  })
}
