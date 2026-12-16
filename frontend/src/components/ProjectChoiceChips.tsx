import { X } from 'lucide-react'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import type { ProjectChoice } from '@/lib/project-choice'

/** The saved project versions a message will read, each removable. */
export function ProjectChoiceChips({ choice, label, onRemove }: {
  choice: ProjectChoice
  label: string
  onRemove: (id: string) => void
}) {
  if (!choice.size) return null
  return (
    <ul aria-label={label} className="flex flex-wrap gap-1 px-1">
      {[...choice.values()].map((file) => (
        <li key={file.id}>
          <Badge variant="secondary" className="h-6 gap-1 pr-0.5">
            <span className="max-w-48 truncate">{file.path}</span>
            <span className="text-muted-foreground">r{file.revision}</span>
            <Button variant="ghost" size="icon-xs" aria-label={`Remove ${file.path} revision ${file.revision}`}
              onClick={() => onRemove(file.id)}>
              <X />
            </Button>
          </Badge>
        </li>
      ))}
    </ul>
  )
}
