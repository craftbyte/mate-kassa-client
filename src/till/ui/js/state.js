/** What the UI knows: config, status, catalogue and the open session. The cart is in cart.js. */

export const app = {
  config: null, // GET /api/config
  status: null, // the latest `status` message
  connected: false, // WebSocket to the backend
  products: [], // GET /api/products
  session: null, // { account: {account_id, name, has_pin}, token }; in memory only
}

// Seconds. `config.ui` wins, so cart_idle_seconds and session_idle_seconds come from the backend.
const TIMINGS = {
  session_idle_seconds: 30,
  cart_idle_seconds: 60,
  cart_countdown_seconds: 10,
  result_seconds: 5,
  qr_idle_seconds: 180,
  notice_seconds: 6,
  diagnostics_press_gap_seconds: 2,
}

export function seconds(name) {
  return { ...TIMINGS, ...app.config.ui }[name]
}

export function productById(id) {
  return app.products.find((product) => product.id === id)
}
