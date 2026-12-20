import { Terminal } from 'lucide-react'
import { Deferred } from '@/components/Deferred'
import { Alert, AlertDescription } from '@/components/ui/alert'
import { Button } from '@/components/ui/button'
import { Empty, EmptyDescription, EmptyHeader, EmptyMedia, EmptyTitle } from '@/components/ui/empty'
import {
  MessageScroller, MessageScrollerButton, MessageScrollerContent, MessageScrollerItem,
  MessageScrollerProvider, MessageScrollerViewport,
} from '@/components/ui/message-scroller'
import { Skeleton } from '@/components/ui/skeleton'
import type { SessionChat } from '@/hooks/use-session-chat'
import type { Transcript } from '@/hooks/use-transcript'
import type { FleetMessage } from '@/lib/messages'
import { ChatMessage, type MessageContext } from './ChatMessage'
import { ChatPlaceholder } from './ChatPlaceholder'

export function ChatTranscript({ transcript, messages, status, linkedRun, hasSkills, context }: {
  transcript: Transcript
  messages: FleetMessage[]
  status: SessionChat['status']
  linkedRun: string | null
  hasSkills: boolean
  context: MessageContext
}) {
  if (transcript.initialMessages === null) return (
    <ChatPlaceholder showHeader={false} loading={!transcript.error} error={transcript.error} actionLabel="Retry" onAction={transcript.retry} />
  )
  const latestPromptIndex = messages.findLastIndex((message) => message.role === 'user')
  const turns = new Map<string, number>()
  if (context.projectId) {
    for (const message of messages) {
      if (message.role === 'assistant') turns.set(message.id, turns.size + 1)
    }
  }
  return (
    <Deferred fallback={(
      <div role="status" aria-label="Loading transcript" className="chat-content-rail min-h-0 flex-1 pt-5 sm:pt-7">
        <Skeleton className="h-24 w-full motion-reduce:animate-none" />
      </div>
    )}>
      <MessageScrollerProvider autoScroll defaultScrollPosition="last-anchor">
        <MessageScroller className="flex-1">
          <MessageScrollerViewport>
            <OlderMessages transcript={transcript} />
            <MessageScrollerContent className="chat-content-rail py-5 sm:py-7" aria-label="Conversation">
              {messages.length ? messages.map((message, index) => {
                const latest = index === messages.length - 1
                return (
                  <MessageScrollerItem
                    key={message.id}
                    messageId={message.id}
                    scrollAnchor={message.role === 'user'}
                    // Measure the latest turn at its real height before positioning the saved transcript.
                    className={latestPromptIndex >= 0 && index >= latestPromptIndex ? '[content-visibility:visible]' : undefined}
                  >
                    <ChatMessage
                      message={message} linked={linkedRun === message.id} context={context}
                      turn={turns.get(message.id) ?? 0}
                      live={latest && status === 'streaming'} pending={latest && status !== 'ready'}
                    />
                  </MessageScrollerItem>
                )
              }) : (
                <MessageScrollerItem className="flex flex-1 items-center">
                  <Empty>
                    <EmptyHeader>
                      <EmptyMedia variant="icon"><Terminal /></EmptyMedia>
                      <EmptyTitle>Start a conversation</EmptyTitle>
                      <EmptyDescription>
                        Ask Fleet a question or attach files from your device.
                        {hasSkills && ' Type @ to pin a skill.'}
                      </EmptyDescription>
                    </EmptyHeader>
                  </Empty>
                </MessageScrollerItem>
              )}
            </MessageScrollerContent>
          </MessageScrollerViewport>
          <MessageScrollerButton aria-label="Jump to latest message" />
        </MessageScroller>
      </MessageScrollerProvider>
    </Deferred>
  )
}

function OlderMessages({ transcript }: { transcript: Transcript }) {
  const { hasOlder, olderError, loadingOlder, loadOlder } = transcript
  if (!hasOlder && !olderError) return null
  return (
    <div className="chat-content-rail flex flex-col gap-2 pt-5 sm:pt-7">
      {hasOlder && (
        <Button variant="ghost" size="sm" className="self-center" disabled={loadingOlder} onClick={() => void loadOlder()}>
          {loadingOlder ? 'Loading older messages…' : 'Load older messages'}
        </Button>
      )}
      {olderError && <Alert variant="destructive"><AlertDescription>{olderError}</AlertDescription></Alert>}
    </div>
  )
}
