import { Activity, Brain, FolderDown } from 'lucide-react'
import { useState, type ComponentProps } from 'react'
import Markdown, { type Components, type ExtraProps, type Options } from 'react-markdown'
import remarkGfm from 'remark-gfm'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import {
  Trace, TraceCollapsible, TraceCollapsibleContent, TraceCollapsibleTrigger, TraceIcon, TraceLine, TraceTitle,
} from '@/components/ui/trace'
import { followMarkdownFragment } from '@/lib/markdown-fragments'
import type { Memory } from '@/lib/api'
import type { FleetPart, RecordedSpan, RunActivity } from '@/lib/messages'
import { runActivityTitle } from '@/lib/run-activity'
import { isInlineDocument } from '@/lib/workspace-browser'
import { FileTree } from './FileTree'
import { RecordedTrace } from './ExecutionEvidence'
import { PythonToolTrace } from './PythonToolTrace'
import { SubagentTrace } from './SubagentTrace'
import { RunActivityRow, TurnDetailsActivity, WebResearchActivity, type TraceLinkResolver } from './TurnActivity'

function ChatMarkdownLink({ node: _node, href, children, ...props }: ComponentProps<'a'> & ExtraProps) {
  const opensNewTab = /^(?:https?:|\/\/)/i.test(href ?? '')
  return (
    <a {...props} href={href} target={opensNewTab ? '_blank' : undefined}
      rel={opensNewTab ? 'noopener noreferrer' : undefined}>
      {children}
      {opensNewTab && <span className="sr-only"> (opens in a new tab)</span>}
    </a>
  )
}

const chatMarkdown = {
  skipHtml: true,
  remarkPlugins: [remarkGfm],
  components: {
    a: ChatMarkdownLink,
    // Keep descriptions readable without loading resources from message content.
    img: ({ alt }) => alt || null,
  },
} satisfies Options

type ActionPart = Extract<FleetPart, { type: 'data-web-call' | 'tool-subagent' | 'tool-python_exec' }>

// Saved turns from before `requested` was recorded spend a request on these outcomes.
const spendingOutcomes = ['results', 'no_results', 'opened', 'truncated']

const inlineMarkdownLimit = 16_384
const inlineExcerptLength = 240
type SourceDownload = (id: string, path: string) => Promise<void>

function addMemorySources(row: RunActivity, links: Map<string, React.ReactNode>) {
  const outputs = row.evidence?.outputs as Record<string, unknown> | undefined
  const supplied = outputs?.['Supplied sources']
  if (Array.isArray(supplied)) for (const item of supplied) {
    if (typeof item?.memory_id !== 'string') continue
    links.set(item.memory_id, <a className="underline" href={`#/memories?memory_id=${encodeURIComponent(item.memory_id)}`}>Supplied {item.scope} {item.kind} · {item.memory_id.slice(-8)}</a>)
  }
}

function TurnSources({ rows, download, answer }: { rows: RunActivity[]; download: SourceDownload; answer: string }) {
  const [failed, setFailed] = useState(false)
  const links = new Map<string, React.ReactNode>()
  for (const row of rows) {
    if (row.status !== 'completed') continue
    if (row.kind === 'project_file' && row.file_id && row.path && !links.has(row.file_id)) {
      const { file_id: id, path } = row
      links.set(id, <button type="button" className="text-left underline underline-offset-2" onClick={() => {
        setFailed(false)
        void download(id, path).catch(() => setFailed(true))
      }}>Download {path} · rev {row.revision} · {row.freshness}{row.selected ? ' · selected' : ' · discovered'}</button>)
    }
    if (row.kind === 'project_excerpt' && row.thread_id && row.exchange_id) {
      const href = `#/sessions/${row.thread_id}?run=${row.exchange_id}`
      if (!answer.includes(href)) links.set(href, <a className="underline" href={href}>Consulted thread · {row.thread_id.slice(-8)}</a>)
    }
    if (row.kind === 'memory') {
      addMemorySources(row, links)
    }
  }
  if (!links.size) return null
  return <section aria-label="Sources" className="mt-2 space-y-1 text-xs text-muted-foreground">
    <strong>Sources</strong>
    {[...links].map(([key, link]) => <div key={key} className="wrap-anywhere">{link}</div>)}
    {failed && <p role="alert">This version could not be downloaded.</p>}
  </section>
}

function Usage({ rows, errors, elapsed }: { rows: RunActivity[]; errors: number; elapsed?: number | null }) {
  const models = rows.filter(row => row.kind === 'model')
  const tools = rows.filter(row => row.kind.startsWith('project_'))
  return <div className="space-y-1 text-xs text-muted-foreground">
    {(['primary', 'decision', 'submodel'] as const).map(role => {
      const calls = models.filter(row => row.role === role)
      if (!calls.length) return null
      const tokens = (field: 'input_tokens' | 'output_tokens') => calls.some(row => row[field] == null) ? '—' : calls.reduce((n, row) => n + (row[field] ?? 0), 0).toLocaleString()
      return <p key={role}>{role} · {calls.length} calls · {tokens('input_tokens')} tokens in · {tokens('output_tokens')} out</p>
    })}
    <p>{tools.length} project operations · {new Set(tools.map(row => row.file_id).filter(Boolean)).size} unique files · {errors} recovered errors{elapsed != null && ` · ${(elapsed / 1000).toFixed(1)} s`}</p>
    {rows.some(row => row.kind === 'omitted') && <p>Some activity was omitted. Counts are partial.</p>}
  </div>
}

export function MessageParts({ downloadSource, parts, live = false, openInline, preview, download, refine, resolveTraceLink, loadRecordedTrace }: {
  downloadSource?: SourceDownload
  parts: FleetPart[]
  live?: boolean
  openInline?: (index: number, trigger: HTMLButtonElement) => void
  preview: (path: string) => void
  download: (path: string) => void
  refine?: () => Promise<Memory | null>
  resolveTraceLink?: TraceLinkResolver
  loadRecordedTrace?: (signal: AbortSignal) => Promise<{ spans: RecordedSpan[] }>
}) {
  const [activityOpen, setActivityOpen] = useState<boolean>()
  const submissionMarkers = new Set(parts.flatMap((part) =>
    part.type === 'data-python-submission' ? [part.data.tool_call_id] : [],
  ))
  const submissions = new Map(parts.flatMap((part) =>
    part.type === 'tool-python_exec' && part.state === 'output-available'
      && part.preliminary !== true && submissionMarkers.has(part.toolCallId)
      ? [[part.toolCallId, part.output] as const] : [],
  ))
  const latestTree = parts.findLast((part) => part.type === 'data-file-tree')
  const publishedArtifacts = latestTree?.data.files.filter(file => file.kind === 'artifact') ?? []
  const answerComponents: Components = {
    ...chatMarkdown.components,
    a: ({ href, children, ...attributes }) => {
      const path = href?.replace(/^\/workspace\//, '')
      const source = isInlineDocument(path)
      if (!source && !path?.startsWith('artifacts/')) return <ChatMarkdownLink {...attributes} href={href}>{children}</ChatMarkdownLink>
      const candidates = source ? latestTree?.data.files : publishedArtifacts
      const artifact = candidates?.find(file => (
        file.path === path || file.path.split('/').map(encodeURIComponent).join('/') === path
      ))
      if (!artifact) return <span>{children}</span>
      return (
        <button type="button" className="inline cursor-pointer text-left text-primary underline underline-offset-4"
          onClick={() => preview(artifact.path)}>{children}</button>
      )
    },
  }
  const submittedPaths = new Set<string>()
  let hasArtifactList = false
  for (const output of submissions.values()) {
    if (typeof output !== 'object' || !Array.isArray(output.artifact_paths)) continue
    hasArtifactList = true
    for (const path of output.artifact_paths) {
      if (typeof path === 'string') submittedPaths.add(path.replace(/^\/workspace\//, ''))
    }
  }
  const details = parts.find((part) => part.type === 'data-turn-details')
  const isAction = (part: FleetPart): part is ActionPart => part.type === 'data-web-call' || part.type === 'tool-subagent'
    || (part.type === 'tool-python_exec' && !submissions.has(part.toolCallId))
  const actions = parts.filter(isAction)
  const runtime = new Map(parts.flatMap(part => part.type === 'data-run-activity' ? [[part.data.id, part] as const] : []))
  const recordedTrace = !live && details?.data.trace_url ? loadRecordedTrace : undefined
  const childrenByParent = new Map<string, RunActivity[]>()
  for (const { data } of runtime.values()) {
    if (data.parent_id && runtime.has(data.parent_id)) {
      const children = childrenByParent.get(data.parent_id) ?? []
      children.push(data)
      childrenByParent.set(data.parent_id, children)
    }
  }
  function adjacent(index: number, direction: -1 | 1) {
    let next = index + direction
    while (parts[next]?.type === 'data-run-activity') next += direction
    return next
  }
  const activity = parts.map((part, index) => ({ part, index })).filter(({ part, index }) => {
    if (part.type === 'data-run-activity') {
      return runtime.get(part.data.id) === part && (!part.data.parent_id || !runtime.has(part.data.parent_id))
    }
    if (part.type !== 'reasoning') return isAction(part)
    const next = parts[adjacent(index, 1)]
    return next?.type !== 'tool-python_exec' || submissions.has(next.toolCallId)
  })
  const recordedSubmissions = [...runtime.values()].filter(({ data }) => data.evidence?.python?.submission).length
  const webCalls = actions.filter((part) => part.type === 'data-web-call')
  // `used` is the turn-wide allowance shared with child agents, so count this scope's own requests.
  const providerRequests = webCalls.filter(({ data }) => data.requested ?? spendingOutcomes.includes(data.outcome)).length
  const models = [...runtime.values()].filter(({ data }) => data.kind === 'model')
  const counts = [
    [actions.filter((part) => part.type === 'tool-python_exec').length + Math.min(recordedSubmissions, submissions.size), 'Python action'],
    [providerRequests, 'web request'],
    [webCalls.filter(({ data }) => data.outcome === 'reused').length, 'web reuse'],
    [webCalls.filter(({ data }) => data.outcome === 'suppressed').length, 'suppressed web open'],
    [actions.filter((part) => part.type === 'tool-subagent').length, 'delegated action'],
    [models.filter(({ data }) => data.status === 'completed').length, 'model call'],
    [models.filter(({ data }) => data.status === 'failed').length, 'failed model call'],
  ] as const
  const answered = parts.some((part) => part.type === 'text' && part.text.trim())
    && (!details || !['failed', 'timeout', 'cancelled'].includes(details.data.completion))
  const recovered = !live && answered ? actions.filter((part, index) => {
    const failed = part.type === 'data-web-call' ? part.data.outcome === 'failed' : part.state === 'output-error'
    return failed && actions.slice(index + 1).some((later) => {
      if (later.type !== part.type) return false
      return later.type === 'data-web-call'
        ? ['results', 'no_results', 'opened', 'truncated', 'reused'].includes(later.data.outcome)
        : later.state === 'output-available' && later.preliminary !== true
    })
  }).length : 0
  const runtimeRecoveries = [...runtime.values()].filter(({ data }) => data.status === 'recovered').length
  const summary = [...counts, [recovered + runtimeRecoveries, 'recovered error'] as const]
    .flatMap(([count, label]) => count ? [`${count} ${label}${count === 1 ? '' : 's'}`] : [])
  const current = parts.findLast((part) => {
    if (part.type === 'data-run-activity') return runtime.get(part.data.id) === part && part.data.status === 'running'
    if (!isAction(part)) return false
    return part.type === 'data-web-call' ? part.data.outcome === 'running'
      : part.state === 'input-streaming' || part.state === 'input-available'
        || (part.state === 'output-available' && part.preliminary === true)
  })
  const liveLabel = current?.type === 'tool-python_exec' ? 'Running Python'
    : current?.type === 'data-web-call' ? 'Researching the web'
      : current?.type === 'tool-subagent' ? 'Delegating'
        : current?.type === 'data-run-activity' ? runActivityTitle(current.data) : 'Working'

  function renderPart(part: FleetPart, index: number) {
    switch (part.type) {
      case 'data-skills':
        return part.data.skills.length > 0 && (
          <div key={part.id ?? index} className="flex flex-wrap gap-1.5" aria-label="Activated skills">
            {part.data.skills.map(({ name, score, source }) => (
              <Badge key={name} variant="secondary">
                @{name} {source === 'pinned' ? (
                  <span title="Pinned by you">Pinned</span>
                ) : (
                  <span title="Skill score">{Math.round(score * 100)}%</span>
                )}
              </Badge>
            ))}
          </div>
        )
      case 'data-web-call':
        return <WebResearchActivity key={part.id} calls={[part.data]} live={live} />
      case 'data-run-activity':
        return <RunActivityRow key={part.id ?? part.data.id} row={part.data} childrenByParent={childrenByParent} preview={preview} />
      case 'reasoning': {
        const streaming = live && part.state === 'streaming'
        return (
          <TraceCollapsible key={`${index}:${streaming}`} defaultOpen={streaming}>
            <TraceCollapsibleTrigger>
              <TraceLine status={streaming ? 'running' : undefined}>
                <TraceIcon><Brain /></TraceIcon>
                <TraceTitle>{streaming ? 'Reasoning' : 'Reasoning notes'}</TraceTitle>
              </TraceLine>
            </TraceCollapsibleTrigger>
            <TraceCollapsibleContent>
              <div className="markdown text-sm" onClick={followMarkdownFragment}><Markdown {...chatMarkdown}>{part.text}</Markdown></div>
            </TraceCollapsibleContent>
          </TraceCollapsible>
        )
      }
      case 'tool-python_exec': {
        const previousIndex = adjacent(index, -1)
        const previous = parts[previousIndex]
        return <PythonToolTrace key={part.toolCallId} part={part} live={live}>
          {previous?.type === 'reasoning' && renderPart(previous, previousIndex)}
        </PythonToolTrace>
      }
      case 'tool-subagent':
        return (
          <SubagentTrace key={part.toolCallId} part={part} live={live}>
            {part.state === 'output-available' && (
              <MessageParts parts={part.output.parts} live={live && part.preliminary === true} preview={preview} download={download} />
            )}
          </SubagentTrace>
        )
      case 'data-file-tree': {
        if (part !== latestTree || (live && !hasArtifactList)) return null
        const artifacts = publishedArtifacts.filter((file) =>
          !hasArtifactList || submittedPaths.has(file.path.replace(/^\/workspace\//, '')))
        return artifacts.length > 0 && (
          <TraceCollapsible key={part.id ?? index} defaultOpen>
            <TraceCollapsibleTrigger>
              <TraceLine><TraceIcon><FolderDown /></TraceIcon><TraceTitle>Artifacts</TraceTitle></TraceLine>
            </TraceCollapsibleTrigger>
            <TraceCollapsibleContent><FileTree files={artifacts} preview={preview} download={download} /></TraceCollapsibleContent>
          </TraceCollapsible>
        )
      }
      case 'text':
        if (openInline && part.text.length > inlineMarkdownLimit) return (
          <div className="min-w-0 space-y-2" key={index}>
            <p className="wrap-anywhere text-sm">{Array.from(part.text.slice(0, inlineExcerptLength * 2)).slice(0, inlineExcerptLength).join('')}…</p>
            <Button size="sm" variant="outline" onClick={(event) => openInline(index, event.currentTarget)}>
              Open in Workspace
            </Button>
          </div>
        )
        return (
          <div className="markdown min-w-0" key={index} onClick={followMarkdownFragment}>
            <Markdown {...chatMarkdown} components={answerComponents}>
              {part.text.replace(/(^|\s)(#\/sessions\/[a-f0-9-]{36}\?run=[a-f0-9-]{36})/gi, '$1[Source thread]($2)')}
            </Markdown>
          </div>
        )
      default:
        return null
    }
  }

  return (
    <div className="flex min-w-0 flex-col gap-3">
      {parts.map((part, index) => part.type === 'data-skills' && renderPart(part, index))}
      {(activity.length > 0 || recordedTrace) && (
        <Trace>
          <TraceCollapsible open={activityOpen ?? live} onOpenChange={setActivityOpen}>
            <TraceCollapsibleTrigger>
              <TraceLine status={live ? 'running' : undefined}>
                <TraceIcon><Activity /></TraceIcon>
                <TraceTitle className="whitespace-normal">
                  {['Activity', ...(live ? [liveLabel] : summary)].join(' · ')}
                </TraceTitle>
              </TraceLine>
            </TraceCollapsibleTrigger>
            <TraceCollapsibleContent>
              <Trace>
                {!live && runtime.size > 0 && <Usage rows={[...runtime.values()].map(part => part.data)} errors={recovered + runtimeRecoveries} elapsed={details?.data.elapsed_ms} />}
                {activity.map(({ part, index }) => renderPart(part, index))}
                {recordedTrace && <RecordedTrace load={recordedTrace} />}
              </Trace>
            </TraceCollapsibleContent>
          </TraceCollapsible>
        </Trace>
      )}
      {parts.map((part, index) => (part.type === 'text' || part.type === 'data-file-tree') && renderPart(part, index))}
      {answered && !live && downloadSource && <TurnSources rows={[...runtime.values()].map(part => part.data)} download={downloadSource} answer={parts.flatMap(part => part.type === 'text' ? [part.text] : []).join(' ')} />}
      {(details || submissions.size > 0) && (
        <Trace>
          <TurnDetailsActivity details={details?.data} submissions={[...submissions.values()]} refine={live ? undefined : refine} resolveTraceLink={resolveTraceLink} />
        </Trace>
      )}
    </div>
  )
}
