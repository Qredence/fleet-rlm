import { CircleAlert, LoaderCircle, MessageSquare, Plus } from 'lucide-react'
import { useRef, useState, type ReactNode } from 'react'
import { NavLink } from 'react-router'
import { FluidHoverHighlight } from '@/components/fluid-hover-highlight'
import { Input } from '@/components/ui/input'
import { Button } from '@/components/ui/button'
import { Empty, EmptyDescription, EmptyHeader } from '@/components/ui/empty'
import { useFluidHover, useRegisterFluidHoverItem, type UseFluidHoverReturn } from '@/hooks/use-fluid-hover'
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

const relative = new Intl.RelativeTimeFormat(undefined, { numeric: 'auto', style: 'narrow' })

function ago(iso: string, now: number) {
  const minutes = Math.round((new Date(iso).getTime() - now) / 60_000)
  if (Math.abs(minutes) < 60) return relative.format(minutes, 'minute')
  const hours = Math.round(minutes / 60)
  if (Math.abs(hours) < 24) return relative.format(hours, 'hour')
  const days = Math.round(hours / 24)
  return Math.abs(days) < 30 ? relative.format(days, 'day') : new Date(iso).toLocaleDateString()
}

function StateGlyph({ state }: { state: ThreadState }) {
  if (state === 'working') return <LoaderCircle aria-hidden="true" className="size-4 shrink-0 animate-spin text-primary motion-reduce:animate-none" />
  if (state === 'attention') return <CircleAlert aria-hidden="true" className="size-4 shrink-0 text-destructive" />
  return <MessageSquare aria-hidden="true" className="size-4 shrink-0 text-muted-foreground" />
}

function ThreadRow({ session, state, index, register, now }: {
  session: Session
  state: ThreadState
  index: number
  register: UseFluidHoverReturn['registerItem']
  now: number
}) {
  const ref = useRef<HTMLLIElement>(null)
  useRegisterFluidHoverItem(register, index, ref)
  return (
    <li ref={ref} className="relative">
      <NavLink
        to={`/sessions/${session.id}`} title={session.title}
        className="group/thread flex h-9 min-w-0 items-center gap-2 rounded-md px-2 text-sm text-muted-foreground outline-none transition-colors duration-80 hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring aria-[current=page]:bg-active aria-[current=page]:text-foreground pointer-coarse:h-11"
      >
        <StateGlyph state={state} />
        <span className="min-w-0 flex-1 truncate">{session.title}</span>
        <span className={`${typeClass('caption')} shrink-0 tabular-nums text-muted-foreground`}>
          {session.deleting ? 'Deletion pending' : state === 'attention' ? 'Failed' : ago(session.updated_at, now)}
        </span>
      </NavLink>
    </li>
  )
}

/** One list per state, each with its own hover highlight, since a heading divides different kinds of rows. */
function ThreadGroup({ label, state, sessions, now }: { label: string; state: ThreadState; sessions: Session[]; now: number }) {
  const ref = useRef<HTMLUListElement>(null)
  const hover = useFluidHover(ref, { axis: 'y' })
  return (
    <section aria-label={label} className="flex flex-col gap-1">
      <h3 className={`${typeClass('caption')} px-2 text-muted-foreground`}>{label} <span className="tabular-nums">{sessions.length}</span></h3>
      <ul ref={ref} {...hover.handlers} className="relative isolate flex flex-col">
        <li role="presentation" aria-hidden="true" className="contents">
          <FluidHoverHighlight hover={hover} className="rounded-md" />
        </li>
        {sessions.map((session, index) => (
          <ThreadRow key={session.id} session={session} state={state} index={index} register={hover.registerItem} now={now} />
        ))}
      </ul>
    </section>
  )
}

/** A project's threads grouped by what they need, most urgent first, newest first within a group. */
export function ProjectThreads({ sessions, running, onNewThread, disabled, empty }: {
  sessions: Session[]
  running: string | null
  onNewThread?: () => void
  disabled?: boolean
  empty?: ReactNode
}) {
  // Ages are measured from when the list opened, so rows stay stable while it is shown.
  const [now] = useState(() => Date.now())
  const [query, setQuery] = useState('')
  const sorted = sessions.filter(({ title }) => title.toLowerCase().includes(query.trim().toLowerCase())).sort((left, right) => right.updated_at.localeCompare(left.updated_at))
  return (
    <div className="flex flex-col gap-4">
      {onNewThread && (
        <Button variant="ghost" size="sm" className="justify-start" disabled={disabled} onClick={onNewThread}>
          <Plus data-icon="inline-start" /> New thread
        </Button>
      )}
      {sessions.length > 5 && <Input type="search" aria-label="Filter threads" placeholder="Filter threads" value={query} onChange={(event) => setQuery(event.target.value)} />}
      {sessions.length > 0 && !sorted.length && <p className="text-sm text-muted-foreground">No matching threads</p>}
      {groups.map(({ state, label }) => {
        const members = sorted.filter((session) => threadState(session, running) === state)
        return members.length ? <ThreadGroup key={state} label={label} state={state} sessions={members} now={now} /> : null
      })}
      {!sessions.length && (
        <Empty className="p-3">
          <EmptyHeader>
            <EmptyDescription>{empty ?? 'No threads yet.'}</EmptyDescription>
          </EmptyHeader>
        </Empty>
      )}
    </div>
  )
}
