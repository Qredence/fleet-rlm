import { Check, Download, History, Plus } from 'lucide-react'
import { lazy, useEffect, useState } from 'react'
import { Deferred } from '@/components/Deferred'
import type { EditorDraft } from '@/components/agent/editor/types'
import { PanelError, PanelLoading } from '@/components/PanelStatus'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Skeleton } from '@/components/ui/skeleton'
import { saveEditedProjectFile } from '@/hooks/use-projects'
import { errorMessage, type FleetApi, type ProjectFile } from '@/lib/api'
import { fileName } from '@/lib/context-place'
import { formatFileSize } from '@/lib/file-tree'
import { typeClass } from '@/lib/type-scale'
import { cn } from '@/lib/utils'

const FilePreview = lazy(() => import('@/components/agent/FilePreview').then((module) => ({ default: module.FilePreview })))

/** Files chosen for the next message, and how to change that choice. */
export interface FileChoice {
  selected: ReadonlyMap<string, ProjectFile>
  onToggle: (file: ProjectFile) => void
}

/** Adds a file version to the next message. Both glyphs share one cell, so the button never resizes. */
export function ChooseFile({ file, selected, onToggle, className }: FileChoice & { file: ProjectFile; className?: string }) {
  const chosen = selected.has(file.id)
  const glyph = 'col-start-1 row-start-1 transition-[opacity,scale] duration-80 motion-reduce:transition-none'
  return (
    <Button
      variant={chosen ? 'secondary' : 'ghost'} size="icon-sm" aria-pressed={chosen}
      className={cn('pointer-coarse:size-11 aria-pressed:opacity-100', className)}
      aria-label={`${chosen ? 'Remove' : 'Use'} ${file.path} ${chosen ? 'from' : 'in'} the next message`}
      title={chosen ? 'Selected for the next message' : 'Use in the next message'}
      onClick={() => onToggle(file)}
    >
      <span className="grid place-items-center">
        <Plus className={cn(glyph, chosen && 'scale-60 opacity-0')} />
        <Check className={cn(glyph, !chosen && 'scale-60 opacity-0')} />
      </span>
    </Button>
  )
}

function Versions({ file, history, selected, onToggle, onDownload }: FileChoice & {
  file: ProjectFile
  history: (path: string, signal: AbortSignal) => Promise<ProjectFile[]>
  onDownload: (file: ProjectFile) => void
}) {
  const [versions, setVersions] = useState<ProjectFile[] | null>(null)
  const [error, setError] = useState('')
  useEffect(() => {
    const request = new AbortController()
    void history(file.path, request.signal).then((items) => {
      if (!request.signal.aborted) setVersions(items)
    }).catch((failure) => {
      if (!request.signal.aborted) setError(errorMessage(failure))
    })
    return () => request.abort()
  }, [file.path, history])
  if (error) return <PanelError>{error}</PanelError>
  if (!versions) return <Skeleton role="status" aria-label="Loading versions" className="m-3 h-6 bg-hover motion-reduce:animate-none" />
  return (
    <ul aria-label={`Versions of ${file.path}`} className="max-h-48 shrink-0 divide-y overflow-y-auto border-b px-3">
      {versions.map((version) => {
        const chosen = selected.has(version.id)
        return (
          <li key={version.id} className="flex items-center gap-1 py-1.5">
            <span className={cn(typeClass('caption'), 'min-w-0 flex-1 text-muted-foreground')}>
              <span className="text-foreground">Revision {version.revision}</span> · {formatFileSize(version.size_bytes)} · {new Date(version.created_at).toLocaleString()}
            </span>
            <Button
              variant={chosen ? 'secondary' : 'ghost'} size="xs" aria-pressed={chosen} className="pointer-coarse:h-11"
              aria-label={`${chosen ? 'Remove' : 'Use'} revision ${version.revision} of ${version.path} ${chosen ? 'from' : 'in'} the next message`}
              onClick={() => onToggle(version)}
            >
              {chosen ? 'Selected' : 'Use'}
            </Button>
            <Button
              variant="ghost" size="icon-xs" className="pointer-coarse:size-11"
              aria-label={`Download revision ${version.revision} of ${version.path}`} title="Download"
              onClick={() => onDownload(version)}
            >
              <Download />
            </Button>
          </li>
        )
      })}
    </ul>
  )
}

/** One saved project file: its contents, its versions and what to do with it. */
export function ProjectFileView({
  api,
  projectId,
  file,
  newer,
  onOpenNewer,
  history,
  showVersions,
  onShowVersions,
  onDownload,
  onRecompute,
  archived = false,
  editing,
  onEditingChange,
  onSavingChange,
  draft,
  onDraftChange,
  onSaved,
  ...choice
}: FileChoice & {
  api: FleetApi
  projectId: string
  file: ProjectFile
  /** The latest revision, when it replaced the open one. */
  newer?: ProjectFile
  onOpenNewer: (file: ProjectFile) => void
  history: (path: string, signal: AbortSignal) => Promise<ProjectFile[]>
  showVersions: boolean
  onShowVersions: (show: boolean) => void
  onDownload: (file: ProjectFile) => void
  onRecompute: (file: ProjectFile) => void
  archived?: boolean
  editing?: boolean
  onEditingChange?: (editing: boolean, expectedSha256?: string) => void
  onSavingChange?: (saving: boolean) => void
  draft?: EditorDraft
  onDraftChange?: (draft: EditorDraft | undefined) => void
  onSaved?: (previous: ProjectFile, saved: ProjectFile) => void
}) {
  const canEdit = Boolean(onSaved && !archived && !newer)
  const editDisabledReason = archived
    ? 'Archived project files are read-only.'
    : newer
      ? 'Open the latest revision before editing.'
      : undefined
  return (
    <Deferred fallback={<PanelLoading label="Loading preview" />}>
      <FilePreview
        key={file.id} api={api} path={file.path}
        load={(signal) => api.getProjectFile(projectId, file.id, signal)}
        onDownload={() => api.downloadProjectFile(projectId, file)}
        heading={`Revision ${file.revision} · ${formatFileSize(file.size_bytes)}`}
        isProjectFile
        canEdit={canEdit}
        editDisabledReason={editDisabledReason}
        editing={editing}
        onEditingChange={onEditingChange}
        onSavingChange={onSavingChange}
        draft={draft}
        onDraftChange={onDraftChange}
        onSaveEdit={onSaved ? async (blob) => {
          const saved = await saveEditedProjectFile(api, projectId, file.id, blob, fileName(file.path))
          onSaved(file, saved)
        } : undefined}
        actions={(
          <>
            <Button
              variant={showVersions ? 'secondary' : 'ghost'} size="icon-sm" className="pointer-coarse:size-11" aria-expanded={showVersions}
              aria-label={`Show versions of ${file.path}`} title="Versions" onClick={() => onShowVersions(!showVersions)}
            >
              <History />
            </Button>
            <ChooseFile file={file} {...choice} />
          </>
        )}
        notice={(
          <>
            {newer && (
              <div role="status" className="flex shrink-0 flex-wrap items-center gap-2 border-b px-3 py-2">
                <Badge variant="secondary">Revision {newer.revision} is available</Badge>
                <Button variant="outline" size="xs" className="pointer-coarse:h-11" onClick={() => onOpenNewer(newer)}>Show latest</Button>
              </div>
            )}
            {file.freshness === 'stale' && (
              <div className="flex shrink-0 flex-wrap items-center gap-2 border-b px-3 py-2">
                <Badge variant="destructive">Source changed since this result</Badge>
                <Button variant="outline" size="xs" className="pointer-coarse:h-11" onClick={() => onRecompute(file)}>Recompute</Button>
              </div>
            )}
            {showVersions && <Versions file={file} history={history} onDownload={onDownload} {...choice} />}
          </>
        )}
      />
    </Deferred>
  )
}
