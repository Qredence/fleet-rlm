import { useEffect, useState } from 'react'
import { Button } from '@/components/ui/button'
import { errorMessage, type FleetApi, type ThreadResult } from '@/lib/api'

type ResultsProps = { api: FleetApi; projectId?: string; sessionId: string; refresh: () => void; visible: boolean; active: boolean }

export function ProjectResults({ visible, active, projectId, ...props }: ResultsProps) {
  return visible && projectId && !active ? <Results {...props} projectId={projectId} /> : null
}

function Results({ api, projectId, sessionId, refresh }: {
  api: FleetApi
  projectId: string
  sessionId: string
  refresh: () => void
}) {
  const [revision, setRevision] = useState(0)
  const [results, setResults] = useState<ThreadResult[]>([])
  const [retrying, setRetrying] = useState('')
  const [error, setError] = useState('')
  useEffect(() => {
    const controller = new AbortController()
    const { signal } = controller
    let timer: ReturnType<typeof setTimeout>
    async function read(attempt: number) {
      try {
        const rows = await api.threadResults(projectId, sessionId, signal)
        if (signal.aborted) return
        setResults(rows)
        if (rows.some((row) => row.published_id)) refresh()
        if (attempt < 4 && rows.some((row) => !row.published_id)) {
          timer = setTimeout(() => { void read(attempt + 1) }, 2000)
        }
      } catch (failure) {
        if (!signal.aborted) setError(errorMessage(failure))
      }
    }
    void read(0)
    return () => { controller.abort(); clearTimeout(timer) }
  }, [api, projectId, sessionId, refresh, revision])

  async function retry(id: string) {
    setRetrying(id)
    setError('')
    try {
      await api.retryResult(projectId, sessionId, id)
      setRevision((value) => value + 1)
    } catch (failure) {
      setError(errorMessage(failure))
    } finally {
      setRetrying('')
    }
  }

  if (!results.length && !error) return null
  return (
    <div role="status" className="max-h-28 overflow-auto px-4 py-1 text-sm text-muted-foreground">
      {results.filter((row) => !row.published_id || row.run_id === results[0]?.run_id).map((row) => (
        <div key={row.id} className="flex flex-wrap items-center gap-2">
          <span className="break-all">{row.path}</span>
          {row.published_id ? 'Shared with project' : (
            <>
              Saved to this thread
              <Button size="sm" variant="outline" disabled={Boolean(retrying)} onClick={() => { void retry(row.id) }}>
                {retrying === row.id ? 'Sharing…' : 'Retry sharing'}
              </Button>
            </>
          )}
        </div>
      ))}
      {error && <span role="alert">{error}</span>}
    </div>
  )
}
