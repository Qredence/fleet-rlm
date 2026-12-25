import { X } from 'lucide-react'
import type { ReactNode } from 'react'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import type { ProjectChoice, ThreadChoice } from '@/lib/project-choice'

/** What a message will carry, one removable chip each. */
export function ComposerChips({ label, children }: { label: string; children: ReactNode }) {
  return <ul aria-label={label} className="flex flex-wrap gap-1 px-1">{children}</ul>
}

export function ComposerChip({ name, detail, removeLabel, onRemove }: {
  name: string
  detail?: string
  removeLabel: string
  onRemove: () => void
}) {
  return (
    <li>
      <Badge variant="secondary" className="h-6 gap-1 pr-0.5">
        <span className="max-w-48 truncate" title={name}>{name}</span>
        {detail && <span className="text-muted-foreground">{detail}</span>}
        <Button variant="ghost" size="icon-xs" aria-label={removeLabel} onClick={onRemove}>
          <X />
        </Button>
      </Badge>
    </li>
  )
}

/** The saved project versions a message will read, each removable. */
export function ProjectChoiceChips({ choice, label, onRemove }: {
  choice: ProjectChoice
  label: string
  onRemove: (id: string) => void
}) {
  if (!choice.size) return null
  return (
    <ComposerChips label={label}>
      {[...choice.values()].map((file) => (
        <ComposerChip
          key={file.id} name={file.path} detail={`r${file.revision}`}
          removeLabel={`Remove ${file.path} revision ${file.revision}`} onRemove={() => onRemove(file.id)}
        />
      ))}
    </ComposerChips>
  )
}

/** The threads a message refers to, each removable. */
export function ThreadChoiceChips({ choice, label, onRemove }: {
  choice: ThreadChoice
  label: string
  onRemove: (id: string) => void
}) {
  if (!choice.size) return null
  return (
    <ComposerChips label={label}>
      {[...choice.values()].map(({ id, title }) => (
        <ComposerChip key={id} name={title} detail="thread" removeLabel={`Remove thread ${title}`} onRemove={() => onRemove(id)} />
      ))}
    </ComposerChips>
  )
}
