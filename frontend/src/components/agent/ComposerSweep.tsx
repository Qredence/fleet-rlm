import { ACCENTS, accentChain, createShader, playSweep } from 'glimm'
import { useEffect, useRef } from 'react'

const { red, orange, yellow, green, cyan, blue, purple } = ACCENTS
const rainbow = { palette: accentChain([red, orange, yellow, green, cyan, blue, purple]), direction: 'ltr', bandTight: 10 } as const

/** One rainbow band across the composer. Without WebGL nothing plays. */
export default function ComposerSweep({ onDone }: { onDone: () => void }) {
  const layer = useRef<HTMLDivElement>(null)
  const done = useRef(onDone)
  useEffect(() => { done.current = onDone }, [onDone])

  useEffect(() => {
    // A canvas keeps its WebGL context for life, so each run gets a new one.
    const canvas = document.createElement('canvas')
    canvas.className = 'size-full'
    layer.current?.append(canvas)
    let shader: ReturnType<typeof createShader> = null
    try {
      shader = createShader({ canvas, ...rainbow, swellAmount: 0.85 })
    } catch {
      // The browser refused WebGL.
    }
    const sweep = shader && playSweep(shader, {
      ...rainbow, sweepMs: 570, outroMs: 80, peakAlpha: 1.3, brightness: 1.4, swellAmount: 1, waveSpeed: 1.8, easing: 'easeOutExpo',
    })
    let playing = true
    // Cancelling also settles `done`.
    void sweep?.done.then(() => { if (playing) done.current() })
    return () => {
      playing = false
      sweep?.cancel()
      shader?.destroy()
      canvas.remove()
    }
  }, [])

  return <div ref={layer} aria-hidden="true" className="pointer-events-none absolute inset-0 -z-10 overflow-hidden rounded-[inherit]" />
}
