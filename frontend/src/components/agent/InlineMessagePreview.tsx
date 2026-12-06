import { ChevronFirst, ChevronLast, ChevronLeft, ChevronRight, X } from 'lucide-react'
import { useMemo, useState } from 'react'
import { Button } from '@/components/ui/button'

const inlinePageSize = 4_096

export function InlineMessagePreview({ text, onClose }: { text: string; onClose?: () => void }) {
  return (
    <section aria-label="Inline message preview" className="flex min-h-0 min-w-0 flex-1 flex-col">
      <header className="flex shrink-0 items-center gap-2 border-b px-3 py-2">
        <h3 className="min-w-0 flex-1 text-sm font-medium">Inline message</h3>
        {onClose && (
          <Button size="icon-sm" variant="ghost" aria-label="Close inline message preview" onClick={onClose}>
            <X />
          </Button>
        )}
      </header>
      <InlineMessagePages text={text} />
    </section>
  )
}

export function InlineMessagePages({ text }: { text: string }) {
  const [page, setPage] = useState(1)
  const boundaries = useMemo(() => {
    const offsets = [0]
    for (let end = inlinePageSize; end < text.length; end += inlinePageSize) {
      // Move the entire character to the next page when the boundary splits a surrogate pair.
      const character = text.charCodeAt(end)
      if (character >= 0xDC00 && character <= 0xDFFF) end -= 1
      offsets.push(end)
    }
    offsets.push(text.length)
    return offsets
  }, [text])
  const pageCount = boundaries.length - 1
  const current = Math.min(page, pageCount)

  return (
    <>
      <div role="group" aria-label="Inline message pages" className="flex shrink-0 flex-wrap items-center gap-1 border-b px-3 py-1">
        <Button size="icon-xs" variant="ghost" aria-label="First page" disabled={current === 1} onClick={() => setPage(1)}>
          <ChevronFirst />
        </Button>
        <Button size="icon-xs" variant="ghost" aria-label="Previous page" disabled={current === 1} onClick={() => setPage(current - 1)}>
          <ChevronLeft />
        </Button>
        <span className="px-1 text-xs tabular-nums" aria-live="polite">Page {current} of {pageCount}</span>
        <Button size="icon-xs" variant="ghost" aria-label="Next page" disabled={current === pageCount} onClick={() => setPage(current + 1)}>
          <ChevronRight />
        </Button>
        <Button size="icon-xs" variant="ghost" aria-label="Last page" disabled={current === pageCount} onClick={() => setPage(pageCount)}>
          <ChevronLast />
        </Button>
      </div>
      <pre key={current} tabIndex={0} aria-label="Inline message text" className="min-h-0 flex-1 overflow-auto overscroll-contain whitespace-pre-wrap wrap-anywhere p-3 font-mono text-xs leading-relaxed">
        {text.slice(boundaries[current - 1], boundaries[current])}
      </pre>
    </>
  )
}
