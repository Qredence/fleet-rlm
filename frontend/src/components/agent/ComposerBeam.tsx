import { BorderBeam } from 'border-beam'
import { useLayoutEffect, useRef, useState, useSyncExternalStore } from 'react'

function subscribeToTheme(notify: () => void) {
  const observer = new MutationObserver(notify)
  observer.observe(document.documentElement, { attributeFilter: ['class'] })
  return () => observer.disconnect()
}

const themeName = () => document.documentElement.classList.contains('dark') ? 'dark' : 'light'

/** The gray light that travels around the composer while Fleet works. Decoration: the Stop button says the same. */
export default function ComposerBeam({ active }: { active: boolean }) {
  const layer = useRef<HTMLDivElement>(null)
  const [radius, setRadius] = useState(0)
  const theme = useSyncExternalStore(subscribeToTheme, themeName)

  // The composer changes shape as the message grows.
  useLayoutEffect(() => {
    const composer = layer.current?.parentElement
    if (!composer) return
    const read = () => setRadius(Math.min(parseFloat(getComputedStyle(composer).borderTopLeftRadius) || 0, 9999))
    read()
    const observer = new ResizeObserver(read)
    observer.observe(composer)
    return () => observer.disconnect()
  }, [])

  return (
    <div
      ref={layer}
      aria-hidden="true"
      className="pointer-events-none absolute -inset-px [--beam-bloom-opacity:5] [--beam-inner-opacity:6] [--beam-stroke-opacity:14] dark:[--beam-bloom-opacity:1] dark:[--beam-inner-opacity:1] dark:[--beam-stroke-opacity:1]"
    >
      <BorderBeam active={active} size="md" colorVariant="mono" strength={0.7} theme={theme} borderRadius={radius} className="size-full">
        {null}
      </BorderBeam>
    </div>
  )
}
