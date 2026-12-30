import { afterEach, expect, it, vi } from 'vitest'
import type { AuthFetch } from './auth'
import { createStreamingChat } from './chat-stream'

afterEach(() => {
  vi.unstubAllGlobals()
})

function sseReply(text: string) {
  const turn = [
    { type: 'start', messageId: 'reply' },
    { type: 'data-file-tree', id: 'files', data: { files: [{ path: 'report.md', kind: 'artifact' }] } },
    { type: 'text-start', id: 'text' },
    { type: 'text-delta', id: 'text', delta: text },
    { type: 'text-end', id: 'text' },
    { type: 'finish', finishReason: 'stop' },
  ]
  const events = turn.map((frame) => `data: ${JSON.stringify(frame)}\n\n`).join('')
  return new Response(`${events}data: [DONE]\n\n`, {
    headers: { 'content-type': 'text/event-stream', 'x-vercel-ai-ui-message-stream': 'v1' },
  })
}

it('sends a turn and reads Fleet text and data frames through the SDK', async () => {
  const authFetch = vi.fn<AuthFetch>(async (input, init) => {
    expect(input).toBe('/api/sessions/session-one/chat')
    expect(init?.method).toBe('POST')
    expect(new Headers(init?.headers).get('authorization')).toBeNull()
    return sseReply('Report ready.')
  })
  const onRequestAccepted = vi.fn()
  const onAccepted = vi.fn()
  const onComplete = vi.fn()
  const chat = createStreamingChat({
    id: 'session-one',
    authFetch,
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

  expect(authFetch).toHaveBeenCalledTimes(1)
  const [path, request] = authFetch.mock.calls[0]
  expect(path).toBe('/api/sessions/session-one/chat')
  expect(request?.method).toBe('POST')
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

it('passes static empty headers to DefaultChatTransport and uses refreshed JWTs from authFetch across turns', async () => {
  let currentToken = 'jwt-1'
  const seenAuth: (string | null)[] = []
  const authFetch = vi.fn<AuthFetch>(async (_input, init) => {
    // Transport must never bake an old Authorization header into static headers.
    expect(new Headers(init?.headers).get('authorization')).toBeNull()
    const headers = new Headers(init?.headers)
    headers.set('Authorization', `Bearer ${currentToken}`)
    seenAuth.push(headers.get('Authorization'))
    return sseReply('Done.')
  })

  const onAccepted = vi.fn()
  const chat = createStreamingChat({
    id: 'session-one',
    authFetch,
    messages: [],
    consumeRecentStop: () => false,
    onWaitingForStop: vi.fn(),
    onRequestAccepted: vi.fn(),
    onAccepted,
    onComplete: vi.fn(),
  })

  await chat.sendMessage({ text: 'Turn 1' })
  currentToken = 'jwt-2'
  await chat.sendMessage({ text: 'Turn 2' })

  expect(seenAuth).toEqual(['Bearer jwt-1', 'Bearer jwt-2'])
  expect(onAccepted).toHaveBeenCalledTimes(2)
})
