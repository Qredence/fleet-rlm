import { afterEach, expect, it, vi } from 'vitest'
import { createStreamingChat } from './chat-stream'

afterEach(() => {
  vi.unstubAllGlobals()
})

it('sends a turn and reads Fleet text and data frames through the SDK', async () => {
  const turn = [
    { type: 'start', messageId: 'reply' },
    { type: 'data-file-tree', id: 'files', data: { files: [{ path: 'report.md', kind: 'artifact' }] } },
    { type: 'text-start', id: 'text' },
    { type: 'text-delta', id: 'text', delta: 'Report ' },
    { type: 'text-delta', id: 'text', delta: 'ready.' },
    { type: 'text-end', id: 'text' },
    { type: 'finish', finishReason: 'stop' },
  ]
  const events = turn.map((frame) => `data: ${JSON.stringify(frame)}\n\n`).join('')
  const fetchMock = vi.fn<typeof fetch>().mockResolvedValue(
    new Response(`${events}data: [DONE]\n\n`, {
      headers: { 'content-type': 'text/event-stream', 'x-vercel-ai-ui-message-stream': 'v1' },
    }),
  )
  vi.stubGlobal('fetch', fetchMock)
  const onRequestAccepted = vi.fn()
  const onAccepted = vi.fn()
  const onComplete = vi.fn()
  const chat = createStreamingChat({
    id: 'session-one',
    token: 'fixture-token',
    messages: [],
    consumeRecentStop: () => false,
    onWaitingForStop: vi.fn(),
    onRequestAccepted,
    onAccepted,
    onComplete,
  })

  await chat.sendMessage({ text: 'Write a report' }, {
    body: { pinned_skills: ['pdf'], selected_project_file_ids: ['version-1'], selected_project_thread_ids: ['thread-1'] },
  })

  expect(fetchMock).toHaveBeenCalledTimes(1)
  const [path, request] = fetchMock.mock.calls[0]
  expect(path).toBe('/api/sessions/session-one/chat')
  expect(request?.method).toBe('POST')
  expect(new Headers(request?.headers).get('authorization')).toBe('Bearer fixture-token')
  expect(JSON.parse(String(request?.body))).toEqual({
    messages: [{ role: 'user', parts: [{ type: 'text', text: 'Write a report' }] }],
    pinned_skills: ['pdf'],
    selected_project_file_ids: ['version-1'],
    selected_project_thread_ids: ['thread-1'],
  })
  expect(chat.status).toBe('ready')
  expect(chat.error).toBeUndefined()
  expect(chat.messages.at(-1)).toMatchObject({
    id: 'reply',
    role: 'assistant',
    parts: [
      { type: 'data-file-tree', id: 'files', data: { files: [{ path: 'report.md', kind: 'artifact' }] } },
      { type: 'text', text: 'Report ready.', state: 'done' },
    ],
  })
  expect(onRequestAccepted).toHaveBeenCalledTimes(1)
  expect(onAccepted).toHaveBeenCalledTimes(1)
  expect(onComplete).toHaveBeenCalledTimes(1)
})
