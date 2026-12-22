import { lazy, useEffect, useMemo, useRef, useState, type RefObject } from 'react'
import { useLocation } from 'react-router'
import { DeferredOverlay } from '@/components/Deferred'
import { ProjectThreads } from '@/components/ProjectThreads'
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
import { DeferredSheet } from '@/components/ui/deferred-sheet'
import { ResizableHandle, ResizablePanel, ResizablePanelGroup } from '@/components/ui/resizable'
import { useChatDraft } from '@/hooks/use-chat-draft'
import { useChatModel } from '@/hooks/use-chat-model'
import { useEditorDrafts } from '@/hooks/use-editor-drafts'
import { chatMinSize, filesMinSize, useFilesPanel } from '@/hooks/use-files-panel'
import { useProjectSharing } from '@/hooks/use-project-sharing'
import { useProjectFiles } from '@/hooks/use-projects'
import { useSessionChat } from '@/hooks/use-session-chat'
import { useRunTarget, useTranscript } from '@/hooks/use-transcript'
import { useWorkspaceFiles } from '@/hooks/use-workspace-files'
import type { FleetApi, Project, ProjectFile, Session, SessionUpdate, Skill } from '@/lib/api'
import { contextRoot, type ContextPlace } from '@/lib/context-place'
import type { FleetMessage } from '@/lib/messages'
import { ChatHeader } from './ChatHeader'
import { ChatTranscript } from './ChatTranscript'
import { ComposerArea } from './ComposerArea'
import { ProjectResults } from './ProjectResults'
import { WorkspaceAttachments } from './WorkspaceAttachments'
import { WorkspaceInspector } from './WorkspaceInspector'

const SaveToProjectDialog = lazy(() => import('@/components/ProjectDialogs').then(({ SaveToProjectDialog }) => ({ default: SaveToProjectDialog })))
const paneLayout = 'flex size-full min-h-0 min-w-0 flex-col overflow-hidden'

function threadTitleMap(threads?: Session[]) {
  return new Map(threads?.map(({ id, title }) => [id, title]))
}

function lastAssistantId(messages: FleetMessage[]) {
  return messages.findLast((message) => message.role === 'assistant')?.id
}

function matchedProject(activeProject: Project | undefined, sessionProjectId?: string | null) {
  return activeProject?.id === sessionProjectId ? activeProject : undefined
}

function isProjectArchived(project?: Project) {
  return Boolean(project?.archived_at)
}

interface SessionWorkspaceProps {
  api: FleetApi
  token: string
  session: Session
  onPublished?: (id: string, revision: number) => void
  project?: Project
  /** The project's threads and the one running, for the Threads tab. */
  projectThreads?: Session[]
  /** Creates a thread in this project, from the Threads tab. Missing when the project is archived. */
  onNewThread?: () => void
  creatingThread?: boolean
  /** Whether a project thread shows Threads instead of Context. Kept by the parent, so browsing threads keeps the list. */
  threadsTab?: boolean
  onThreadsTabChange?: (open: boolean) => void
  running?: string | null
  /** A task to send once, when the thread opens from the project page. */
  launch?: Launch
  /** Called once the launch task is sent, so a later visit does not send it again. */
  onLaunched?: () => void
  skills: Skill[]
  skillsError: string
  visible: boolean
  recentStops: RefObject<Map<string, number>>
  preferFilesDock: boolean
  setPreferFilesDock: (value: boolean) => void
  onActivity: (id: string | null) => void
  onTurnAccepted: () => void
  onTurnComplete: () => void
  onFilesUploaded: () => void
  onSkillInstalled: (skill: Skill) => void
  settingsOpen: boolean
  onDeleteThread?: () => Promise<void>
  onChatSettingsChange: (changes: SessionUpdate) => Promise<Session>
}

export interface Launch {
  pins?: string[]
  uploads?: File[]
  prompt: string
  files: ProjectFile[]
}

export function SessionWorkspace({
  api, token, session, project: activeProject, projectThreads, onNewThread, creatingThread, threadsTab, onThreadsTabChange, running, launch, onLaunched, skills, skillsError, visible, recentStops, preferFilesDock, setPreferFilesDock,
  onPublished, onDeleteThread, onActivity, onTurnAccepted, onTurnComplete, onFilesUploaded, onSkillInstalled, settingsOpen, onChatSettingsChange,
}: SessionWorkspaceProps) {
  const project = matchedProject(activeProject, session.project_id)
  const projectId = project?.id
  const archived = isProjectArchived(project)
  const linkedRun = new URLSearchParams(useLocation().search).get('run')
  const composer = useRef<HTMLTextAreaElement>(null)
  const launched = useRef(!launch)
  const [contextPlace, setContextPlace] = useState<ContextPlace>(contextRoot)
  const [completedTurns, setCompletedTurns] = useState(0)
  const [pendingNav, setPendingNav] = useState<(() => void) | null>(null)
  const editorDrafts = useEditorDrafts()

  const transcript = useTranscript(api, session.id)
  const draft = useChatDraft({ launch, visible })
  const panel = useFilesPanel({
    visible, preferDock: preferFilesDock, setPreferDock: setPreferFilesDock,
    listsThreads: Boolean(session.project_id && threadsTab), composer,
  })
  const files = useWorkspaceFiles(api, session.id, onFilesUploaded)
  const projectFiles = useProjectFiles(api, session.project_id, onPublished)
  const sharing = useProjectSharing({ api, session, projectId, files, projectFiles, onPublished })
  const chat = useSessionChat({
    id: session.id, token, initialMessages: transcript.initialMessages, recentStops,
    onAccepted: onTurnAccepted,
    onComplete: () => {
      setCompletedTurns((count) => count + 1)
      files.refresh()
      projectFiles.refresh()
      onTurnComplete()
    },
  })
  const model = useChatModel({
    api, session, visible, settingsOpen, isBusy: chat.isBusy, onChange: onChatSettingsChange,
  })
  const { active, stream } = chat
  const messages = transcript.withOlder(chat.messages)
  const latestRunId = lastAssistantId(messages)
  const threadTitles = useMemo(() => threadTitleMap(projectThreads), [projectThreads])
  useRunTarget({ runId: linkedRun, messages, visible, transcript })

  useEffect(() => {
    if (!active) return
    onActivity(session.id)
    return () => onActivity(null)
  }, [active, onActivity, session.id])

  async function submit(text: string, pins = draft.pinned) {
    if (!text || active || sharing.sharing || model.resolving || model.isSaving() || files.isUploading() || files.hasFailed) return
    const fileIds = [...draft.choice.keys()]
    await chat.send(text, pins, () => {
      draft.accepted(text, pins, fileIds)
      files.clearCompleted()
    }, fileIds)
  }

  // Send the task from the project page once the thread can accept it. A refusal leaves it in the composer.
  useEffect(() => {
    if (launched.current || !launch || transcript.initialMessages === null || model.resolving || active) return
    launched.current = true
    onLaunched?.()
    const text = launch.prompt.trim()
    if (!launch.uploads?.length) void submit(text)
    else void files.add(launch.uploads, true).then(async (entries) => {
      const shared = await sharing.publishUploads(entries)
      if (shared && entries.length === launch.uploads?.length) await submit(text)
    })
  })

  // The observer stays mounted while the workspace is hidden, so a run continues.
  const observer = stream && <stream.Observer chat={stream.chat} onChange={chat.setSnapshot} />
  if (!visible) return <>{observer}</>

  const busy = active || files.uploading || sharing.sharing
  function upload(batch: File[]) {
    if (!busy && !chat.isBusy()) void files.add(batch, Boolean(projectId)).then(sharing.publishUploads)
  }
  function retryUpload(id: number) {
    if (!busy && !chat.isBusy()) void files.retry(id).then(sharing.publishUploads)
  }
  function shareUpload(id: number) {
    const entry = files.attachments.find((item) => item.id === id)
    if (entry) sharing.reviewUpload(entry)
  }
  const attachments = (
    <WorkspaceAttachments
      attachments={files.attachments} canUpload={!busy} onRetry={retryUpload} onDismiss={files.dismiss}
      onShare={projectId ? shareUpload : undefined}
    />
  )
  const activeEditKey = panel.selection.projectFile
    ? `project:${panel.selection.projectFile.id}`
    : panel.selection.path
      ? `thread:${panel.selection.path}`
      : null
  function guardNavigation(action: () => void) {
    if (editorDrafts.isDirty(activeEditKey) || editorDrafts.isSaving(activeEditKey)) {
      setPendingNav(() => action)
    } else {
      action()
    }
  }
  const inspector = (
    <WorkspaceInspector
      api={api} session={session} project={project} panel={panel} files={files} projectFiles={projectFiles} threadTitles={threadTitles}
      messages={messages} draft={draft} place={contextPlace} onPlaceChange={setContextPlace}
      tab={threadsTab ? 'threads' : 'context'} onTabChange={(tab) => onThreadsTabChange?.(tab === 'threads')}
      threads={<ProjectThreads sessions={projectThreads ?? []} running={running ?? null} disabled={creatingThread} onNewThread={onNewThread} />}
      attachments={attachments} canUpload={!busy} onUpload={upload} onReview={sharing.review} onSkillInstalled={onSkillInstalled}
      editorDrafts={editorDrafts}
      guardNavigation={guardNavigation}
      onReplaceProjectChoice={(previous, next) => {
        if (draft.choice.has(previous.id)) {
          draft.toggleFile(previous)
          draft.toggleFile(next)
        }
      }}
    />
  )

  return (
    <>
      {observer}
      <span ref={panel.rem} aria-hidden="true" className="invisible absolute h-px w-[1rem]" />
      <ResizablePanelGroup elementRef={panel.shell} orientation="horizontal" className="min-h-0 min-w-0 flex-1">
        <ResizablePanel id="chat" minSize={panel.docked ? chatMinSize : undefined}>
          <section className={paneLayout} aria-label="Chat">
            <ChatHeader
              session={session} project={project} panel={panel} busy={busy}
              onRename={(title) => onChatSettingsChange({ title })} onDelete={onDeleteThread}
            />
            <ChatTranscript
              transcript={transcript} messages={messages} status={chat.status} linkedRun={linkedRun} hasSkills={skills.length > 0}
              context={{
                api, session, projectId, download: files.download, review: sharing.review,
                openInline: (inline, trigger) => guardNavigation(() => panel.openInline(inline, trigger)),
                openFile(path) {
                  guardNavigation(() => {
                    panel.openFromChat(path)
                    onThreadsTabChange?.(false)
                  })
                },
              }}
            />
            <ProjectResults
              key={session.id} visible={visible} active={active} api={api} projectId={projectId} sessionId={session.id}
              latestRunId={latestRunId} afterTurn={completedTurns > 0} archived={archived}
              refresh={projectFiles.refresh} onPublished={onPublished} composerRef={composer}
            />
            <ComposerArea
              api={api} session={session} inProject={Boolean(projectId)} chat={chat} model={model} draft={draft} files={files}
              sharing={sharing} messages={messages} loaded={transcript.initialMessages !== null} skills={skills} skillsError={skillsError}
              attachments={attachments} inputRef={composer} onUpload={busy ? undefined : upload} onSubmit={submit}
            />
          </section>
        </ResizablePanel>
        {panel.docked && (
          <>
            <ResizableHandle withHandle aria-label="Resize Files panel" />
            <ResizablePanel id="files" defaultSize="48%" minSize={filesMinSize} maxSize="64%" snapSizes={[filesMinSize, "48%", "64%"]}>
              <aside ref={panel.dock} aria-label="Workspace files" className={paneLayout}>
                {inspector}
              </aside>
            </ResizablePanel>
          </>
        )}
      </ResizablePanelGroup>
      <DeferredSheet
        open={panel.drawerOpen} onOpenChange={(open) => { if (!open) guardNavigation(panel.closeDrawer) }} title="Workspace"
        headerClassName="sr-only"
        content={{
          ref: panel.drawer, side: 'right', initialFocus: panel.drawerInitialFocus, finalFocus: panel.drawerFinalFocus,
          className: 'w-[min(100%,32rem)] gap-0 data-[side=right]:w-[min(100%,32rem)] data-[side=right]:sm:max-w-none [&>[data-slot=sheet-close]]:top-2',
        }}
      >
        {panel.drawerOpen && inspector}
      </DeferredSheet>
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
                const action = pendingNav
                setPendingNav(null)
                if (activeEditKey) editorDrafts.clearKey(activeEditKey)
                action?.()
              }}
            >
              Discard
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
      {projectId && (
        <DeferredOverlay open={Boolean(sharing.draft)}>
          <SaveToProjectDialog
            api={api} projectId={projectId} draft={sharing.draft} heads={projectFiles.page?.files ?? []}
            onRefresh={projectFiles.reload} finalFocus={sharing.reviewTrigger}
            onClose={sharing.closeReview} onSaved={sharing.onSaved}
          />
        </DeferredOverlay>
      )}
    </>
  )
}
