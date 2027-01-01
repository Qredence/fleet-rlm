import { useCallback, useEffect, useRef, useState, type RefObject } from 'react'
import { bearerHeaders, errorMessage, sessionPath } from '@/lib/api'
import { STOP_RETRY_WINDOW_MS } from '@/lib/chat-fetch'
import type { ChatObserver, ChatSnapshot, createStreamingChat } from '@/lib/chat-stream'
import type { FleetMessage } from '@/lib/messages'

type StreamingChat = ReturnType<typeof createStreamingChat>
/** The error text the server ends a cancelled run with. */
const STOPPED = 'Stopped'

type PendingSend = {
  chat?: StreamingChat
  previousMessages?: FleetMessage[]
  accepted: boolean
  onAccepted: () => void
}

export function useSessionChat({ id, token, recover, initialMessages, recentStops, onAccepted, onComplete, onStopped }: {
  id: string
  recover?: () => void
  token: string
  initialMessages: FleetMessage[] | null
  recentStops: RefObject<Map<string, number>>
  onAccepted: () => void
  onComplete: () => void
  onStopped?: () => void
}) {
  const [stream, setStream] = useState<{ chat: StreamingChat; Observer: typeof ChatObserver }>()
  const [snapshot, setSnapshot] = useState<ChatSnapshot>()
  const [preparing, setPreparing] = useState(false)
  const [waitingForStop, setWaitingForStop] = useState(false)
  const [sendError, setSendError] = useState('')
  const pending = useRef<PendingSend | null>(null)
  const streamChatRef = useRef<StreamingChat | undefined>(undefined)
  const onAcceptedRef = useRef(onAccepted)
  const onStoppedRef = useRef(onStopped)
  // The server owns the run, so Stop asks it to cancel and waits for the run's last frame.
  const run = useRef<string | null>(null)
  const stopRequested = useRef(false)
  const [stopping, setStopping] = useState(false)
  const callbacks = useRef({ onComplete, recover })
  useEffect(() => { callbacks.current = { onComplete, recover } })

  const status = snapshot?.status ?? 'ready'
  const active = preparing || status === 'submitted' || status === 'streaming'

  useEffect(() => {
    streamChatRef.current = stream?.chat
    onAcceptedRef.current = onAccepted
    onStoppedRef.current = onStopped
  })

  const clearStop = useCallback(() => {
    stopRequested.current = false
    setStopping(false)
  }, [])

  const cancelRun = useCallback(async (target: string) => {
    try {
      const response = await fetch(`${sessionPath(id)}/runs/${target}/cancel`, { headers: bearerHeaders(token), method: 'POST' })
      if (!response.ok) throw new Error('Stop failed. Check the run and retry.')
    } catch (failure) {
      clearStop()
      setSendError(errorMessage(failure))
    }
  }, [id, token, clearStop])

  const trackRun = useCallback((value: string | null) => {
    run.current = value
    if (value && stopRequested.current) void cancelRun(value)
  }, [cancelRun])

  /** The run ended. A Stop that arrived too late leaves a normal completion. */
  const settle = useCallback((chat: StreamingChat) => {
    if (!stopRequested.current) return
    clearStop()
    if (chat.error?.message === STOPPED) onStoppedRef.current?.()
  }, [clearStop])

  /** What every chat needs, whether it sends first or reattaches to a run. */
  const chatOptions = useCallback(() => ({
    id, token, onRun: trackRun,
    onAccepted: () => onAcceptedRef.current(),
    onComplete: () => callbacks.current.onComplete(),
    onRequestAccepted: () => {
      const request = pending.current
      if (request) {
        request.accepted = true
        request.onAccepted()
      }
    },
    consumeRecentStop: () => {
      const stoppedAt = recentStops.current.get(id)
      recentStops.current.delete(id)
      return stoppedAt !== undefined && Date.now() - stoppedAt < STOP_RETRY_WINDOW_MS
    },
    onWaitingForStop: setWaitingForStop,
    stopRequested: () => stopRequested.current,
  }), [id, token, trackRun, recentStops])

  function stop() {
    if (!active) return
    const request = pending.current
    if (request && !request.chat) {
      // Nothing has been sent yet.
      pending.current = null
      setPreparing(false)
      return
    }
    stopRequested.current = true
    setStopping(true)
    recentStops.current.set(id, Date.now())
    // Without an id yet, the response headers bring it and `trackRun` cancels then.
    if (run.current) void cancelRun(run.current)
  }

  const shouldRecover = !!recover
  useEffect(() => {
    if (!shouldRecover || !initialMessages || pending.current || stream) return
    const controller = new AbortController()
    const { signal } = controller
    async function attach(messages: FleetMessage[]) {
      const response = await fetch(`${sessionPath(id)}/runs/active`, { headers: bearerHeaders(token), signal, cache: 'no-store' })
      if (!response.ok) throw new Error('Could not reconnect to this run.')
      const current: { run_id: string, prompt: string } | null = await response.json()
      if (!current || signal.aborted || pending.current) return
      const { createStreamingChat, ChatObserver } = await import('@/lib/chat-stream')
      if (signal.aborted || pending.current) return
      run.current = current.run_id
      const chat = createStreamingChat({
        ...chatOptions(), resumeRun: current.run_id,
        messages: [...messages, { id: current.run_id + ':user', role: 'user', parts: [{ type: 'text', text: current.prompt }] }],
      })
      setStream({ chat, Observer: ChatObserver })
      await chat.resumeStream()
      settle(chat)
      if (chat.messages.at(-1)?.role === 'user' && streamChatRef.current === chat) {
        setStream(undefined)
        setSnapshot(undefined)
        callbacks.current.recover?.()
      }
    }
    void attach(initialMessages).catch(error => {
      if (!signal.aborted) setSendError(errorMessage(error))
    })
    return () => controller.abort()
  }, [token, id, initialMessages, shouldRecover, stream, settle, chatOptions])

  // Leaving a thread only detaches. A Stop still waiting for its run id keeps the request.
  useEffect(() => () => {
    const request = pending.current
    pending.current = null
    if (stopRequested.current && !run.current) return
    void (request?.chat ?? streamChatRef.current)?.stop()
  }, [])

  async function send(text: string, pinned: string[], onRequestAccepted: () => void, selected: string[] = [], threads: string[] = []) {
    if (pending.current || initialMessages === null) return
    const request: PendingSend = { accepted: false, onAccepted: onRequestAccepted }
    run.current = null
    pending.current = request
    clearStop()
    setSendError('')
    try {
      let chat = stream?.chat
      if (!chat) {
        setPreparing(true)
        const { createStreamingChat, ChatObserver } = await import('@/lib/chat-stream')
        // The import can finish after Stop or after switching sessions.
        if (pending.current !== request) return
        chat = createStreamingChat({ ...chatOptions(), messages: initialMessages })
        setStream({ chat, Observer: ChatObserver })
      }

      request.chat = chat
      request.previousMessages = chat.messages
      const sending = chat.sendMessage({ text }, {
        body: { pinned_skills: pinned, selected_project_file_ids: selected, selected_project_thread_ids: threads },
      })
      setSnapshot({ messages: chat.messages, status: chat.status, error: chat.error })
      setPreparing(false)
      await sending
    } catch (failure) {
      if (pending.current === request) {
        setSendError(request.chat ? errorMessage(failure) : 'Could not load chat. Your draft is still here. Try Send again.')
      }
    } finally {
      if (request.chat) settle(request.chat)
      if (pending.current === request) {
        const { chat, previousMessages, accepted } = request
        if (chat && previousMessages && !accepted) {
          chat.messages = previousMessages
          setSnapshot({ messages: chat.messages, status: chat.status, error: chat.error })
        }
        pending.current = null
        setPreparing(false)
      }
    }
  }

  return {
    messages: snapshot?.messages ?? initialMessages ?? [], status,
    // A stopped run ends with an error frame, which isn't a failure to report.
    error: snapshot?.error?.message === STOPPED ? undefined : snapshot?.error,
    active, preparing, stopping, waitingForStop, sendError, stream, setSnapshot, send, stop,
    isBusy: () => pending.current !== null,
  }
}

export type SessionChat = ReturnType<typeof useSessionChat>
