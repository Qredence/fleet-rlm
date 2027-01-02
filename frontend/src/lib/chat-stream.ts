import { Chat, useChat } from '@ai-sdk/react'
import { DefaultChatTransport, type ChatStatus } from 'ai'
import { useLayoutEffect } from 'react'
import { bearerHeaders, chatPath, sessionPath } from './api'
import { chatFetch } from './chat-fetch'
import type { FleetMessage } from './messages'

export type ChatSnapshot = {
  messages: FleetMessage[]
  status: ChatStatus
  error: Error | undefined
}

export function createStreamingChat({ id, token, messages, onRun, resumeRun, consumeRecentStop, onWaitingForStop, stopRequested, onRequestAccepted, onAccepted, onComplete }: {
  id: string
  onRun?: (id: string | null) => void
  resumeRun?: string
  token: string
  messages: FleetMessage[]
  consumeRecentStop: () => boolean
  onWaitingForStop: (waiting: boolean) => void
  stopRequested?: () => boolean
  onRequestAccepted: () => void
  onAccepted: () => void
  onComplete: () => void
}) {
  // The run this chat follows: the one it reattached to, or the one its last send started.
  let run = resumeRun
  return new Chat<FleetMessage>({
    id,
    messages,
    transport: new DefaultChatTransport<FleetMessage>({
      api: chatPath(id),
      headers: bearerHeaders(token),
      resumeStreamIsReplay: true,
      prepareReconnectToStreamRequest: () => ({ api: `${sessionPath(id)}/runs/${run}/stream` }),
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
      fetch: chatFetch(consumeRecentStop, onWaitingForStop, response => {
        const started = response.headers.get('x-fleet-run')
        run = started ?? run
        onRun?.(started)
        onRequestAccepted()
        onAccepted()
      }, stopRequested),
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
