import { Link } from 'react-router'
import type { Removal } from '@/components/RemoveKnowledgeDialog'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Empty, EmptyDescription, EmptyHeader } from '@/components/ui/empty'
import type { Memory, Project, Skill } from '@/lib/api'
import { allowedSkills, memoryRun, needsReview } from '@/lib/project-knowledge'
import { typeClass } from '@/lib/type-scale'
import { cn } from '@/lib/utils'

function Nothing({ children }: { children: string }) {
  return <Empty className="p-6"><EmptyHeader><EmptyDescription>{children}</EmptyDescription></EmptyHeader></Empty>
}

const card = 'flex flex-col gap-1.5 px-2.5 py-3 wrap-anywhere'

export function ProjectMemories({ memories, onApprove, onRemove }: {
  memories: Memory[]
  onApprove: (item: Memory) => void
  onRemove: (removal: Pick<Removal, 'title' | 'description'>, item: Memory) => void
}) {
  if (!memories.length) return <Nothing>No memories yet. Fleet suggests facts and procedures worth keeping as threads run.</Nothing>
  const sorted = memories.toSorted((left, right) => Number(needsReview(right)) - Number(needsReview(left)))
  return (
    <ul aria-label="Project memories" className="flex flex-col divide-y">
      {sorted.map((item) => (
        <li key={item.id} className={card}>
          <p className={cn(typeClass('caption'), 'flex flex-wrap items-center gap-x-1.5 text-muted-foreground')}>
            {memoryRun(item) ? 'Procedure' : 'Fact'} ·{' '}
            {item.session_id
              ? <Link to={`/sessions/${item.session_id}`} className="rounded-sm underline underline-offset-3 outline-none hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring">Source thread</Link>
              : `Deleted thread ${item.origin_session_id?.slice(-8) ?? ''}`}
            {needsReview(item) && <Badge variant="secondary">To review</Badge>}
          </p>
          <p className={typeClass('body')}>{item.content}</p>
          <div className="-ml-2 flex flex-wrap gap-1">
            {needsReview(item) && <Button size="xs" variant="outline" className="ml-2 pointer-coarse:h-11" onClick={() => onApprove(item)}>Approve for project</Button>}
            <Button size="xs" variant="ghost" className="pointer-coarse:h-11" onClick={() => onRemove({
              title: 'Remove this memory?', description: 'Threads in this project will no longer recall it. This cannot be undone.',
            }, item)}>Remove</Button>
          </div>
        </li>
      ))}
    </ul>
  )
}

export function ProjectSkills({ skills, owned, project, onRemove }: {
  skills: Skill[]
  owned: string[]
  project: Project
  onRemove: (removal: Pick<Removal, 'title' | 'description'>, name: string) => void
}) {
  const described = new Map(skills.map(({ name, description }) => [name, description]))
  // Skills installed here stay listed even when the policy turns them off, so they can be removed.
  const names = [...owned, ...allowedSkills(skills, project).map(({ name }) => name).filter((name) => !owned.includes(name))]
  if (!names.length) return <Nothing>No Skills are available to this project.</Nothing>
  return (
    <ul aria-label="Project Skills" className="flex flex-col divide-y">
      {names.map((name) => (
        <li key={name} className={card}>
          <div className="flex min-h-6 flex-wrap items-center gap-2">
            <span className={typeClass('subtitle')}>{name}</span>
            {owned.includes(name) && <Badge variant="outline">This project</Badge>}
            {project.default_pins.includes(name) && <Badge variant="secondary">Always used</Badge>}
            {owned.includes(name) && (
              <Button size="xs" variant="ghost" className="ml-auto pointer-coarse:h-11" aria-label={`Remove ${name}`} onClick={() => onRemove({
                title: `Remove ${name}?`, description: 'This uninstalls the Skill from this project. Other projects are unaffected.',
              }, name)}>Remove</Button>
            )}
          </div>
          {described.get(name) && <p className={cn(typeClass('caption'), 'line-clamp-2 text-muted-foreground')} title={described.get(name)}>{described.get(name)}</p>}
        </li>
      ))}
    </ul>
  )
}
