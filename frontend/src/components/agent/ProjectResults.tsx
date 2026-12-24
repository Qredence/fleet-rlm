import type { ProjectFilePage } from '@/lib/api'
import { typeClass } from '@/lib/type-scale'
import { cn } from '@/lib/utils'

/** The results that the turn which just finished shared with its project. */
export function ProjectResults({ active, turns, page, runId }: {
  active: boolean
  /** Turns finished since the thread opened. Results of earlier turns are not news. */
  turns: number
  page: ProjectFilePage | null
  runId?: string
}) {
  const shared = page?.files.filter((file) => file.source_kind === 'artifact' && file.source_run_id === runId)
  if (active || !turns || !runId || !shared?.length) return null
  return (
    <section aria-label="Thread results" className="chat-content-rail max-h-28 shrink-0 overflow-auto pb-2">
      <ul role="status" className={cn(typeClass('caption'), 'flex flex-col gap-1')}>
        {shared.map((file) => (
          <li key={file.id} className="flex flex-wrap items-center gap-2">
            <span className="break-all text-foreground">{file.path}</span>
            <span className="text-muted-foreground">Shared with project</span>
          </li>
        ))}
      </ul>
    </section>
  )
}
