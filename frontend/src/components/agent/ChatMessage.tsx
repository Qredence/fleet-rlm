import { FolderUp, Terminal } from 'lucide-react'
import { lazy } from 'react'
import { Bubble, BubbleContent } from '@/components/ui/bubble'
import { Button } from '@/components/ui/button'
import { Message, MessageContent, MessageHeader } from '@/components/ui/message'
import type { FleetApi, Session } from '@/lib/api'
import type { FleetMessage } from '@/lib/messages'
import { answerDraft, answerText, type SaveDraft } from '@/lib/save-draft'
import type { InlineMessageSelection } from '@/lib/workspace-browser'

const MessageParts = lazy(() => import('./MessageParts').then(({ MessageParts }) => ({ default: MessageParts })))

/** What the messages of one thread share. */
export interface MessageContext {
  api: FleetApi
  session: Session
  projectId?: string
  openFile: (path: string) => void
  openInline: (inline: InlineMessageSelection, trigger: HTMLButtonElement) => void
  download: (path: string) => void
  review: (draft: SaveDraft, trigger: HTMLElement) => void
}

export function ChatMessage({ message, linked, turn, live, pending, context }: {
  message: FleetMessage
  /** Whether the link names this message, so it can take focus. */
  linked: boolean
  /** The answer's number in the thread, counted from 1. */
  turn: number
  live: boolean
  /** Whether this answer can still change, so it cannot be saved yet. */
  pending: boolean
  context: MessageContext
}) {
  const user = message.role === 'user'
  return (
    <Message id={`exchange-${message.id}`} tabIndex={linked ? -1 : undefined} align={user ? 'end' : 'start'} role="article" aria-label={user ? 'You' : 'Fleet'}>
      <MessageContent>
        {user ? (
          <Bubble variant="muted" align="end" className="max-w-[90%] sm:max-w-[80%]">
            <BubbleContent>
              <MessageParts parts={message.parts} preview={context.openFile} download={context.download}
                openInline={(partIndex, trigger) => context.openInline({ messageId: message.id, partIndex }, trigger)} />
            </BubbleContent>
          </Bubble>
        ) : <Answer message={message} turn={turn} live={live} pending={pending} context={context} />}
      </MessageContent>
    </Message>
  )
}

function Answer({ message, turn, live, pending, context }: {
  message: FleetMessage
  turn: number
  live: boolean
  pending: boolean
  context: MessageContext
}) {
  const { api, session, projectId, openFile, download, review } = context
  const text = projectId && !pending && answerText(message)
  return (
    <>
      <MessageHeader className="gap-2 px-0">
        <Terminal className="size-4" aria-hidden="true" /> Fleet
        {text && (
          <Button variant="ghost" size="xs" className="ml-auto"
            aria-label={`Save answer ${turn} to project as a note`}
            onClick={(event) => {
              const trigger = event.currentTarget
              void answerDraft(session, message.id, turn, text).then((draft) => review(draft, trigger))
            }}>
            <FolderUp data-icon="inline-start" /> Save to project
          </Button>
        )}
      </MessageHeader>
      <MessageParts
        parts={message.parts} live={live}
        preview={openFile} download={download}
        resolveTraceLink={api.resolveTraceLink}
        downloadSource={projectId ? (id, path) => api.downloadProjectFile(projectId, { id, path }) : undefined}
        loadRecordedTrace={signal => api.getRunTrace(session.id, message.id, signal)}
        refine={() => api.refineTurn(session.id, message.id)}
      />
    </>
  )
}
