import type { LucideIcon } from 'lucide-react'
import { useEffect, type RefObject } from 'react'
import { PopoverContent } from '@/components/ui/popover'
import type { ProjectFile, Session } from '@/lib/api'
import { RowHighlight } from './RowHighlight'

export interface ComposerRow {
  /** The element's id, for aria-activedescendant. */
  id: string
  label: string
  description: string
  icon: LucideIcon
  disabled?: boolean
  /** What replaces the word being typed. */
  insert: string
  /** The project file to add. */
  file?: ProjectFile
  /** The project thread to refer to. */
  thread?: Session
}

/** The list above the composer. Focus stays in the text box, which moves `active` and picks. */
export function ComposerMenu({ id, label, rows, active, query, anchor, onActive, onPick }: {
  id: string
  label: string
  rows: ComposerRow[]
  active?: ComposerRow
  query: string
  anchor: RefObject<HTMLElement | null>
  onActive: (index: number) => void
  onPick: (row: ComposerRow) => void
}) {
  const activeId = active?.id
  useEffect(() => {
    if (activeId) document.getElementById(activeId)?.scrollIntoView({ block: 'nearest' })
  }, [activeId])

  return (
    <PopoverContent
      aria-label={label} anchor={anchor} side="top" align="start" sideOffset={8} initialFocus={false} finalFocus={false}
      className="max-h-[min(20rem,var(--available-height))] w-(--anchor-width) animate-in overflow-y-auto overscroll-contain p-1 duration-150 fade-in-0 motion-reduce:animate-none"
    >
      <RowHighlight rows={['[data-active]']}>
        <div id={id} role="listbox" aria-label={label}>
          {rows.map((row, index) => (
            <div
              key={row.id} id={row.id} role="option" aria-selected={row === active} aria-disabled={row.disabled || undefined}
              data-active={row === active || undefined}
              onMouseDown={(event) => event.preventDefault()}
              onPointerMove={(event) => { if (event.pointerType === 'mouse') onActive(index) }}
              onClick={() => onPick(row)}
              className="flex h-8 cursor-default items-center gap-2 rounded-md px-2 text-sm select-none aria-disabled:opacity-50 pointer-coarse:h-11"
            >
              <row.icon aria-hidden="true" className="size-4 shrink-0 text-muted-foreground" />
              <span className="max-w-3/5 shrink-0 truncate font-medium" title={row.label}>{row.label}</span>
              <span className="min-w-0 flex-1 truncate text-xs text-muted-foreground" title={row.description}>{row.description}</span>
            </div>
          ))}
        </div>
      </RowHighlight>
      {rows.length === 0 && (
        <p role="status" className="flex min-h-8 items-center px-2 text-sm text-muted-foreground">No matches for “{query}”.</p>
      )}
    </PopoverContent>
  )
}
