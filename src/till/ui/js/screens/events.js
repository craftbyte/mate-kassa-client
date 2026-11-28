/** Rows of ledger events, for History and Recent. */

import { button, h } from '../dom.js'
import { describeItems } from '../flows.js'
import { money, t, when } from '../i18n.js'

const VOIDABLE = ['sale', 'topup']

function describe({ type, payload }) {
  switch (type) {
    case 'sale':
      return describeItems(payload.items)
    case 'topup':
      return t(`event.topup_${payload.method}`)
    case 'adjustment':
      return t('event.adjustment', { note: payload.note })
    case 'account_updated':
      return payload.name ? t('event.renamed', { name: payload.name }) : t('event.account_updated')
    case 'card_added':
      return t('event.card_added', { name: payload.name })
    case 'pin_set':
      return t(payload.has_pin ? 'event.pin_set' : 'event.pin_removed')
    default:
      return t(`event.${type}`)
  }
}

/** What the row shows as money: the effect on the balance, or the total of a cash sale. */
function amountOf(event) {
  if (event.type === 'sale' && event.payload.payment === 'cash') return money(event.payload.total_cents)
  return event.amount === 0 ? '' : money(event.amount)
}

/** A list of events, newest first. Sales and top-ups get a Void button; a voided one is
    struck through and has none. `onVoid(event)` runs after the tap. */
export function eventList(events, onVoid, emptyText) {
  if (!events.length) return h('p', { class: 'muted', testid: 'events-empty' }, emptyText)
  return h('div', { class: 'event-list' }, events.map((event) => {
    const row = h('div', { class: event.voided ? 'event voided' : 'event', testid: `event-${event.id}` },
      h('span', { class: 'event-time' }, when(event.created_at)),
      h('span', { class: 'event-text' }, describe(event)),
      h('span', { class: 'event-amount' }, amountOf(event)),
    )
    row.dataset.type = event.type
    if (event.voided) row.append(h('span', { class: 'event-void' }, t('event.voided')))
    else if (VOIDABLE.includes(event.type)) row.append(button(`void-${event.id}`, t('void'), () => onVoid(event)))
    return row
  }))
}
