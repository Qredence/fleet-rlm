import { ChevronRight } from 'lucide-react'
import { motion, useReducedMotion } from 'motion/react'
import { useId, useLayoutEffect, useRef, useState, type ReactNode } from 'react'
import { SidebarGroup, SidebarGroupLabel } from '@/components/ui/sidebar'
import { section } from '@/lib/springs'
import { cn } from '@/lib/utils'

/**
 * Measured-height collapse for sidebar sections and project sub-lists. It animates to the content's
 * offsetHeight, never "auto", and animates only when it toggles itself: a height change from a nested
 * collapse snaps, so an outer section never chases an inner one. Closed content stays mounted, so
 * the rows keep their place in the list's shared hover highlight, but it is inert and hidden.
 */
export function SidebarCollapse({ open, id, children }: { open: boolean; id?: string; children: ReactNode }) {
  const content = useRef<HTMLDivElement>(null)
  const [height, setHeight] = useState<number | null>(null)
  const [previous, setPrevious] = useState(open)
  const [toggling, setToggling] = useState(false)
  const reduced = useReducedMotion()
  // Clipping hides focus rings on the first and last rows, so an open section stops clipping once settled.
  const [settled, setSettled] = useState(open)
  if (previous !== open) {
    setPrevious(open)
    setToggling(true)
    if (!open) setSettled(false)
  }

  useLayoutEffect(() => {
    const element = content.current
    if (!element) return
    const measure = () => setHeight(element.offsetHeight)
    measure()
    const observer = new ResizeObserver(measure)
    observer.observe(element)
    return () => observer.disconnect()
  }, [])

  return (
    <motion.div
      id={id} inert={!open} aria-hidden={open ? undefined : true} data-state={open ? 'open' : 'closed'}
      className={cn(open && settled ? 'overflow-visible' : 'overflow-hidden', height === null && !open && 'h-0')}
      initial={false}
      animate={height === null ? { opacity: open ? 1 : 0 } : { height: open ? height : 0, opacity: open ? 1 : 0 }}
      transition={toggling && !reduced ? section : { duration: 0 }}
      onAnimationComplete={() => {
        setToggling(false)
        if (open) setSettled(true)
      }}
    >
      <div ref={content} className="flex min-w-0 flex-col">{children}</div>
    </motion.div>
  )
}

/** One chevron for both states, turned a quarter with its section. Open, it waits for the header's hover or focus. */
function SectionChevron({ open }: { open: boolean }) {
  return (
    <span
      aria-hidden="true"
      className={cn(
        'flex size-4 shrink-0 items-center justify-center transition-opacity duration-80',
        open && 'opacity-0 pointer-coarse:opacity-100 group-hover/section-header:opacity-100 group-focus-within/section-header:opacity-100',
      )}
    >
      <motion.span className="inline-flex" initial={false} animate={{ rotate: open ? 90 : 0 }} transition={section}>
        <ChevronRight className="size-4" />
      </motion.span>
    </span>
  )
}

/**
 * A sidebar section whose label toggles everything below it. Hover only raises the label's contrast and
 * reveals the chevron. An optional action sits on the rows' action axis, outside the toggle button.
 */
export function SidebarSection({ label, open, onOpenChange, action, children }: {
  label: string
  open: boolean
  onOpenChange: (open: boolean) => void
  action?: ReactNode
  children: ReactNode
}) {
  const id = useId()
  return (
    <SidebarGroup>
      <div className="group/section-header grid min-w-0 grid-cols-[minmax(0,1fr)_auto] items-stretch gap-0.5">
        <SidebarGroupLabel
          render={<button type="button" aria-expanded={open} aria-controls={id} onClick={() => onOpenChange(!open)} />}
          className={cn('min-w-0 gap-2 text-muted-foreground transition-colors duration-80 hover:text-sidebar-foreground', !action && 'col-span-2')}
        >
          <span className="min-w-0 truncate">{label}</span>
          <span className="ml-auto flex"><SectionChevron open={open} /></span>
        </SidebarGroupLabel>
        {action}
      </div>
      <SidebarCollapse open={open} id={id}>{children}</SidebarCollapse>
    </SidebarGroup>
  )
}
