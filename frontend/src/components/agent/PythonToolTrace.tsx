import { Terminal } from 'lucide-react'
import { useState, type ReactNode } from 'react'
import { CodeBlock, CodeBlockActions, CodeBlockContent, CodeBlockCopyButton, CodeBlockHeader, CodeBlockLine, CodeBlockTitle } from '@/components/ui/code-block'
import {
  TraceCollapsible, TraceCollapsibleContent, TraceCollapsibleTrigger, TraceIcon, TraceLine, TraceTitle,
} from '@/components/ui/trace'
import { useHighlightedCode } from '@/hooks/use-highlighted-code'
import type { FleetPart } from '@/lib/messages'

type PythonPart = Extract<FleetPart, { type: 'tool-python_exec' }>

function PythonCode({ code }: { code: string }) {
  const lines = useHighlightedCode(code, 'python')
  return (
    <CodeBlock size="sm">
      <CodeBlockHeader>
        <CodeBlockTitle>Python</CodeBlockTitle>
        <CodeBlockActions><CodeBlockCopyButton value={code} /></CodeBlockActions>
      </CodeBlockHeader>
      <CodeBlockContent className="max-h-80" aria-label="Python source" data-language="python">
        {lines.map((line, index) => <CodeBlockLine key={index}>{line}</CodeBlockLine>)}
      </CodeBlockContent>
    </CodeBlock>
  )
}

function parseToolError(error: string) {
  try {
    const parsed = JSON.parse(error)
    if (typeof parsed?.name === 'string' && typeof parsed.message === 'string' && typeof parsed.traceback === 'string') {
      const title = [parsed.name, parsed.message].filter(Boolean).join(': ')
      return { title, stack: parsed.traceback.trim() || title }
    }
  } catch {
    // Plain tool errors already contain displayable text.
  }
  return { title: error.split('\n')[0] || 'Error', stack: error }
}

export function StackTrace({ error }: { error: string }) {
  return (
    <CodeBlock size="sm" variant="destructive">
      <CodeBlockContent wrap className="max-h-80" aria-label="Error traceback">{parseToolError(error).stack}</CodeBlockContent>
    </CodeBlock>
  )
}

/** The agent opens each cell with a comment that says what it does. */
function stepTitle(code: string, number: number) {
  return /^\s*#+[ \t]*(\S.*)/.exec(code)?.[1] ?? `Python step ${number}`
}

export function PythonToolTrace({ part, number, live, calls, model }: {
  part: PythonPart
  /** The step's place in the turn, counted from 1. */
  number: number
  live: boolean
  /** What the code called while it ran. */
  calls?: ReactNode
  /** The model call that wrote the code. */
  model?: ReactNode
}) {
  const [open, setOpen] = useState<boolean>()
  const pending = part.state === 'input-streaming' || part.state === 'input-available'
    || (part.state === 'output-available' && part.preliminary === true)
  const running = live && pending
  const failed = part.state === 'output-error'
  const raw = 'rawInput' in part ? part.rawInput : undefined
  const code = typeof part.input === 'string' ? part.input : typeof raw === 'string' ? raw : ''
  const output = part.state === 'output-available' ? part.output : undefined
  const stdout = typeof output === 'string' ? output : JSON.stringify(output, null, 2)
  const problem = failed ? parseToolError(part.errorText).title.slice(0, 160) : pending && !live ? 'interrupted' : ''

  return (
    <TraceCollapsible open={open ?? (running && (stdout !== undefined || Boolean(calls)))} onOpenChange={setOpen}>
      <TraceCollapsibleTrigger>
        <TraceLine status={failed ? 'error' : running ? 'running' : undefined}>
          <TraceIcon><Terminal /></TraceIcon>
          <TraceTitle className="whitespace-normal">{[stepTitle(code, number), problem].filter(Boolean).join(' · ')}</TraceTitle>
        </TraceLine>
      </TraceCollapsibleTrigger>
      <TraceCollapsibleContent>
        <div className="flex min-w-0 flex-col gap-2">
          {code && <PythonCode code={code} />}
          {calls}
          {stdout !== undefined && (
            <CodeBlock size="sm">
              <CodeBlockHeader>
                <CodeBlockTitle>{typeof output === 'string' ? 'Stdout' : 'Result'}</CodeBlockTitle>
              </CodeBlockHeader>
              <CodeBlockContent className="max-h-80" wrap>{stdout || 'No output'}</CodeBlockContent>
            </CodeBlock>
          )}
          {failed && <StackTrace error={part.errorText} />}
          {model}
        </div>
      </TraceCollapsibleContent>
    </TraceCollapsible>
  )
}
