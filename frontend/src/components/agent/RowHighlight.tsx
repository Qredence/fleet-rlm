import { useLayoutEffect, useRef, useState, type ReactNode } from 'react'
import { FluidHoverHighlight } from '@/components/fluid-hover-highlight'

/**
 * A fill that glides to the first row matching `rows`, a list of selectors in order of preference.
 * It reads the attributes that the pointer and the keyboard both set, so the two never disagree.
 */
export function RowHighlight({ rows, children }: { rows: string[]; children: ReactNode }) {
  const list = useRef<HTMLDivElement>(null)
  const [rect, setRect] = useState<{ left: number; top: number; width: number; height: number } | null>(null)
  const selectors = rows.join('|')

  useLayoutEffect(() => {
    const element = list.current
    if (!element) return
    function place() {
      const row = selectors.split('|').reduce<HTMLElement | null>((found, selector) => found ?? element!.querySelector<HTMLElement>(selector), null)
      setRect((current) => {
        if (!row) return null
        const next = { left: row.offsetLeft, top: row.offsetTop, width: row.offsetWidth, height: row.offsetHeight }
        return current && current.top === next.top && current.width === next.width && current.height === next.height ? current : next
      })
    }
    place()
    const marks = new MutationObserver(place)
    marks.observe(element, { subtree: true, childList: true, attributeFilter: ['aria-selected', 'data-active', 'data-highlighted'] })
    const size = new ResizeObserver(place)
    size.observe(element)
    return () => {
      marks.disconnect()
      size.disconnect()
    }
  }, [selectors])

  return (
    <div ref={list} role="presentation" className="relative isolate">
      <FluidHoverHighlight rect={rect} className="-z-10 rounded-md" />
      {children}
    </div>
  )
}
