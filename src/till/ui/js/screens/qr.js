/** QR: the payment code of a bank top-up that is already written (spec 6).

The UPN QR shows first; the switch to the EPC QR and back writes nothing.
Amount, IBAN and reference stand beside either code as text. */

import { act } from '../actions.js'
import { button, h, screenRoot } from '../dom.js'
import { endSession, undo } from '../flows.js'
import { money, t } from '../i18n.js'
import { show } from '../router.js'
import { seconds } from '../state.js'
import { showHome } from './home.js'

export function showQr({ qr, event, account }) {
  const svgs = { upn: qr.upn_svg, epc: qr.epc_svg }
  const code = h('div', { class: 'code', testid: 'qr-code' })
  const switches = {
    upn: button('qr-show-upn', 'UPN QR', () => select('upn')),
    epc: button('qr-show-epc', 'EPC QR', () => select('epc')),
  }

  function select(kind) {
    code.dataset.kind = kind
    for (const [name, each] of Object.entries(switches)) each.classList.toggle('selected', name === kind)
    if (svgs[kind]) {
      code.innerHTML = svgs[kind] // built by the backend from the snapshot's bank settings
      fit(code.firstElementChild)
    } else {
      code.replaceChildren(h('p', { testid: 'qr-missing' }, t('qr.missing')))
    }
  }

  /** Draw every module the same whole number of pixels wide, as large as the box allows. */
  function fit(svg) {
    const modules = svg.viewBox.baseVal.width
    const style = getComputedStyle(code)
    const room = code.clientWidth - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight)
    const size = Math.max(1, Math.floor(Math.min(room, code.clientHeight) / modules)) * modules
    svg.setAttribute('width', size)
    svg.setAttribute('height', size)
  }

  const done = () => {
    endSession()
    showHome()
  }
  const el = screenRoot('qr', '',
    code,
    h('div', { class: 'details' },
      h('div', { class: 'row' }, switches.upn, switches.epc),
      h('dl', { class: 'facts' },
        h('dt', {}, t('qr.amount')), h('dd', { testid: 'qr-amount' }, money(qr.amount_cents)),
        h('dt', {}, t('qr.recipient')), h('dd', { testid: 'qr-recipient' }, qr.recipient_name),
        h('dt', {}, 'IBAN'), h('dd', { testid: 'qr-iban' }, qr.iban),
        h('dt', {}, t('qr.reference')), h('dd', { testid: 'qr-reference' }, qr.reference),
      ),
      h('div', { class: 'row' },
        button('qr-undo', t('undo'), act(() => undo(event, account))),
        button('qr-done', t('done'), done, 'primary'),
      ),
    ),
  )
  show({ name: 'qr', el, idleSeconds: seconds('qr_idle_seconds'), onIdle: done })
  select('upn')
}
