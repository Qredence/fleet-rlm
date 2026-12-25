import { Archive, Ellipsis, Library, MessagesSquare, Pencil, ScrollText } from 'lucide-react'
import { lazy, useId, useMemo, useRef, useState } from 'react'
import { DeferredOverlay } from '@/components/Deferred'
import { PageHeader, PaneHeader } from '@/components/PageHeader'
import { ComposerChip, ComposerChips, ProjectChoiceChips, ThreadChoiceChips } from '@/components/ProjectChoiceChips'
import type { ProjectAction } from '@/components/ProjectDialogs'
import { ProjectContext } from '@/components/ProjectContext'
import { ProjectThreads } from '@/components/ProjectThreads'
import { ChatComposer } from '@/components/agent/ChatComposer'
import { Alert, AlertDescription } from '@/components/ui/alert'
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from '@/components/ui/alert-dialog'
import { useEditorDrafts } from '@/hooks/use-editor-drafts'
import { Button } from '@/components/ui/button'
import { DeferredDropdownMenu } from '@/components/ui/deferred-dropdown-menu'
import { Tabs, TabsItem, TabsPanel } from '@/components/ui/fluid-tabs'
import { useNewThreadModel } from '@/hooks/use-chat-model'
import { useProjectFiles } from '@/hooks/use-projects'
import { errorMessage, type SessionUpdate, type FleetApi, type Project, type ProjectFile, type ProjectPolicy, type Session, type Skill } from '@/lib/api'
import { contextRoot, type ContextPlace } from '@/lib/context-place'
import { mentionableThreads, toggleProjectChoice, withoutChoice, withThread, type ProjectChoice, type ThreadChoice } from '@/lib/project-choice'
import { allowedSkills } from '@/lib/project-knowledge'
import { typeClass } from '@/lib/type-scale'

const ProjectActionDialogs = lazy(() => import('@/components/ProjectDialogs').then((module) => ({ default: module.ProjectActionDialogs })))
const ProjectPolicyDialog = lazy(() => import('@/components/ProjectPolicyDialog').then((module) => ({ default: module.ProjectPolicyDialog })))

const overviewTabs = [
  { label: 'Threads', icon: MessagesSquare },
  { label: 'Context', icon: Library },
] as const

export interface ThreadOptions {
  uploads: File[]
  settings: SessionUpdate
  /** The project's threads the task refers to. */
  threads: Session[]
}

export interface ProjectPageProps {
  skills?: Skill[]
  api: FleetApi
  project: Project
  sessions: Session[]
  running: string | null
  changing: boolean
  /** Creates a thread in this project and sends it the task with the chosen context. */
  onStart: (task: string, context: ProjectFile[], options: ThreadOptions) => Promise<void>
  onNewThread: () => void
  /** Runs as a thread in the Threads tab is followed. */
  onOpenThread?: () => void
  onRename: (project: Project, name: string) => Promise<void>
  onArchive: (project: Project) => Promise<void>
  onEditPolicy: (project: Project, policy: ProjectPolicy) => Promise<void>
  onPublished?: (id: string, revision: number) => void
}

/**
 * A project's home: start a thread from the main column, and follow the project in the overview beside it.
 * Threads groups the project's chats by what they need. Context browses the files, memories and Skills they share.
 */
export function ProjectPage({ api, project, skills = [], sessions, running, changing, onStart, onNewThread, onOpenThread, onRename, onArchive, onEditPolicy, onPublished }: ProjectPageProps) {
  const files = useProjectFiles(api, project.id, onPublished)
  const [error, setError] = useState('')
  const [uploads, setUploads] = useState<File[]>([])
  const model = useNewThreadModel(api)
  const [tab, setTab] = useState(0)
  const [task, setTask] = useState('')
  const [choice, setChoice] = useState<ProjectChoice>(new Map())
  const [threadChoice, setThreadChoice] = useState<ThreadChoice>(new Map())
  const [place, setPlace] = useState<ContextPlace>(contextRoot)
  const [preview, setPreview] = useState<ProjectFile>()
  const [starting, setStarting] = useState(false)
  const [action, setAction] = useState<ProjectAction | null>(null)
  const [editingPolicy, setEditingPolicy] = useState(false)
  const [pendingNav, setPendingNav] = useState<(() => void) | null>(null)
  const editorDrafts = useEditorDrafts()
  const activeEditKey = preview ? `project:${preview.id}` : null
  function guardNavigation(actionFn: () => void) {
    if (editorDrafts.isDirty(activeEditKey) || editorDrafts.isSaving(activeEditKey)) setPendingNav(() => actionFn)
    else actionFn()
  }
  const menuTrigger = useRef<HTMLButtonElement>(null)
  const policyTrigger = useRef<HTMLElement | null>(null)
  const composer = useRef<HTMLTextAreaElement>(null)
  const tabsId = useId()
  const shownError = error || model.error
  const threads = useMemo(() => sessions.filter((session) => session.project_id === project.id), [sessions, project.id])
  const threadTitles = useMemo(() => new Map(threads.map(({ id, title }) => [id, title])), [threads])

  async function start(text: string) {
    setStarting(true)
    setError('')
    try {
      await onStart(text, [...choice.values()], { uploads, settings: model.settings, threads: [...threadChoice.values()] })
    } catch (failure) {
      setError(errorMessage(failure))
      setStarting(false)
    }
  }

  return (
    <div className="flex min-h-0 min-w-0 flex-1 flex-col">
      <PageHeader title={project.name}>
        <DeferredDropdownMenu
          modal={false} align="end"
          trigger={(
            <Button ref={menuTrigger} variant="ghost" size="icon-sm" aria-label={`Project options for ${project.name}`} title="Project options">
              <Ellipsis />
            </Button>
          )}
          items={[
            {
              label: 'Instructions and Skills', icon: <ScrollText />,
              onSelect: () => { policyTrigger.current = menuTrigger.current; setEditingPolicy(true) },
            },
            { label: 'Rename', icon: <Pencil />, onSelect: () => setAction({ kind: 'rename', project }) },
            { label: 'Archive', icon: <Archive />, variant: 'destructive', onSelect: () => setAction({ kind: 'archive', project }) },
          ]}
        />
      </PageHeader>
      <div className="grid min-h-0 flex-1 grid-rows-[auto_minmax(0,1fr)] lg:grid-cols-[minmax(0,1fr)_clamp(20rem,40%,36rem)] lg:grid-rows-1">
        <section aria-label="Start a thread" className="flex min-h-0 min-w-0 flex-col overflow-y-auto">
          <div className="mx-auto flex w-full max-w-2xl flex-col gap-3 px-4 py-8 sm:py-14">
            <div className="flex flex-col gap-1">
              <h2 className={typeClass('title')}>Start a thread</h2>
              <p className="text-sm text-muted-foreground">
                Threads can search project files, memories and past conversations. Uploads and declared results are shared automatically; draft artifacts and answers stay in the thread until you save them.
              </p>
            </div>
            <ChatComposer
              label="Task for the new thread" placeholder="What should this thread do?" submitLabel="Start thread"
              skills={allowedSkills(skills, project)}
              projectFiles={files.page?.files.filter(({ id }) => !choice.has(id))}
              onPickFile={(file) => setChoice((current) => toggleProjectChoice(current, file))}
              projectThreads={mentionableThreads(threads, threadChoice)}
              onPickThread={(thread) => setThreadChoice((current) => withThread(current, thread))}
              value={task} onValueChange={setTask} inputRef={composer}
              onSubmit={start} submitDisabled={starting || changing}
              projectUpload onUpload={starting ? undefined : (batch) => setUploads((current) => [...current, ...batch])}
              attachments={(
                <>
                  <ProjectChoiceChips
                    choice={choice} label="Project files for the new thread"
                    onRemove={(id) => setChoice((current) => withoutChoice(current, id))}
                  />
                  <ThreadChoiceChips
                    choice={threadChoice} label="Threads for the new thread"
                    onRemove={(id) => setThreadChoice((current) => withoutChoice(current, id))}
                  />
                  {uploads.length > 0 && (
                    <ComposerChips label="Uploads for the new thread">
                      {uploads.map((file, index) => (
                        <ComposerChip
                          key={index} name={file.name} removeLabel={`Remove ${file.name}`}
                          onRemove={() => setUploads((items) => items.filter((_, i) => i !== index))}
                        />
                      ))}
                    </ComposerChips>
                  )}
                </>
              )}
              model={{ api, override: model.override, settings: model, disabled: starting }}
            />
            {shownError && <Alert variant="destructive"><AlertDescription>{shownError}</AlertDescription></Alert>}
          </div>
        </section>
        <aside aria-label="Project overview" className="flex min-h-0 min-w-0 flex-col border-t lg:border-t-0 lg:border-l">
          <PaneHeader className="px-2.5 sm:px-2.5">
            <Tabs idPrefix={tabsId} selectedIndex={tab} onSelect={(next) => guardNavigation(() => setTab(next))} size="compact" className="workspace-fluid-tabs min-w-0" aria-label="Project views">
              {overviewTabs.map(({ label, icon }, index) => <TabsItem key={label} index={index} label={label} icon={icon} />)}
            </Tabs>
          </PaneHeader>
          <TabsPanel index={tab} selectedIndex={tab} idPrefix={tabsId} className="min-h-0 flex-1">
            {tab === 0 ? (
              <ProjectThreads
                sessions={threads} running={running} onNewThread={onNewThread} onOpenThread={onOpenThread} disabled={changing}
                empty="No threads yet. Describe a task to start the first one."
              />
            ) : (
              <ProjectContext
                api={api} project={project} files={files} threadTitles={threadTitles} place={place} onPlaceChange={setPlace}
                file={preview}
                onOpenFile={(next) => guardNavigation(() => setPreview(next))}
                onCloseFile={() => guardNavigation(() => setPreview(undefined))}
                selected={choice} onToggle={(file) => setChoice((current) => toggleProjectChoice(current, file))}
                editorDrafts={editorDrafts}
                guardNavigation={guardNavigation}
                onProjectFileSaved={(previous, saved) => {
                  setChoice((current) => {
                    if (!current.has(previous.id)) return current
                    const next = withoutChoice(current, previous.id)
                    return toggleProjectChoice(next, saved)
                  })
                  files.refresh()
                  setPreview(saved)
                }}
                onRecompute={(file) => guardNavigation(() => {
                  setPreview(undefined)
                  setChoice((current) => current.has(file.id) ? current : toggleProjectChoice(current, file))
                  setTask(`Recompute ${file.path} from the current project sources and cite the revisions you used.`)
                  composer.current?.focus()
                })}
                onEditInstructions={(trigger) => { policyTrigger.current = trigger; setEditingPolicy(true) }}
              />
            )}
          </TabsPanel>
          {overviewTabs.map((_, index) => index === tab ? null : (
            <TabsPanel key={index} index={index} selectedIndex={tab} idPrefix={tabsId}>{null}</TabsPanel>
          ))}
        </aside>
      </div>
      <DeferredOverlay open={Boolean(action)}>
        <ProjectActionDialogs
          action={action} onClose={() => setAction(null)} finalFocus={() => menuTrigger.current}
          onCreate={async () => {}} onRename={onRename} onArchive={onArchive}
        />
      </DeferredOverlay>
      <AlertDialog open={pendingNav !== null} onOpenChange={(open) => { if (!open) setPendingNav(null) }}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>Discard unsaved changes?</AlertDialogTitle>
            <AlertDialogDescription>
              Leaving this file will discard your unsaved edits.
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>Keep editing</AlertDialogCancel>
            <AlertDialogAction
              variant="destructive"
              disabled={editorDrafts.isSaving()}
              onClick={() => {
                if (editorDrafts.isSaving()) return
                const next = pendingNav
                setPendingNav(null)
                if (activeEditKey) editorDrafts.clearKey(activeEditKey)
                next?.()
              }}
            >
              Discard
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
      <DeferredOverlay open={editingPolicy}>
        <ProjectPolicyDialog
          api={api} project={project} open={editingPolicy} onClose={() => setEditingPolicy(false)}
          finalFocus={() => policyTrigger.current} onSave={onEditPolicy}
        />
      </DeferredOverlay>
    </div>
  )
}
