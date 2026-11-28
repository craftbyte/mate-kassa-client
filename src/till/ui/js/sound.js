/** Two tones from WebAudio, one for success and one for errors (spec 5.4). No sound files. */

import { app } from './state.js'

const TONES = {
  ok: { type: 'sine', hertz: 880, seconds: 0.09 },
  error: { type: 'square', hertz: 196, seconds: 0.3 },
}

let context

export function tone(kind) {
  if (!app.config.ui.sound) return
  context ??= new AudioContext()
  if (context.state === 'suspended') context.resume()
  const { type, hertz, seconds } = TONES[kind]
  const oscillator = new OscillatorNode(context, { type, frequency: hertz })
  const gain = new GainNode(context, { gain: 0.2 })
  oscillator.connect(gain).connect(context.destination)
  oscillator.start()
  oscillator.stop(context.currentTime + seconds)
}
