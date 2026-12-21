import { ChevronRight, Package } from 'lucide-react'
import { useEffect, useState } from 'react'
import { Link } from 'react-router'
import { Markdown } from '@/components/Markdown'
import { PanelList, PanelRow, rowActionClass } from '@/components/PanelList'
import { PanelError, PanelLoading } from '@/components/PanelStatus'
import type { Removal } from '@/components/RemoveKnowledgeDialog'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Empty, EmptyDescription, EmptyHeader } from '@/components/ui/empty'
import { errorMessage, type FleetApi, type Memory, type Project, type Skill, type SkillDetail } from '@/lib/api'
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

const chevron = (
  <span aria-hidden="true" className="flex shrink-0 justify-end text-muted-foreground @sm:-ml-3 @sm:w-16 pointer-coarse:ml-0 pointer-coarse:w-auto">
    <ChevronRight className="size-4" />
  </span>
)

function skillRemoval(name: string): Pick<Removal, 'title' | 'description'> {
  return {
    title: `Remove ${name}?`,
    description: 'This uninstalls the Skill from this project. Other projects are unaffected.',
  }
}

function SkillBadges({ owned, alwaysUsed }: { owned: boolean; alwaysUsed: boolean }) {
  if (!owned && !alwaysUsed) return null
  return (
    <span className="flex items-center gap-1.5">
      {owned && <Badge variant="outline">This project</Badge>}
      {alwaysUsed && <Badge variant="secondary">Always used</Badge>}
    </span>
  )
}

export function ProjectSkills({ skills, owned, project, onOpen, onRemove }: {
  skills: Skill[]
  owned: string[]
  project: Project
  onOpen: (name: string) => void
  onRemove: (removal: Pick<Removal, 'title' | 'description'>, name: string) => void
}) {
  const described = new Map(skills.map(({ name, description }) => [name, description]))
  // Skills installed here stay listed even when the policy turns them off, so they can be removed.
  const names = [...owned, ...allowedSkills(skills, project).map(({ name }) => name).filter((name) => !owned.includes(name))]
  if (!names.length) return <Nothing>No Skills are available to this project.</Nothing>
  return (
    <PanelList label="Project Skills">
      {(register) => names.map((name, index) => {
        const isOwned = owned.includes(name)
        const canRemove = isOwned && !project.archived_at
        const alwaysUsed = project.default_pins.includes(name)
        return (
          <PanelRow
            key={name}
            index={index}
            register={register}
            focusKey={`skill:${name}`}
            icon={<Package />}
            title={name}
            label={`Open Skill ${name}`}
            note={isOwned || alwaysUsed ? <SkillBadges owned={isOwned} alwaysUsed={alwaysUsed} /> : undefined}
            meta={described.get(name)}
            onOpen={() => onOpen(name)}
            trailing={canRemove ? undefined : chevron}
            actions={canRemove ? (
              <Button
                size="xs"
                variant="ghost"
                className={cn(rowActionClass, 'pointer-coarse:h-11')}
                aria-label={`Remove ${name}`}
                onClick={() => onRemove(skillRemoval(name), name)}
              >
                Remove
              </Button>
            ) : undefined}
          />
        )
      })}
    </PanelList>
  )
}

export function ProjectSkillView({ api, project, name, owned, summary, refreshToken = 0, onRemove }: {
  api: FleetApi
  project: Project
  name: string
  owned: boolean
  summary?: Skill
  refreshToken?: number
  onRemove?: (removal: Pick<Removal, 'title' | 'description'>, name: string) => void
}) {
  const [skill, setSkill] = useState<SkillDetail>()
  const [error, setError] = useState('')
  const [attempt, setAttempt] = useState(0)

  useEffect(() => {
    const request = new AbortController()
    void api.getSkill(name, request.signal, project.id).then((result) => {
      if (request.signal.aborted) return
      setSkill(result)
      setError('')
    }).catch((failure) => {
      if (!request.signal.aborted) setError(errorMessage(failure))
    })
    return () => request.abort()
  }, [api, name, project.id, refreshToken, attempt])

  if (error) {
    return (
      <div className="flex flex-col items-start gap-2 p-2.5">
        <PanelError>{error}</PanelError>
        <Button
          type="button"
          size="xs"
          variant="outline"
          className="pointer-coarse:h-11"
          onClick={() => { setError(''); setAttempt((v) => v + 1) }}
        >
          Retry
        </Button>
      </div>
    )
  }

  if (!skill) return <PanelLoading label="Loading Skill" />

  const alwaysUsed = project.default_pins.includes(skill.name)
  const description = skill.description || summary?.description
  return (
    <article aria-label={`Skill ${skill.name}`} className="flex flex-col gap-3 px-2.5 py-2 wrap-anywhere">
      <header className="flex flex-col gap-1.5 border-b pb-3">
        <div className="flex flex-wrap items-center gap-2">
          <h3 className={cn(typeClass('subtitle'), 'weight-semibold text-foreground')}>@{skill.name}</h3>
          <SkillBadges owned={owned} alwaysUsed={alwaysUsed} />
          {owned && !project.archived_at && onRemove && (
            <Button
              type="button"
              size="xs"
              variant="ghost"
              className="ml-auto pointer-coarse:h-11"
              aria-label={`Remove ${skill.name}`}
              onClick={() => onRemove(skillRemoval(skill.name), skill.name)}
            >
              Remove
            </Button>
          )}
        </div>
        {description && <p className={cn(typeClass('caption'), 'text-muted-foreground')}>{description}</p>}
      </header>
      <Markdown mode="static" disallowedElements={['img']}>
        {skill.body || 'This skill has no instructions.'}
      </Markdown>
    </article>
  )
}
