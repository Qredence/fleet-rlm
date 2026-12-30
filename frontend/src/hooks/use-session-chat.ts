import { useCallback, useEffect, useRef, useState, type RefObject } from 'react'
import { errorMessage } from '@/lib/api'
import type { AuthFetch } from '@/lib/auth'
import { STOP_RETRY_WINDOW_MS } from '@/lib/chat-fetch'
import type { ChatObserver, ChatSnapshot, createStreamingChat } from '@/lib/chat-stream'
import type { FleetMessage } from '@/lib/messages'

type StreamingChat = ReturnType<typeof createStreamingChat>
type PendingSend = {
  chat?: StreamingChat
  previousMessages?: FleetMessage[]
  accepted: boolean
  onAccepted: () => void
}

export function useSessionChat({ id, authFetch, initialMessages, recentStops, onAccepted, onComplete, onStopped }: {
  id: string
  authFetch: AuthFetch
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
  const activeRef = useRef(false)
  const onAcceptedRef = useRef(onAccepted)
  const onStoppedRef = useRef(onStopped)

  const stopStream = useCallback((chat: StreamingChat) => {
    recentStops.current.set(id, Date.now())
    void chat.stop()
  }, [id, recentStops])

  const status = snapshot?.status ?? 'ready'
  const active = preparing || status === 'submitted' || status === 'streaming'

  useEffect(() => {
    streamChatRef.current = stream?.chat
    activeRef.current = active
    onAcceptedRef.current = onAccepted
    onStoppedRef.current = onStopped
  })

  function stop() {
    const request = pending.current
    if (request?.chat) {
      stopStream(request.chat)
      onStopped?.()
    } else if (request) {
      pending.current = null
      setPreparing(false)
    } else if (stream?.chat && active) {
      stopStream(stream.chat)
      onStopped?.()
    }
  }

  useEffect(() => () => {
    const request = pending.current
    pending.current = null
    if (request?.chat) {
      stopStream(request.chat)
      onStoppedRef.current?.()
    } else if (streamChatRef.current && activeRef.current) {
      stopStream(streamChatRef.current)
      onStoppedRef.current?.()
    }
  }, [stopStream])

  async function send(text: string, pinned: string[], onRequestAccepted: () => void, selected: string[] = [], threads: string[] = []) {
    if (pending.current || initialMessages === null) return
    const request: PendingSend = { accepted: false, onAccepted: onRequestAccepted }
    pending.current = request
    setSendError('')
    try {
      let chat = stream?.chat
      if (!chat) {
        setPreparing(true)
        const { createStreamingChat, ChatObserver } = await import('@/lib/chat-stream')
        // The import can finish after Stop or after switching sessions.
        if (pending.current !== request) return
        chat = createStreamingChat({
          id, authFetch, messages: initialMessages, onAccepted: () => onAcceptedRef.current(), onComplete,
          onRequestAccepted: () => {
            const active = pending.current
            if (active) {
              active.accepted = true
              active.onAccepted()
            }
          },
          consumeRecentStop: () => {
            const stoppedAt = recentStops.current.get(id)
            recentStops.current.delete(id)
            return stoppedAt !== undefined && Date.now() - stoppedAt < STOP_RETRY_WINDOW_MS
          },
          onWaitingForStop: setWaitingForStop,
        })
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
    messages: snapshot?.messages ?? initialMessages ?? [], status, error: snapshot?.error,
    active, preparing, waitingForStop, sendError, stream, setSnapshot, send, stop,
    isBusy: () => pending.current !== null,
  }
}

export type SessionChat = ReturnType<typeof useSessionChat>
