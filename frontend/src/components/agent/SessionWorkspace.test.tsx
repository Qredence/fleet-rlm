// @vitest-environment jsdom
import '@/test/dom'
import { render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter } from 'react-router'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { SidebarProvider } from '@/components/ui/sidebar'
import type { ChatModel, FleetApi, Project, Session } from '@/lib/api'
import type { FleetMessage } from '@/lib/messages'
import { SessionWorkspace } from './SessionWorkspace'

function deferred<T = void>() {
  let resolve!: (value: T) => void
  const promise = new Promise<T>((done) => { resolve = done })
  return { promise, resolve }
}

// The workspace loads the chat client lazily. Hold that import open so a test controls when it finishes.
const client = vi.hoisted(() => ({ loaded: Promise.resolve() }))
vi.mock('@/lib/chat-stream', async (importOriginal) => {
  await client.loaded
  return importOriginal()
})

const project: Project = {
  id: 'p1', name: 'Quarterly', revision: 0, archived_at: null, created_at: '2026-12-01T00:00:00Z',
  instructions: '', skill_allowlist: null, default_pins: [], policy_version: 0,
}
const session: Session = {
  id: 's1', project_id: 'p1', title: 'Research', model_override: null, daytona_sandbox_id: null, deleting: false,
  created_at: '2026-12-01T00:00:00Z', updated_at: '2026-12-01T00:00:00Z',
}
const model: ChatModel = { id: 'test-model', label: 'Test model', efforts: [], effort: null }
const transcript: FleetMessage[] = [
  { id: 'u1', role: 'user', parts: [{ type: 'text', text: 'Summarize the report' }] },
  { id: 'a1', role: 'assistant', parts: [{ type: 'text', text: 'The report covers Q3.' }] },
]

function sse(frames: object[]) {
  const body = frames.map((frame) => `data: ${JSON.stringify(frame)}\n\n`).join('')
  return new Response(`${body}data: [DONE]\n\n`, {
    headers: { 'content-type': 'text/event-stream', 'x-vercel-ai-ui-message-stream': 'v1' },
  })
}

const reply = () => sse([
  { type: 'start', messageId: 'a2' },
  { type: 'text-start', id: 't' },
  { type: 'text-delta', id: 't', delta: 'Totals are 42.' },
  { type: 'text-end', id: 't' },
  { type: 'finish', finishReason: 'stop' },
])

// A chat POST whose response the test releases. Like a browser fetch, it rejects on abort,
// so a response the server sends after Stop never reaches the client.
type ChatRequest = { signal: AbortSignal; respond: (response: Response) => void }
let chatRequests: ChatRequest[]

beforeEach(() => {
  vi.resetModules()
  client.loaded = Promise.resolve()
  chatRequests = []
  vi.stubGlobal('fetch', vi.fn<typeof fetch>((_input, init) => new Promise<Response>((resolve, reject) => {
    const signal = init?.signal as AbortSignal
    chatRequests.push({ signal, respond: resolve })
    signal?.throwIfAborted()
    signal?.addEventListener('abort', () => reject(signal.reason), { once: true })
  })))
})

afterEach(() => {
  vi.unstubAllGlobals()
})

function renderWorkspace(recentStops = new Map<string, number>()) {
  const user = userEvent.setup()
  const api = {
    getMessagePage: vi.fn(async () => ({ messages: transcript, before: null })),
    getChatModel: vi.fn(async () => model),
    listFiles: vi.fn(async () => []),
    listWorkspace: vi.fn(async () => []),
    listProjectFiles: vi.fn(async () => ({ revision: 0, files: [] })),
    listMemories: vi.fn(async () => []),
    projectSkills: vi.fn(async () => []),
    listSkills: vi.fn(async () => []),
    searchProject: vi.fn(async () => []),
  } as unknown as FleetApi
  const onTurnAccepted = vi.fn()
  render(
    <MemoryRouter>
      <SidebarProvider>
        <SessionWorkspace
          api={api} token="secret" session={session} project={project} projectThreads={[session]}
          onDeleteThread={async () => {}} skills={[]} skillsError="" visible
          recentStops={{ current: recentStops }} preferFilesDock={false} setPreferFilesDock={() => {}}
          onActivity={() => {}} onTurnAccepted={onTurnAccepted} onTurnComplete={() => {}}
          onFilesUploaded={() => {}} onSkillInstalled={() => {}} settingsOpen={false}
          onChatSettingsChange={async () => session}
        />
      </SidebarProvider>
    </MemoryRouter>,
  )
  return { user, onTurnAccepted }
}

const composer = () => screen.getByRole<HTMLTextAreaElement>('textbox', { name: 'Message Fleet' })
const idle = () => screen.findByRole('button', { name: 'Send' })

async function ready() {
  await screen.findByText('Summarize the report')
  await waitFor(() => expect(screen.getByRole<HTMLButtonElement>('button', { name: 'Send' }).disabled).toBe(true))
  await waitFor(() => expect(composer().disabled).toBe(false))
}

it('cancels a send stopped while the chat client loads and keeps the draft', async () => {
  const startup = deferred()
  client.loaded = startup.promise
  const { user, onTurnAccepted } = renderWorkspace()
  await ready()

  await user.type(composer(), 'Find the totals{Enter}')
  expect(await screen.findByText('Loading chat client…')).toBeTruthy()
  await user.click(screen.getByRole('button', { name: 'Stop' }))

  await idle()
  expect(screen.queryByText('Loading chat client…')).toBeNull()
  expect(composer().value).toBe('Find the totals')

  // The client finishes loading after Stop. It must not send the stopped prompt.
  startup.resolve()
  await vi.dynamicImportSettled()
  expect(chatRequests).toHaveLength(0)
  expect(onTurnAccepted).not.toHaveBeenCalled()
  expect(composer().value).toBe('Find the totals')

  // The kept draft still sends once on the next attempt.
  await user.click(await idle())
  await waitFor(() => expect(chatRequests).toHaveLength(1))
  chatRequests[0].respond(reply())
  expect(await screen.findByText('Totals are 42.')).toBeTruthy()
  expect(composer().value).toBe('')
})

it('cancels the run a Stop was pressed for before it was admitted', async () => {
  const { user } = renderWorkspace()
  await ready()

  await user.type(composer(), 'Find the totals{Enter}')
  await waitFor(() => expect(chatRequests).toHaveLength(1))
  await user.click(screen.getByRole('button', { name: 'Stop' }))
  // Dropping the request would leave the run going on the server.
  expect(chatRequests[0].signal.aborted).toBe(false)
  expect(await screen.findByText('Stopping…')).toBeTruthy()

  const stopped = sse([{ type: 'start', messageId: 'a2' }, { type: 'error', errorText: 'Stopped' }])
  stopped.headers.set('x-fleet-run', 'run-1')
  chatRequests[0].respond(stopped)
  await waitFor(() => expect(chatRequests).toHaveLength(2))
  expect(vi.mocked(fetch).mock.calls[1][0]).toBe('/api/sessions/s1/runs/run-1/cancel')

  await idle()
  expect(screen.queryByText('Stopping…')).toBeNull()
  expect(screen.queryByRole('alert')).toBeNull()
  expect(composer().value).toBe('')
})

it('does not retry a stopped send while waiting for a previous run to stop', async () => {
  // A run stopped just before this send makes a 409 eligible for the stop-retry loop.
  const { user, onTurnAccepted } = renderWorkspace(new Map([['s1', Date.now()]]))
  await ready()

  await user.type(composer(), 'Find the totals{Enter}')
  await waitFor(() => expect(chatRequests).toHaveLength(1))
  chatRequests[0].respond(Response.json({ detail: 'A run is already active.' }, { status: 409 }))
  expect(await screen.findByText('Stopping previous run…')).toBeTruthy()

  await user.click(screen.getByRole('button', { name: 'Stop' }))
  await idle()
  // Without the abort, the first retry would start 300 ms after the 409.
  await new Promise((resolve) => setTimeout(resolve, 400))

  expect(chatRequests).toHaveLength(1)
  expect(screen.queryByText('Stopping previous run…')).toBeNull()
  expect(screen.queryByRole('alert')).toBeNull()
  expect(composer().value).toBe('Find the totals')
  expect(onTurnAccepted).not.toHaveBeenCalled()
})
