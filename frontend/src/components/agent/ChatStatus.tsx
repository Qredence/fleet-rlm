import { CircleAlert, LoaderCircle } from 'lucide-react'
import { AnimatePresence, motion, useIsPresent } from 'motion/react'
import { Button } from '@/components/ui/button'
import { StatusPill } from '@/components/ui/status-pill'
import type { SessionChat } from '@/hooks/use-session-chat'
import type { FleetMessage } from '@/lib/messages'
import { spring } from '@/lib/springs'

/** The first failure that needs attention. A refused model also offers the request again. */
export function ChatError({ chat, modelError, skillsError, projectError, retryDisabled, onRetry }: {
  chat: SessionChat
  modelError: string
  skillsError: string
  projectError: string
  retryDisabled: boolean
  /** Sends the last request again. Missing before the first one. */
  onRetry?: () => void
}) {
  const { sendError, error } = chat
  const message = modelError || sendError || error?.message || skillsError || projectError
  if (!message) return null
  const refusedModel = (sendError || error?.message)?.includes('Choose another model and retry')
  return (
    <div role="alert" className="flex justify-center">
      <StatusPill tone="destructive">
        <span className="inline-flex min-w-0 items-center gap-1.5 text-left">
          <CircleAlert aria-hidden="true" className="size-3.5 shrink-0" />
          <span className="min-w-0">{message}</span>
        </span>
        {refusedModel && onRetry && (
          <Button variant="outline" size="xs" disabled={retryDisabled} onClick={onRetry}>
            Retry last request with selected model
          </Button>
        )}
      </StatusPill>
    </div>
  )
}

function showsActivity(message?: FleetMessage) {
  return message?.role === 'assistant' && message.parts.some((part) => part.type.startsWith('tool-')
    || part.type === 'data-web-call' || part.type === 'data-run-activity'
    || (part.type === 'text' && part.text.trim()))
}

function runLabel({ preparing, stopping, waitingForStop, status }: SessionChat, latestMessage?: FleetMessage) {
  if (preparing) return 'Loading chat client…'
  if (stopping) return 'Stopping…'
  if (waitingForStop) return 'Stopping previous run…'
  if (status === 'submitted') return 'Starting run…'
  if (status === 'streaming' && !showsActivity(latestMessage)) return 'Request accepted. Waiting for first activity…'
  return 'Run in progress…'
}

/** Both labels share one grid cell, so the pill keeps its height. Only the arriving one is announced. */
function RunLabel({ label, starting }: { label: string; starting: boolean }) {
  const present = useIsPresent()
  return (
    <motion.span
      className="col-start-1 row-start-1 justify-self-center" aria-hidden={present ? undefined : true}
      initial={{ opacity: 0 }}
      animate={{ opacity: 1, transition: { type: 'tween', duration: spring.fast.duration, ease: 'easeOut' } }}
      exit={{ opacity: 0, transition: { type: 'tween', ...spring.fast.exit, ease: 'easeIn' } }}
    >
      <span className={starting ? 'shimmer motion-reduce:shimmer-none' : undefined}>{label}</span>
    </motion.span>
  )
}

export function RunStatus({ chat, latestMessage }: { chat: SessionChat; latestMessage?: FleetMessage }) {
  if (!chat.active) return null
  const label = runLabel(chat, latestMessage)
  return (
    <div role="status" className="flex justify-center">
      <StatusPill tone="neutral">
        <span className="inline-flex min-w-0 items-center gap-1.5">
          <LoaderCircle aria-hidden="true" className="size-3.5 shrink-0 animate-spin text-muted-foreground motion-reduce:animate-none" />
          <span className="grid min-w-0">
            <AnimatePresence initial={false}>
              <RunLabel key={label} label={label} starting={chat.preparing || chat.status === 'submitted'} />
            </AnimatePresence>
          </span>
        </span>
      </StatusPill>
    </div>
  )
}
