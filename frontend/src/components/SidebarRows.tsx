import { Ellipsis, MessageSquare, Pencil, Trash2 } from 'lucide-react'
import { useRef, type ReactNode, type RefObject } from 'react'
import { NavLink } from 'react-router'
import { FluidHoverHighlight } from '@/components/fluid-hover-highlight'
import { DeferredDropdownMenu } from '@/components/ui/deferred-dropdown-menu'
import { SidebarMenu, SidebarMenuAction, SidebarMenuButton, SidebarMenuItem } from '@/components/ui/sidebar'
import { useFluidHover, useRegisterFluidHoverItem, type UseFluidHoverReturn } from '@/hooks/use-fluid-hover'
import type { Session } from '@/lib/api'

export type Register = UseFluidHoverReturn['registerItem']
export type SessionAction = (kind: 'rename' | 'delete', session: Session) => void

// Rows under a collapsed section or project stay registered, so the list's measurements stay stable.
// They are skipped instead, like disabled rows.
const skipped = (row: HTMLElement) =>
  Boolean(row.closest('[inert]') || row.querySelector('[data-sidebar="menu-button"]:disabled'))

/** One list with one hover highlight that glides between its rows, sub-rows included. */
export function FluidMenu({ label, children }: { label: string; children: (register: Register) => ReactNode }) {
  const ref = useRef<HTMLUListElement>(null)
  const hover = useFluidHover(ref, { axis: 'y', isItemDisabled: skipped })
  return (
    <SidebarMenu ref={ref} {...hover.handlers} aria-label={label} className="relative isolate gap-0">
      <li role="presentation" aria-hidden="true" className="contents">
        <FluidHoverHighlight hover={hover} className="rounded-md" />
      </li>
      {children(hover.registerItem)}
    </SidebarMenu>
  )
}

export function FluidRow({ index, register, children, withAction }: {
  index: number
  register: Register
  children: ReactNode
  withAction?: boolean
}) {
  const ref = useRef<HTMLLIElement>(null)
  useRegisterFluidHoverItem(register, index, ref)
  return <SidebarMenuItem ref={ref} layout={withAction ? 'with-action' : undefined} className="fleet-sidebar-row">{children}</SidebarMenuItem>
}

/** A session row. Nested rows drop the icon so their label lands on the parent row's text axis. */
export function SessionRow({ session, active, running, changing, triggerRef, onAction, nested }: {
  session: Session
  active: boolean
  running: boolean
  changing: boolean
  triggerRef: RefObject<HTMLButtonElement | null>
  onAction: SessionAction
  nested?: boolean
}) {
  return (
    <>
      <SidebarMenuButton
        render={<NavLink to={`/sessions/${session.id}`} id={`fleet-sidebar-session-${session.id}`} />}
        isActive={active} title={session.title}
      >
        {!nested && <MessageSquare aria-hidden="true" />}
        <span className="min-w-0 truncate">{session.title}</span>
        {session.deleting && <span className="ml-auto shrink-0 text-xs text-muted-foreground">Deletion pending</span>}
        {running && (
          <span title="Run in progress" className="ml-auto shrink-0">
            <span className="block size-1.5 rounded-full bg-primary" aria-hidden="true" />
            <span className="sr-only">Run in progress</span>
          </span>
        )}
      </SidebarMenuButton>
      <DeferredDropdownMenu
        modal={false} align="end"
        trigger={(
          <SidebarMenuAction
            placement="inline" showOnHover disabled={changing}
            aria-label={`More options for ${session.title}`} title={`More options for ${session.title}`}
            onPointerDown={(event) => { triggerRef.current = event.currentTarget }}
            onFocus={(event) => { triggerRef.current = event.currentTarget }}
          ><Ellipsis aria-hidden="true" /></SidebarMenuAction>
        )}
        items={[
          ...session.deleting ? [] : [{ label: 'Rename', icon: <Pencil />, onSelect: () => onAction('rename', session) }],
          { label: session.deleting ? 'Retry deletion' : 'Delete', icon: <Trash2 />, variant: 'destructive', onSelect: () => onAction('delete', session) },
        ]}
      />
    </>
  )
}
