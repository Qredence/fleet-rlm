import { Archive, Ellipsis, Folder, FolderOpen, MessageSquarePlus, Pencil, Plus } from 'lucide-react'
import { motion } from 'motion/react'
import { useState } from 'react'
import { NavLink } from 'react-router'
import { SidebarSection } from '@/components/SidebarSection'
import { FluidMenu, FluidRow, type Register } from '@/components/SidebarRows'
import { DeferredDropdownMenu } from '@/components/ui/deferred-dropdown-menu'
import { SidebarGroupAction, SidebarMenuAction, SidebarMenuButton } from '@/components/ui/sidebar'
import { Tooltip, TooltipContent, TooltipTrigger } from '@/components/ui/tooltip'
import type { Project, Session } from '@/lib/api'
import { spring } from '@/lib/springs'
import type { ProjectAction } from './ProjectDialogs'

interface ProjectRows {
  pathname: string
  running: string | null
  changing: boolean
}

interface Entry {
  project: Project
  threads: Session[]
}

const shown = { opacity: 1, scale: 1, filter: 'blur(0px)' }
const hidden = { opacity: 0, scale: 0.6, filter: 'blur(4px)' }
const enter = { type: 'tween', duration: spring.fast.duration, ease: 'easeOut' } as const
const leave = { type: 'tween', ...spring.fast.exit, ease: 'easeIn' } as const

/** The closed and open folders crossfade in one cell, so the label never moves. */
function FolderGlyph({ open }: { open: boolean }) {
  return (
    <span aria-hidden="true" className="grid size-4 shrink-0">
      <motion.span className="col-start-1 row-start-1 flex" initial={false} animate={open ? hidden : shown} transition={open ? leave : enter}>
        <Folder />
      </motion.span>
      <motion.span className="col-start-1 row-start-1 flex" initial={false} animate={open ? shown : hidden} transition={open ? enter : leave}>
        <FolderOpen />
      </motion.span>
    </span>
  )
}

/** While searching, a project shows when its name or any of its threads' titles match. */
function projectEntries(projects: Project[], sessions: Session[], search: string): Entry[] {
  return projects.flatMap((project) => {
    const threads = sessions.filter((session) => session.project_id === project.id)
    const matches = !search || project.name.toLowerCase().includes(search)
      || threads.some((session) => session.title.toLowerCase().includes(search))
    return matches ? [{ project, threads }] : []
  })
}

/**
 * A project is one row that opens its page, like a folder you step into. Its threads live on that page,
 * so the sidebar stays a short list of places. The row stays selected inside any of its threads.
 */
function ProjectRow({ entry, index, register, rows, onProjectAction, onCreateIn }: {
  entry: Entry
  index: number
  register: Register
  rows: ProjectRows
  onProjectAction: (action: ProjectAction, trigger: HTMLElement | null) => void
  onCreateIn: (project: Project) => void
}) {
  const { project, threads } = entry
  const active = rows.pathname === `/projects/${project.id}`
    || threads.some(({ id }) => rows.pathname === `/sessions/${id}`)
  const running = threads.some(({ id, last_run_status }) => rows.running === id || last_run_status === 'running')
  return (
    <FluidRow index={index} register={register} withAction>
      <SidebarMenuButton render={<NavLink to={`/projects/${project.id}`} />} isActive={active} title={project.name}>
        <FolderGlyph open={active} />
        <span className="min-w-0 truncate">{project.name}</span>
        {running ? (
          <span title="A thread is working" className="ml-auto shrink-0">
            <span className="block size-1.5 rounded-full bg-primary" aria-hidden="true" />
            <span className="sr-only">, a thread is working</span>
          </span>
        ) : threads.length > 0 && (
          <>
            <span aria-hidden="true" className="ml-auto shrink-0 text-xs text-muted-foreground tabular-nums">{threads.length}</span>
            <span className="sr-only">{`, ${threads.length} ${threads.length === 1 ? 'thread' : 'threads'}`}</span>
          </>
        )}
      </SidebarMenuButton>
      <DeferredDropdownMenu
        modal={false} align="end"
        trigger={(
          <SidebarMenuAction
            placement="inline" showOnHover disabled={rows.changing}
            aria-label={`More options for project ${project.name}`} title={`More options for project ${project.name}`}
          ><Ellipsis aria-hidden="true" /></SidebarMenuAction>
        )}
        items={[
          { label: 'New thread', icon: <MessageSquarePlus />, onSelect: () => onCreateIn(project) },
          { label: 'Rename', icon: <Pencil />, onSelect: () => onProjectAction({ kind: 'rename', project }, null) },
          { label: 'Archive', icon: <Archive />, variant: 'destructive', onSelect: () => onProjectAction({ kind: 'archive', project }, null) },
        ]}
      />
    </FluidRow>
  )
}

export function ProjectsSection({ projects, loading, error, sessions, search, rows, onProjectAction, onCreateIn }: {
  projects: Project[]
  loading?: boolean
  error?: string
  sessions: Session[]
  search: string
  rows: ProjectRows
  onProjectAction: (action: ProjectAction, trigger: HTMLElement | null) => void
  onCreateIn: (project: Project) => void
}) {
  const [open, setOpen] = useState(true)
  const entries = projectEntries(projects, sessions, search)

  return (
    <SidebarSection
      label="Projects" open={open} onOpenChange={setOpen}
      action={(
        <Tooltip>
          <TooltipTrigger
            render={<SidebarGroupAction className="relative top-auto right-auto aspect-auto w-(--sidebar-control-height) self-stretch pointer-coarse:w-11" />}
            aria-label="New project" disabled={rows.changing}
            onClick={(event) => onProjectAction({ kind: 'create' }, event.currentTarget)}
          ><Plus aria-hidden="true" /></TooltipTrigger>
          <TooltipContent side="top">New project</TooltipContent>
        </Tooltip>
      )}
    >
      <nav aria-label="Projects">
        <FluidMenu label="Project list">
          {(register) => entries.map((entry, index) => (
            <ProjectRow
              key={entry.project.id} entry={entry} index={index} register={register} rows={rows}
              onProjectAction={onProjectAction} onCreateIn={onCreateIn}
            />
          ))}
        </FluidMenu>
        {loading && <p role="status" className="px-2 py-3 text-xs text-muted-foreground">Loading projects…</p>}
        {error && <p role="alert" className="px-2 py-3 text-xs text-muted-foreground">{error}</p>}
        {!loading && !error && !entries.length && (
          <p className="px-2 py-3 text-xs text-muted-foreground">{search ? 'No matching projects.' : 'No projects yet.'}</p>
        )}
      </nav>
    </SidebarSection>
  )
}
