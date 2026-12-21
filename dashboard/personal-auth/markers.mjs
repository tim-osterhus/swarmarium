// Synthetic brief markers for H01–H09. Never put this file in the browser bundle.
export const markers = Object.freeze({
  A: 'quartz-rill-3281',
  B: 'quartz-fern-7946',
  C: 'basalt-wick-1862',
  D: 'slate-frost-5039',
})

// Pass raw observations from just one state and one surface at a time.
// The caller supplies expectations from the case, never from the response.
// This checks marker presence only. The real API also needs a field allowlist.
export function checkMarkers(observation, expected) {
  const text = typeof observation === 'string' ? observation : JSON.stringify(observation)
  if (typeof text !== 'string' || !Array.isArray(expected) ||
      expected.some(key => !Object.hasOwn(markers, key))) throw Error('Invalid test input')
  for (const [key, marker] of Object.entries(markers)) {
    const present = text.includes(marker)
    if (present !== expected.includes(key)) {
      // Never echo response bodies, session identifiers or user input.
      throw Error((present ? 'Unexpected' : 'Missing') + ' assignment marker ' + key)
    }
  }
}
