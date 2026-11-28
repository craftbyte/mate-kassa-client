/** Strings, money and times for the configured language (spec 5.4). */

const LOCALES = { sl: 'sl-SI', en: 'en-IE' }

let strings = {}
let locale = LOCALES.en
let moneyFormat

export async function loadLocale(language) {
  strings = await (await fetch(`locales/${language}.json`)).json()
  locale = LOCALES[language]
  moneyFormat = new Intl.NumberFormat(locale, { style: 'currency', currency: 'EUR' })
  document.documentElement.lang = language
}

export function hasText(key) {
  return key in strings
}

/** The string for `key`, with {name} placeholders filled from `values`. */
export function t(key, values = {}) {
  return (strings[key] ?? key).replace(/\{(\w+)\}/g, (_, name) => values[name] ?? '')
}

/** Cents as money: "2,50 €" in Slovenian, "€2.50" in English. */
export function money(cents) {
  return moneyFormat.format(cents / 100)
}

/** HH:MM of a Date. */
export function clockTime(date) {
  return date.toLocaleTimeString(locale, { hour: '2-digit', minute: '2-digit', hour12: false })
}

/** A contract timestamp as local time: HH:MM today, with the date before it on other days. */
export function when(iso) {
  const date = new Date(iso)
  if (date.toDateString() === new Date().toDateString()) return clockTime(date)
  const day = date.toLocaleDateString(locale, { day: 'numeric', month: 'numeric' })
  return `${day} ${clockTime(date)}`
}
