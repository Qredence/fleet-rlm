import { ArrowDown, ChevronRight, Ellipsis, Search } from 'lucide-react'
import { useId, useRef, type ComponentProps, type ReactNode, type RefObject } from 'react'
import { NavLink } from 'react-router'
import { FluidHoverHighlight } from '@/components/fluid-hover-highlight'
import { Button } from '@/components/ui/button'
import { DeferredDropdownMenu } from '@/components/ui/deferred-dropdown-menu'
import { Input } from '@/components/ui/input'
import { Tooltip, TooltipContent, TooltipTrigger } from '@/components/ui/tooltip'
import { useFluidHover, useRegisterFluidHoverItem, type UseFluidHoverReturn } from '@/hooks/use-fluid-hover'
import type { ContextSort } from '@/lib/context-place'
import { ago } from '@/lib/relative-time'
import { typeClass } from '@/lib/type-scale'
import { cn } from '@/lib/utils'

type Register = UseFluidHoverReturn['registerItem']

/** An icon button that names itself, for the side panel's toolbar and rows. */
export function PanelAction({ label, className, children, ...props }: ComponentProps<typeof Button> & { label: string }) {
  return (
    <Tooltip>
      <TooltipTrigger render={(
        <Button variant="ghost" size="icon-sm" aria-label={label} className={cn('pointer-coarse:size-11', className)} {...props} />
      )}>
        {children}
      </TooltipTrigger>
      <TooltipContent>{label}</TooltipContent>
    </Tooltip>
  )
}

/** The row under the panel's tabs. `query` is null while the search field is closed. */
export function PanelToolbar({ children, actions, search }: {
  children: ReactNode
  actions?: ReactNode
  search?: { label: string; placeholder: string; query: string | null; onQuery: (query: string | null) => void }
}) {
  const toggle = useRef<HTMLButtonElement>(null)
  const open = typeof search?.query === 'string'
  return (
    <div className="shrink-0 border-b">
      <div className="flex h-10 items-center gap-1 px-2.5 pointer-coarse:h-12">
        <div className="flex min-w-0 flex-1 items-center">{children}</div>
        {actions}
        {search && (
          <PanelAction
            ref={toggle} label={open ? 'Close search' : search.label} aria-expanded={open}
            onClick={() => search.onQuery(open ? null : '')}
          >
            <Search />
          </PanelAction>
        )}
      </div>
      {search && open && (
        <div role="search" className="px-2.5 pb-2.5">
          <Input
            type="search" autoFocus aria-label={search.label} placeholder={search.placeholder} maxLength={200}
            value={search.query ?? ''} onChange={(event) => search.onQuery(event.target.value)}
            onKeyDown={(event) => {
              if (event.key !== 'Escape') return
              // Close the field only, not the sheet that may hold the panel.
              event.preventDefault()
              event.stopPropagation()
              toggle.current?.focus()
              search.onQuery(null)
            }}
          />
        </div>
      )}
    </div>
  )
}

interface PanelCrumb {
  label: string
  onOpen: () => void
}

function CrumbButton({ crumb, index, register }: { crumb: PanelCrumb; index: number; register: Register }) {
  const ref = useRef<HTMLLIElement>(null)
  useRegisterFluidHoverItem(register, index, ref)
  return (
    <li ref={ref} className="relative flex min-w-0 shrink-0 items-center">
      <button
        type="button" title={crumb.label} onClick={crumb.onOpen}
        className={cn(
          typeClass('body'),
          'flex h-7 min-w-0 cursor-pointer items-center gap-1 rounded-md pr-1 pl-1.5 text-muted-foreground outline-none transition-colors duration-80 hover:text-foreground focus-visible:text-foreground focus-visible:ring-2 focus-visible:ring-ring pointer-coarse:h-11',
        )}
      >
        <span className="max-w-28 truncate">{crumb.label}</span>
        <ChevronRight aria-hidden="true" className="size-3.5 shrink-0" />
      </button>
    </li>
  )
}

/** The path to what the panel shows. Every step but the last opens that step; a long middle folds into a menu. */
export function PanelTrail({ crumbs, current }: { crumbs: PanelCrumb[]; current: RefObject<HTMLSpanElement | null> }) {
  const ref = useRef<HTMLOListElement>(null)
  const hover = useFluidHover(ref, { axis: 'x', gapClick: false })
  const page = crumbs.at(-1)
  const steps = crumbs.slice(0, -1)
  const folded = steps.length > 3 ? steps.slice(1, -1) : []
  const shown = folded.length ? [steps[0], steps[steps.length - 1]] : steps
  return (
    <nav aria-label="Context path" className="min-w-0">
      <ol ref={ref} {...hover.handlers} className="relative isolate flex min-w-0 items-center">
        <li role="presentation" aria-hidden="true" className="contents">
          <FluidHoverHighlight hover={hover} className="rounded-md" />
        </li>
        {shown.map((crumb, index) => [
          index === 1 && folded.length > 0 && (
            <li key="folded" className="relative flex shrink-0 items-center text-muted-foreground">
              <DeferredDropdownMenu
                modal={false} align="start" className="w-auto max-w-64"
                trigger={<Button variant="ghost" size="icon-xs" aria-label={`Show ${folded.length} hidden folders`}><Ellipsis /></Button>}
                items={folded.map(({ label, onOpen }) => ({ label, icon: null, onSelect: onOpen }))}
              />
              <ChevronRight aria-hidden="true" className="mx-0.5 size-3.5 shrink-0" />
            </li>
          ),
          <CrumbButton key={`${index}:${crumb.label}`} crumb={crumb} index={index} register={hover.registerItem} />,
        ])}
        {page && (
          <li className="relative flex min-w-0 items-center">
            <span
              ref={current} tabIndex={-1} aria-current="page" title={page.label}
              className={cn(typeClass('body'), 'truncate rounded-md px-1.5 text-foreground outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-inset')}
            >
              {page.label}
            </span>
          </li>
        )}
      </ol>
    </nav>
  )
}

/** One list with one highlight that glides between its rows. */
export function PanelList({ label, children }: { label: string; children: (register: Register) => ReactNode }) {
  const ref = useRef<HTMLUListElement>(null)
  const hover = useFluidHover(ref, { axis: 'y', followScroll: true })
  return (
    <ul ref={ref} {...hover.handlers} aria-label={label} className="relative isolate flex flex-col">
      <li role="presentation" aria-hidden="true" className="contents">
        <FluidHoverHighlight hover={hover} className="rounded-lg" />
      </li>
      {children(hover.registerItem)}
    </ul>
  )
}

/** A row action that appears with the row's highlight, and stays for touch and keyboard. */
export const rowActionClass = 'opacity-0 group-data-fluid-hover-active/row:opacity-100 group-focus-within/row:opacity-100 group-has-aria-expanded/row:opacity-100 pointer-coarse:opacity-100'

export interface PanelRowProps {
  index: number
  register: Register
  icon: ReactNode
  title: string
  /** Sits beside the title, such as a status badge. */
  note?: ReactNode
  meta?: ReactNode
  /** When it last changed. Its age is measured from `now`. */
  edited?: string
  now?: number
  /** The accessible name when the title alone is ambiguous. The note and details describe the row. */
  label?: string
  /** Names the row so focus can return to it. */
  focusKey?: string
  /** Controls beside the row. Rows without them show `trailing` inside the row instead. */
  actions?: ReactNode
  trailing?: ReactNode
  to?: string
  /** Opens the row, or runs beside the link when the row has one. */
  onOpen?: () => void
}

/** A two-line card row: icon, title and details, then its age and actions. */
export function PanelRow({ index, register, icon, title, note, meta, edited, now = 0, label, focusKey, actions, trailing, to, onOpen }: PanelRowProps) {
  const ref = useRef<HTMLLIElement>(null)
  const noteId = useId()
  const metaId = useId()
  useRegisterFluidHoverItem(register, index, ref)
  const activator = {
    title,
    'aria-label': label ?? title,
    'aria-describedby': [note && noteId, (meta || edited) && metaId].filter(Boolean).join(' ') || undefined,
    'data-files-focus': focusKey,
    className: 'flex min-h-14 min-w-0 flex-1 cursor-pointer items-center gap-3 rounded-lg px-2.5 py-2 text-left outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-inset',
  }
  const content = (
    <>
      <span aria-hidden="true" className="grid size-5 shrink-0 place-items-center text-muted-foreground [&_svg]:size-5 [&_svg]:stroke-[1.5]">{icon}</span>
      <span className="flex min-w-0 flex-1 flex-col gap-0.5">
        <span className="flex min-w-0 items-center gap-2">
          <span className={cn(typeClass('subtitle'), 'min-w-0 truncate text-foreground')}>{title}</span>
          {note && <span id={noteId} className={cn(typeClass('caption'), 'shrink-0 text-muted-foreground')}>{note}</span>}
        </span>
        {(meta || edited) && (
          <span id={metaId} className={cn(typeClass('caption'), 'truncate text-muted-foreground')}>
            {meta}
            {edited && <span className={meta ? '@sm:sr-only' : 'sr-only'}> · {ago(edited, now)}</span>}
          </span>
        )}
      </span>
      {edited && (
        <time
          aria-hidden="true" dateTime={edited} title={new Date(edited).toLocaleString()}
          className={cn(typeClass('caption'), 'w-20 shrink-0 text-muted-foreground tabular-nums', meta && 'hidden @sm:block')}
        >
          {ago(edited, now)}
        </time>
      )}
      {trailing}
    </>
  )
  return (
    <li
      ref={ref}
      className={cn(
        'group/row relative flex min-w-0 items-center rounded-lg has-[[aria-current=page]]:bg-active',
        // The hairline above a row steps aside while the highlight touches it.
        index > 0 && 'before:pointer-events-none before:absolute before:inset-x-2.5 before:top-0 before:h-px before:bg-border before:transition-opacity before:duration-80 data-fluid-hover-active:before:opacity-0 has-[[aria-current=page]]:before:opacity-0 [[data-fluid-hover-active]+&]:before:opacity-0 [:has([aria-current=page])+&]:before:opacity-0',
      )}
    >
      {to ? <NavLink to={to} onClick={onOpen} {...activator}>{content}</NavLink> : <button type="button" onClick={onOpen} {...activator}>{content}</button>}
      {actions && <span className="flex w-16 shrink-0 items-center justify-end gap-0.5 pr-1.5 pointer-coarse:w-auto">{actions}</span>}
    </li>
  )
}

/** Column headings that sort the list below them. */
export function PanelSort({ sort, onSort }: { sort: ContextSort; onSort: (sort: ContextSort) => void }) {
  const column = (by: ContextSort['by'], label: string, order: string, className: string) => {
    const active = sort.by === by
    return (
      <button
        type="button" aria-pressed={active}
        onClick={() => onSort({ by, descending: active ? !sort.descending : by === 'edited' })}
        className={cn(
          typeClass('caption'),
          'flex h-7 cursor-pointer items-center gap-1 rounded-md outline-none transition-colors duration-80 hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring pointer-coarse:h-11',
          active ? 'text-foreground' : 'text-muted-foreground', className,
        )}
      >
        {label}
        {active && <ArrowDown aria-hidden="true" className={cn('size-3 transition-transform duration-150 motion-reduce:transition-none', !sort.descending && 'rotate-180')} />}
        {active && <span className="sr-only">, {order}</span>}
      </button>
    )
  }
  return (
    <div role="group" aria-label="Sort" className="flex items-center px-2.5 pt-2">
      {column('name', 'Name', sort.descending ? 'Z to A' : 'A to Z', '')}
      <span className="flex-1" />
      {column('edited', 'Edited', sort.descending ? 'newest first' : 'oldest first', '@sm:w-20')}
      <span aria-hidden="true" className="hidden w-16 shrink-0 @sm:block pointer-coarse:hidden" />
    </div>
  )
}
