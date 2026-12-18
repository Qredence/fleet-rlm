import { Brain, RefreshCw } from 'lucide-react'
import { motion } from 'motion/react'
import { lazy, useLayoutEffect, useRef, useState, type ReactNode } from 'react'
import { Link } from 'react-router'
import { DeferredOverlay } from '@/components/Deferred'
import { PanelAction, PanelToolbar, PanelTrail } from '@/components/PanelList'
import { PanelError, PanelHint, PanelLoading } from '@/components/PanelStatus'
import { ContextHits, ContextResults, ContextRoot, ProjectFolder, ThreadFolder } from '@/components/ProjectContextLists'
import { ProjectFileView, type FileChoice } from '@/components/ProjectFileView'
import { ProjectMemories, ProjectSkills } from '@/components/ProjectKnowledge'
import type { Removal } from '@/components/RemoveKnowledgeDialog'
import { buttonVariants } from '@/components/ui/button'
import { ScrollArea } from '@/components/ui/scroll-area'
import { useProjectKnowledge, useProjectSearch, type Knowledge } from '@/hooks/use-project-knowledge'
import type { useProjectFiles } from '@/hooks/use-projects'
import { errorMessage, type FleetApi, type Project, type ProjectFile, type Skill } from '@/lib/api'
import { contextTrail, fileName, placeKey, projectFolder, threadFolder, type ContextPlace } from '@/lib/context-place'
import type { WorkspaceFileEntry } from '@/lib/messages'
import { memoryRun } from '@/lib/project-knowledge'
import { spring } from '@/lib/springs'
import { typeClass } from '@/lib/type-scale'
import { cn } from '@/lib/utils'

const RemoveKnowledgeDialog = lazy(() => import('@/components/RemoveKnowledgeDialog').then((module) => ({ default: module.RemoveKnowledgeDialog })))

interface ThreadFiles {
  id: string
  files: WorkspaceFileEntry[] | null
  open?: { path: string; preview: ReactNode }
  onOpen: (path: string) => void
  onDownload: (path: string) => void
}

interface ProjectContextProps extends FileChoice {
  api: FleetApi
  project: Project
  files: Pick<ReturnType<typeof useProjectFiles>, 'page' | 'error' | 'refresh' | 'history'>
  place: ContextPlace
  onPlaceChange: (place: ContextPlace) => void
  /** The saved project file open in the panel. */
  file?: ProjectFile
  onOpenFile: (file: ProjectFile) => void
  /** Closes the open file, whether it belongs to the project or the thread. */
  onCloseFile: () => void
  onRecompute: (file: ProjectFile) => void
  onSkillInstalled: (skill: Skill) => void
  onEditInstructions?: (trigger: HTMLElement) => void
  /** The open thread's own workspace, when the panel sits beside a thread. */
  thread?: ThreadFiles
  /** Uploads and errors shown above the list. */
  children?: ReactNode
}

interface Step {
  key: string
  label: string
  /** Missing on an open file, which is always the last step. */
  place?: ContextPlace
}

/** The path to the open file, or to the open place when no file is open. */
function stepsTo(place: ContextPlace, file?: ProjectFile, threadPath?: string): Step[] {
  const to = (parent: ContextPlace): Step[] => contextTrail(parent).map((step) => ({ ...step, key: placeKey(step.place) }))
  if (file) return [...to(projectFolder(file.path)), { key: `file:${file.path}`, label: fileName(file.path) }]
  if (threadPath) return [...to(threadFolder(threadPath)), { key: `thread:${threadPath}`, label: fileName(threadPath) }]
  return to(place)
}

/**
 * The Context tab. It opens on every folder the project shares and drills into one at a time,
 * with the path back on top. Opening a file adds it to the same path.
 */
export function ProjectContext({
  api, project, files, place, onPlaceChange, file, onOpenFile, onCloseFile, selected, onToggle, onRecompute,
  onSkillInstalled, onEditInstructions, thread, children,
}: ProjectContextProps) {
  // Ages are measured from when the panel opened, so rows stay stable while it is shown.
  const [now] = useState(() => Date.now())
  const [query, setQuery] = useState<string | null>(null)
  const [showVersions, setShowVersions] = useState(false)
  const [actionError, setActionError] = useState('')
  const [removal, setRemoval] = useState<Removal | null>(null)
  const shared = useProjectKnowledge(api, project)
  const searched = (query ?? '').trim()
  const results = useProjectSearch(api, project.id, searched)
  const current = useRef<HTMLSpanElement>(null)
  const body = useRef<HTMLDivElement>(null)
  const removeTrigger = useRef<HTMLElement | null>(null)
  const pendingFocus = useRef<string | null>(null)

  const fileOpen = Boolean(file || thread?.open)
  const steps = stepsTo(place, file, thread?.open?.path)
  const viewKey = steps[steps.length - 1].key

  // A deeper view slides in from the right and a parent from the left.
  const [view, setView] = useState({ key: viewKey, depth: steps.length, direction: 0 })
  if (view.key !== viewKey) setView({ key: viewKey, depth: steps.length, direction: Math.sign(steps.length - view.depth) })

  // Opening a row removes it, so focus moves to the new path. Going back returns focus to the row.
  useLayoutEffect(() => {
    const key = pendingFocus.current
    if (!key) return
    pendingFocus.current = null
    const row = body.current?.querySelector<HTMLElement>(`[data-files-focus="${CSS.escape(key)}"]`)
    ;(row ?? current.current)?.focus()
  }, [viewKey, query])

  function leave(focus: string) {
    pendingFocus.current = focus
    setQuery(null)
    setShowVersions(false)
    setActionError('')
  }

  function go(next: ContextPlace, focus = placeKey(next)) {
    leave(focus)
    if (fileOpen) onCloseFile()
    onPlaceChange(next)
  }

  function openFile(next: ProjectFile, versions = false) {
    leave(`file:${next.path}`)
    setShowVersions(versions)
    onOpenFile(next)
  }

  function act(action: Promise<unknown>) {
    setActionError('')
    void action.catch((failure) => setActionError(errorMessage(failure)))
  }

  function confirmRemoval(next: Removal) {
    removeTrigger.current = document.activeElement instanceof HTMLElement ? document.activeElement : null
    setRemoval(next)
  }

  const open = (next: ContextPlace) => go(next)
  const download = (item: ProjectFile) => act(api.downloadProjectFile(project.id, item))
  const heads = files.page?.files
  const error = actionError || files.error || shared.error

  return (
    <div className="flex h-full min-h-0 min-w-0 flex-1 flex-col">
      <PanelToolbar
        actions={!fileOpen && (
          <PanelAction label="Refresh project files" onClick={() => {
            setActionError('')
            files.refresh()
            shared.refresh()
          }}><RefreshCw /></PanelAction>
        )}
        search={fileOpen ? undefined : {
          label: 'Search project context', placeholder: 'Search files, memories and chats', query, onQuery: setQuery,
        }}
      >
        <PanelTrail
          current={current}
          crumbs={steps.map((step, index) => ({
            label: step.label,
            // Going up returns focus to the row that led here.
            onOpen: () => step.place && go(step.place, steps[index + 1]?.key),
          }))}
        />
      </PanelToolbar>
      {error && <div className="shrink-0 p-2.5"><PanelError>{error}</PanelError></div>}
      <motion.div
        key={view.key} ref={body} className="flex min-h-0 min-w-0 flex-1 flex-col"
        initial={view.direction ? { opacity: 0, x: view.direction * 12 } : false}
        animate={{ opacity: 1, x: 0 }} transition={spring.moderate}
      >
        {file ? (
          <ProjectFileView
            api={api} projectId={project.id} file={file} history={files.history} selected={selected} onToggle={onToggle}
            showVersions={showVersions} onShowVersions={setShowVersions} onDownload={download}
            onRecompute={onRecompute} onSkillInstalled={onSkillInstalled}
          />
        ) : thread?.open ? thread.open.preview : (
          <ScrollArea className="min-h-0 flex-1">
            <div className="@container flex min-w-0 flex-col gap-2 px-2 pt-2.5 pb-4">
              {!searched && children}
              {searched ? (
                <ContextResults query={searched} results={results} heads={heads ?? []} onOpen={open} onOpenFile={openFile} />
              ) : (
                <ContextView
                  project={project} place={place} heads={heads} failed={Boolean(error)} knowledge={shared.knowledge} thread={thread} now={now}
                  selected={selected} onToggle={onToggle} onOpen={open} onOpenFile={openFile} onDownload={download}
                  onRecompute={onRecompute} onEditInstructions={onEditInstructions}
                  onOpenThreadFile={(path) => {
                    leave(`thread:${path}`)
                    thread?.onOpen(path)
                  }}
                  onApprove={(id, procedure) => act(api.editMemory(id, procedure ? { approved: true, procedure_scope: 'project' } : { approved: true }).then(shared.refresh))}
                  onRemoveMemory={(text, id) => confirmRemoval({ ...text, run: async () => {
                    await api.deleteMemory(id)
                    shared.refresh()
                  } })}
                  onRemoveSkill={(text, name) => confirmRemoval({ ...text, run: async () => {
                    await api.removeProjectSkill(project.id, name)
                    shared.refresh()
                    window.dispatchEvent(new Event('fleet-skills-changed'))
                  } })}
                />
              )}
            </div>
          </ScrollArea>
        )}
      </motion.div>
      <DeferredOverlay open={Boolean(removal)}>
        <RemoveKnowledgeDialog
          removal={removal} onClose={() => setRemoval(null)}
          finalFocus={() => removeTrigger.current?.isConnected ? removeTrigger.current : current.current}
        />
      </DeferredOverlay>
    </div>
  )
}

type RemovalText = Pick<Removal, 'title' | 'description'>

interface ContextViewProps extends FileChoice, Pick<ProjectContextProps, 'project' | 'place' | 'thread' | 'onRecompute' | 'onEditInstructions'> {
  heads?: ProjectFile[]
  /** A failed load shows its error above the list instead of loading forever. */
  failed: boolean
  knowledge: Knowledge | null
  now: number
  onOpen: (place: ContextPlace) => void
  onOpenFile: (file: ProjectFile, versions?: boolean) => void
  onOpenThreadFile: (path: string) => void
  onDownload: (file: ProjectFile) => void
  onApprove: (id: string, procedure: boolean) => void
  onRemoveMemory: (text: RemovalText, id: string) => void
  onRemoveSkill: (text: RemovalText, name: string) => void
}

/** What one place lists. */
function ContextView(props: ContextViewProps) {
  const { place, project, heads, failed, knowledge, thread, now, ...actions } = props
  const loading = failed ? null : <PanelLoading label="Loading project context" />
  switch (place.kind) {
    case 'root':
      return heads || failed ? (
        <ContextRoot
          project={project} heads={heads ?? []} knowledge={knowledge} threadFiles={thread?.files} now={now}
          onOpen={actions.onOpen} onEditInstructions={actions.onEditInstructions}
        />
      ) : loading
    case 'folder':
      return heads ? (
        <ProjectFolder
          files={heads.filter(({ path }) => path.startsWith(`${place.folder}/`))} now={now} selected={actions.selected} onToggle={actions.onToggle}
          onOpen={actions.onOpenFile} onDownload={actions.onDownload} onRecompute={actions.onRecompute}
        />
      ) : loading
    case 'thread':
      return thread?.files ? (
        <ThreadFolder
          files={thread.files} path={place.path} now={now} onOpen={actions.onOpen}
          onOpenFile={actions.onOpenThreadFile} onDownload={thread.onDownload}
        />
      ) : loading
    case 'instructions':
      return (
        <div className="flex flex-col items-start gap-3 p-2.5">
          <p className={cn(typeClass('body'), 'whitespace-pre-wrap wrap-anywhere')}>{project.instructions || 'No project instructions yet.'}</p>
          <Link to={`/projects/${project.id}`} className={buttonVariants({ variant: 'outline', size: 'sm' })}>Edit in project</Link>
        </div>
      )
    default:
      return knowledge ? <KnowledgeView {...props} knowledge={knowledge} /> : loading
  }
}

/** Memories, Skills and past conversations, which load together. */
function KnowledgeView({ place, project, heads = [], knowledge, thread, onOpen, onOpenFile, onApprove, onRemoveMemory, onRemoveSkill }: ContextViewProps & { knowledge: Knowledge }) {
  if (place.kind === 'skills') {
    return <ProjectSkills skills={knowledge.skills} owned={knowledge.owned} project={project} onRemove={onRemoveSkill} />
  }
  if (place.kind === 'conversations') {
    return knowledge.conversations.length
      ? <ContextHits label="Recent conversations" hits={knowledge.conversations} heads={heads} onOpen={onOpen} onOpenFile={onOpenFile} />
      : <PanelHint>No finished conversations in this project yet.</PanelHint>
  }
  return (
    <>
      <ProjectMemories
        memories={knowledge.memories} onApprove={(item) => onApprove(item.id, Boolean(memoryRun(item)))}
        onRemove={(text, item) => onRemoveMemory(text, item.id)}
      />
      {thread && (
        <Link to={`/memories?session_id=${encodeURIComponent(thread.id)}`} className={cn(buttonVariants({ variant: 'ghost', size: 'sm' }), 'self-start')}>
          <Brain data-icon="inline-start" /> Thread memories
        </Link>
      )}
    </>
  )
}
