/** The parts of the server snapshot the UI shows: products, top-up presets, bank on or off. */

import * as api from './api.js'
import { cart } from './cart.js'
import { t } from './i18n.js'
import { notice } from './notice.js'
import { refresh } from './router.js'
import { app } from './state.js'

/** Fetch config and products again; the status message says when (`snapshot_version`). */
export async function loadCatalogue() {
  const [config, { products }] = await Promise.all([api.get('/api/config'), api.get('/api/products')])
  app.config = config
  app.products = products
  if (cart.reprice(products)) notice(t('cart.updated'))
  refresh()
}
