import { Archive, ArrowUp, Paperclip, Plus, Ellipsis, Library, MessagesSquare, Pencil, ScrollText } from 'lucide-react'
import { lazy, useEffect, useId, useMemo, useRef, useState } from 'react'
import { DeferredOverlay } from '@/components/Deferred'
import { PageHeader, PaneHeader } from '@/components/PageHeader'
import { ProjectChoiceChips } from '@/components/ProjectChoiceChips'
import type { ProjectAction } from '@/components/ProjectDialogs'
import { ProjectContext } from '@/components/ProjectContext'
import { ProjectThreads } from '@/components/ProjectThreads'
import { ModelSelector } from '@/components/agent/ModelSelector'
import { Select, SelectContent, SelectItem, SelectTrigger } from '@/components/ui/select'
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
import { Textarea } from '@/components/ui/textarea'
import { useProjectFiles } from '@/hooks/use-projects'
import { errorMessage, type ChatModel, type SessionUpdate, type FleetApi, type Project, type ProjectFile, type ProjectPolicy, type Session, type Skill } from '@/lib/api'
import { contextRoot, type ContextPlace } from '@/lib/context-place'
import { toggleProjectChoice, withoutChoice, type ProjectChoice } from '@/lib/project-choice'
import { typeClass } from '@/lib/type-scale'

const ProjectActionDialogs = lazy(() => import('@/components/ProjectDialogs').then((module) => ({ default: module.ProjectActionDialogs })))
const ProjectPolicyDialog = lazy(() => import('@/components/ProjectPolicyDialog').then((module) => ({ default: module.ProjectPolicyDialog })))

const overviewTabs = [
  { label: 'Threads', icon: MessagesSquare },
  { label: 'Context', icon: Library },
] as const

export interface ThreadOptions {
  uploads: File[]
  pins: string[]
  settings: SessionUpdate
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
  const [pins, setPins] = useState<string[]>([])
  const [model, setModel] = useState<string | null>(null)
  const [resolved, setResolved] = useState<ChatModel>()
  const [effort, setEffort] = useState<ChatModel['effort']>(null)
  const picker = useRef<HTMLInputElement>(null)
  useEffect(() => {
    const request = new AbortController()
    void api.previewChatModel(model, request.signal).then((info) => {
      if (!request.signal.aborted) setResolved(info)
    }).catch((failure) => {
      if (!request.signal.aborted) setError(errorMessage(failure))
    })
    return () => request.abort()
  }, [api, model])
  const [tab, setTab] = useState(0)
  const [task, setTask] = useState('')
  const [choice, setChoice] = useState<ProjectChoice>(new Map())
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
  const threads = useMemo(() => sessions.filter((session) => session.project_id === project.id), [sessions, project.id])
  const threadTitles = useMemo(() => new Map(threads.map(({ id, title }) => [id, title])), [threads])

  async function start() {
    const text = task.trim()
    if (!text || starting || changing) return
    setStarting(true)
    setError('')
    try {
      const settings: SessionUpdate = {}
      if (model) settings.model_override = model
      if (resolved && effort) settings.reasoning_override = { model: resolved.id, effort }
      await onStart(text, [...choice.values()], { uploads, pins, settings })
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
          <form
            className="mx-auto flex w-full max-w-2xl flex-col gap-3 px-4 py-8 sm:py-14"
            onSubmit={(event) => {
              event.preventDefault()
              void start()
            }}
          >
            <div className="flex flex-col gap-1">
              <h2 className={typeClass('title')}>Start a thread</h2>
              <p className="text-sm text-muted-foreground">
                Threads can search project files, memories and past conversations. Uploads and declared results are shared automatically; draft artifacts and answers stay in the thread until you save them.
              </p>
            </div>
            <div className="flex flex-col gap-2 rounded-xl border bg-background p-2 focus-within:border-ring">
              <Textarea
                ref={composer} aria-label="Task for the new thread" placeholder={`What should a thread in ${project.name} do?`}
                value={task} onChange={(event) => setTask(event.currentTarget.value)}
                className="max-h-64 min-h-20 resize-none border-0 bg-transparent px-1.5 shadow-none focus-visible:ring-0 dark:bg-transparent"
                onKeyDown={(event) => {
                  if (event.key !== 'Enter' || event.shiftKey || event.nativeEvent.isComposing) return
                  event.preventDefault()
                  void start()
                }}
              />
              <input ref={picker} type="file" multiple hidden aria-label="Upload to project" onChange={(event) => {
                const batch = Array.from(event.currentTarget.files ?? [])
                setUploads((current) => [...current, ...batch])
                event.currentTarget.value = ''
              }} />
              <div className="flex flex-wrap gap-1">
                {uploads.map((file, index) => <Button key={index} type="button" size="xs" variant="secondary" onClick={() => setUploads((items) => items.filter((_, i) => i !== index))}>{file.name} ×</Button>)}
                {pins.map((name) => <Button type="button" key={name} size="xs" variant="secondary" onClick={() => setPins((items) => items.filter((item) => item !== name))}>@{name} ×</Button>)}
              </div>
              <div className="flex flex-wrap items-end gap-2">
                <DeferredDropdownMenu
                  trigger={<Button type="button" size="icon" variant="ghost" aria-label="Add files or Skills"><Plus /></Button>}
                  items={[{ label: 'Upload to project', icon: <Paperclip />, onSelect: () => picker.current?.click() }]}
                  checkboxGroup={{ label: 'Skills', options: skills.filter(({ name }) => !project.skill_allowlist || project.skill_allowlist.includes(name)).map(({ name, description }) => ({
                    id: name, label: name, description, checked: pins.includes(name),
                    onCheckedChange: (checked) => setPins((items) => checked ? [...items, name] : items.filter((item) => item !== name)),
                  })) }}
                />
                <ModelSelector api={api} model={model} resolvedLabel={resolved?.label} disabled={starting} saving={false}
                  onChange={(value) => { if (value !== model) { setResolved(undefined); setEffort(null); setModel(value) } }} />
                {resolved && resolved.efforts.length > 0 && (
                  <Select value={effort ?? 'default'} onValueChange={(value) => setEffort(resolved.efforts.find((item) => item === value) ?? null)}>
                    <SelectTrigger variant="borderless" size="compact" aria-label="Thinking effort" className="h-8" />
                    <SelectContent>
                      <SelectItem index={0} value="default">Default</SelectItem>
                      {resolved.efforts.map((item, index) => <SelectItem key={item} index={index + 1} value={item}>{item}</SelectItem>)}
                    </SelectContent>
                  </Select>
                )}
                <div className="min-w-0 flex-1">
                  <ProjectChoiceChips
                    choice={choice} label="Project files for the new thread"
                    onRemove={(id) => setChoice((current) => withoutChoice(current, id))}
                  />
                </div>
                <Button type="submit" size="icon" aria-label="Start thread" title="Start thread" disabled={!task.trim() || starting || changing}>
                  <ArrowUp />
                </Button>
              </div>
            </div>
            {error && <Alert variant="destructive"><AlertDescription>{error}</AlertDescription></Alert>}
          </form>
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
