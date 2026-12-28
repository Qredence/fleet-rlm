import { ArrowLeft, Library, MessagesSquare, Upload } from 'lucide-react'
import { useEffect, useId, useRef, useState, type DragEvent, type ReactNode } from 'react'
import { cn } from 'cn'
import { PaneHeader } from '@/components/PageHeader'
import { Button } from '@/components/ui/button'
import { Tabs, TabsItem, TabsPanel } from '@/components/ui/fluid-tabs'

const projectTabs = [
  { value: 'threads', label: 'Threads', icon: MessagesSquare },
  { value: 'context', label: 'Context', icon: Library },
] as const

/** A project thread's side panel views: its Threads list and its shared Context. */
export interface ProjectViews {
  tab: 'threads' | 'context'
  onTabChange: (tab: 'threads' | 'context') => void
  threads: ReactNode
  context: ReactNode
}

export function WorkspaceSidePanel({
  project, canUpload, wide, preview, inlinePreview, onBack, filesToggle, onUpload,
}: {
  project: ProjectViews
  canUpload: boolean
  wide: boolean
  preview?: ReactNode
  inlinePreview: boolean
  onBack: () => void
  filesToggle?: ReactNode
  onUpload: (files: File[]) => void
}) {
  const [dragging, setDragging] = useState(false)
  const picker = useRef<HTMLInputElement>(null)
  const back = useRef<HTMLButtonElement>(null)
  const content = useRef<HTMLDivElement>(null)
  const tabsId = useId()
  const selectedIndex = projectTabs.findIndex(({ value }) => value === project.tab)
  // Project views keep their own path back from a file. Only a chat message replaces the whole panel.
  const previewOnly = !wide && inlinePreview
  const showUpload = project.tab === 'context'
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
            <ArrowLeft data-icon="inline-start" /> Back to chat
          </Button>
        ) : (
          <>
            <Tabs
              idPrefix={tabsId}
              selectedIndex={selectedIndex}
              onSelect={(index) => project.onTabChange(projectTabs[index].value)}
              size="compact"
              className="workspace-fluid-tabs min-w-0"
              aria-label="Workspace views"
            >
              {projectTabs.map(({ value, label, icon }, index) => (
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
      <TabsPanel
        ref={content}
        index={selectedIndex}
        selectedIndex={selectedIndex}
        idPrefix={tabsId}
        aria-labelledby={previewOnly ? undefined : `${tabsId}-tab-${selectedIndex}`}
        aria-label={previewOnly ? 'Inline message' : undefined}
        className="relative grid min-h-0 min-w-0 flex-1 grid-cols-[minmax(0,1fr)] overflow-hidden text-sm"
      >
        <div className={cn('flex min-h-0 min-w-0 flex-col overflow-hidden', dropClass)} {...dropZone}>
          {inlinePreview ? preview : project[project.tab]}
        </div>
      </TabsPanel>
      {projectTabs.map((_, index) => index === selectedIndex ? null : (
        <TabsPanel key={index} index={index} selectedIndex={selectedIndex} idPrefix={tabsId}>
          {null}
        </TabsPanel>
      ))}
    </div>
  )
}
