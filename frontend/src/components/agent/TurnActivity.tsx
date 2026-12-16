import { AlertCircle, Brain, Cpu, Database, FolderOpen, FolderUp, Globe, Layers, SquareTerminal, Wrench } from 'lucide-react'
import { useEffect, useState } from 'react'
import { Link } from 'react-router'
import { Button } from '@/components/ui/button'
import { CodeBlock, CodeBlockContent, CodeBlockHeader, CodeBlockTitle } from '@/components/ui/code-block'
import { errorMessage, type Memory } from '@/lib/api'
import type { RunActivity, TurnDetails, WebCall } from '@/lib/messages'
import { runActivityTitle } from '@/lib/run-activity'
import { EvidenceSections } from './ExecutionEvidence'
import {
  Trace, TraceCollapsible, TraceCollapsibleContent, TraceCollapsibleTrigger, TraceDescription, TraceIcon, TraceLine, TraceTitle,
} from '@/components/ui/trace'

const webOutcomes: Record<WebCall['outcome'], string> = {
  running: 'Running',
  results: 'Results found',
  no_results: 'No results',
  opened: 'Page opened',
  truncated: 'Page opened, extract truncated',
  failed: 'Failed',
  exhausted: 'Allowance exhausted',
  reused: 'Reused truncated extract · no provider request',
  suppressed: 'Repeat open suppressed · no provider request',
  interrupted: 'Interrupted',
}

const completionLabels: Record<TurnDetails['completion'], string> = {
  submit: 'Submitted by the RLM',
  iteration_limit: 'Iteration limit reached, answer extracted from trajectory',
  unknown: 'Unavailable',
  failed: 'Failed',
  timeout: 'Timed out',
  cancelled: 'Cancelled',
}

function turnTitle(completion?: TurnDetails['completion']) {
  return completion === 'failed' || completion === 'timeout' || completion === 'cancelled'
    ? `Turn details · ${completionLabels[completion]}`
    : 'Turn details'
}

function elapsed(ms: number) {
  return ms < 1000 ? `${ms} ms` : `${(ms / 1000).toFixed(1)} s`
}

const runtimeIcons = {
  sandbox: Cpu,
  worker: SquareTerminal,
  skill_route: Layers,
  skill_context: Layers,
  skill_tool: Wrench,
  memory: Database,
  project_file: FolderOpen,
  project_catalog: FolderOpen,
  project_search: Database,
  project_excerpt: Layers,
  predict: Brain,
  model: Brain,
  output_parse: AlertCircle,
  publish: FolderUp,
  omitted: Layers,
} satisfies Record<RunActivity['kind'], typeof Brain>

export function RunActivityRow({ row, childrenByParent, preview }: {
  row: RunActivity
  childrenByParent: Map<string, RunActivity[]>
  preview: (path: string) => void
}) {
  const Icon = runtimeIcons[row.kind]
  const children = childrenByParent.get(row.id) ?? []
  const line = (
    <TraceLine status={row.status === 'running' ? 'running' : row.status === 'failed' || row.status === 'interrupted' ? 'error' : undefined}>
      <TraceIcon><Icon /></TraceIcon>
      <TraceTitle className="whitespace-normal">{runActivityTitle(row)}</TraceTitle>
      {row.elapsed_ms !== null && <TraceDescription>{elapsed(row.elapsed_ms)}</TraceDescription>}
    </TraceLine>
  )
  const modelDetails = row.kind === 'model' && row.status !== 'running'
  if (!children.length && !modelDetails && !row.evidence) return line

  return (
    <TraceCollapsible>
      <TraceCollapsibleTrigger>{line}</TraceCollapsibleTrigger>
      <TraceCollapsibleContent>
        {row.evidence && <EvidenceSections evidence={row.evidence} preview={preview} predict={row.kind === 'predict'} />}
        {children.length > 0 && (
          <Trace>{children.map(child => <RunActivityRow key={child.id} row={child} childrenByParent={childrenByParent} preview={preview} />)}</Trace>
        )}
        {modelDetails && (
          <dl className="grid grid-cols-[auto_minmax(0,1fr)] gap-x-4 gap-y-1 text-sm">
            {row.model && <><dt className="text-muted-foreground">Model</dt><dd>{row.model}</dd></>}
            {row.cached ? <><dt className="text-muted-foreground">Usage</dt><dd>Served from cache</dd></> : <>
              <dt className="text-muted-foreground">Input tokens</dt><dd>{row.input_tokens?.toLocaleString() ?? 'Unavailable'}</dd>
              <dt className="text-muted-foreground">Output tokens</dt><dd>{row.output_tokens?.toLocaleString() ?? 'Unavailable'}</dd>
            </>}
          </dl>
        )}
      </TraceCollapsibleContent>
    </TraceCollapsible>
  )
}

export function WebResearchActivity({ calls, live }: { calls: WebCall[]; live: boolean }) {
  const usage = calls.reduce<WebCall | undefined>((latest, call) => {
    if (call.used === null || (latest?.used ?? -1) > call.used) return latest
    return call
  }, undefined)
  const running = live && calls.some((call) => call.outcome === 'running')

  return (
    <TraceCollapsible defaultOpen={running}>
      <TraceCollapsibleTrigger>
        <TraceLine status={running ? 'running' : undefined}>
          <TraceIcon><Globe /></TraceIcon>
          <TraceTitle>
            Web research{usage ? ` · ${usage.used} of ${usage.limit} requests used` : ''}
          </TraceTitle>
        </TraceLine>
      </TraceCollapsibleTrigger>
      <TraceCollapsibleContent>
        <ul className="divide-y text-sm">
          {calls.map((call) => (
            <li key={call.id} className="grid min-w-0 gap-1 py-2">
              <div className="flex flex-wrap gap-x-2">
                <span className="font-medium">{call.tool === 'web_search' ? 'Search' : 'Open page'}</span>
                <span className="text-muted-foreground">
                  {webOutcomes[!live && call.outcome === 'running' ? 'interrupted' : call.outcome]}
                  {call.elapsed_ms === null ? '' : ` · ${elapsed(call.elapsed_ms)}`}
                </span>
              </div>
              {call.target && <span className="wrap-anywhere">{call.target}</span>}
            </li>
          ))}
        </ul>
      </TraceCollapsibleContent>
    </TraceCollapsible>
  )
}

export type TraceLinkResolver = (id: string, signal: AbortSignal) => Promise<{ url: string | null }>

function VerifiedTraceLink({ traceId, resolve }: { traceId: string; resolve: TraceLinkResolver }) {
  const [url, setUrl] = useState<string | null>(null)

  useEffect(() => {
    const controller = new AbortController()
    let retry: ReturnType<typeof setTimeout>
    async function check(remaining: number) {
      const result = await resolve(traceId, controller.signal).catch(() => null)
      if (controller.signal.aborted) return
      if (result?.url) setUrl(result.url)
      else if (remaining > 0) retry = setTimeout(() => void check(remaining - 1), 1000)
    }
    void check(2)
    return () => {
      controller.abort()
      clearTimeout(retry)
    }
  }, [traceId, resolve])

  return url && (
    <a className="text-sm underline" href={url} target="_blank" rel="noreferrer">Open in MLflow</a>
  )
}

export function TurnDetailsActivity({ details, submissions = [], refine, resolveTraceLink }: {
  details?: TurnDetails
  submissions?: unknown[]
  refine?: () => Promise<Memory | null>
  resolveTraceLink?: TraceLinkResolver
}) {
  const [open, setOpen] = useState(false)
  const traceId = details?.trace_url?.match(/[?&]traceId=(tr-[a-f0-9]{32})$/)?.[1]
  const [memory, setMemory] = useState<Memory | null>()
  const [refining, setRefining] = useState(false)
  const [error, setError] = useState('')
  const canRefine = refine && details?.runtime === 'dspy.RLM'
    && ['submit', 'iteration_limit', 'unknown'].includes(details.completion)

  async function requestRefinement() {
    if (!refine || refining) return
    setError('')
    setRefining(true)
    try {
      setMemory(await refine())
    } catch (failure) {
      setError(errorMessage(failure))
    } finally {
      setRefining(false)
    }
  }

  return (
    <TraceCollapsible open={open} onOpenChange={setOpen}>
      <TraceCollapsibleTrigger>
        <TraceLine>
          <TraceIcon><SquareTerminal /></TraceIcon>
          <TraceTitle>{turnTitle(details?.completion)}</TraceTitle>
        </TraceLine>
      </TraceCollapsibleTrigger>
      <TraceCollapsibleContent>
        {details && <dl className="grid grid-cols-[auto_minmax(0,1fr)] gap-x-4 gap-y-1 text-sm">
          <dt className="text-muted-foreground">Runtime</dt>
          <dd>{details.runtime ?? 'RLM did not start'}</dd>
          <dt className="text-muted-foreground">Root actions</dt><dd>{details.root_actions}</dd>
          <dt className="text-muted-foreground">Child RLMs started</dt><dd>{details.child_rlms}</dd>
          <dt className="text-muted-foreground">Sub-LM queries</dt><dd>{details.sub_lm_queries}</dd>
          {details.elapsed_ms !== null && <>
            <dt className="text-muted-foreground">RLM elapsed</dt><dd>{elapsed(details.elapsed_ms)}</dd>
          </>}
          <dt className="text-muted-foreground">Completion</dt><dd>{completionLabels[details.completion]}</dd>
        </dl>}
        {submissions.map((submission, index) => (
          <CodeBlock key={index} size="sm" className="mt-2">
            <CodeBlockHeader><CodeBlockTitle>Submission</CodeBlockTitle></CodeBlockHeader>
            <CodeBlockContent wrap className="max-h-80">
              {typeof submission === 'string' ? submission : JSON.stringify(submission, null, 2)}
            </CodeBlockContent>
          </CodeBlock>
        ))}
        <div className="mt-2 flex flex-wrap items-center gap-2">
          {open && traceId && resolveTraceLink && (
            <VerifiedTraceLink key={traceId} traceId={traceId} resolve={resolveTraceLink} />
          )}
          {canRefine && (memory === undefined ? (
            <Button variant="outline" size="sm" disabled={refining} onClick={() => void requestRefinement()}>
              {refining ? 'Refining…' : 'Refine this turn'}
            </Button>
          ) : memory ? (
            <Link className="text-sm underline" to={`/memories?session_id=${memory.session_id}&memory_id=${memory.id}`}>
              Review memory
            </Link>
          ) : <span role="status" className="text-sm">No grounded memory could be saved from this turn.</span>)}
        </div>
        {error && <p role="alert" className="mt-1 text-sm text-destructive">{error}</p>}
      </TraceCollapsibleContent>
    </TraceCollapsible>
  )
}
