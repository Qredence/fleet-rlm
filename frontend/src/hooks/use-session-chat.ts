import { useCallback, useEffect, useRef, useState, type RefObject } from 'react'
import { bearerHeaders, errorMessage, sessionPath } from '@/lib/api'
import { STOP_RETRY_WINDOW_MS } from '@/lib/chat-fetch'
import type { ChatObserver, ChatSnapshot, createStreamingChat } from '@/lib/chat-stream'
import type { FleetMessage } from '@/lib/messages'

type StreamingChat = ReturnType<typeof createStreamingChat>
/** The error text the server ends a cancelled run with. */
const STOPPED = 'Stopped'
/** Waits between tries to follow a run again after its connection drops. The last one repeats. */
const RECONNECT_DELAYS = [500, 2000, 5000]

/** Whether fetch or a cut response body threw, as the SDK tells them apart. */
function disconnected(error: Error | undefined) {
  return error instanceof TypeError && /fetch|network|load failed|input stream/i.test(error.message)
}

type PendingSend = {
  chat?: StreamingChat
  previousMessages?: FleetMessage[]
  accepted: boolean
  onAccepted: () => void
}

export function useSessionChat({ id, token, running, reload, initialMessages, recentStops, onAccepted, onComplete, onStopped }: {
  id: string
  /** The server's last word on the thread is that a run is going. */
  running: boolean
  /** Reads the saved transcript again. */
  reload: () => void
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
  /** Tries since the connection dropped, 0 while it holds. */
  const [reconnects, setReconnects] = useState(0)
  const gone = useRef(false)
  const reloaded = useRef(false)
  const callbacks = useRef({ onComplete, reload })
  useEffect(() => { callbacks.current = { onComplete, reload } })

  const status = snapshot?.status ?? 'ready'
  const active = preparing || reconnects > 0 || status === 'submitted' || status === 'streaming'
  // The first tries are quiet. After them the lost connection shows, and Stop stays.
  const quiet = reconnects > 0 && reconnects <= RECONNECT_DELAYS.length

  // A reloaded transcript replaces what a dropped chat was still showing.
  const [shown, setShown] = useState(initialMessages)
  if (shown !== initialMessages) {
    setShown(initialMessages)
    if (!stream) setSnapshot(undefined)
  }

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
      // A later send owns Stop now.
      if (run.current !== target) return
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

  /** Follows the chat's run. A reply that adds nothing means it ended, and the transcript has it. */
  const follow = useCallback(async (chat: StreamingChat) => {
    const last = chat.messages.at(-1)
    await chat.resumeStream()
    const ended = chat.messages.at(-1) === last && (!chat.error || chat.error.message === STOPPED)
    if (!ended || gone.current || streamChatRef.current !== chat) return
    streamChatRef.current = undefined
    reloaded.current = true
    setStream(undefined)
    setSnapshot({ messages: chat.messages, status: 'ready', error: undefined })
    callbacks.current.reload()
  }, [])

  /** A dropped connection only detaches this viewer, so it tries until the run answers. */
  const reconnect = useCallback(async (chat: StreamingChat) => {
    for (let attempt = 1; run.current && disconnected(chat.error); attempt++) {
      setReconnects(attempt)
      const delay = RECONNECT_DELAYS[Math.min(attempt, RECONNECT_DELAYS.length) - 1]
      await new Promise(resolve => setTimeout(resolve, delay))
      if (gone.current) return
      const last = chat.messages.at(-1)
      await follow(chat)
      // Frames arrived, so a later drop starts over.
      if (chat.messages.at(-1) !== last) attempt = 0
    }
    setReconnects(0)
  }, [follow])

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

  useEffect(() => {
    if (!running) reloaded.current = false
    if (!running || !initialMessages || pending.current || stream) return
    const controller = new AbortController()
    const { signal } = controller
    async function attach(messages: FleetMessage[]) {
      const response = await fetch(`${sessionPath(id)}/runs/active`, { headers: bearerHeaders(token), signal, cache: 'no-store' })
      if (!response.ok) throw new Error('Could not reconnect to this run.')
      const current: { run_id: string, prompt: string } | null = await response.json()
      if (signal.aborted || pending.current) return
      if (!current) {
        // It ended after the transcript was read. One reload brings its answer.
        if (!reloaded.current) {
          reloaded.current = true
          callbacks.current.reload()
        }
        return
      }
      const { createStreamingChat, ChatObserver } = await import('@/lib/chat-stream')
      if (signal.aborted || pending.current) return
      run.current = current.run_id
      // A run that is still closing can already have its prompt in the transcript.
      const asked = current.run_id + ':user'
      const chat = createStreamingChat({
        ...chatOptions(), resumeRun: current.run_id,
        messages: messages.some(message => message.id === asked) ? messages
          : [...messages, { id: asked, role: 'user', parts: [{ type: 'text', text: current.prompt }] }],
      })
      streamChatRef.current = chat
      setStream({ chat, Observer: ChatObserver })
      await follow(chat)
      await reconnect(chat)
      settle(chat)
    }
    void attach(initialMessages).catch(error => {
      if (!signal.aborted) setSendError(errorMessage(error))
    })
    return () => controller.abort()
  }, [token, id, initialMessages, running, stream, settle, follow, reconnect, chatOptions])

  // Leaving a thread only detaches. A Stop still waiting for its run id keeps the request.
  useEffect(() => {
    gone.current = false
    return () => {
      gone.current = true
      const request = pending.current
      pending.current = null
      if (stopRequested.current && !run.current) return
      void (request?.chat ?? streamChatRef.current)?.stop()
    }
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
      if (pending.current === request) await reconnect(chat)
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
    error: quiet || snapshot?.error?.message === STOPPED ? undefined : snapshot?.error,
    active, preparing, stopping, waitingForStop, sendError, stream, setSnapshot, send, stop,
    isBusy: () => pending.current !== null,
  }
}

export type SessionChat = ReturnType<typeof useSessionChat>
