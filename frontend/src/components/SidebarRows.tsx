import { useRef, type ReactNode } from 'react'
import { FluidHoverHighlight } from '@/components/fluid-hover-highlight'
import { SidebarMenu, SidebarMenuItem } from '@/components/ui/sidebar'
import { useFluidHover, useRegisterFluidHoverItem, type UseFluidHoverReturn } from '@/hooks/use-fluid-hover'

export type Register = UseFluidHoverReturn['registerItem']

// Rows under a collapsed section stay registered, so the list's measurements stay stable.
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
