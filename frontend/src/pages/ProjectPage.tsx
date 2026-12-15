import { Archive, ArrowUp, Ellipsis, Library, MessagesSquare, Pencil, RefreshCw } from 'lucide-react'
import { lazy, useId, useRef, useState } from 'react'
import { DeferredOverlay } from '@/components/Deferred'
import { PageHeader, PaneHeader } from '@/components/PageHeader'
import { ProjectChoiceChips } from '@/components/ProjectChoiceChips'
import type { ProjectAction } from '@/components/ProjectDialogs'
import { ProjectThreads } from '@/components/ProjectThreads'
import { FilePreview } from '@/components/agent/FilePreview'
import { ProjectFilesList, type ProjectPanel } from '@/components/agent/WorkspaceSidePanel'
import { Alert, AlertDescription } from '@/components/ui/alert'
import { Button } from '@/components/ui/button'
import { DeferredDropdownMenu } from '@/components/ui/deferred-dropdown-menu'
import { Tabs, TabsItem, TabsPanel } from '@/components/ui/fluid-tabs'
import { ScrollArea } from '@/components/ui/scroll-area'
import { Textarea } from '@/components/ui/textarea'
import { useProjectFiles } from '@/hooks/use-projects'
import { errorMessage, type FleetApi, type Project, type ProjectFile, type Session, type Skill } from '@/lib/api'
import { toggleProjectChoice, withoutChoice, type ProjectChoice } from '@/lib/project-choice'
import { typeClass } from '@/lib/type-scale'

const ProjectActionDialogs = lazy(() => import('@/components/ProjectDialogs').then((module) => ({ default: module.ProjectActionDialogs })))

const overviewTabs = [
  { label: 'Threads', icon: MessagesSquare },
  { label: 'Context', icon: Library },
] as const

export interface ProjectPageProps {
  api: FleetApi
  project: Project
  sessions: Session[]
  running: string | null
  changing: boolean
  /** Creates a thread in this project and sends it the task with the chosen context. */
  onStart: (task: string, context: ProjectFile[]) => Promise<void>
  onNewThread: () => void
  onRename: (project: Project, name: string) => Promise<void>
  onArchive: (project: Project) => Promise<void>
  onSkillInstalled: (skill: Skill) => void
}

/**
 * A project's home: start a thread from the main column, and follow the project in the overview beside it.
 * Threads groups the project's chats by what they need; Context holds the files saved to the project.
 */
export function ProjectPage({ api, project, sessions, running, changing, onStart, onNewThread, onRename, onArchive, onSkillInstalled }: ProjectPageProps) {
  const files = useProjectFiles(api, project.id)
  const [tab, setTab] = useState(0)
  const [task, setTask] = useState('')
  const [choice, setChoice] = useState<ProjectChoice>(new Map())
  const [preview, setPreview] = useState<ProjectFile | null>(null)
  const [error, setError] = useState('')
  const [starting, setStarting] = useState(false)
  const [action, setAction] = useState<ProjectAction | null>(null)
  const menuTrigger = useRef<HTMLButtonElement>(null)
  const composer = useRef<HTMLTextAreaElement>(null)
  const tabsId = useId()
  const threads = sessions.filter((session) => session.project_id === project.id)

  async function start() {
    const text = task.trim()
    if (!text || starting || changing) return
    setStarting(true)
    setError('')
    try {
      await onStart(text, [...choice.values()])
    } catch (failure) {
      setError(errorMessage(failure))
      setStarting(false)
    }
  }

  const context: ProjectPanel = {
    name: project.name,
    page: files.page,
    error: files.error,
    selected: choice,
    previewId: preview?.id,
    onToggle: (file) => setChoice((current) => toggleProjectChoice(current, file)),
    onPreview: setPreview,
    onDownload: (file) => void api.downloadProjectFile(project.id, file).catch((failure) => setError(errorMessage(failure))),
    onRecompute: (file) => {
      setPreview(null)
      setChoice((current) => current.has(file.id) ? current : toggleProjectChoice(current, file))
      setTask(`Recompute ${file.path} from the current project sources and cite the revisions you used.`)
      composer.current?.focus()
    },
    onRefresh: files.refresh,
    history: files.history,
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
            { label: 'Rename', icon: <Pencil />, onSelect: () => setAction({ kind: 'rename', project }) },
            { label: 'Archive', icon: <Archive />, variant: 'destructive', onSelect: () => setAction({ kind: 'archive', project }) },
          ]}
        />
      </PageHeader>
      <div className="grid min-h-0 flex-1 grid-rows-[auto_minmax(0,1fr)] lg:grid-cols-[minmax(0,1fr)_minmax(18rem,24rem)] lg:grid-rows-1">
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
                Each thread is its own chat. It can read the files you pick from Context, and its results can be saved back to the project.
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
              <div className="flex items-end gap-2">
                <div className="min-w-0 flex-1">
                  <ProjectChoiceChips
                    choice={choice} label="Project files for the new thread"
                    onRemove={(id) => setChoice((current) => withoutChoice(current, id))}
                  />
                </div>
                <Button type="submit" size="icon-sm" aria-label="Start thread" title="Start thread" disabled={!task.trim() || starting || changing}>
                  <ArrowUp />
                </Button>
              </div>
            </div>
            {error && <Alert variant="destructive"><AlertDescription>{error}</AlertDescription></Alert>}
            {preview && (
              <div className="flex h-96 min-h-0 flex-col overflow-hidden rounded-xl border">
                <FilePreview
                  key={preview.id} api={api} sessionId="" path={preview.path}
                  load={(signal) => api.getProjectFile(project.id, preview.id, signal)}
                  onClose={() => setPreview(null)}
                  onDownload={() => api.downloadProjectFile(project.id, preview)}
                  onSkillInstalled={onSkillInstalled}
                  notice={<span className="text-xs text-muted-foreground">Saved project file · revision {preview.revision}</span>}
                />
              </div>
            )}
          </form>
        </section>
        <aside aria-label="Project overview" className="flex min-h-0 min-w-0 flex-col border-t lg:border-t-0 lg:border-l">
          <PaneHeader className="px-2.5 sm:px-2.5">
            <Tabs idPrefix={tabsId} selectedIndex={tab} onSelect={setTab} size="compact" className="workspace-fluid-tabs min-w-0" aria-label="Project views">
              {overviewTabs.map(({ label, icon }, index) => <TabsItem key={label} index={index} label={label} icon={icon} />)}
            </Tabs>
            {tab === 1 && (
              <Button variant="ghost" size="icon-sm" className="ml-auto" aria-label="Refresh project files" title="Refresh project files" onClick={files.refresh}>
                <RefreshCw />
              </Button>
            )}
          </PaneHeader>
          <TabsPanel index={tab} selectedIndex={tab} idPrefix={tabsId} className="min-h-0 flex-1">
            <ScrollArea className="h-full">
              <div className="min-w-0 p-1.5 pb-3">
                {tab === 0 ? (
                  <ProjectThreads
                    sessions={threads} running={running} onNewThread={onNewThread} disabled={changing}
                    empty="No threads yet. Describe a task to start the first one."
                  />
                ) : <ProjectFilesList project={context} />}
              </div>
            </ScrollArea>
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
    </div>
  )
}
