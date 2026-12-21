import { FolderUp } from 'lucide-react'
import { lazy, type ReactNode } from 'react'
import { Deferred } from '@/components/Deferred'
import { IconButton } from '@/components/IconButton'
import { ProjectContext } from '@/components/ProjectContext'
import { Alert, AlertDescription } from '@/components/ui/alert'
import { Skeleton } from '@/components/ui/skeleton'
import type { ChatDraft } from '@/hooks/use-chat-draft'
import type { FilesPanel } from '@/hooks/use-files-panel'
import type { useProjectFiles } from '@/hooks/use-projects'
import type { WorkspaceFiles } from '@/hooks/use-workspace-files'
import type { FleetApi, Project, Session, Skill } from '@/lib/api'
import type { ContextPlace } from '@/lib/context-place'
import { formatFileSize } from '@/lib/file-tree'
import type { FleetMessage } from '@/lib/messages'
import { answerTurn, fileDraft, isRegistered, type SaveDraft } from '@/lib/save-draft'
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
}

/** The Files panel content: workspace files, or a project's Threads and Context. */
export function WorkspaceInspector(props: WorkspaceInspectorProps) {
  const { session, project, panel, files, messages, attachments, canUpload, onUpload } = props
  const { docked, selection } = panel
  const { inline } = selection
  const inlinePart = inline && messages.find(({ id }) => id === inline.messageId)?.parts[inline.partIndex]
  const filePreview = selection.path ? <ThreadFilePreview {...props} path={selection.path} /> : undefined
  return (
    <WorkspaceSidePanel
      session={session} files={files.files} error={files.error} canUpload={canUpload}
      attachments={docked ? undefined : attachments}
      wide={docked} tab={selection.tab} selectedPath={selection.path}
      reveal={selection.reveal} focusPath={selection.focus} onFocusRestored={panel.onFocusRestored}
      folderOverrides={panel.folders}
      project={project && projectViews(props, project, filePreview)}
      onFolderChange={panel.setFolder}
      onTabChange={panel.showTab}
      onBack={panel.closePreview}
      filesToggle={docked ? <FilesPanelToggle panel={panel} /> : undefined}
      onUpload={onUpload} onPreview={panel.openFile} onDownload={files.download}
      inlinePreview={inlinePart?.type === 'text'}
      preview={inline && inlinePart?.type === 'text' ? (
        <InlineMessagePreview key={`${inline.messageId}:${inline.partIndex}`} text={inlinePart.text}
          onClose={docked ? panel.closePreview : undefined} />
      ) : filePreview}
    />
  )
}

function projectViews(
  { api, session, panel, files, projectFiles, threadTitles, draft, place, onPlaceChange, tab, onTabChange, threads, attachments }: WorkspaceInspectorProps,
  project: Project, filePreview: ReactNode,
): ProjectViews {
  const { docked, selection } = panel
  return {
    tab, threads,
    onTabChange(next) {
      if (selection.inline) panel.close()
      onTabChange(next)
    },
    context: (
      <ProjectContext
        api={api} project={project} files={projectFiles} threadTitles={threadTitles} place={place} onPlaceChange={onPlaceChange}
        file={selection.projectFile} onOpenFile={panel.openProjectFile} onCloseFile={panel.close}
        selected={draft.choice} onToggle={draft.toggleFile}
        onRecompute={(file) => {
          draft.setPrompt(`Recompute ${file.path} from the current project sources and cite the revisions you used.`)
          panel.leaveToComposer()
        }}
        thread={{
          id: session.id, files: files.files, failed: Boolean(files.error),
          open: selection.path ? { path: selection.path, preview: filePreview } : undefined,
          onOpen: panel.openFile, onDownload: files.download,
        }}
      >
        {!docked && attachments}
        {files.error && <Alert variant="destructive"><AlertDescription>{files.error}</AlertDescription></Alert>}
      </ProjectContext>
    ),
  }
}

function ThreadFilePreview({ api, session, project, panel, files, messages, onReview, onSkillInstalled, path }: WorkspaceInspectorProps & { path: string }) {
  // A just-published chat artifact already has its digest before the Files panel refreshes.
  const publishedTree = messages.at(-1)?.parts.findLast((part) => part.type === 'data-file-tree')
  const file = [files.files, publishedTree?.data.files].flatMap((list) => list ?? []).find((entry) => entry.path === path)
  const version = file?.sha256 ?? file?.revision ?? ''
  const heading = file ? `Thread file · ${formatFileSize(file.size_bytes)}` : 'Thread file'
  return (
    <Deferred fallback={<Skeleton role="status" aria-label="Loading preview" className="m-3 h-32 motion-reduce:animate-none" />}>
      <FilePreview
        key={`${path}:${version}`} api={api} projectId={project?.id} sessionId={session.id} path={path}
        heading={project && heading}
        onClose={panel.docked && !project ? panel.closePreview : undefined}
        onDownload={() => api.downloadFile(session.id, path)}
        onSkillInstalled={onSkillInstalled}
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
