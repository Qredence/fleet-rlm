import { useEffect, useRef, useState, type RefObject } from 'react'
import { Alert, AlertDescription } from '@/components/ui/alert'
import { Button } from '@/components/ui/button'
import { ApiError, errorMessage, type FleetApi, type ThreadResult } from '@/lib/api'
import { typeClass } from '@/lib/type-scale'
import { cn } from '@/lib/utils'

const POLL_BACKOFF_MS = [2000, 2000, 4000, 8000, 15000] as const

type ResultsProps = {
  api: FleetApi
  projectId?: string
  sessionId: string
  latestRunId?: string
  afterTurn: boolean
  archived: boolean
  refresh: () => void
  onPublished?: (id: string, revision: number) => void
  composerRef?: RefObject<HTMLTextAreaElement | null>
  visible: boolean
  active: boolean
}

function classifyInitialRows(rows: ThreadResult[], afterTurn: boolean, latestRunId?: string) {
  const seen = new Set<string>()
  const confirmed: string[] = []
  for (const row of rows) {
    if (!row.published_id) continue
    seen.add(row.published_id)
    if (afterTurn && row.run_id === latestRunId) confirmed.push(row.id)
  }
  return { seen, confirmed }
}

function findNewlyPublished(rows: ThreadResult[], seen: Set<string>) {
  const confirmed: string[] = []
  for (const row of rows) {
    if (!row.published_id || seen.has(row.published_id)) continue
    seen.add(row.published_id)
    confirmed.push(row.id)
  }
  return confirmed
}

function retryAriaLabel(row: ThreadResult, pathCounts: Map<string, number>) {
  return (pathCounts.get(row.path) ?? 0) > 1
    ? `Retry sharing ${row.path} (run ${row.run_id.slice(-6)})`
    : `Retry sharing ${row.path}`
}

function countPendingPaths(rows: ThreadResult[]) {
  const counts = new Map<string, number>()
  for (const row of rows) {
    if (!row.published_id) counts.set(row.path, (counts.get(row.path) ?? 0) + 1)
  }
  return counts
}

function ResultRow({
  row, archived, isSharing, retrying, label, onRetry,
}: {
  row: ThreadResult
  archived: boolean
  isSharing: boolean
  retrying: string
  label: string
  onRetry: (row: ThreadResult) => void
}) {
  const statusText = row.published_id
    ? 'Shared with project'
    : archived
      ? 'Saved to this thread · Project archived'
      : isSharing
        ? 'Sharing with project…'
        : 'Saved to this thread'
  const showRetry = !row.published_id && !archived && !isSharing
  return (
    <li className={cn(typeClass('caption'), 'flex flex-wrap items-center gap-2')}>
      <span className="break-all text-foreground">{row.path}</span>
      <span role="status" className="text-muted-foreground">{statusText}</span>
      {showRetry && (
        <Button
          type="button"
          data-result-retry={row.id}
          size="sm"
          variant="outline"
          className="pointer-coarse:h-11"
          aria-label={label}
          disabled={Boolean(retrying)}
          onClick={() => onRetry(row)}
        >
          {retrying === row.id ? 'Sharing…' : 'Retry sharing'}
        </Button>
      )}
    </li>
  )
}

function mergeConfirmed(prev: string[], next: string[]) {
  return next.length ? [...new Set([...prev, ...next])] : prev
}

function isReconcilableError(failure: unknown) {
  return failure instanceof ApiError && (failure.status === 404 || failure.status === 409)
}

function lostFocusedRetry(rows: ThreadResult[]) {
  const focusedId = (document.activeElement as HTMLElement | null)?.dataset.resultRetry
  return Boolean(focusedId && !rows.some((row) => row.id === focusedId && !row.published_id))
}

function shouldRestoreFocus(container: HTMLElement | null) {
  const activeEl = document.activeElement
  return !activeEl || activeEl === document.body || Boolean(container?.contains(activeEl))
}

export function ProjectResults({ visible, active, projectId, ...props }: ResultsProps) {
  return visible && projectId && !active ? <Results {...props} projectId={projectId} /> : null
}

function Results({
  api, projectId, sessionId, latestRunId, afterTurn, archived, refresh, onPublished, composerRef,
}: Omit<ResultsProps, 'visible' | 'active' | 'projectId'> & { projectId: string }) {
  const [revision, setRevision] = useState(0)
  const [results, setResults] = useState<ThreadResult[]>([])
  const [confirmedIds, setConfirmedIds] = useState<string[]>([])
  const [sharingIds, setSharingIds] = useState<string[]>([])
  const [graceActive, setGraceActive] = useState(afterTurn)
  const [pollFailed, setPollFailed] = useState(false)
  const [retrying, setRetrying] = useState('')
  const [error, setError] = useState('')

  const seenPublishedRef = useRef<Set<string> | null>(null)
  const pollControllerRef = useRef<AbortController | null>(null)
  const retryControllerRef = useRef<AbortController | null>(null)
  const mountedRef = useRef(true)
  const containerRef = useRef<HTMLElement>(null)
  const pendingFocusRef = useRef(false)
  const contextRef = useRef({ refresh, onPublished, afterTurn, latestRunId, archived })

  useEffect(() => {
    contextRef.current = { refresh, onPublished, afterTurn, latestRunId, archived }
  }, [refresh, onPublished, afterTurn, latestRunId, archived])

  useEffect(() => {
    mountedRef.current = true
    return () => {
      mountedRef.current = false
      retryControllerRef.current?.abort()
    }
  }, [])

  function markPublished(publishedId: string, rowId: string) {
    seenPublishedRef.current ??= new Set()
    if (!seenPublishedRef.current.has(publishedId)) {
      seenPublishedRef.current.add(publishedId)
      contextRef.current.refresh()
    }
    setConfirmedIds((ids) => mergeConfirmed(ids, [rowId]))
    setSharingIds((ids) => ids.filter((id) => id !== rowId))
    pendingFocusRef.current = true
  }

  function applyPolledRows(rows: ThreadResult[]) {
    const seen = seenPublishedRef.current
    if (seen === null) {
      const initial = classifyInitialRows(rows, contextRef.current.afterTurn, contextRef.current.latestRunId)
      seenPublishedRef.current = initial.seen
      if (initial.confirmed.length) {
        setConfirmedIds((prev) => mergeConfirmed(prev, initial.confirmed))
        contextRef.current.refresh()
      }
      return
    }
    const newlyPublished = findNewlyPublished(rows, seen)
    if (newlyPublished.length) {
      setConfirmedIds((prev) => mergeConfirmed(prev, newlyPublished))
      setSharingIds((prev) => prev.filter((id) => !newlyPublished.includes(id)))
      contextRef.current.refresh()
    }
  }

  useEffect(() => {
    const controller = new AbortController()
    pollControllerRef.current = controller
    const { signal } = controller
    let timer: ReturnType<typeof setTimeout> | undefined

    async function read(attempt: number) {
      try {
        const rows = await api.threadResults(projectId, sessionId, signal)
        if (signal.aborted || !mountedRef.current) return
        if (lostFocusedRetry(rows)) pendingFocusRef.current = true
        setResults(rows)
        setPollFailed(false)
        setError('')
        applyPolledRows(rows)
        const hasPending = rows.some((row) => !row.published_id)
        if (attempt >= 2) setGraceActive(false)
        if (!contextRef.current.archived && hasPending && attempt < POLL_BACKOFF_MS.length) {
          timer = setTimeout(() => { void read(attempt + 1) }, POLL_BACKOFF_MS[attempt])
        } else {
          if (hasPending) setGraceActive(false)
          setSharingIds([])
        }
      } catch (failure) {
        if (!signal.aborted && mountedRef.current) {
          setGraceActive(false)
          setSharingIds([])
          setPollFailed(true)
          setError(errorMessage(failure))
        }
      }
    }

    void read(0)
    return () => {
      controller.abort()
      if (timer !== undefined) clearTimeout(timer)
      if (pollControllerRef.current === controller) pollControllerRef.current = null
    }
  }, [api, projectId, sessionId, revision])

  useEffect(() => {
    if (!pendingFocusRef.current || retrying) return
    pendingFocusRef.current = false
    if (!shouldRestoreFocus(containerRef.current)) return
    const nextRetry = containerRef.current?.querySelector<HTMLButtonElement>('button[data-result-retry]:not(:disabled)')
    ;(nextRetry ?? composerRef?.current)?.focus()
  }, [results, sharingIds, retrying, composerRef])

  async function reconcile(row: ThreadResult, failure: unknown, signal: AbortSignal) {
    try {
      const rows = await api.threadResults(projectId, sessionId, signal)
      if (signal.aborted || !mountedRef.current) return
      const latest = rows.find((item) => item.id === row.id)
      setResults(rows)
      if (latest?.published_id) {
        markPublished(latest.published_id, row.id)
        setError('')
      } else if (!latest) {
        setSharingIds((ids) => ids.filter((id) => id !== row.id))
        setError('')
        pendingFocusRef.current = true
      } else {
        setError(errorMessage(failure))
      }
    } catch {
      if (!signal.aborted && mountedRef.current) setError(errorMessage(failure))
    }
  }

  async function retry(row: ThreadResult) {
    pollControllerRef.current?.abort()
    retryControllerRef.current?.abort()
    const controller = new AbortController()
    retryControllerRef.current = controller
    setGraceActive(false)
    setRetrying(row.id)
    setError('')
    try {
      const { file, pending } = await api.retryResult(projectId, sessionId, row.id, controller.signal)
      if (controller.signal.aborted || !mountedRef.current) return
      if (pending) {
        setSharingIds((ids) => mergeConfirmed(ids, [row.id]))
        pendingFocusRef.current = true
      } else {
        if (file.revision != null) contextRef.current.onPublished?.(projectId, file.revision)
        setResults((prev) => prev.map((item) => (item.id === row.id ? { ...item, published_id: file.id } : item)))
        markPublished(file.id, row.id)
      }
      setRevision((value) => value + 1)
    } catch (failure) {
      if (controller.signal.aborted || !mountedRef.current) return
      if (isReconcilableError(failure)) await reconcile(row, failure, controller.signal)
      else setError(errorMessage(failure))
    } finally {
      if (retryControllerRef.current === controller) retryControllerRef.current = null
      if (mountedRef.current) setRetrying('')
    }
  }

  const visibleRows = results.filter((row) => !row.published_id || confirmedIds.includes(row.id))
  if (!visibleRows.length && !error) return null
  const pathCounts = countPendingPaths(visibleRows)

  return (
    <section
      ref={containerRef}
      aria-label="Thread results"
      className="chat-content-rail flex max-h-28 shrink-0 flex-col gap-1.5 overflow-auto pb-2"
    >
      {visibleRows.length > 0 && (
        <ul className="flex flex-col gap-1">
          {visibleRows.map((row) => (
            <ResultRow
              key={row.id}
              row={row}
              archived={archived}
              isSharing={!row.published_id && !archived && (
                sharingIds.includes(row.id) || (afterTurn && graceActive && row.run_id === latestRunId)
              )}
              retrying={retrying}
              label={retryAriaLabel(row, pathCounts)}
              onRetry={(target) => { void retry(target) }}
            />
          ))}
        </ul>
      )}
      {error && (
        <Alert variant="destructive">
          <AlertDescription className="flex flex-wrap items-center gap-2">
            <span>{error}</span>
            {(!visibleRows.length || pollFailed) && (
              <Button
                type="button"
                size="sm"
                variant="outline"
                className="pointer-coarse:h-11"
                onClick={() => {
                  setPollFailed(false)
                  setError('')
                  setRevision((value) => value + 1)
                }}
              >
                Retry
              </Button>
            )}
          </AlertDescription>
        </Alert>
      )}
    </section>
  )
}
