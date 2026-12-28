import { Chat, useChat } from '@ai-sdk/react'
import { DefaultChatTransport, type ChatStatus } from 'ai'
import { useLayoutEffect } from 'react'
import { chatPath } from './api'
import type { AuthFetch } from './auth'
import { chatFetch } from './chat-fetch'
import type { FleetMessage } from './messages'

export type ChatSnapshot = {
  messages: FleetMessage[]
  status: ChatStatus
  error: Error | undefined
}

export function createStreamingChat({ id, authFetch, messages, consumeRecentStop, onWaitingForStop, onRequestAccepted, onAccepted, onComplete }: {
  id: string
  authFetch: AuthFetch
  messages: FleetMessage[]
  consumeRecentStop: () => boolean
  onWaitingForStop: (waiting: boolean) => void
  onRequestAccepted: () => void
  onAccepted: () => void
  onComplete: () => void
}) {
  let firstTurnPending = messages.length === 0

  return new Chat<FleetMessage>({
    id,
    messages,
    transport: new DefaultChatTransport<FleetMessage>({
      api: chatPath(id),
      headers: {},
      prepareSendMessagesRequest: ({ messages: outgoing, body }) => {
        const latest = outgoing.findLast((message) => message.role === 'user')
        return {
          body: {
            messages: latest ? [{ role: latest.role, parts: latest.parts }] : [],
            pinned_skills: body?.pinned_skills ?? [],
            // The server resolves the project and pinned revision for these ids.
            selected_project_file_ids: body?.selected_project_file_ids ?? [],
            selected_project_thread_ids: body?.selected_project_thread_ids ?? [],
          },
        }
      },
      fetch: chatFetch(authFetch, consumeRecentStop, onWaitingForStop, () => {
        onRequestAccepted()
        if (!firstTurnPending) return
        firstTurnPending = false
        onAccepted()
      }),
    }),
    onFinish: onComplete,
  })
}

export function ChatObserver({ chat, onChange }: {
  chat: Chat<FleetMessage>
  onChange: (snapshot: ChatSnapshot) => void
}) {
  const { messages, status, error } = useChat({ chat })
  useLayoutEffect(() => {
    onChange({ messages, status, error })
  }, [messages, status, error, onChange])
  return null
}
