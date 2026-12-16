import type { ReactNode } from 'react'
import { Link } from 'react-router'
import { SidebarTrigger, useSidebar } from '@/components/ui/sidebar'
import { Tooltip, TooltipContent, TooltipTrigger } from '@/components/ui/tooltip'
import { cn } from '@/lib/utils'

export function PaneHeader({ children, className }: { children: ReactNode; className?: string }) {
  return <header className={cn('flex h-(--pane-header-height) shrink-0 items-center gap-2 border-b px-2 sm:px-4', className)}>{children}</header>
}

/** `parent` names the place this page belongs to, such as a thread's project, as a link before the title. */
export function PageHeader({ title, parent, children }: { title: string; parent?: { label: string; to: string }; children?: ReactNode }) {
  const { open, openMobile, isMobile } = useSidebar()
  return (
    <PaneHeader>
      <Tooltip>
        <TooltipTrigger render={<SidebarTrigger
          id="fleet-sidebar-trigger" aria-label="Toggle navigation sidebar" aria-expanded={isMobile ? openMobile : open}
          aria-haspopup={isMobile ? 'dialog' : undefined} className="size-9 pointer-coarse:size-11"
        />} />
        <TooltipContent>Toggle navigation sidebar</TooltipContent>
      </Tooltip>
      {parent && (
        <>
          <Link to={parent.to} title={parent.label} className="max-w-40 shrink-0 truncate rounded-sm text-sm text-muted-foreground outline-none hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring">
            {parent.label}
          </Link>
          <span aria-hidden="true" className="text-muted-foreground">/</span>
        </>
      )}
      <h1 title={title} className="min-w-0 flex-1 truncate text-sm font-medium">{title}</h1>
      {children}
    </PaneHeader>
  )
}
