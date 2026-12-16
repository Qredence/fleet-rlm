import { renderToStaticMarkup } from 'react-dom/server'
import { expect, it } from 'vitest'
import type { FleetPart, RunActivity } from '@/lib/messages'
import { runActivityTitle } from '@/lib/run-activity'
import { EvidenceSections } from './ExecutionEvidence'
import { InlineMessagePreview } from './InlineMessagePreview'
import { MessageParts } from './MessageParts'

const parts: FleetPart[] = [
  { type: 'reasoning', text: 'Check precision', state: 'done' },
  { type: 'tool-python_exec', toolCallId: 'failed', state: 'output-error', input: 'calculate()', errorText: 'ValueError: integer conversion limit' },
  { type: 'tool-python_exec', toolCallId: 'retry', state: 'output-available', input: 'retry()', output: { answer: 'ordinary tool data' } },
  { type: 'tool-python_exec', toolCallId: 'submit', state: 'output-available', input: 'SUBMIT()', output: { answer: 'The digit is 5.' } },
  { type: 'data-python-submission', data: { tool_call_id: 'submit' } },
  { type: 'text', text: 'The digit is 5.' },
]

function render(items: FleetPart[], live = false) {
  return renderToStaticMarkup(<MessageParts parts={items} live={live} preview={() => {}} download={() => {}} />)
}

it('keeps large inline messages compact in chat and paginates their Workspace preview', () => {
  const firstPage = '**Inline ledger**'.padEnd(4095, 'x')
  const text = `${firstPage}😀${'y'.repeat(2_269_000)}End of ledger.`
  const chat = renderToStaticMarkup(
    <MessageParts parts={[{ type: 'text', text }]} openInline={() => {}} preview={() => {}} download={() => {}} />,
  )

  expect(chat).toContain('Open in Workspace')
  expect(chat).toContain(`${firstPage.slice(0, 240)}…</p>`)
  expect(chat).not.toContain('Inline message pages')
  expect(chat.length).toBeLessThan(4_000)

  const preview = renderToStaticMarkup(<InlineMessagePreview text={text} />)
  expect(preview).toContain('Page 1 of 555')
  expect(preview).toContain(`${firstPage}</pre>`)
  expect(preview).not.toContain('End of ledger.')
  expect(preview).not.toContain('<strong>')
  expect(preview.length).toBeLessThan(12_000)
})

it('shows which skills were pinned and whether automatic routing was available', () => {
  const row: RunActivity = {
    id: 'routing', parent_id: null, kind: 'skill_route', status: 'completed', elapsed_ms: 20,
    skills: ['data-analysis', 'chart-visualization'], pinned_skills: ['data-analysis'],
  }
  expect(runActivityTitle(row)).toBe('Pinned · data-analysis | Selected · chart-visualization')
  expect(runActivityTitle({ ...row, routing_unavailable: true }))
    .toBe('Automatic skill selection unavailable')
})

it('counts a reused truncated extract separately from web requests', () => {
  // A child's first request can report used: 2 when the parent already spent one.
  const open: FleetPart = {
    type: 'data-web-call', id: 'first',
    data: { id: 'first', tool: 'web_open', target: 'https://example.org', outcome: 'truncated', used: 2, limit: 8, requested: true, elapsed_ms: 0 },
  }
  const reuse: FleetPart = { ...open, id: 'second', data: { ...open.data, id: 'second', outcome: 'reused', requested: false } }
  const suppressed: FleetPart = { ...open, id: 'third', data: { ...open.data, id: 'third', outcome: 'suppressed', requested: false } }
  const exhausted: FleetPart = { ...open, id: 'fourth', data: { ...open.data, id: 'fourth', outcome: 'exhausted', requested: false } }
  expect(render([open, reuse, suppressed, exhausted])).toContain('Activity · 1 web request · 1 web reuse · 1 suppressed web open')
})

it('summarizes a recovered Python error while showing the submitted answer once', () => {
  const html = render(parts)
  expect(html).toContain('Activity · 2 Python actions · 1 recovered error')
  expect(html).toContain('Turn details')
  expect(html.match(/The digit is 5\./g)).toHaveLength(1)
})

it.each([
  ['failed', 'Failed'],
  ['timeout', 'Timed out'],
  ['cancelled', 'Cancelled'],
] as const)('shows a %s turn after reload without expanding the trace', (completion, label) => {
  expect(render([{ type: 'data-turn-details', data: {
    runtime: null, root_actions: 0, child_rlms: 0, sub_lm_queries: 0,
    elapsed_ms: null, completion, trace_url: null,
  } }])).toContain(`Turn details · ${label}`)
})

it('preserves unmarked Python results as actions and distinguishes a running call', () => {
  expect(render(parts.filter((part) => part.type !== 'data-python-submission')))
    .toContain('Activity · 3 Python actions · 1 recovered error')
  expect(render([{ type: 'tool-python_exec', toolCallId: 'running', state: 'input-available', input: 'compute()' }], true))
    .toContain('Activity · Running Python')
  const progress: FleetPart = {
    type: 'tool-python_exec', toolCallId: 'running', state: 'output-available',
    input: 'compute()', output: 'Working on the result', preliminary: true,
  }
  const marker: FleetPart = { type: 'data-python-submission', data: { tool_call_id: 'running' } }
  const live = render([progress, marker], true)
  expect(live).toContain('Activity · Running Python')
  expect(live).toContain('Working on the result')
  expect(live).not.toContain('Turn details')
  expect(render([progress, marker])).toContain('Activity · 1 Python action')
})

it('shows the submitted artifact once across repeated workspace snapshots', () => {
  const tree: FleetPart = { type: 'data-file-tree', data: { files: ['old.csv', 'new.csv'].map(name => ({
    path: 'artifacts/' + name, kind: 'artifact', size_bytes: 12,
  })) } }
  expect(render([tree], true)).not.toContain('old.csv')
  const html = render([tree, { ...tree }, { type: 'tool-python_exec', toolCallId: 'done',
    state: 'output-available', input: 'SUBMIT()', output: { artifact_paths: ['/workspace/artifacts/new.csv'] } },
    { type: 'data-python-submission', data: { tool_call_id: 'done' } }])
  expect(html).not.toContain('old.csv')
  expect(html.match(/Preview artifacts\/new.csv/g)).toHaveLength(1)
})

it('previews published artifacts from Markdown and preserves ordinary links', () => {
  const html = render([
    { type: 'data-file-tree', data: { files: ['dispatch.csv', 'draft #1 summary.md'].map(name => ({
      path: `artifacts/${name}`, kind: 'artifact', size_bytes: 12,
    })) } },
    { type: 'text', text: [
      '[Dispatch CSV](artifacts/dispatch.csv)',
      '[Findings](/workspace/artifacts/draft%20%231%20summary.md)',
      '[Missing](artifacts/missing.csv)',
      '[External](https://example.org/docs)',
      '[Section](#details)',
      '[Download](/api/files)',
      '[Contact](mailto:help@example.org)',
    ].join(' ') },
  ])
  expect(html).toMatch(/<button[^>]*>Dispatch CSV<\/button>/)
  expect(html).toMatch(/<button[^>]*>Findings<\/button>/)
  expect(html).toContain('<span>Missing</span>')
  expect(html).toContain('<a href="https://example.org/docs" target="_blank" rel="noopener noreferrer">External<span class="sr-only"> (opens in a new tab)</span></a>')
  expect(html).toContain('<a href="#details">Section</a>')
  expect(html).toContain('<a href="/api/files">Download</a>')
  expect(html).toContain('<a href="mailto:help@example.org">Contact</a>')
})

it('opens a saved inline document link from the latest Workspace inventory', () => {
  const path = 'files/inline-message-original.txt'
  const html = render([
    { type: 'data-file-tree', data: { files: [{ path, kind: 'input', size_bytes: 20_000 }] } },
    { type: 'text', text: `[Original ledger](/workspace/${path})` },
  ])
  expect(html).toMatch(/<button[^>]*>Original ledger<\/button>/)
})

it.each(['text', 'reasoning'] as const)('renders %s without loading Markdown images', (type) => {
  const html = render([{
    type, state: 'streaming', text: [
      '![Chart description](https://images.example/chart.png)',
      '![Second chart][chart]',
      '![](/api/picture.png)',
      '<img src="https://images.example/raw.png">',
      '[Source](//sources.example/docs)',
      '[Footnote](#note)',
      '',
      '[chart]: https://images.example/second.png',
    ].join('\n'),
  }], true)
  expect(html).toContain('Chart description')
  expect(html).toContain('Second chart')
  expect(html).not.toMatch(/<img|rel="preload"|images\.example|picture\.png/)
  expect(html).toContain('<a href="//sources.example/docs" target="_blank" rel="noopener noreferrer">Source<span class="sr-only"> (opens in a new tab)</span></a>')
  expect(html).toContain('<a href="#note">Footnote</a>')
})

it('opens live activity and replaces a running row when replaying the final outcome', () => {
  const starting: FleetPart = { type: 'data-run-activity', id: 'run:activity:1', data: {
    id: '1', parent_id: null, kind: 'worker', status: 'running', elapsed_ms: null,
  } }
  const ready: FleetPart = { ...starting, data: { ...starting.data, status: 'completed', elapsed_ms: 200 } }
  expect(render([starting], true)).toContain('Activity · Starting Python worker')
  const updated = render([starting, ready], true)
  expect(updated).toContain('Python worker ready')
  expect(updated).toContain('200 ms')
  expect(updated).not.toContain('Starting Python worker')
  expect(render([ready])).toContain('aria-expanded="false"')
})

it('counts nested model calls once and retains a recovered XML error in the turn summary', () => {
  const prediction: RunActivity = { id: '1', parent_id: null, kind: 'predict', status: 'completed', elapsed_ms: 2000 }
  const model: RunActivity = { id: '2', parent_id: '1', kind: 'model', status: 'completed', elapsed_ms: 1900, role: 'decision' }
  const parse: RunActivity = { id: '3', parent_id: '1', kind: 'output_parse', status: 'recovered', elapsed_ms: 2, error: 'xml_output' }
  const timeline: FleetPart[] = [prediction, model, parse].map(data => ({ type: 'data-run-activity', id: `run:activity:${data.id}`, data }))
  expect(render(timeline)).toContain('Activity · 1 model call · 1 recovered error')
  expect(render([...timeline, { type: 'data-run-activity', data: { ...model, id: '4', status: 'failed' } }]))
    .toContain('Activity · 1 model call · 1 failed model call · 1 recovered error')
  expect(render(timeline, true)).toContain('DSPy Predict')
  expect(runActivityTitle(parse)).toBe('Recovered from XML parse error')
})

it('exposes signature, declared note, Python result, and span events as expandable sections', () => {
  const html = renderToStaticMarkup(<EvidenceSections predict evidence={{
    signature: { inputs: { iteration: 'int' } },
    note: { source: 'Declared action note', text: 'Check both schedules' },
    python: { action: 1, code: 'compute()', result: 'Verified' },
    events: ['XMLAdapter.parse completed'],
  }} />)
  expect(html.match(/aria-expanded="false"/g)).toHaveLength(5)
  for (const title of ['Signature', 'Declared action note', 'Python action 1', 'Python result', 'Span events']) {
    expect(html).toContain(title)
  }
  expect(renderToStaticMarkup(<EvidenceSections predict evidence={{}} />)).toContain('Signature values were not recorded')
})

it('counts a submission as a Python action when it has linked execution evidence', () => {
  const prediction: FleetPart = { type: 'data-run-activity', data: {
    id: '1', parent_id: null, kind: 'predict', status: 'completed', elapsed_ms: 1000,
    evidence: { python: { action: 3, submission: true } },
  } }
  expect(render([...parts, prediction])).toContain('Activity · 3 Python actions · 1 recovered error')
})

it('attributes only completed opens and supplied knowledge once on replay', () => {
  const file: RunActivity = { id: '1', parent_id: null, status: 'completed', elapsed_ms: 10,
    kind: 'project_file', file_id: 'src', path: 'input.csv', revision: 3, freshness: 'source' }
  const rows: RunActivity[] = [
    file, { ...file, id: '2', reused: true },
    { ...file, id: '3', status: 'failed', file_id: 'bad', path: 'failed.csv' },
    { id: '4', parent_id: null, status: 'completed', elapsed_ms: 2, kind: 'project_excerpt', thread_id: 't', exchange_id: 'x' },
    { id: '5', parent_id: null, status: 'completed', elapsed_ms: 2, kind: 'memory',
      evidence: { outputs: { 'Supplied sources': [{ memory_id: 'm', scope: 'project', kind: 'Memory' }] } } },
  ]
  const events: FleetPart[] = rows.map(data => ({ type: 'data-run-activity', data }))
  const view = (live: boolean) => renderToStaticMarkup(<MessageParts live={live}
    parts={[...events, { type: 'text', text: 'Done' }]} downloadSource={async () => {}} preview={() => {}} download={() => {}} />)
  expect(view(true)).not.toContain('aria-label="Sources"')
  const saved = view(false)
  expect(saved.match(/Download input.csv/g)).toHaveLength(1)
  expect(saved).not.toContain('Download failed.csv')
  expect(saved).toContain('#/sessions/t?run=x')
  expect(saved).toContain('#/memories?memory_id=m')
})
