import { CircleAlert, LoaderCircle, MessageSquare, Plus } from 'lucide-react'
import { useLayoutEffect, useRef, useState, type ReactNode } from 'react'
import { PanelList, PanelRow, PanelToolbar } from '@/components/PanelList'
import { Button } from '@/components/ui/button'
import { Empty, EmptyDescription, EmptyHeader } from '@/components/ui/empty'
import { ScrollArea } from '@/components/ui/scroll-area'
import type { Session } from '@/lib/api'
import { typeClass } from '@/lib/type-scale'

type ThreadState = 'attention' | 'working' | 'idle'

/** A thread needs the person when its last turn failed or its deletion stalled. */
function threadState(session: Session, running: string | null): ThreadState {
  if (running === session.id || session.last_run_status === 'running') return 'working'
  if (session.deleting || session.last_run_status === 'failed') return 'attention'
  return 'idle'
}

const groups: { state: ThreadState; label: string }[] = [
  { state: 'attention', label: 'Needs you' },
  { state: 'working', label: 'Working' },
  { state: 'idle', label: 'Idle' },
]

function detail(session: Session, state: ThreadState) {
  if (state === 'working') return 'Run in progress'
  if (session.deleting) return 'Deletion pending'
  if (session.last_run_status === 'failed') return 'Last turn failed'
  if (session.last_run_status === 'cancelled') return 'Last turn stopped'
  return session.last_run_status === 'completed' ? 'Last turn completed' : 'No turns yet'
}

function StateGlyph({ state }: { state: ThreadState }) {
  if (state === 'working') return <LoaderCircle className="animate-spin text-primary motion-reduce:animate-none" />
  if (state === 'attention') return <CircleAlert className="text-destructive" />
  return <MessageSquare />
}

/** A project's threads as one panel: New thread and search on top, then a list for each state, most urgent first. */
export function ProjectThreads({ sessions, running, onNewThread, onOpenThread, disabled, empty }: {
  sessions: Session[]
  running: string | null
  /** Missing when the project takes no new threads. */
  onNewThread?: () => void
  /** Runs as a thread in the list is followed. */
  onOpenThread?: () => void
  disabled?: boolean
  empty?: ReactNode
}) {
  // Ages are measured from when the list opened, so rows stay stable while it is shown.
  const [now] = useState(() => Date.now())
  const [query, setQuery] = useState<string | null>(null)
  const root = useRef<HTMLDivElement>(null)

  // Opening a thread from this list replaces the whole view, so focus returns to the row that was followed.
  useLayoutEffect(() => {
    if (document.activeElement === document.body) root.current?.querySelector<HTMLElement>('a[aria-current="page"]')?.focus()
  }, [])

  const wanted = (query ?? '').trim().toLowerCase()
  const sorted = sessions.filter(({ title }) => title.toLowerCase().includes(wanted))
    .toSorted((left, right) => right.updated_at.localeCompare(left.updated_at))
  return (
    <div ref={root} className="flex h-full min-h-0 flex-col">
      <PanelToolbar search={sessions.length > 0 ? {
        label: 'Search threads', placeholder: 'Search threads by title', query, onQuery: setQuery,
      } : undefined}>
        {onNewThread ? (
          <Button variant="secondary" size="sm" className="pointer-coarse:h-11" disabled={disabled} onClick={onNewThread}>
            <Plus data-icon="inline-start" /> New thread
          </Button>
        ) : <span className={typeClass('body')}>All threads</span>}
      </PanelToolbar>
      <ScrollArea className="min-h-0 flex-1">
        <div className="@container flex min-w-0 flex-col gap-4 px-2 pt-3 pb-4">
          {wanted && <p role="status" className={sorted.length ? 'sr-only' : 'p-3 text-center text-sm text-muted-foreground'}>
            {sorted.length ? `${sorted.length} matching threads` : 'No matching threads'}
          </p>}
          {groups.map(({ state, label }) => {
            const members = sorted.filter((session) => threadState(session, running) === state)
            return members.length > 0 && (
              <section key={state} aria-label={label} className="flex flex-col gap-1">
                <h3 className={`${typeClass('caption')} px-2.5 text-muted-foreground`}>{label} <span className="tabular-nums">{members.length}</span></h3>
                <PanelList label={`${label} threads`}>
                  {(register) => members.map((session, index) => (
                    <PanelRow
                      key={session.id} index={index} register={register} to={`/sessions/${session.id}`} onOpen={onOpenThread}
                      icon={<StateGlyph state={state} />} title={session.title} meta={detail(session, state)}
                      edited={session.updated_at} now={now}
                    />
                  ))}
                </PanelList>
              </section>
            )
          })}
          {!sessions.length && (
            <Empty className="p-3">
              <EmptyHeader>
                <EmptyDescription>{empty ?? 'No threads yet.'}</EmptyDescription>
              </EmptyHeader>
            </Empty>
          )}
        </div>
      </ScrollArea>
    </div>
  )
}
