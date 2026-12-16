import { Archive, ArrowLeft, Brain, Check, Download, FileText, FolderOpen, HardDrive, History, Library, MessagesSquare, Plus, RefreshCw, Upload } from 'lucide-react'
import { useEffect, useId, useRef, useState, type ReactNode } from 'react'
import { Link } from 'react-router'
import { cn } from 'cn'
import { PaneHeader } from '@/components/PageHeader'
import { ProjectThreads } from '@/components/ProjectThreads'
import { Alert, AlertDescription } from '@/components/ui/alert'
import { Badge } from '@/components/ui/badge'
import { Button, buttonVariants } from '@/components/ui/button'
import { Empty, EmptyDescription, EmptyHeader, EmptyMedia } from '@/components/ui/empty'
import { ScrollArea } from '@/components/ui/scroll-area'
import { Input } from '@/components/ui/input'
import { Skeleton } from '@/components/ui/skeleton'
import { Tabs, TabsItem, TabsPanel } from '@/components/ui/fluid-tabs'
import { errorMessage, type Freshness, type ProjectFile, type ProjectFilePage, type Session } from '@/lib/api'
import { formatFileSize } from '@/lib/file-tree'
import type { WorkspaceFileEntry } from '@/lib/messages'
import { filesInWorkspaceTab, type WorkspaceTab } from '@/lib/workspace-browser'
import { FileTree } from './FileTree'

const workspaceTabs = [
  { value: 'workspace', label: 'Workspace', icon: FolderOpen },
  { value: 'artifacts', label: 'Artifacts', icon: Archive },
  { value: 'threads', label: 'Threads', icon: MessagesSquare },
  { value: 'project', label: 'Context', icon: Library },
] as const

const freshnessLabels: Record<Freshness, { label: string; variant: 'secondary' | 'outline' | 'destructive' }> = {
  source: { label: 'Source', variant: 'secondary' },
  current: { label: 'Inputs current', variant: 'outline' },
  stale: { label: 'Source changed since this result', variant: 'destructive' },
  unknown: { label: 'Inputs unknown', variant: 'outline' },
}

export interface ProjectPanel {
  knowledge?: ReactNode
  name: string
  /** The project's threads, this one included, for the Threads tab inside a thread. */
  threads?: { sessions: Session[]; running: string | null }
  page: ProjectFilePage | null
  error: string
  selected: ReadonlyMap<string, ProjectFile>
  previewId?: string
  onToggle: (file: ProjectFile) => void
  onPreview: (file: ProjectFile) => void
  onDownload: (file: ProjectFile) => void
  onRecompute: (file: ProjectFile) => void
  onRefresh: () => void
  history: (path: string, signal: AbortSignal) => Promise<ProjectFile[]>
}

function ProjectVersions({ file, project }: { file: ProjectFile; project: ProjectPanel }) {
  const [versions, setVersions] = useState<ProjectFile[] | null>(null)
  const [error, setError] = useState('')
  const { history } = project
  useEffect(() => {
    const request = new AbortController()
    void history(file.path, request.signal).then((items) => {
      if (!request.signal.aborted) setVersions(items)
    }).catch((failure) => {
      if (!request.signal.aborted) setError(errorMessage(failure))
    })
    return () => request.abort()
  }, [file.path, history])
  if (error) return <Alert variant="destructive"><AlertDescription>{error}</AlertDescription></Alert>
  if (!versions) return <Skeleton role="status" aria-label="Loading versions" className="h-6 w-full motion-reduce:animate-none" />
  return (
    <ul aria-label={`Versions of ${file.path}`} className="flex flex-col gap-1 border-l pl-2">
      {versions.map((version) => {
        const chosen = project.selected.has(version.id)
        const earlier = version.id !== file.id
        return (
          <li key={version.id} className="flex items-center gap-1 text-xs">
            <span className="min-w-0 flex-1 truncate">
              Revision {version.revision} · {formatFileSize(version.size_bytes)} · {new Date(version.created_at).toLocaleString()}
            </span>
            <Button variant={chosen ? 'secondary' : 'ghost'} size="xs" aria-pressed={chosen}
              aria-label={`${chosen ? 'Remove' : 'Use'} revision ${version.revision} of ${version.path} ${chosen ? 'from' : 'in'} the next message`}
              onClick={() => project.onToggle(version)}>
              {chosen ? 'Selected' : earlier ? 'Use this earlier version' : 'Use'}
            </Button>
            <Button variant="ghost" size="icon-xs" aria-label={`Download revision ${version.revision} of ${version.path}`}
              onClick={() => project.onDownload(version)}>
              <Download />
            </Button>
          </li>
        )
      })}
    </ul>
  )
}

export function ProjectFilesList({ project }: { project: ProjectPanel }) {
  const [expanded, setExpanded] = useState<string | null>(null)
  const [filter, setFilter] = useState('')
  const previewTrigger = useRef<HTMLButtonElement>(null)
  useEffect(() => {
    if (!project.previewId) {
      // Back focuses the panel. Keep focus on any other control the user chose.
      const active = document.activeElement
      if (active === document.body || active?.role === 'tabpanel') previewTrigger.current?.focus()
      previewTrigger.current = null
    }
  }, [project.previewId])
  const files = project.page?.files
  if (project.error) return <Alert variant="destructive"><AlertDescription>{project.error}</AlertDescription></Alert>
  if (!files) {
    return (
      <div className="flex flex-col gap-2 px-1.5" role="status" aria-label="Loading project files">
        <Skeleton className="h-7 w-full motion-reduce:animate-none" />
        <Skeleton className="h-7 w-3/4 motion-reduce:animate-none" />
      </div>
    )
  }
  if (!files.length) {
    return (
      <Empty className="p-3">
        <EmptyHeader>
          <EmptyDescription>Nothing saved yet. Save a file or an answer from a thread to share it with every thread in this project.</EmptyDescription>
        </EmptyHeader>
      </Empty>
    )
  }
  return (
    <>
    {files.length > 10 && <Input type="search" aria-label="Filter saved files" placeholder="Filter by path" value={filter} onChange={(event) => setFilter(event.target.value)} />}
    <ul aria-label="Saved project files" className="flex flex-col gap-1 px-1.5">
      {files.filter((file) => files.length <= 10 || file.path.toLowerCase().includes(filter.toLowerCase())).map((file) => {
        const freshness = file.freshness ? freshnessLabels[file.freshness] : undefined
        const chosen = project.selected.has(file.id)
        return (
          <li key={file.id} className="flex flex-col gap-1 rounded-md px-1 py-1 data-[active=true]:bg-muted" data-active={project.previewId === file.id}>
            <div className="flex min-w-0 items-center gap-1">
              <Button variant="ghost" size="sm" className="min-w-0 flex-1 justify-start transition-colors"
                aria-label={`Preview ${file.path}`} onClick={(event) => {
                  previewTrigger.current = event.currentTarget
                  project.onPreview(file)
                }}>
                <FileText data-icon="inline-start" />
                <span className="min-w-0 truncate">{file.path}</span>
              </Button>
              <Button variant={chosen ? 'secondary' : 'ghost'} size="icon-sm" aria-pressed={chosen}
                aria-label={`${chosen ? 'Remove' : 'Use'} ${file.path} ${chosen ? 'from' : 'in'} the next message`}
                title={chosen ? 'Selected for the next message' : 'Use in the next message'}
                onClick={() => project.onToggle(file)}>
                {chosen ? <Check /> : <Plus />}
              </Button>
              <Button variant="ghost" size="icon-sm" aria-expanded={expanded === file.id}
                aria-label={`Show versions of ${file.path}`} title="Versions"
                onClick={() => setExpanded((current) => current === file.id ? null : file.id)}>
                <History />
              </Button>
            </div>
            <div className="flex flex-wrap items-center gap-1 px-2 text-xs text-muted-foreground">
              <span>Revision {file.revision} · {formatFileSize(file.size_bytes)}</span>
              {freshness && <Badge variant={freshness.variant}>{freshness.label}</Badge>}
            </div>
            {file.freshness === 'stale' && (
              <div className="flex flex-wrap gap-1 px-2">
                <Button variant="outline" size="xs" onClick={() => project.onRecompute(file)}>Recompute</Button>
                <Button variant="ghost" size="xs" onClick={() => setExpanded(file.id)}>Open previous version</Button>
              </div>
            )}
            {expanded === file.id && <div className="px-2"><ProjectVersions file={file} project={project} /></div>}
          </li>
        )
      })}
    </ul>
    </>
  )
}

export function WorkspaceSidePanel({
  session, files, error, canUpload, attachments, wide, tab, selectedPath, reveal, focusPath, onFocusRestored,
  folderOverrides, preview, inlinePreview, onTabChange, onBack, filesToggle, onUpload, onDownload, onPreview, onFolderChange,
  project,
}: {
  session: Session
  project?: ProjectPanel
  files: WorkspaceFileEntry[] | null
  error: string
  canUpload: boolean
  attachments?: ReactNode
  wide: boolean
  tab: WorkspaceTab
  selectedPath?: string
  reveal?: { path: string }
  focusPath?: string
  onFocusRestored: (path: string) => void
  folderOverrides: ReadonlyMap<string, boolean>
  preview?: ReactNode
  inlinePreview: boolean
  onTabChange: (tab: WorkspaceTab) => void
  onBack: () => void
  filesToggle?: ReactNode
  onUpload: (files: File[]) => void
  onDownload: (path: string) => void
  onPreview: (path: string) => void
  onFolderChange: (path: string, open: boolean) => void
}) {
  const [dragging, setDragging] = useState(false)
  const picker = useRef<HTMLInputElement>(null)
  const back = useRef<HTMLButtonElement>(null)
  const content = useRef<HTMLDivElement>(null)
  const tabsId = useId()
  const tabs = workspaceTabs.filter(({ value }) => value === 'project' ? project : value === 'threads' ? project?.threads : !project)
  const selectedIndex = Math.max(0, tabs.findIndex(({ value }) => value === (project && tab !== 'threads' ? 'project' : tab)))
  const previewOnly = !wide && (Boolean(selectedPath || project?.previewId) || inlinePreview)
  const showUpload = tab === 'workspace'
  const projectView = project && tab !== 'threads'
  const threads = tab === 'threads' && project?.threads
  const visibleFiles = files && filesInWorkspaceTab(files, tab === 'project' ? 'workspace' : tab)

  useEffect(() => {
    if (previewOnly) back.current?.focus()
  }, [previewOnly])

  return (
    <div className="flex min-h-0 min-w-0 flex-1 flex-col">
      <PaneHeader className={cn('px-2.5 sm:px-2.5', !wide && 'pr-12 sm:pr-12')}>
        {previewOnly ? (
          <Button ref={back} variant="ghost" size="sm" onClick={() => {
            // Keep focus inside the Sheet while its Back button is removed.
            content.current?.focus({ preventScroll: true })
            onBack()
          }}>
            <ArrowLeft data-icon="inline-start" /> {inlinePreview ? 'Back to chat' : 'Back to files'}
          </Button>
        ) : (
          <>
            <Tabs
              idPrefix={tabsId}
              selectedIndex={selectedIndex}
              onSelect={(index) => onTabChange(tabs[index].value)}
              size="compact"
              className="workspace-fluid-tabs min-w-0"
              aria-label="Workspace views"
            >
              {tabs.map(({ value, label, icon }, index) => (
                <TabsItem key={value} index={index} label={label} icon={icon} data-files-focus={`tab:${value}`} />
              ))}
            </Tabs>
            <div className="ml-auto flex shrink-0 items-center gap-1">
              {projectView && (
                <Button variant="ghost" size="icon-sm" aria-label="Refresh project files" title="Refresh project files"
                  onClick={project.onRefresh}>
                  <RefreshCw />
                </Button>
              )}
              {showUpload && (
                <Button variant="ghost" size="icon-sm" aria-label="Upload files" title="Upload files"
                  disabled={!canUpload} onClick={() => picker.current?.click()}>
                  <Upload />
                </Button>
              )}
              {filesToggle}
            </div>
          </>
        )}
        <input
          ref={picker} type="file" aria-label="Upload workspace files" multiple hidden
          onChange={(event) => {
            const selected = Array.from(event.currentTarget.files ?? [])
            event.currentTarget.value = ''
            if (canUpload) onUpload(selected)
          }}
        />
      </PaneHeader>
      {/* Keep the active panel and preview mounted when a file belongs to both views. */}
      <TabsPanel
        ref={content}
        index={selectedIndex}
        selectedIndex={selectedIndex}
        idPrefix={tabsId}
        aria-labelledby={previewOnly ? undefined : `${tabsId}-tab-${selectedIndex}`}
        aria-label={previewOnly ? (inlinePreview ? 'Inline message' : 'File preview') : undefined}
        className={cn(
          'relative grid min-h-0 min-w-0 flex-1 overflow-hidden text-sm',
          wide && !threads ? 'grid-cols-[minmax(0,1fr)_clamp(11rem,32%,16rem)]' : 'grid-cols-[minmax(0,1fr)]',
        )}
      >
        {threads ? (
          <ScrollArea className="min-h-0">
            <div className="min-w-0 p-1.5 pb-3">
              <ProjectThreads sessions={threads.sessions} running={threads.running} />
            </div>
          </ScrollArea>
        ) : (
        <>
        {(wide || previewOnly) && (
          <div className={cn('flex min-h-0 min-w-0 flex-col overflow-hidden', wide && 'border-r')}>
            {preview ?? (
              <Empty className="m-auto p-4">
                <EmptyHeader>
                  <EmptyMedia variant="icon"><FolderOpen /></EmptyMedia>
                  <EmptyDescription>Select a file to preview</EmptyDescription>
                </EmptyHeader>
              </Empty>
            )}
          </div>
        )}
        <div
          className={cn(
            'flex min-h-0 min-w-0 flex-col overflow-hidden bg-background/30',
            previewOnly && 'invisible pointer-events-none absolute inset-0',
            dragging && showUpload && 'ring-1 ring-inset ring-ring',
          )}
          onDragOver={(event) => {
            if (!showUpload || !event.dataTransfer.types.includes('Files')) return
            event.preventDefault()
            event.dataTransfer.dropEffect = canUpload ? 'copy' : 'none'
            setDragging(canUpload)
          }}
          onDragLeave={(event) => {
            if (!event.currentTarget.contains(event.relatedTarget as Node | null)) setDragging(false)
          }}
          onDrop={(event) => {
            if (!showUpload || !event.dataTransfer.types.includes('Files')) return
            event.preventDefault()
            setDragging(false)
            if (canUpload) onUpload(Array.from(event.dataTransfer.files))
          }}
        >
          <div className="flex shrink-0 items-center gap-2 px-2.5 py-2">
            <div className="flex min-w-0 flex-1 items-center gap-1.5 rounded-md bg-muted px-2 py-1 text-xs text-muted-foreground">
              {projectView ? <Library className="size-3.5 shrink-0" aria-hidden="true" /> : <HardDrive className="size-3.5 shrink-0" aria-hidden="true" />}
              <span className={cn('truncate', !projectView && 'font-mono')}>
                {projectView
                  ? `${project.name}${project.page ? ` · revision ${project.page.revision}` : ''}`
                  : tab === 'artifacts' ? '/workspace/artifacts' : '/workspace'}
              </span>
            </div>
          </div>
          {(attachments || error) && (
            <div className="px-2.5 pb-2">
              {attachments}
              {error && <Alert variant="destructive"><AlertDescription>{error}</AlertDescription></Alert>}
            </div>
          )}
          <ScrollArea className="min-h-0 flex-1">
            <div className="min-w-0 px-1.5 pb-3">
              {project && (
                <div className="flex flex-col gap-2 pb-3">
                  <h3 className="px-2 font-medium">Project</h3>
                  {project.knowledge}
                  <ProjectFilesList project={project} />
                  <h3 className="border-t px-2 pt-3 font-medium">This thread</h3>
                  <div className="flex flex-wrap gap-1">
                    <Button size="xs" variant={tab === 'artifacts' ? 'ghost' : 'secondary'} onClick={() => onTabChange('workspace')}>Workspace</Button>
                    <Button size="xs" variant={tab === 'artifacts' ? 'secondary' : 'ghost'} onClick={() => onTabChange('artifacts')}>Draft artifacts</Button>
                  </div>
                </div>
              )}
              {visibleFiles === null ? (
                <div className="flex flex-col gap-2 px-1.5" role="status" aria-label="Loading files">
                  <Skeleton className="h-7 w-full motion-reduce:animate-none" />
                  <Skeleton className="h-7 w-3/4 motion-reduce:animate-none" />
                </div>
              ) : visibleFiles.length ? (
                <FileTree
                  key={tab} files={visibleFiles} preview={onPreview} download={onDownload}
                  compact selectedPath={selectedPath} reveal={reveal} focusPath={focusPath}
                  onFocusRestored={onFocusRestored}
                  hidden={previewOnly} folderOverrides={folderOverrides} onFolderChange={onFolderChange}
                />
              ) : (
                <Empty className="p-3">
                  <EmptyHeader>
                    <EmptyDescription>{showUpload ? 'No workspace files yet.' : 'No artifacts yet.'}</EmptyDescription>
                  </EmptyHeader>
                </Empty>
              )}
            </div>
          </ScrollArea>
          <div className="shrink-0 border-t p-1.5">
            <Link
              to={`/memories?session_id=${encodeURIComponent(session.id)}`}
              className={buttonVariants({ variant: 'ghost', size: 'sm' })}
            >
              <Brain data-icon="inline-start" /> Thread memories
            </Link>
          </div>
        </div>
        </>
        )}
      </TabsPanel>
      {tabs.map((_, index) => index === selectedIndex ? null : (
        <TabsPanel key={index} index={index} selectedIndex={selectedIndex} idPrefix={tabsId}>
          {null}
        </TabsPanel>
      ))}
    </div>
  )
}
