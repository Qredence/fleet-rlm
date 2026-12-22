import { Archive, ArrowLeft, Brain, FolderOpen, HardDrive, Library, MessagesSquare, Upload } from 'lucide-react'
import { useEffect, useId, useRef, useState, type DragEvent, type ReactNode } from 'react'
import { Link } from 'react-router'
import { cn } from 'cn'
import { PaneHeader } from '@/components/PageHeader'
import { Alert, AlertDescription } from '@/components/ui/alert'
import { Button, buttonVariants } from '@/components/ui/button'
import { Empty, EmptyDescription, EmptyHeader, EmptyMedia } from '@/components/ui/empty'
import { ScrollArea } from '@/components/ui/scroll-area'
import { Skeleton } from '@/components/ui/skeleton'
import { Tabs, TabsItem, TabsPanel } from '@/components/ui/fluid-tabs'
import type { Session } from '@/lib/api'
import type { WorkspaceFileEntry } from '@/lib/messages'
import { filesInWorkspaceTab, type WorkspaceTab } from '@/lib/workspace-browser'
import { FileTree } from './FileTree'

const workspaceTabs = [
  { value: 'workspace', label: 'Workspace', icon: FolderOpen },
  { value: 'artifacts', label: 'Artifacts', icon: Archive },
] as const

const projectTabs = [
  { value: 'threads', label: 'Threads', icon: MessagesSquare },
  { value: 'context', label: 'Context', icon: Library },
] as const

/** A project thread swaps the workspace views for the project's own two. */
export interface ProjectViews {
  tab: 'threads' | 'context'
  onTabChange: (tab: 'threads' | 'context') => void
  threads: ReactNode
  context: ReactNode
}

export function WorkspaceSidePanel({
  session, files, error, canUpload, attachments, wide, tab, selectedPath, reveal, focusPath, onFocusRestored,
  folderOverrides, preview, inlinePreview, editingPreview = false, onTabChange, onBack, filesToggle, onUpload, onDownload, onPreview, onFolderChange,
  project,
}: {
  session: Session
  project?: ProjectViews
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
  editingPreview?: boolean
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
  const tabs = project ? projectTabs : workspaceTabs
  const selectedIndex = tabs.findIndex(({ value }) => value === (project?.tab ?? tab))
  // Project views keep their own path back from a file. Only a chat message replaces the whole panel there.
  const previewOnly = !wide && (inlinePreview || (!project && Boolean(selectedPath)))
  const showUpload = project ? project.tab === 'context' : tab === 'workspace'
  const visibleFiles = files && filesInWorkspaceTab(files, tab)
  const dropZone = {
    onDragOver: (event: DragEvent) => {
      if (!showUpload || !event.dataTransfer.types.includes('Files')) return
      event.preventDefault()
      event.dataTransfer.dropEffect = canUpload ? 'copy' : 'none'
      setDragging(canUpload)
    },
    onDragLeave: (event: DragEvent) => {
      if (!event.currentTarget.contains(event.relatedTarget as Node | null)) setDragging(false)
    },
    onDrop: (event: DragEvent) => {
      if (!showUpload || !event.dataTransfer.types.includes('Files')) return
      event.preventDefault()
      setDragging(false)
      if (canUpload) onUpload(Array.from(event.dataTransfer.files))
    },
  }
  const dropClass = dragging && showUpload && 'ring-1 ring-inset ring-ring'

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
              onSelect={(index) => project ? project.onTabChange(projectTabs[index].value) : onTabChange(workspaceTabs[index].value)}
              size="compact"
              className="workspace-fluid-tabs min-w-0"
              aria-label="Workspace views"
            >
              {tabs.map(({ value, label, icon }, index) => (
                <TabsItem key={value} index={index} label={label} icon={icon} data-files-focus={`tab:${value}`} />
              ))}
            </Tabs>
            <div className="ml-auto flex shrink-0 items-center gap-1">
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
          wide && !project && !editingPreview ? 'grid-cols-[minmax(0,1fr)_clamp(11rem,32%,16rem)]' : 'grid-cols-[minmax(0,1fr)]',
        )}
      >
        {project ? (
          <div className={cn('flex min-h-0 min-w-0 flex-col overflow-hidden', dropClass)} {...dropZone}>
            {inlinePreview ? preview : project[project.tab]}
          </div>
        ) : (
        <>
        {(wide || previewOnly) && (
          <div className={cn('flex min-h-0 min-w-0 flex-col overflow-hidden', wide && !editingPreview && 'border-r')}>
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
            (previewOnly || (wide && editingPreview)) && 'invisible pointer-events-none absolute inset-0',
            dropClass,
          )}
          {...dropZone}
        >
          <div className="flex shrink-0 items-center gap-2 px-2.5 py-2">
            <div className="flex min-w-0 flex-1 items-center gap-1.5 rounded-md bg-muted px-2 py-1 text-xs text-muted-foreground">
              <HardDrive className="size-3.5 shrink-0" aria-hidden="true" />
              <span className="truncate font-mono">{tab === 'artifacts' ? '/workspace/artifacts' : '/workspace'}</span>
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
