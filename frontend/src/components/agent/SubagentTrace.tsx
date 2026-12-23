import { useState, type ReactNode } from 'react'
import { GitBranch, MessageSquare } from 'lucide-react'
import { CodeBlock, CodeBlockContent, CodeBlockHeader, CodeBlockTitle } from '@/components/ui/code-block'
import {
  TraceCollapsible, TraceCollapsibleContent, TraceCollapsibleTrigger, TraceIcon, TraceLine, TraceTitle,
} from '@/components/ui/trace'
import type { FleetPart } from '@/lib/messages'
import { StackTrace } from './PythonToolTrace'

type SubagentPart = Extract<FleetPart, { type: 'tool-subagent' }>

export function SubagentTrace({ part, live, children }: { part: SubagentPart; live: boolean; children: ReactNode }) {
  const label = part.input?.kind === 'llm_query' ? 'Model query' : 'Subagent'
  const incomplete = part.state === 'input-streaming' || part.state === 'input-available' || (part.state === 'output-available' && part.preliminary === true)
  const running = live && incomplete
  const failed = part.state === 'output-error'
  const [open, setOpen] = useState(running || failed)
  const state = failed ? 'failed' : running ? 'running' : incomplete ? 'interrupted' : 'finished'

  const line = (
    <TraceLine status={failed ? 'error' : running ? 'running' : undefined}>
      <TraceIcon>{part.input?.kind === 'llm_query' ? <MessageSquare /> : <GitBranch />}</TraceIcon>
      <TraceTitle>{label} {state}</TraceTitle>
    </TraceLine>
  )
  if (!part.input?.task && !children && !failed) return line

  return (
    <TraceCollapsible open={open} onOpenChange={setOpen}>
      <TraceCollapsibleTrigger>{line}</TraceCollapsibleTrigger>
      <TraceCollapsibleContent>
        <div className="flex min-w-0 flex-col gap-3">
          {part.input?.task && (
            <CodeBlock size="sm">
              <CodeBlockHeader><CodeBlockTitle>Task</CodeBlockTitle></CodeBlockHeader>
              <CodeBlockContent className="max-h-80" wrap>{part.input.task}</CodeBlockContent>
            </CodeBlock>
          )}
          {children}
          {failed && <StackTrace error={part.errorText} />}
        </div>
      </TraceCollapsibleContent>
    </TraceCollapsible>
  )
}
