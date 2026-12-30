import { lazy, useEffect, useMemo, useRef, useState, type ReactNode, type RefObject } from 'react'
import { useLocation } from 'react-router'
import { ConfirmNavigationDialog } from '@/components/ConfirmNavigationDialog'
import { DeferredOverlay } from '@/components/Deferred'
import { ProjectThreads } from '@/components/ProjectThreads'
import { DeferredSheet } from '@/components/ui/deferred-sheet'
import { ResizableHandle, ResizablePanel, ResizablePanelGroup } from '@/components/ui/resizable'
import { useChatDraft } from '@/hooks/use-chat-draft'
import { useChatModel } from '@/hooks/use-chat-model'
import { useEditorDrafts } from '@/hooks/use-editor-drafts'
import { chatMinSize, filesMinSize, useFilesPanel } from '@/hooks/use-files-panel'
import { useNavigationGuard } from '@/hooks/use-navigation-guard'
import { useProjectSharing } from '@/hooks/use-project-sharing'
import { useProjectFiles } from '@/hooks/use-projects'
import { useSessionChat } from '@/hooks/use-session-chat'
import { useRunTarget, useTranscript } from '@/hooks/use-transcript'
import { useWorkspaceFiles } from '@/hooks/use-workspace-files'
import type { FleetApi, Project, ProjectFile, Session, SessionUpdate, Skill } from '@/lib/api'
import type { AuthFetch } from '@/lib/auth'
import { pinnedSkills } from '@/lib/composer-text'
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

function threadTitleMap(threads: Session[]) {
  return new Map(threads.map(({ id, title }) => [id, title]))
}

function lastAssistantId(messages: FleetMessage[]) {
  return messages.findLast((message) => message.role === 'assistant')?.id
}

function selectionEditKey(selection: { projectFile?: ProjectFile; path?: string }) {
  if (selection.projectFile) return `project:${selection.projectFile.id}`
  return selection.path ? `thread:${selection.path}` : null
}

interface SessionWorkspaceProps {
  /** What the user has to set up before a message can be sent. */
  setup?: ReactNode
  api: FleetApi
  authFetch: AuthFetch
  canInstallGlobal?: boolean
  session: Session
  onPublished?: (id: string, revision: number) => void
  project: Project
  /** The project's threads and the one running, for the Threads tab. */
  projectThreads: Session[]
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
  onTurnStopped?: () => void
  onTurnInactive?: () => void
  onFilesUploaded: () => void
  onSkillInstalled: (skill: Skill) => void
  settingsOpen: boolean
  onDeleteThread: () => Promise<void>
  onChatSettingsChange: (changes: SessionUpdate) => Promise<Session>
}

export interface Launch {
  uploads?: File[]
  prompt: string
  files: ProjectFile[]
  threads?: Session[]
}

export function SessionWorkspace({
  setup, api, authFetch, canInstallGlobal = false, session, project, projectThreads, onNewThread, creatingThread, threadsTab, onThreadsTabChange, running, launch, onLaunched, skills, skillsError, visible, recentStops, preferFilesDock, setPreferFilesDock,
  onPublished, onDeleteThread, onActivity, onTurnAccepted, onTurnComplete, onTurnStopped, onTurnInactive, onFilesUploaded, onSkillInstalled, settingsOpen, onChatSettingsChange,
}: SessionWorkspaceProps) {
  const projectId = project.id
  const linkedRun = new URLSearchParams(useLocation().search).get('run')
  const composer = useRef<HTMLTextAreaElement>(null)
  const launched = useRef(!launch)
  const [contextPlace, setContextPlace] = useState<ContextPlace>(contextRoot)
  const [completedTurns, setCompletedTurns] = useState(0)
  const editorDrafts = useEditorDrafts()

  const transcript = useTranscript(api, session.id)
  const draft = useChatDraft({ launch, visible })
  const panel = useFilesPanel({
    visible, preferDock: preferFilesDock, setPreferDock: setPreferFilesDock,
    listsThreads: Boolean(threadsTab), settingsOpen, composer,
  })
  const nav = useNavigationGuard(editorDrafts, selectionEditKey(panel.selection))
  const files = useWorkspaceFiles(api, session.id, onFilesUploaded)
  const projectFiles = useProjectFiles(api, projectId, onPublished)
  const sharing = useProjectSharing({ api, session, projectId, files, projectFiles, onPublished })
  const chat = useSessionChat({
    id: session.id, authFetch, initialMessages: transcript.initialMessages, recentStops,
    onAccepted: onTurnAccepted,
    onStopped: onTurnStopped,
    onComplete: () => {
      completedCurrentTurn.current = true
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
  const wasActive = useRef(false)
  const completedCurrentTurn = useRef(false)
  const messages = transcript.withOlder(chat.messages)
  const latestRunId = lastAssistantId(messages)
  const threadTitles = useMemo(() => threadTitleMap(projectThreads), [projectThreads])
  useRunTarget({ runId: linkedRun, messages, visible, transcript })

  useEffect(() => {
    if (!active) return
    onActivity(session.id)
    return () => onActivity(null)
  }, [active, onActivity, session.id])

  useEffect(() => {
    if (active) {
      completedCurrentTurn.current = false
    } else if (wasActive.current && !completedCurrentTurn.current) {
      onTurnInactive?.()
    }
    wasActive.current = active
  }, [active, onTurnInactive])

  async function submit(text: string) {
    if (!text || active || sharing.sharing || model.resolving || model.isSaving() || files.isUploading() || files.hasFailed) return
    const fileIds = [...draft.choice.keys()]
    const threadIds = [...draft.threads.keys()]
    await chat.send(text, pinnedSkills(text, skills), () => {
      draft.accepted(text, fileIds, threadIds)
      files.clearCompleted()
    }, fileIds, threadIds)
  }

  // Send the task from the project page once the thread can accept it. A refusal leaves it in the composer.
  useEffect(() => {
    if (launched.current || !launch || transcript.initialMessages === null || model.resolving || active) return
    launched.current = true
    onLaunched?.()
    const text = launch.prompt.trim()
    if (!launch.uploads?.length) void submit(text)
    else void files.add(launch.uploads).then(async (entries) => {
      const shared = await sharing.publishUploads(entries)
      if (shared && entries.length === launch.uploads?.length) await submit(text)
    })
  })

  // The observer stays mounted while the workspace is hidden, so a run continues.
  const observer = stream && <stream.Observer chat={stream.chat} onChange={chat.setSnapshot} />
  if (!visible) return <>{observer}</>

  const busy = active || files.uploading || sharing.sharing
  function upload(batch: File[]) {
    if (!busy && !chat.isBusy()) void files.add(batch).then(sharing.publishUploads)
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
      onShare={shareUpload}
    />
  )
  const inspector = (
    <WorkspaceInspector
      api={api} session={session} project={project} panel={panel} files={files} projectFiles={projectFiles} threadTitles={threadTitles}
      messages={messages} draft={draft} place={contextPlace} onPlaceChange={setContextPlace}
      tab={threadsTab ? 'threads' : 'context'} onTabChange={(tab) => onThreadsTabChange?.(tab === 'threads')}
      threads={<ProjectThreads sessions={projectThreads} running={running ?? null} disabled={creatingThread} onNewThread={onNewThread} />}
      attachments={attachments} canUpload={!busy} onUpload={upload} onReview={sharing.review} onSkillInstalled={onSkillInstalled}
      canInstallGlobal={canInstallGlobal}
      editorDrafts={editorDrafts}
      guardNavigation={nav.guardNavigation}
      onRecompute={(file) => nav.guardNavigation(() => {
        draft.recompute(file.path)
        panel.leaveToComposer()
      }, draft.fromSkill ? file.path : undefined)}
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
                openInline: (inline, trigger) => nav.guardNavigation(() => panel.openInline(inline, trigger)),
                openFile(path) {
                  nav.guardNavigation(() => {
                    panel.openFromChat(path)
                    onThreadsTabChange?.(false)
                  })
                },
              }}
            />
            <ProjectResults active={active} turns={completedTurns} page={projectFiles.page} runId={latestRunId} />
            <ComposerArea
              setup={setup}
              api={api} session={session} chat={chat} model={model} draft={draft} files={files}
              sharing={sharing} projectPage={projectFiles.page} projectThreads={projectThreads} messages={messages} loaded={transcript.initialMessages !== null} skills={skills} skillsError={skillsError}
              attachments={attachments} inputRef={composer} onUpload={busy ? undefined : upload} onSubmit={submit}
            />
          </section>
        </ResizablePanel>
        {panel.docked && (
          <>
            <ResizableHandle withHandle aria-label="Resize Files panel" />
            <ResizablePanel id="files" defaultSize="48%" minSize={filesMinSize} maxSize="64%">
              <aside ref={panel.dock} aria-label="Workspace files" className={paneLayout}>
                {inspector}
              </aside>
            </ResizablePanel>
          </>
        )}
      </ResizablePanelGroup>
      <DeferredSheet
        open={panel.drawerOpen} onOpenChange={(open) => { if (!open) nav.guardNavigation(panel.closeDrawer) }} title="Workspace"
        headerClassName="sr-only"
        content={{
          ref: panel.drawer, side: 'right', initialFocus: panel.drawerInitialFocus, finalFocus: panel.drawerFinalFocus,
          className: 'w-[min(100%,32rem)] gap-0 data-[side=right]:w-[min(100%,32rem)] data-[side=right]:sm:max-w-none [&>[data-slot=sheet-close]]:top-2',
        }}
      >
        {panel.drawerOpen && inspector}
      </DeferredSheet>
      <ConfirmNavigationDialog pending={nav.pending} saving={nav.saving} onClose={nav.close} />
      <DeferredOverlay open={Boolean(sharing.draft)}>
        <SaveToProjectDialog
          api={api} projectId={projectId} draft={sharing.draft} heads={projectFiles.page?.files ?? []}
          onRefresh={projectFiles.reload} finalFocus={sharing.reviewTrigger}
          onClose={sharing.closeReview} onSaved={sharing.onSaved}
        />
      </DeferredOverlay>
    </>
  )
}
