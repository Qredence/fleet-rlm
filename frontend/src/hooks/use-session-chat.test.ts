// @vitest-environment jsdom
import '@/test/dom'
import { act, renderHook, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { STOP_RETRY_WINDOW_MS } from '@/lib/chat-fetch'
import type { createStreamingChat } from '@/lib/chat-stream'
import type { FleetMessage } from '@/lib/messages'
import { useSessionChat } from './use-session-chat'

type ChatOptions = Parameters<typeof createStreamingChat>[0]

const stream = vi.hoisted(() => ({
  createStreamingChat: vi.fn(),
  ChatObserver: () => null,
}))
vi.mock('@/lib/chat-stream', () => stream)

function fakeChat() {
  let finish!: () => void
  let fail!: (error: Error) => void
  const chat = {
    messages: [] as FleetMessage[],
    status: 'ready' as string,
    error: undefined as Error | undefined,
    stop: vi.fn(async () => {}),
    // A run that is still going streams its reply.
    resumeStream: vi.fn(async () => {
      chat.messages = [...chat.messages, { id: 'reply', role: 'assistant', parts: [] }]
    }),
    sendMessage: vi.fn(() => {
      chat.status = 'submitted'
      return new Promise<void>((resolve, reject) => {
        finish = resolve
        fail = reject
      })
    }),
  }
  return { chat, finish: () => finish(), fail: (error: Error) => fail(error) }
}

const history: FleetMessage[] = [{ id: 'm1', role: 'user', parts: [{ type: 'text', text: 'Earlier' }] }]

function renderChat(
  initialMessages: FleetMessage[] | null = history,
  onStopped = vi.fn(),
  reload?: () => void,
) {
  const recentStops = { current: new Map<string, number>() }
  const running = !!reload
  const view = renderHook(() => useSessionChat({ id: 's1', token: 'secret', running, reload: reload ?? (() => {}), initialMessages, recentStops, onAccepted: vi.fn(), onComplete: vi.fn(), onStopped }))
  return { ...view, recentStops, onStopped }
}

describe('useSessionChat', () => {
  let current: ReturnType<typeof fakeChat>

  const fetch = vi.fn()

  beforeEach(() => {
    current = fakeChat()
    stream.createStreamingChat.mockImplementation(() => current.chat)
    fetch.mockReset().mockResolvedValue(new Response(null, { status: 204 }))
    vi.stubGlobal('fetch', fetch)
  })

  afterEach(() => {
    vi.useRealTimers()
    vi.unstubAllGlobals()
  })

  const options = () => stream.createStreamingChat.mock.calls[0][0] as ChatOptions
  const cancelled = () => fetch.mock.calls.filter(([path]) => String(path).endsWith('/cancel')).map(([path]) => path)

  async function startTurn(result: ReturnType<typeof renderChat>['result']) {
    act(() => {
      void result.current.send('Hello', [], vi.fn())
    })
    await waitFor(() => expect(current.chat.sendMessage).toHaveBeenCalled())
  }

  it('returns the saved transcript before the first send', () => {
    const { result } = renderChat()

    expect(result.current.messages).toBe(history)
    expect(result.current.status).toBe('ready')
    expect(result.current.active).toBe(false)
    expect(result.current.isBusy()).toBe(false)
  })

  it('does not send before the transcript loads', async () => {
    const { result } = renderChat(null)
    const onStart = vi.fn()

    await act(() => result.current.send('Hello', [], onStart))

    expect(stream.createStreamingChat).not.toHaveBeenCalled()
    expect(onStart).not.toHaveBeenCalled()
    expect(result.current.messages).toEqual([])
  })

  it('creates the chat on first send and passes pinned skills', async () => {
    const { result } = renderChat()
    const onStart = vi.fn()

    let sending!: Promise<void>
    act(() => {
      sending = result.current.send('Hello', ['pdf-reader'], onStart, ['version-1'], ['thread-1'])
    })
    expect(result.current.preparing).toBe(true)
    expect(result.current.active).toBe(true)

    await waitFor(() => expect(current.chat.sendMessage).toHaveBeenCalled())
    expect(stream.createStreamingChat).toHaveBeenCalledWith(expect.objectContaining<Partial<ChatOptions>>({
      id: 's1', token: 'secret', messages: history,
    }))
    expect(current.chat.sendMessage).toHaveBeenCalledWith({ text: 'Hello' }, {
      body: { pinned_skills: ['pdf-reader'], selected_project_file_ids: ['version-1'], selected_project_thread_ids: ['thread-1'] },
    })
    // The draft callback waits for the server to accept the turn.
    expect(onStart).not.toHaveBeenCalled()
    act(() => stream.createStreamingChat.mock.calls[0][0].onRequestAccepted!())
    expect(onStart).toHaveBeenCalledOnce()
    expect(result.current.preparing).toBe(false)
    expect(result.current.status).toBe('submitted')
    expect(result.current.isBusy()).toBe(true)

    await act(async () => {
      current.finish()
      await sending
    })
    expect(result.current.isBusy()).toBe(false)
  })

  it('ignores a second send while a turn is pending', async () => {
    const { result } = renderChat()

    act(() => {
      void result.current.send('First', [], vi.fn())
    })
    await waitFor(() => expect(current.chat.sendMessage).toHaveBeenCalledOnce())
    const onStart = vi.fn()
    await act(() => result.current.send('Second', [], onStart))

    expect(current.chat.sendMessage).toHaveBeenCalledOnce()
    expect(onStart).not.toHaveBeenCalled()
  })

  it('cancels a send that is still loading the chat client without firing onStopped', async () => {
    const { result, onStopped } = renderChat()
    const onStart = vi.fn()

    let sending!: Promise<void>
    act(() => {
      sending = result.current.send('Hello', [], onStart)
    })
    act(() => result.current.stop())
    expect(result.current.preparing).toBe(false)
    expect(result.current.isBusy()).toBe(false)
    expect(onStopped).not.toHaveBeenCalled()

    await act(() => sending)
    expect(stream.createStreamingChat).not.toHaveBeenCalled()
    expect(onStart).not.toHaveBeenCalled()
    expect(result.current.active).toBe(false)
  })

  it('keeps a Stop pressed before the run id arrives and cancels that run', async () => {
    const { result, recentStops, onStopped } = renderChat()

    await startTurn(result)
    act(() => result.current.stop())

    // Aborting the request would leave the run going on the server.
    expect(current.chat.stop).not.toHaveBeenCalled()
    expect(cancelled()).toEqual([])
    expect(result.current.stopping).toBe(true)

    act(() => options().onRun!('run-1'))
    expect(cancelled()).toEqual(['/api/sessions/s1/runs/run-1/cancel'])
    expect(onStopped).not.toHaveBeenCalled()

    const { consumeRecentStop } = options()
    expect(recentStops.current.has('s1')).toBe(true)
    expect(consumeRecentStop()).toBe(true)
    expect(consumeRecentStop()).toBe(false)
  })

  it('shows Stopping until the run ends, then reports it stopped without an error', async () => {
    const { result, onStopped } = renderChat()

    await startTurn(result)
    act(() => options().onRun!('run-1'))
    await act(async () => result.current.stop())
    expect(cancelled()).toEqual(['/api/sessions/s1/runs/run-1/cancel'])
    expect(result.current.stopping).toBe(true)
    expect(onStopped).not.toHaveBeenCalled()

    await act(async () => {
      current.chat.status = 'error'
      current.chat.error = new Error('Stopped')
      result.current.setSnapshot({ messages: history, status: 'error', error: current.chat.error })
      current.finish()
    })
    expect(onStopped).toHaveBeenCalledOnce()
    expect(result.current.stopping).toBe(false)
    expect(result.current.error).toBeUndefined()
  })

  it('does not report a run as stopped when it finished anyway', async () => {
    const { result, onStopped } = renderChat()

    await startTurn(result)
    act(() => options().onRun!('run-1'))
    await act(async () => result.current.stop())
    await act(async () => current.finish())

    expect(onStopped).not.toHaveBeenCalled()
    expect(result.current.stopping).toBe(false)
  })

  it('reattaches to the run that is still going', async () => {
    fetch.mockResolvedValue(Response.json({ run_id: 'run-1', prompt: 'Still going' }))
    renderChat(history, vi.fn(), vi.fn())

    await waitFor(() => expect(current.chat.resumeStream).toHaveBeenCalledOnce())
    expect(options().resumeRun).toBe('run-1')
    expect(options().messages.at(-1)).toEqual({ id: 'run-1:user', role: 'user', parts: [{ type: 'text', text: 'Still going' }] })
  })

  it('accepts the next message on a chat it reattached', async () => {
    fetch.mockResolvedValue(Response.json({ run_id: 'run-1', prompt: 'Still going' }))
    const { result } = renderChat(history, vi.fn(), vi.fn())
    await waitFor(() => expect(current.chat.resumeStream).toHaveBeenCalledOnce())

    const onStart = vi.fn()
    act(() => {
      void result.current.send('Next', [], onStart)
    })
    await waitFor(() => expect(current.chat.sendMessage).toHaveBeenCalled())
    act(() => options().onRequestAccepted!())

    expect(onStart).toHaveBeenCalledOnce()
  })

  it('leaves a later Stop alone when an earlier cancel fails late', async () => {
    const { result } = renderChat()
    let refuse!: (error: Error) => void
    fetch.mockReturnValueOnce(new Promise((_, reject) => { refuse = reject }))
    await startTurn(result)
    act(() => options().onRun!('run-1'))
    await act(async () => result.current.stop())
    await act(async () => current.finish())

    act(() => {
      void result.current.send('Again', [], vi.fn())
    })
    await waitFor(() => expect(current.chat.sendMessage).toHaveBeenCalledTimes(2))
    act(() => result.current.stop())
    await act(async () => refuse(new Error('Stop failed.')))

    expect(result.current.stopping).toBe(true)
    expect(result.current.sendError).toBe('')
  })

  it('follows the run again when its connection drops', async () => {
    vi.useFakeTimers()
    const { result } = renderChat()
    act(() => {
      void result.current.send('Hello', [], vi.fn())
    })
    await act(() => vi.advanceTimersByTimeAsync(0))
    act(() => {
      options().onRun!('run-1')
      options().onRequestAccepted!()
    })
    current.chat.resumeStream.mockImplementationOnce(async () => {
      current.chat.error = undefined
      current.chat.messages = [{ id: 'run-1', role: 'assistant', parts: [] }]
      result.current.setSnapshot({ messages: current.chat.messages, status: 'ready', error: undefined })
    })
    await act(async () => {
      current.chat.error = new TypeError('network error')
      result.current.setSnapshot({ messages: history, status: 'error', error: current.chat.error })
      current.finish()
    })
    // Stop stays available while the connection is away.
    expect(result.current.active).toBe(true)
    expect(result.current.error).toBeUndefined()
    expect(current.chat.resumeStream).not.toHaveBeenCalled()

    await act(() => vi.advanceTimersByTimeAsync(500))

    expect(current.chat.resumeStream).toHaveBeenCalledOnce()
    expect(result.current.active).toBe(false)
    expect(result.current.isBusy()).toBe(false)
  })

  it('keeps trying, with Stop available, while the connection stays away', async () => {
    vi.useFakeTimers()
    const { result } = renderChat()
    act(() => {
      void result.current.send('Hello', [], vi.fn())
    })
    await act(() => vi.advanceTimersByTimeAsync(0))
    act(() => {
      options().onRun!('run-1')
      options().onRequestAccepted!()
    })
    // Every try fails until the network is back.
    current.chat.resumeStream.mockImplementation(async () => {})
    await act(async () => {
      current.chat.error = new TypeError('Failed to fetch')
      result.current.setSnapshot({ messages: history, status: 'error', error: current.chat.error })
      current.finish()
    })

    await act(() => vi.advanceTimersByTimeAsync(30_000))

    expect(current.chat.resumeStream.mock.calls.length).toBeGreaterThan(3)
    expect(result.current.active).toBe(true)
    expect(result.current.error?.message).toBe('Failed to fetch')
    await act(async () => result.current.stop())
    expect(cancelled()).toEqual(['/api/sessions/s1/runs/run-1/cancel'])

    current.chat.resumeStream.mockImplementation(async () => {
      current.chat.error = undefined
      current.chat.messages = [{ id: 'run-1', role: 'assistant', parts: [] }]
      result.current.setSnapshot({ messages: current.chat.messages, status: 'ready', error: undefined })
    })
    await act(() => vi.advanceTimersByTimeAsync(5_000))

    expect(result.current.active).toBe(false)
    expect(result.current.isBusy()).toBe(false)
  })

  it('does not add a prompt the transcript already has', async () => {
    const saved: FleetMessage[] = [{ id: 'run-1:user', role: 'user', parts: [{ type: 'text', text: 'Still going' }] }]
    fetch.mockResolvedValue(Response.json({ run_id: 'run-1', prompt: 'Still going' }))
    renderChat(saved, vi.fn(), vi.fn())

    await waitFor(() => expect(current.chat.resumeStream).toHaveBeenCalledOnce())
    expect(options().messages).toBe(saved)
  })

  it('reloads the transcript once when the run ended before it could attach', async () => {
    fetch.mockImplementation(async () => Response.json(null))
    const reload = vi.fn()
    const view = renderChat(history, vi.fn(), reload)

    await waitFor(() => expect(reload).toHaveBeenCalledOnce())
    view.rerender()
    expect(stream.createStreamingChat).not.toHaveBeenCalled()
    expect(reload).toHaveBeenCalledOnce()
  })

  it('reloads the transcript when the stream has nothing left to send', async () => {
    fetch.mockImplementation(async () => Response.json({ run_id: 'run-1', prompt: 'Done' }))
    current.chat.resumeStream.mockImplementation(async () => {})
    const reload = vi.fn()
    renderChat(history, vi.fn(), reload)

    await waitFor(() => expect(reload).toHaveBeenCalledOnce())
  })

  it('keeps a refused reconnect on screen instead of reloading', async () => {
    fetch.mockImplementation(async () => Response.json({ run_id: 'run-1', prompt: 'Still going' }))
    current.chat.resumeStream.mockImplementation(async () => {
      current.chat.error = new Error('Fleet is not ready')
    })
    const reload = vi.fn()
    renderChat(history, vi.fn(), reload)

    await waitFor(() => expect(current.chat.resumeStream).toHaveBeenCalledOnce())
    await act(async () => {})
    expect(reload).not.toHaveBeenCalled()
  })

  it('ignores a recorded stop that is older than the retry window', async () => {
    const { result, recentStops } = renderChat()

    await startTurn(result)
    recentStops.current.set('s1', Date.now() - STOP_RETRY_WINDOW_MS - 1)

    const { consumeRecentStop } = stream.createStreamingChat.mock.calls[0][0] as ChatOptions
    expect(consumeRecentStop()).toBe(false)
  })

  it('only detaches when the thread is closed', async () => {
    const { result, unmount, onStopped } = renderChat()

    await startTurn(result)
    act(() => options().onRun!('run-1'))
    unmount()

    expect(current.chat.stop).toHaveBeenCalledOnce()
    expect(cancelled()).toEqual([])
    expect(onStopped).not.toHaveBeenCalled()
  })

  it('still cancels after the thread is closed when Stop is waiting for the run id', async () => {
    const { result, unmount } = renderChat()

    await startTurn(result)
    act(() => result.current.stop())
    unmount()
    expect(current.chat.stop).not.toHaveBeenCalled()

    act(() => options().onRun!('run-1'))
    expect(cancelled()).toEqual(['/api/sessions/s1/runs/run-1/cancel'])
  })

  it('reports a send failure and accepts the next send', async () => {
    const { result } = renderChat()

    let sending!: Promise<void>
    act(() => {
      sending = result.current.send('Hello', [], vi.fn())
    })
    await waitFor(() => expect(current.chat.sendMessage).toHaveBeenCalled())
    await act(async () => {
      current.fail(new Error('Network down'))
      await sending
    })

    expect(result.current.sendError).toBe('Network down')
    expect(result.current.isBusy()).toBe(false)

    act(() => {
      void result.current.send('Again', [], vi.fn())
    })
    expect(result.current.sendError).toBe('')
    await waitFor(() => expect(current.chat.sendMessage).toHaveBeenCalledTimes(2))
    expect(stream.createStreamingChat).toHaveBeenCalledOnce()
  })

  it('keeps the draft when the chat client cannot load', async () => {
    stream.createStreamingChat.mockImplementationOnce(() => {
      throw new Error('chunk failed')
    })
    const { result } = renderChat()
    const onStart = vi.fn()

    await act(() => result.current.send('Hello', [], onStart))

    expect(result.current.sendError).toBe('Could not load chat. Your draft is still here. Try Send again.')
    expect(onStart).not.toHaveBeenCalled()
    expect(result.current.preparing).toBe(false)
  })
})
