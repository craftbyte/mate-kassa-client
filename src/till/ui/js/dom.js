/** A tiny DOM builder, so screens read as markup: h('p', {class: 'muted'}, 'text'). */

export function h(tag, props = {}, ...children) {
  const el = document.createElement(tag)
  for (const [key, value] of Object.entries(props)) {
    if (value === null || value === undefined || value === false) continue
    if (key === 'testid') el.dataset.testid = value
    else if (key === 'class') el.className = value
    else if (key.startsWith('on')) el.addEventListener(key.slice(2), value)
    else el.setAttribute(key, value === true ? '' : value)
  }
  el.append(...children.flat(Infinity).filter((child) => child !== null && child !== undefined && child !== false))
  return el
}

export function button(testid, label, onclick, className = '') {
  return h('button', { type: 'button', testid, class: className, onclick }, label)
}

/** The root of a screen: <section class="screen NAME" data-testid="screen-NAME">. */
export function screenRoot(name, className, ...children) {
  return h('section', { class: `screen ${name} ${className}`, testid: `screen-${name}` }, ...children)
}

/** Visible feedback for an accepted tap or scan (spec 5.4). */
export function flash(el) {
  if (!el) return
  el.classList.remove('flash')
  void el.offsetWidth // restart the animation
  el.classList.add('flash')
}
