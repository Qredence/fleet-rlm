import { Brain, RefreshCw } from 'lucide-react'
import { motion } from 'motion/react'
import { lazy, useLayoutEffect, useRef, useState, type ReactNode, type RefObject } from 'react'
import { Link } from 'react-router'
import { DeferredOverlay } from '@/components/Deferred'
import { PanelAction, PanelToolbar, PanelTrail } from '@/components/PanelList'
import { PanelError, PanelLoading } from '@/components/PanelStatus'
import { ContextConversations, ContextResults, ContextRoot, ProjectFolder, ThreadFolder } from '@/components/ProjectContextLists'
import { ProjectFileView, type FileChoice } from '@/components/ProjectFileView'
import { ProjectMemories, ProjectSkills, ProjectSkillView } from '@/components/ProjectKnowledge'
import type { Removal } from '@/components/RemoveKnowledgeDialog'
import { buttonVariants } from '@/components/ui/button'
import { ScrollArea } from '@/components/ui/scroll-area'
import type { EditorDraftStore } from '@/hooks/use-editor-drafts'
import { useProjectKnowledge, useProjectSearch, type Conversations, type Knowledge } from '@/hooks/use-project-knowledge'
import type { useProjectFiles } from '@/hooks/use-projects'
import { errorMessage, type FleetApi, type Project, type ProjectFile } from '@/lib/api'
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
  failed: boolean
  open?: { path: string; preview: ReactNode }
  onOpen: (path: string) => void
  onDownload: (path: string) => void
}

interface ProjectContextProps extends FileChoice {
  api: FleetApi
  project: Project
  files: Pick<ReturnType<typeof useProjectFiles>, 'page' | 'error' | 'refresh' | 'history'>
  threadTitles?: ReadonlyMap<string, string>
  place: ContextPlace
  onPlaceChange: (place: ContextPlace) => void
  /** The saved project file open in the panel. */
  file?: ProjectFile
  onOpenFile: (file: ProjectFile) => void
  /** Closes the open file, whether it belongs to the project or the thread. */
  onCloseFile: () => void
  onRecompute: (file: ProjectFile) => void
  onEditInstructions?: (trigger: HTMLElement) => void
  editorDrafts?: EditorDraftStore
  guardNavigation?: (action: () => void) => void
  onProjectFileSaved?: (previous: ProjectFile, saved: ProjectFile) => void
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

/** The open file as last loaded, so a changed source shows, and the newer revision when one replaced it. */
function latestOf(file?: ProjectFile, heads?: ProjectFile[]) {
  const head = file && heads?.find(({ path }) => path === file.path)
  if (!head || head.id === file.id) return { shown: head ?? file }
  return { shown: file, newer: (head.revision ?? 0) > (file.revision ?? 0) ? head : undefined }
}

function runGuarded(guard: ((action: () => void) => void) | undefined, action: () => void) {
  if (guard) guard(action)
  else action()
}

function projectEditProps(editorDrafts?: EditorDraftStore, shown?: ProjectFile) {
  if (!editorDrafts || !shown) return {}
  const key = `project:${shown.id}`
  return {
    editing: editorDrafts.isEditing(key),
    onEditingChange: (editing: boolean, sha?: string) => editorDrafts.setEditing(key, editing, sha),
    onSavingChange: (saving: boolean) => editorDrafts.setSaving(key, saving),
    draft: editorDrafts.getDraft(key),
    onDraftChange: (next: Parameters<typeof editorDrafts.setDraft>[1]) => editorDrafts.setDraft(key, next),
  }
}

function projectSaveHandler(
  editorDrafts?: EditorDraftStore,
  onProjectFileSaved?: (previous: ProjectFile, saved: ProjectFile) => void,
) {
  if (!onProjectFileSaved) return undefined
  return (previous: ProjectFile, saved: ProjectFile) => {
    editorDrafts?.clearKey(`project:${previous.id}`)
    onProjectFileSaved(previous, saved)
  }
}

/**
 * The Context tab. It opens on every folder the project shares and drills into one at a time,
 * with the path back on top. Opening a file adds it to the same path.
 */
export function ProjectContext({
  api, project, files, threadTitles, place, onPlaceChange, file, onOpenFile, onCloseFile, selected, onToggle, onRecompute,
  onEditInstructions, editorDrafts, guardNavigation, onProjectFileSaved, thread, children,
}: ProjectContextProps) {
  // Ages are measured from when the panel opened, so rows stay stable while it is shown.
  const [now] = useState(() => Date.now())
  const [query, setQuery] = useState<string | null>(null)
  const [showVersions, setShowVersions] = useState(false)
  const [actionError, setActionError] = useState('')
  const [removal, setRemoval] = useState<Removal | null>(null)
  const [skillRefresh, setSkillRefresh] = useState(0)
  const shared = useProjectKnowledge(api, project)
  const searched = (query ?? '').trim()
  const results = useProjectSearch(api, project.id, searched)
  const current = useRef<HTMLSpanElement>(null)
  const body = useRef<HTMLDivElement>(null)
  const removeTrigger = useRef<HTMLElement | null>(null)
  const pendingFocus = useRef<string | null>(null)

  const threadFile = thread?.open
  const steps = stepsTo(place, file, threadFile?.path)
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
  }, [viewKey, query, file?.id])

  function leave(focus: string) {
    pendingFocus.current = focus
    setQuery(null)
    setShowVersions(false)
    setActionError('')
  }

  function go(next: ContextPlace, focus = placeKey(next)) {
    runGuarded(guardNavigation, () => {
      leave(focus)
      if (file || threadFile) onCloseFile()
      onPlaceChange(next)
    })
  }

  function openFile(next: ProjectFile, versions = false) {
    runGuarded(guardNavigation, () => {
      leave(`file:${next.path}`)
      setShowVersions(versions)
      onOpenFile(next)
    })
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
  const { shown, newer } = latestOf(file, heads)
  const error = actionError || files.error || shared.error

  const editProps = projectEditProps(editorDrafts, shown)
  const handleProjectSaved = projectSaveHandler(editorDrafts, onProjectFileSaved)

  return (
    <div className="flex h-full min-h-0 min-w-0 flex-1 flex-col">
      <ContextToolbar
        steps={steps} current={current} open={threadFile ? 'thread' : file && 'project'} query={query} onQuery={setQuery} onGo={go}
        onRefresh={() => {
          setActionError('')
          files.refresh()
          shared.refresh()
          setSkillRefresh((value) => value + 1)
        }}
      />
      {error && <div className="shrink-0 p-2.5"><PanelError>{error}</PanelError></div>}
      <motion.div
        key={view.key} ref={body} className="flex min-h-0 min-w-0 flex-1 flex-col"
        initial={view.direction ? { opacity: 0, x: view.direction * 12 } : false}
        animate={{ opacity: 1, x: 0 }} transition={spring.moderate}
      >
        {shown ? (
          <ProjectFileView
            api={api} projectId={project.id} file={shown} newer={newer} onOpenNewer={openFile}
            history={files.history} selected={selected} onToggle={onToggle}
            showVersions={showVersions} onShowVersions={setShowVersions} onDownload={download}
            onRecompute={onRecompute}
            archived={Boolean(project.archived_at)}
            {...editProps}
            onSaved={handleProjectSaved}
          />
        ) : threadFile ? threadFile.preview : (
          <ScrollArea className="min-h-0 flex-1">
            <div className="@container flex min-w-0 flex-col gap-2 px-2 pt-2.5 pb-4">
              {!searched && children}
              {searched ? (
                <ContextResults query={searched} results={results} heads={heads ?? []} onOpen={open} onOpenFile={openFile} />
              ) : (
                <ContextView
                  api={api} project={project} place={place} heads={heads} threadTitles={threadTitles} filesFailed={Boolean(files.error)} thread={thread} now={now}
                  knowledge={shared.knowledge} knowledgeFailed={Boolean(shared.error)} conversations={shared.conversations} skillRefresh={skillRefresh}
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
                    if (place.kind === 'skill' && place.name === name) go({ kind: 'skills' })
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

function ContextToolbar({ steps, current, open, query, onQuery, onGo, onRefresh }: {
  steps: Step[]
  current: RefObject<HTMLSpanElement | null>
  /** Which kind of file is open. A thread file has its own toolbar, so it takes no refresh. */
  open?: 'thread' | 'project'
  query: string | null
  onQuery: (query: string | null) => void
  onGo: (place: ContextPlace, focus?: string) => void
  onRefresh: () => void
}) {
  return (
    <PanelToolbar
      actions={open !== 'thread' && <PanelAction label="Refresh project files" onClick={onRefresh}><RefreshCw /></PanelAction>}
      search={open ? undefined : {
        label: 'Search project context', placeholder: 'Search files, memories and chats', query, onQuery,
      }}
    >
      <PanelTrail
        current={current}
        crumbs={steps.map((step, index) => ({
          label: step.label,
          // Going up returns focus to the row that led here.
          onOpen: () => step.place && onGo(step.place, steps[index + 1]?.key),
        }))}
      />
    </PanelToolbar>
  )
}

type RemovalText = Pick<Removal, 'title' | 'description'>

interface ContextViewProps extends FileChoice, Pick<ProjectContextProps, 'api' | 'project' | 'place' | 'thread' | 'threadTitles' | 'onRecompute' | 'onEditInstructions'> {
  heads?: ProjectFile[]
  /** A failed load shows its error above the list instead of loading forever. */
  filesFailed: boolean
  knowledge: Knowledge | null
  knowledgeFailed: boolean
  conversations: Conversations
  skillRefresh: number
  now: number
  onOpen: (place: ContextPlace) => void
  onOpenFile: (file: ProjectFile, versions?: boolean) => void
  onOpenThreadFile: (path: string) => void
  onDownload: (file: ProjectFile) => void
  onApprove: (id: string, procedure: boolean) => void
  onRemoveMemory: (text: RemovalText, id: string) => void
  onRemoveSkill: (text: RemovalText, name: string) => void
}

function InstructionsView({ project }: { project: Project }) {
  return (
    <div className="flex flex-col items-start gap-3 p-2.5">
      <p className={cn(typeClass('body'), 'whitespace-pre-wrap wrap-anywhere')}>{project.instructions || 'No project instructions yet.'}</p>
      {!project.archived_at && (
        <Link to={`/projects/${project.id}`} className={buttonVariants({ variant: 'outline', size: 'sm' })}>Edit in project</Link>
      )}
    </div>
  )
}

function skillMetadata(knowledge: Knowledge | null, name: string) {
  return {
    owned: Boolean(knowledge?.owned.includes(name)),
    summary: knowledge?.skills.find((item) => item.name === name),
  }
}

/** What one place lists. */
function ContextView(props: ContextViewProps) {
  const { api, place, project, heads, threadTitles, filesFailed, knowledge, knowledgeFailed, conversations, skillRefresh, thread, now, ...actions } = props
  const loading = (failed: boolean) => failed ? null : <PanelLoading label="Loading project context" />
  switch (place.kind) {
    case 'root':
      return heads || filesFailed ? (
        <ContextRoot
          project={project} heads={heads} knowledge={knowledge} knowledgeFailed={knowledgeFailed}
          threadFiles={thread?.files} threadFailed={thread?.failed} now={now}
          onOpen={actions.onOpen} onEditInstructions={actions.onEditInstructions}
        />
      ) : loading(false)
    case 'folder':
      return heads ? (
        <ProjectFolder
          files={heads.filter(({ path }) => path.startsWith(`${place.folder}/`))} now={now} threadTitles={threadTitles} selected={actions.selected} onToggle={actions.onToggle}
          onOpen={actions.onOpenFile} onDownload={actions.onDownload} onRecompute={actions.onRecompute}
        />
      ) : loading(filesFailed)
    case 'thread':
      return thread?.files ? (
        <ThreadFolder
          files={thread.files} path={place.path} now={now} onOpen={actions.onOpen}
          onOpenFile={actions.onOpenThreadFile} onDownload={thread.onDownload}
        />
      ) : loading(Boolean(thread?.failed))
    case 'instructions':
      return <InstructionsView project={project} />
    case 'conversations':
      return <ContextConversations conversations={conversations} heads={heads ?? []} onOpen={actions.onOpen} onOpenFile={actions.onOpenFile} />
    case 'skill':
      return (
        <ProjectSkillView
          key={`${project.id}:${place.name}`}
          api={api} project={project} name={place.name}
          {...skillMetadata(knowledge, place.name)}
          refreshToken={skillRefresh}
          onRemove={actions.onRemoveSkill}
        />
      )
    default:
      return knowledge ? <KnowledgeView {...props} knowledge={knowledge} /> : loading(knowledgeFailed)
  }
}

/** Memories and Skills, which load together. */
function KnowledgeView({ place, project, knowledge, thread, onOpen, onApprove, onRemoveMemory, onRemoveSkill }: ContextViewProps & { knowledge: Knowledge }) {
  if (place.kind === 'skills') {
    return (
      <ProjectSkills
        skills={knowledge.skills} owned={knowledge.owned} project={project}
        onOpen={(name) => onOpen({ kind: 'skill', name })} onRemove={onRemoveSkill}
      />
    )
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
