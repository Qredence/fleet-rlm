import { ChevronLeft, ChevronRight } from 'lucide-react'
import type { PPTXViewer } from 'pptxviewjs'
import { useEffect, useRef, useState, type KeyboardEvent } from 'react'
import { Alert, AlertDescription } from '@/components/ui/alert'
import { Button } from '@/components/ui/button'
import { errorMessage } from '@/lib/api'

export function PptxPreview({ bytes }: { bytes: Uint8Array }) {
  const canvasRef = useRef<HTMLCanvasElement>(null)
  const viewerRef = useRef<PPTXViewer | null>(null)
  const renderChainRef = useRef<Promise<void>>(Promise.resolve())
  const [loaded, setLoaded] = useState(false)
  const [slideCount, setSlideCount] = useState(0)
  const [slideIndex, setSlideIndex] = useState(0)
  const [ready, setReady] = useState(false)
  const [error, setError] = useState('')

  useEffect(() => {
    let closed = false
    let instance: PPTXViewer | undefined

    async function load() {
      viewerRef.current = null
      setLoaded(false)
      setSlideCount(0)
      setSlideIndex(0)
      setReady(false)
      setError('')
      const { PPTXViewer: Viewer } = await import('pptxviewjs')
      if (closed) return
      instance = new Viewer({
        slideSizeMode: 'fit',
        autoRenderFirstSlide: false,
        autoChartRerenderDelayMs: 0,
      })
      await instance.loadFile(bytes.slice())
      if (closed) {
        instance.destroy()
        return
      }
      viewerRef.current = instance
      setSlideCount(instance.getSlideCount())
      setLoaded(true)
    }

    void load().catch((failure) => {
      if (!closed) setError(errorMessage(failure))
    })
    return () => {
      closed = true
      viewerRef.current = null
      instance?.destroy()
    }
  }, [bytes])

  useEffect(() => {
    const canvas = canvasRef.current
    const activeViewer = viewerRef.current
    if (!loaded || !activeViewer || slideCount === 0 || !canvas) return
    let closed = false

    const run = renderChainRef.current.then(async () => {
      if (closed || viewerRef.current !== activeViewer) return
      setReady(false)
      setError('')
      // PptxViewJS reads inline logical dimensions during render and persists them onto style.width/height,
      // which overrides Tailwind's h-auto and stretches the slide vertically in narrow panes.
      canvas.style.width = '1280px'
      canvas.style.height = '720px'
      try {
        await activeViewer.renderSlide(slideIndex, canvas)
      } finally {
        if (!closed && viewerRef.current === activeViewer) {
          canvas.style.width = ''
          canvas.style.height = ''
        }
      }
      if (!closed && viewerRef.current === activeViewer) setReady(true)
    })
    renderChainRef.current = run.catch(() => {})
    void run.catch((failure) => {
      if (!closed && viewerRef.current === activeViewer) setError(errorMessage(failure))
    })
    return () => {
      closed = true
    }
  }, [loaded, slideCount, slideIndex])

  function handleKeyDown(event: KeyboardEvent<HTMLDivElement>) {
    if (slideCount <= 1) return
    if (event.key === 'ArrowLeft' && slideIndex > 0) {
      event.preventDefault()
      setSlideIndex(slideIndex - 1)
    } else if (event.key === 'ArrowRight' && slideIndex < slideCount - 1) {
      event.preventDefault()
      setSlideIndex(slideIndex + 1)
    }
  }

  const isLoadingDeck = !loaded && !error
  const isEmptyDeck = loaded && slideCount === 0 && !error

  return (
    <div
      role="region"
      aria-label="Presentation preview"
      tabIndex={0}
      onKeyDown={handleKeyDown}
      className="flex min-w-0 flex-col outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-inset"
    >
      {slideCount > 1 && !error && (
        <div className="flex items-center justify-center gap-3 border-b px-2 py-1">
          <Button
            variant="ghost"
            size="icon-sm"
            aria-label="Previous slide"
            disabled={slideIndex === 0}
            onClick={() => setSlideIndex(slideIndex - 1)}
          >
            <ChevronLeft />
          </Button>
          <span className="text-xs tabular-nums" aria-live="polite">
            Slide {slideIndex + 1} of {slideCount}
          </span>
          <Button
            variant="ghost"
            size="icon-sm"
            aria-label="Next slide"
            disabled={slideIndex >= slideCount - 1}
            onClick={() => setSlideIndex(slideIndex + 1)}
          >
            <ChevronRight />
          </Button>
        </div>
      )}
      <div className="grid max-h-[62dvh] place-items-center overflow-auto bg-muted p-2 sm:p-4">
        {error && <Alert variant="destructive"><AlertDescription>{error}</AlertDescription></Alert>}
        {isLoadingDeck && <p role="status" className="p-4 text-muted-foreground">Loading presentation…</p>}
        {isEmptyDeck && <p className="p-4 text-muted-foreground">This presentation has no slides.</p>}
        {!isLoadingDeck && !isEmptyDeck && !ready && !error && (
          <p role="status" className="p-4 text-muted-foreground">Rendering slide…</p>
        )}
        <canvas
          ref={canvasRef}
          width={1280}
          height={720}
          hidden={!ready || Boolean(error) || slideCount === 0}
          role="img"
          aria-label={`Slide ${slideIndex + 1}`}
          className="office-preview-paper h-auto max-w-full shadow-sm"
        />
      </div>
    </div>
  )
}
