import { Archive, Ellipsis, Folder, FolderOpen, MessageSquarePlus, Pencil, Plus } from 'lucide-react'
import { motion } from 'motion/react'
import { useId, useRef, useState, type RefObject } from 'react'
import { SidebarSection, SidebarCollapse } from '@/components/SidebarSection'
import { FluidMenu, FluidRow, SessionRow, type Register, type SessionAction } from '@/components/SidebarRows'
import { DeferredDropdownMenu } from '@/components/ui/deferred-dropdown-menu'
import { SidebarGroupAction, SidebarMenu, SidebarMenuAction, SidebarMenuButton } from '@/components/ui/sidebar'
import { Tooltip, TooltipContent, TooltipTrigger } from '@/components/ui/tooltip'
import { useRegisterFluidHoverItem } from '@/hooks/use-fluid-hover'
import type { Project, Session } from '@/lib/api'
import { spring } from '@/lib/springs'
import type { ProjectAction } from './ProjectDialogs'

interface SessionRows {
  pathname: string
  running: string | null
  changing: boolean
  triggerRef: RefObject<HTMLButtonElement | null>
  onAction: SessionAction
}

interface Entry {
  project: Project
  members: Session[]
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

/** While searching, a project shows when its name matches (with all its chats) or when any of its chats match. */
function projectEntries(projects: Project[], sessions: Session[], search: string): Entry[] {
  return projects.flatMap((project) => {
    const own = sessions.filter((session) => session.project_id === project.id)
    const named = project.name.toLowerCase().includes(search)
    const members = named ? own : own.filter((session) => session.title.toLowerCase().includes(search))
    return named || members.length ? [{ project, members }] : []
  })
}

const toggled = (set: ReadonlySet<string>, id: string) => {
  const next = new Set(set)
  if (!next.delete(id)) next.add(id)
  return next
}

function ProjectRow({ entry, index, register, expanded, subId, changing, onToggle, onProjectAction, onCreateIn }: {
  entry: Entry
  index: number
  register: Register
  expanded: boolean
  subId: string
  changing: boolean
  onToggle: () => void
  onProjectAction: (action: ProjectAction, trigger: HTMLElement | null) => void
  onCreateIn: (project: Project) => void
}) {
  const ref = useRef<HTMLDivElement>(null)
  const { project, members } = entry
  useRegisterFluidHoverItem(register, index, ref)
  return (
    <div ref={ref} className="fleet-sidebar-row group/menu-item relative grid min-w-0 grid-cols-[minmax(0,1fr)_auto] items-stretch gap-0.5">
      <SidebarMenuButton type="button" aria-expanded={expanded} aria-controls={subId} title={project.name} onClick={onToggle}>
        <FolderGlyph open={expanded} />
        <span className="min-w-0 truncate">{project.name}</span>
        {members.length > 0 && (
          <>
            <span aria-hidden="true" className="ml-auto shrink-0 text-xs text-muted-foreground tabular-nums">{members.length}</span>
            <span className="sr-only">{`, ${members.length} ${members.length === 1 ? 'chat' : 'chats'}`}</span>
          </>
        )}
      </SidebarMenuButton>
      <DeferredDropdownMenu
        modal={false} align="end"
        trigger={(
          <SidebarMenuAction
            placement="inline" showOnHover disabled={changing}
            aria-label={`More options for project ${project.name}`} title={`More options for project ${project.name}`}
          ><Ellipsis aria-hidden="true" /></SidebarMenuAction>
        )}
        items={[
          { label: 'New chat in project', icon: <MessageSquarePlus />, onSelect: () => onCreateIn(project) },
          { label: 'Rename', icon: <Pencil />, onSelect: () => onProjectAction({ kind: 'rename', project }, null) },
          { label: 'Archive', icon: <Archive />, variant: 'destructive', onSelect: () => onProjectAction({ kind: 'archive', project }, null) },
        ]}
      />
    </div>
  )
}

/**
 * A project and its chats as one branch of the projects list. Its chats are sub-rows on a guide line
 * and share the list's hover highlight, so it glides from the project into its chats. The outer item
 * is a plain list item: a menu-item group here would reveal every nested row's actions at once.
 */
function ProjectBranch({ entry, index, register, expanded, rows, onToggle, onProjectAction, onCreateIn }: {
  entry: Entry
  index: number
  register: Register
  expanded: boolean
  rows: SessionRows
  onToggle: () => void
  onProjectAction: (action: ProjectAction, trigger: HTMLElement | null) => void
  onCreateIn: (project: Project) => void
}) {
  const subId = useId()
  const { project, members } = entry
  return (
    <li className="relative min-w-0">
      <ProjectRow
        entry={entry} index={index} register={register} expanded={expanded} subId={subId} changing={rows.changing}
        onToggle={onToggle} onProjectAction={onProjectAction} onCreateIn={onCreateIn}
      />
      <SidebarCollapse open={expanded} id={subId}>
        {/* 15px + the 1px guide + 8px + the row's own 8px puts each chat's title on the project name's axis. */}
        <SidebarMenu aria-label={`Chats in ${project.name}`} className="ml-[15px] w-auto border-l border-sidebar-border pl-2">
          {members.map((session, offset) => (
            <FluidRow key={session.id} index={index + 1 + offset} register={register} withAction>
              <SessionRow
                nested session={session} active={rows.pathname === `/sessions/${session.id}`}
                running={rows.running === session.id} changing={rows.changing}
                triggerRef={rows.triggerRef} onAction={rows.onAction}
              />
            </FluidRow>
          ))}
          {!members.length && (
            <FluidRow index={index + 1} register={register}>
              <SidebarMenuButton
                type="button" disabled={rows.changing} className="text-muted-foreground"
                aria-label={`New chat in ${project.name}`} onClick={() => onCreateIn(project)}
              ><span>New chat</span></SidebarMenuButton>
            </FluidRow>
          )}
        </SidebarMenu>
      </SidebarCollapse>
    </li>
  )
}

export function ProjectsSection({ projects, sessions, search, rows, onProjectAction, onCreateIn }: {
  projects: Project[]
  sessions: Session[]
  search: string
  rows: SessionRows
  onProjectAction: (action: ProjectAction, trigger: HTMLElement | null) => void
  onCreateIn: (project: Project) => void
}) {
  const [open, setOpen] = useState(true)
  const [closed, setClosed] = useState<ReadonlySet<string>>(new Set())
  const [seenPath, setSeenPath] = useState(rows.pathname)
  // Opening a chat in a collapsed project, or creating one there, unfolds that project.
  if (seenPath !== rows.pathname) {
    setSeenPath(rows.pathname)
    const owner = sessions.find(({ id }) => rows.pathname === `/sessions/${id}`)?.project_id
    if (owner && closed.has(owner)) setClosed(toggled(closed, owner))
  }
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
          {(register) => {
            let index = 0
            return entries.map((entry) => {
              const start = index
              index += 1 + Math.max(entry.members.length, 1)
              return (
                <ProjectBranch
                  key={entry.project.id} entry={entry} index={start} register={register} rows={rows}
                  expanded={Boolean(search) || !closed.has(entry.project.id)}
                  onToggle={() => setClosed((current) => toggled(current, entry.project.id))}
                  onProjectAction={onProjectAction} onCreateIn={onCreateIn}
                />
              )
            })
          }}
        </FluidMenu>
        {!entries.length && (
          <p className="px-2 py-3 text-xs text-muted-foreground">{search ? 'No matching projects.' : 'No projects yet.'}</p>
        )}
      </nav>
    </SidebarSection>
  )
}
