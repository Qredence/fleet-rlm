import { AlertCircle, Brain, Cpu, Database, FolderOpen, FolderUp, Globe, Layers, SquareTerminal } from 'lucide-react'
import { useState } from 'react'
import { Link } from 'react-router'
import { Button } from '@/components/ui/button'
import { CodeBlock, CodeBlockContent } from '@/components/ui/code-block'
import { errorMessage, type Memory } from '@/lib/api'
import type { RunActivity, TurnDetails, WebCall } from '@/lib/messages'
import { runActivityTitle } from '@/lib/run-activity'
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

function turnTitle(completion: TurnDetails['completion']) {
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
  const { outputs, artifacts = [], truncated } = row.evidence ?? {}
  const line = (
    <TraceLine status={row.status === 'running' ? 'running' : row.status === 'failed' || row.status === 'interrupted' ? 'error' : undefined}>
      <TraceIcon><Icon /></TraceIcon>
      <TraceTitle className="whitespace-normal">{runActivityTitle(row)}</TraceTitle>
      {row.elapsed_ms !== null && <TraceDescription>{elapsed(row.elapsed_ms)}</TraceDescription>}
    </TraceLine>
  )
  if (!children.length && !outputs && !artifacts.length && !truncated) return line

  return (
    <TraceCollapsible>
      <TraceCollapsibleTrigger>{line}</TraceCollapsibleTrigger>
      <TraceCollapsibleContent>
        <Trace>
          {outputs !== undefined && (
            <CodeBlock size="sm"><CodeBlockContent wrap className="max-h-80">{JSON.stringify(outputs, null, 2)}</CodeBlockContent></CodeBlock>
          )}
          {artifacts.map((path) => <Button key={path} variant="link" size="sm" className="self-start" onClick={() => preview(path)}>{path}</Button>)}
          {truncated && <p className="text-sm">Some recorded values were truncated.</p>}
          {children.map((child) => <RunActivityRow key={child.id} row={child} childrenByParent={childrenByParent} preview={preview} />)}
        </Trace>
      </TraceCollapsibleContent>
    </TraceCollapsible>
  )
}

export function WebCallRow({ call, live }: { call: WebCall; live: boolean }) {
  const running = call.outcome === 'running'
  const outcome = webOutcomes[running && !live ? 'interrupted' : call.outcome]
  return (
    <TraceLine status={running && live ? 'running' : call.outcome === 'failed' ? 'error' : undefined}>
      <TraceIcon><Globe /></TraceIcon>
      <TraceTitle className="whitespace-normal wrap-anywhere">
        {[call.tool === 'web_search' ? 'Web search' : 'Open page', call.target, outcome].filter(Boolean).join(' · ')}
      </TraceTitle>
      {call.elapsed_ms !== null && <TraceDescription>{elapsed(call.elapsed_ms)}</TraceDescription>}
    </TraceLine>
  )
}

export function TurnDetailsActivity({ details, refine }: {
  details: TurnDetails
  refine?: () => Promise<Memory | null>
}) {
  const [memory, setMemory] = useState<Memory | null>()
  const [refining, setRefining] = useState(false)
  const [error, setError] = useState('')
  const canRefine = refine && details.runtime === 'dspy.RLM'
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
    <TraceCollapsible>
      <TraceCollapsibleTrigger>
        <TraceLine>
          <TraceIcon><SquareTerminal /></TraceIcon>
          <TraceTitle>{turnTitle(details.completion)}</TraceTitle>
        </TraceLine>
      </TraceCollapsibleTrigger>
      <TraceCollapsibleContent>
        <dl className="grid grid-cols-[auto_minmax(0,1fr)] gap-x-4 gap-y-1 text-sm">
          <dt className="text-muted-foreground">Runtime</dt>
          <dd>{details.runtime ?? 'RLM did not start'}</dd>
          <dt className="text-muted-foreground">Root actions</dt><dd>{details.root_actions}</dd>
          <dt className="text-muted-foreground">Child RLMs started</dt><dd>{details.child_rlms}</dd>
          <dt className="text-muted-foreground">Sub-LM queries</dt><dd>{details.sub_lm_queries}</dd>
          {details.elapsed_ms !== null && <>
            <dt className="text-muted-foreground">RLM elapsed</dt><dd>{elapsed(details.elapsed_ms)}</dd>
          </>}
          <dt className="text-muted-foreground">Completion</dt><dd>{completionLabels[details.completion]}</dd>
        </dl>
        {canRefine && <div className="mt-2">
          {memory === undefined ? (
            <Button variant="outline" size="sm" disabled={refining} onClick={() => void requestRefinement()}>
              {refining ? 'Saving…' : 'Save as procedure'}
            </Button>
          ) : memory ? (
            <Link className="text-sm underline" to={`/memories?session_id=${memory.origin_session_id}&memory_id=${memory.id}`}>
              Review procedure
            </Link>
          ) : <span role="status" className="text-sm">Fleet found no procedure to save in this turn.</span>}
        </div>}
        {error && <p role="alert" className="mt-1 text-sm text-destructive">{error}</p>}
      </TraceCollapsibleContent>
    </TraceCollapsible>
  )
}
