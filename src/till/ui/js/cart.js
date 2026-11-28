/** The cart. It lives only here: the backend holds none, and a page reload empties it. */

const lines = [] // { key, product_id, name, unit_price_cents, qty }

function add(line) {
  const existing = lines.find((other) => other.key === line.key)
  if (existing) existing.qty += 1
  else lines.push({ ...line, qty: 1 })
  return line.key
}

export const cart = {
  lines,

  /** Add a catalogue product or raise its quantity. Returns the line's key. */
  addProduct(product) {
    return add({ key: product.id, product_id: product.id, name: product.name, unit_price_cents: product.price_cents })
  },

  addCustom(name, cents) {
    return add({ key: `custom-${cents}`, product_id: null, name, unit_price_cents: cents })
  },

  /** Change a quantity by +1 or -1; a line that reaches 0 goes away. */
  change(key, delta) {
    const line = lines.find((other) => other.key === key)
    line.qty += delta
    if (line.qty < 1) cart.remove(key)
  },

  remove(key) {
    lines.splice(lines.findIndex((line) => line.key === key), 1)
  },

  clear() {
    lines.length = 0
  },

  isEmpty() {
    return lines.length === 0
  },

  total() {
    return lines.reduce((sum, line) => sum + line.qty * line.unit_price_cents, 0)
  },

  /** The lines as `POST /api/sales` wants them. */
  items() {
    return lines.map((line) =>
      line.product_id === null
        ? { product_id: null, qty: line.qty, name: line.name, unit_price_cents: line.unit_price_cents }
        : { product_id: line.product_id, qty: line.qty },
    )
  },

  /** Follow a new catalogue: take its names and prices, drop what is no longer sold.
      Returns true when that changed the cart. */
  reprice(products) {
    const before = JSON.stringify(lines)
    for (const line of [...lines]) {
      if (line.product_id === null) continue
      const product = products.find((other) => other.id === line.product_id)
      if (!product) cart.remove(line.key)
      else Object.assign(line, { name: product.name, unit_price_cents: product.price_cents })
    }
    return JSON.stringify(lines) !== before
  },
}
