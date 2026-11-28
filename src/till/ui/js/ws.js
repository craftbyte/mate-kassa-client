/** The WebSocket from the backend. It reconnects on its own, forever (spec 7.1). */

const RETRY_MS = 1000

/** `onMessage(message)` for every message; `onConnection(bool)` when the link opens or drops. */
export function connect(onMessage, onConnection) {
  const scheme = location.protocol === 'https:' ? 'wss' : 'ws'
  const socket = new WebSocket(`${scheme}://${location.host}/ws`)
  socket.onopen = () => onConnection(true)
  socket.onmessage = (event) => onMessage(JSON.parse(event.data))
  socket.onclose = () => {
    onConnection(false)
    setTimeout(() => connect(onMessage, onConnection), RETRY_MS)
  }
}
