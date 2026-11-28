/** Custom amount: a keypad that adds a cart line named "Custom" with that price. */

import { cart } from '../cart.js'
import { button, h, screenRoot } from '../dom.js'
import { money, t } from '../i18n.js'
import { MONEY_KEYS, keypad, typedCents } from '../keys.js'
import { show } from '../router.js'
import { flashLine, showHome } from './home.js'

export function showCustomAmount() {
  let cents = 0
  const amount = h('p', { class: 'amount', testid: 'custom-value' })
  const add = button('custom-add', t('custom.add'), () => flashLine(cart.addCustom(t('custom.name'), cents)), 'primary')
  const render = () => {
    amount.textContent = money(cents)
    add.disabled = cents === 0
  }
  const pad = keypad(MONEY_KEYS, (key) => {
    cents = typedCents(cents, key, 6)
    render()
  })
  const el = screenRoot('custom', 'split',
    h('div', { class: 'side' },
      h('h1', {}, t('custom.title')),
      amount,
      h('footer', {}, button('custom-cancel', t('cancel'), showHome), add),
    ),
    pad,
  )
  show({ name: 'custom', el })
  render()
}
