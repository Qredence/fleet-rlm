import { FolderUp } from 'lucide-react'
import { lazy, type ReactNode } from 'react'
import { Deferred } from '@/components/Deferred'
import { IconButton } from '@/components/IconButton'
import { ProjectContext } from '@/components/ProjectContext'
import { Alert, AlertDescription } from '@/components/ui/alert'
import { Skeleton } from '@/components/ui/skeleton'
import type { ChatDraft } from '@/hooks/use-chat-draft'
import type { EditorDraftStore } from '@/hooks/use-editor-drafts'
import type { FilesPanel } from '@/hooks/use-files-panel'
import type { useProjectFiles } from '@/hooks/use-projects'
import type { WorkspaceFiles } from '@/hooks/use-workspace-files'
import type { FleetApi, Project, ProjectFile, Session, Skill } from '@/lib/api'
import type { ContextPlace } from '@/lib/context-place'
import { formatFileSize } from '@/lib/file-tree'
import type { FleetMessage } from '@/lib/messages'
import { answerTurn, fileDraft, isRegistered, type SaveDraft } from '@/lib/save-draft'
import { isInlineDocument } from '@/lib/workspace-browser'
import { FilesPanelToggle } from './FilesPanelToggle'
import { InlineMessagePreview } from './InlineMessagePreview'
import { WorkspaceSidePanel, type ProjectViews } from './WorkspaceSidePanel'

const FilePreview = lazy(() => import('./FilePreview').then(({ FilePreview }) => ({ default: FilePreview })))

interface WorkspaceInspectorProps {
  api: FleetApi
  session: Session
  /** The thread's own project. Missing outside a project. */
  project?: Project
  panel: FilesPanel
  files: WorkspaceFiles
  projectFiles: ReturnType<typeof useProjectFiles>
  threadTitles?: ReadonlyMap<string, string>
  messages: FleetMessage[]
  draft: ChatDraft
  /** Kept by the parent, because this content remounts when the panel moves between the dock and the drawer. */
  place: ContextPlace
  onPlaceChange: (place: ContextPlace) => void
  tab: ProjectViews['tab']
  onTabChange: ProjectViews['onTabChange']
  threads: ReactNode
  attachments: ReactNode
  canUpload: boolean
  onUpload: (files: File[]) => void
  onReview: (draft: SaveDraft, trigger: HTMLElement) => void
  onSkillInstalled: (skill: Skill) => void
  editorDrafts: EditorDraftStore
  guardNavigation: (action: () => void) => void
  onReplaceProjectChoice: (previous: ProjectFile, next: ProjectFile) => void
}

/** The Files panel content: workspace files, or a project's Threads and Context. */
export function WorkspaceInspector(props: WorkspaceInspectorProps) {
  const { session, project, panel, files, messages, attachments, canUpload, onUpload, editorDrafts, guardNavigation } = props
  const { docked, selection } = panel
  const { inline } = selection
  const inlinePart = inline && messages.find(({ id }) => id === inline.messageId)?.parts[inline.partIndex]
  const filePreview = selection.path ? <ThreadFilePreview {...props} path={selection.path} /> : undefined
  const editingThreadFile = Boolean(selection.path && editorDrafts.isEditing(`thread:${selection.path}`))
  return (
    <WorkspaceSidePanel
      session={session} files={files.files} error={files.error} canUpload={canUpload}
      attachments={docked ? undefined : attachments}
      wide={docked} tab={selection.tab} selectedPath={selection.path}
      reveal={selection.reveal} focusPath={selection.focus} onFocusRestored={panel.onFocusRestored}
      folderOverrides={panel.folders}
      project={project && projectViews(props, project, filePreview)}
      onFolderChange={panel.setFolder}
      onTabChange={(next) => guardNavigation(() => panel.showTab(next))}
      onBack={() => guardNavigation(panel.closePreview)}
      filesToggle={docked ? <FilesPanelToggle panel={panel} /> : undefined}
      onUpload={onUpload}
      onPreview={(path) => guardNavigation(() => panel.openFile(path))}
      onDownload={files.download}
      inlinePreview={inlinePart?.type === 'text'}
      editingPreview={editingThreadFile}
      preview={inline && inlinePart?.type === 'text' ? (
        <InlineMessagePreview key={`${inline.messageId}:${inline.partIndex}`} text={inlinePart.text}
          onClose={docked ? panel.closePreview : undefined} />
      ) : filePreview}
    />
  )
}

function projectViews(
  { api, session, panel, files, projectFiles, threadTitles, draft, place, onPlaceChange, tab, onTabChange, threads, attachments, editorDrafts, guardNavigation, onReplaceProjectChoice }: WorkspaceInspectorProps,
  project: Project, filePreview: ReactNode,
): ProjectViews {
  const { docked, selection } = panel
  return {
    tab, threads,
    onTabChange(next) {
      guardNavigation(() => {
        if (selection.inline) panel.close()
        onTabChange(next)
      })
    },
    context: (
      <ProjectContext
        api={api} project={project} files={projectFiles} threadTitles={threadTitles} place={place} onPlaceChange={onPlaceChange}
        file={selection.projectFile}
        onOpenFile={(next) => guardNavigation(() => panel.openProjectFile(next))}
        onCloseFile={() => guardNavigation(panel.close)}
        selected={draft.choice} onToggle={draft.toggleFile}
        editorDrafts={editorDrafts}
        guardNavigation={guardNavigation}
        onProjectFileSaved={(previous, next) => {
          onReplaceProjectChoice(previous, next)
          projectFiles.refresh()
          panel.openProjectFile(next)
        }}
        onRecompute={(file) => guardNavigation(() => {
          draft.setPrompt(`Recompute ${file.path} from the current project sources and cite the revisions you used.`)
          panel.leaveToComposer()
        })}
        thread={{
          id: session.id, files: files.files, failed: Boolean(files.error),
          open: selection.path ? { path: selection.path, preview: filePreview } : undefined,
          onOpen: (path) => guardNavigation(() => panel.openFile(path)),
          onDownload: files.download,
        }}
      >
        {!docked && attachments}
        {files.error && <Alert variant="destructive"><AlertDescription>{files.error}</AlertDescription></Alert>}
      </ProjectContext>
    ),
  }
}

function resolveThreadFile(files: WorkspaceFiles, messages: FleetMessage[], path: string) {
  // A just-published chat artifact already has its digest before the Files panel refreshes.
  const publishedTree = messages.at(-1)?.parts.findLast((part) => part.type === 'data-file-tree')
  return [files.files, publishedTree?.data.files].flatMap((list) => list ?? []).find((entry) => entry.path === path)
}

function isThreadFileEditable(file: ReturnType<typeof resolveThreadFile>, path: string, canUpload: boolean, archived: boolean) {
  return Boolean(canUpload && !archived && file && file.kind !== 'workspace' && file.sha256 && !isInlineDocument(path))
}

function threadEditReason(archived: boolean, canUpload: boolean, kind?: string): string | undefined {
  if (archived) return 'Archived project files are read-only.'
  if (!canUpload) return 'Wait for the current turn or upload to finish before editing.'
  if (kind === 'workspace') return 'Sandbox scratch files cannot be saved back.'
  return undefined
}

function ThreadFilePreview({ api, session, project, panel, files, messages, canUpload, onReview, onSkillInstalled, editorDrafts, guardNavigation, path }: WorkspaceInspectorProps & { path: string }) {
  const file = resolveThreadFile(files, messages, path)
  const version = file?.sha256 ?? file?.revision ?? ''
  const heading = file ? `Thread file · ${formatFileSize(file.size_bytes)}` : 'Thread file'
  const editKey = `thread:${path}`
  const isEditing = editorDrafts.isEditing(editKey)
  const pinnedSha256 = editorDrafts.getExpectedSha256(editKey)
  const archived = Boolean(project?.archived_at)
  const editable = isThreadFileEditable(file, path, canUpload, archived)
  const editDisabledReason = threadEditReason(archived, canUpload, file?.kind)
  const onClose = panel.docked && !project ? () => guardNavigation(panel.closePreview) : undefined
  const canSaveSha = pinnedSha256 ?? file?.sha256
  const onSaveEdit = canSaveSha ? async (blob: Blob, expectedSha?: string) => {
    const shaToSend = expectedSha ?? pinnedSha256 ?? file?.sha256
    if (!shaToSend) return
    const saved = await api.saveFile(session.id, path, blob, shaToSend)
    editorDrafts.clearKey(editKey)
    files.replace(saved)
    files.refresh()
  } : undefined
  return (
    <Deferred fallback={<Skeleton role="status" aria-label="Loading preview" className="m-3 h-32 motion-reduce:animate-none" />}>
      <FilePreview
        key={`${path}:${isEditing ? 'editing' : version}`} api={api} projectId={project?.id} sessionId={session.id} path={path}
        heading={project && heading}
        onClose={onClose}
        onDownload={() => api.downloadFile(session.id, path)}
        onSkillInstalled={onSkillInstalled}
        canEdit={editable}
        editDisabledReason={editDisabledReason}
        expectedSha256={file?.sha256}
        pinnedSha256={pinnedSha256}
        editing={isEditing}
        onEditingChange={(editing, sha) => editorDrafts.setEditing(editKey, editing, sha)}
        onSavingChange={(saving) => editorDrafts.setSaving(editKey, saving)}
        draft={editorDrafts.getDraft(editKey)}
        onDraftChange={(next) => editorDrafts.setDraft(editKey, next)}
        onSaveEdit={onSaveEdit}
        actions={project && isRegistered(file) && (
          <IconButton label={`Save ${path} to project`} tooltip="Save to project"
            onClick={(event) => onReview(fileDraft(api, session, file, answerTurn(messages, file.origin_run_id)), event.currentTarget)}>
            <FolderUp />
          </IconButton>
        )}
      />
    </Deferred>
  )
}
