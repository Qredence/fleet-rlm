import { useEffect, useRef, useState } from 'react'
import { Button } from '@/components/ui/button'
import { CodeBlock, CodeBlockContent } from '@/components/ui/code-block'
import {
  Trace, TraceCollapsible, TraceCollapsibleContent, TraceCollapsibleTrigger,
  TraceDescription, TraceLine, TraceTitle,
} from '@/components/ui/trace'
import type { ExecutionEvidence, RecordedSpan } from '@/lib/messages'

function hasContent(value: unknown) {
  return value !== null && value !== undefined && (typeof value !== 'object' || Object.keys(value).length > 0)
}

function EvidenceBlock({ title, value }: { title: string; value: unknown }) {
  if (!hasContent(value)) return null
  return (
    <TraceCollapsible>
      <TraceCollapsibleTrigger><TraceLine><TraceTitle>{title}</TraceTitle></TraceLine></TraceCollapsibleTrigger>
      <TraceCollapsibleContent>
        <CodeBlock size="sm"><CodeBlockContent wrap className="max-h-80" aria-label={title}>
          {typeof value === 'string' ? value : JSON.stringify(value, null, 2)}
        </CodeBlockContent></CodeBlock>
      </TraceCollapsibleContent>
    </TraceCollapsible>
  )
}

export function EvidenceSections({ evidence, preview, predict = false }: {
  evidence: ExecutionEvidence
  preview?: (path: string) => void
  predict?: boolean
}) {
  return (
    <Trace>
      <EvidenceBlock title="Signature" value={evidence.signature} />
      {predict && !evidence.signature && <p className="text-sm text-muted-foreground">Signature values were not recorded.</p>}
      <EvidenceBlock title="Inputs sent" value={evidence.inputs} />
      <EvidenceBlock title="Workspace variables supplied" value={evidence.workspace} />
      <EvidenceBlock title="Outputs" value={evidence.outputs} />
      <EvidenceBlock title={evidence.note?.source ?? 'Action note'} value={evidence.note?.text} />
      {predict && !evidence.note && <p className="text-sm text-muted-foreground">No verified action note was recorded.</p>}
      {evidence.python && <>
        <EvidenceBlock title={evidence.python.action ? `Python action ${evidence.python.action}` : 'Python code'} value={evidence.python.code} />
        <EvidenceBlock title="Python result" value={evidence.python.result} />
        <EvidenceBlock title="Python error" value={evidence.python.error} />
      </>}
      <EvidenceBlock title="Span events" value={evidence.events?.join('\n')} />
      <EvidenceBlock title="Recorded excerpt" value={evidence.excerpt} />
      {evidence.artifacts?.map(path => preview
        ? <Button key={path} variant="link" size="sm" className="self-start" onClick={() => preview(path)}>{path}</Button>
        : <p key={path} className="text-sm">{path}</p>)}
      {evidence.truncated && <p className="text-sm text-muted-foreground">Some recorded values were truncated.</p>}
    </Trace>
  )
}

function SpanRow({ span, childrenByParent, depth = 0 }: {
  span: RecordedSpan
  childrenByParent: Map<string | null, RecordedSpan[]>
  depth?: number
}) {
  const children = depth < 16 ? childrenByParent.get(span.id) ?? [] : []
  const hasEvidence = Object.values(span.evidence).some(hasContent)
  const predict = span.name.startsWith('Predict.')
  const line = <TraceLine status={span.status === 'ERROR' ? 'error' : undefined}>
    <TraceTitle>{span.name}</TraceTitle>
    {span.elapsed_ms !== null && <TraceDescription>{span.elapsed_ms.toLocaleString()} ms</TraceDescription>}
  </TraceLine>
  if (!hasEvidence && !children.length && !predict) return line
  return <TraceCollapsible>
    <TraceCollapsibleTrigger>{line}</TraceCollapsibleTrigger>
    <TraceCollapsibleContent>
      <EvidenceSections evidence={span.evidence} predict={predict} />
      <Trace>{children.map(child => <SpanRow key={child.id} span={child} childrenByParent={childrenByParent} depth={depth + 1} />)}</Trace>
    </TraceCollapsibleContent>
  </TraceCollapsible>
}

export function RecordedTrace({ load }: { load: (signal: AbortSignal) => Promise<{ spans: RecordedSpan[] }> }) {
  const [spans, setSpans] = useState<RecordedSpan[]>()
  const [failed, setFailed] = useState(false)
  const request = useRef<AbortController | null>(null)
  useEffect(() => () => request.current?.abort(), [])

  function show(open: boolean) {
    if (!open || spans?.length || request.current) return
    setSpans(undefined)
    setFailed(false)
    const controller = new AbortController()
    request.current = controller
    void load(controller.signal).then(({ spans }) => {
      if (!controller.signal.aborted) setSpans(spans)
    }).catch(() => {
      if (!controller.signal.aborted) setFailed(true)
    }).finally(() => { request.current = null })
  }

  const childrenByParent = new Map<string | null, RecordedSpan[]>()
  const ids = new Set(spans?.map(span => span.id))
  for (const span of spans ?? []) {
    const parent = span.parent_id && ids.has(span.parent_id) ? span.parent_id : null
    const siblings = childrenByParent.get(parent) ?? []
    siblings.push(span)
    childrenByParent.set(parent, siblings)
  }

  return <TraceCollapsible onOpenChange={show}>
    <TraceCollapsibleTrigger><TraceLine><TraceTitle>Recorded trace spans</TraceTitle></TraceLine></TraceCollapsibleTrigger>
    <TraceCollapsibleContent>
      {failed ? <p role="alert" className="text-sm">Could not load the recorded trace. Reopen to retry.</p>
        : !spans ? <p role="status" className="text-sm">Loading recorded spans…</p>
          : !spans.length ? <p className="text-sm text-muted-foreground">The recorded trace is unavailable.</p>
            : <Trace>{childrenByParent.get(null)?.map(span => <SpanRow key={span.id} span={span} childrenByParent={childrenByParent} />)}</Trace>}
    </TraceCollapsibleContent>
  </TraceCollapsible>
}
