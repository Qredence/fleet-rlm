import { AnimatePresence, motion, useIsPresent } from 'motion/react'
import { Alert, AlertDescription } from '@/components/ui/alert'
import { Button } from '@/components/ui/button'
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
  if (!modelError && !sendError && !error && !skillsError && !projectError) return null
  const refusedModel = (sendError || error?.message)?.includes('Choose another model and retry')
  return (
    <Alert variant="destructive"><AlertDescription>{modelError || sendError || error?.message || skillsError || projectError}
      {refusedModel && onRetry && (
        <Button variant="outline" size="sm" disabled={retryDisabled} onClick={onRetry}>Retry last request with selected model</Button>
      )}</AlertDescription></Alert>
  )
}

function showsActivity(message?: FleetMessage) {
  return message?.role === 'assistant' && message.parts.some((part) => part.type.startsWith('tool-')
    || part.type === 'reasoning' || part.type === 'data-web-call' || part.type === 'data-run-activity'
    || (part.type === 'text' && part.text.trim()))
}

function runLabel({ preparing, waitingForStop, status }: SessionChat, latestMessage?: FleetMessage) {
  if (preparing) return 'Loading chat client…'
  if (waitingForStop) return 'Stopping previous run…'
  if (status === 'submitted') return 'Starting run…'
  if (status === 'streaming' && !showsActivity(latestMessage)) return 'Request accepted. Waiting for first activity…'
  return 'Run in progress…'
}

/** Both labels share one grid cell, so the line keeps its height. Only the arriving one is announced. */
function RunLabel({ label, starting }: { label: string; starting: boolean }) {
  const present = useIsPresent()
  return (
    <motion.span
      className="col-start-1 row-start-1 justify-self-start" aria-hidden={present ? undefined : true}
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
    <p role="status" className="grid px-1 text-xs text-muted-foreground">
      <AnimatePresence initial={false}>
        <RunLabel key={label} label={label} starting={chat.preparing || chat.status === 'submitted'} />
      </AnimatePresence>
    </p>
  )
}
