import { Brain, FolderUp, PanelRight, Terminal } from 'lucide-react'
import { lazy, useEffect, useRef, useState, type RefObject } from 'react'
import { useLocation, useNavigate } from 'react-router'
import { Deferred, DeferredOverlay } from '@/components/Deferred'
import { PageHeader } from '@/components/PageHeader'
import { ProjectChoiceChips } from '@/components/ProjectChoiceChips'
import { Alert, AlertDescription } from '@/components/ui/alert'
import { Select, SelectContent, SelectItem, SelectTrigger } from '@/components/ui/select'
import { Button } from '@/components/ui/button'
import { Bubble, BubbleContent } from '@/components/ui/bubble'
import { Empty, EmptyDescription, EmptyHeader, EmptyMedia, EmptyTitle } from '@/components/ui/empty'
import { Message, MessageContent, MessageHeader } from '@/components/ui/message'
import {
  MessageScroller, MessageScrollerButton, MessageScrollerContent, MessageScrollerItem,
  MessageScrollerProvider, MessageScrollerViewport,
} from '@/components/ui/message-scroller'
import { ResizableHandle, ResizablePanel, ResizablePanelGroup } from '@/components/ui/resizable'
import { DeferredSheet } from '@/components/ui/deferred-sheet'
import { Skeleton } from '@/components/ui/skeleton'
import { Tooltip, TooltipContent, TooltipTrigger } from '@/components/ui/tooltip'
import { ProjectContext } from '@/components/ProjectContext'
import { ProjectThreads } from '@/components/ProjectThreads'
import { useChatModel } from '@/hooks/use-chat-model'
import { chatMinSize, filesMinSize, useFilesPanel } from '@/hooks/use-files-panel'
import { useProjectSharing } from '@/hooks/use-project-sharing'
import { useProjectFiles } from '@/hooks/use-projects'
import { useSessionChat } from '@/hooks/use-session-chat'
import { useRunTarget, useTranscript } from '@/hooks/use-transcript'
import { useWorkspaceFiles } from '@/hooks/use-workspace-files'
import type { FleetApi, Project, ProjectFile, ReasoningEffort, Session, SessionUpdate, Skill } from '@/lib/api'
import { formatFileSize } from '@/lib/file-tree'
import { contextRoot, type ContextPlace } from '@/lib/context-place'
import { toggleProjectChoice, withoutChoice } from '@/lib/project-choice'
import { answerDraft, answerText, fileDraft, isRegistered } from '@/lib/save-draft'
import { ChatComposer } from './ChatComposer'
import { ChatPlaceholder } from './ChatPlaceholder'
import { InlineMessagePreview } from './InlineMessagePreview'
import { ModelSelector } from './ModelSelector'
import { WorkspaceAttachments } from './WorkspaceAttachments'
import { WorkspaceSidePanel } from './WorkspaceSidePanel'

const ThreadMenu = lazy(() => import('@/components/SessionActionDialogs').then(({ ThreadMenu }) => ({ default: ThreadMenu })))
const FilePreview = lazy(() => import('./FilePreview').then(({ FilePreview }) => ({ default: FilePreview })))
const SaveToProjectDialog = lazy(() => import('@/components/ProjectDialogs').then(({ SaveToProjectDialog }) => ({ default: SaveToProjectDialog })))
const MessageParts = lazy(() => import('./MessageParts').then(({ MessageParts }) => ({ default: MessageParts })))
const paneLayout = 'flex size-full min-h-0 min-w-0 flex-col overflow-hidden'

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

const effortLabels: Record<ReasoningEffort | 'default', string> = {
  default: 'Default', none: 'None', minimal: 'Minimal', low: 'Low', medium: 'Medium',
  high: 'High', xhigh: 'Extra high', max: 'Max',
}

export function SessionWorkspace({
  api, token, session, project, projectThreads, onNewThread, creatingThread, threadsTab, onThreadsTabChange, running, launch, onLaunched, skills, skillsError, visible, recentStops, preferFilesDock, setPreferFilesDock,
  onPublished, onDeleteThread, onActivity, onTurnAccepted, onTurnComplete, onFilesUploaded, onSkillInstalled, settingsOpen, onChatSettingsChange,
}: SessionWorkspaceProps) {
  const transcript = useTranscript(api, session.id)
  const { initialMessages, olderMessages, olderError, loadingOlder, hasOlder } = transcript
  const [prompt, setPrompt] = useState(launch?.prompt ?? '')
  const [skillDraft, setSkillDraft] = useState<string | null>(null)
  const [receivedDraftKey, setReceivedDraftKey] = useState<string | null>(null)
  const [pinned, setPinned] = useState<string[]>(launch?.pins ?? [])
  const lastAcceptedPins = useRef<string[]>([])
  const composer = useRef<HTMLTextAreaElement>(null)
  const panel = useFilesPanel({
    visible, preferDock: preferFilesDock, setPreferDock: setPreferFilesDock,
    listsThreads: Boolean(session.project_id && threadsTab), composer,
  })
  const { canDock, docked: dockFiles, drawerOpen, selection } = panel
  const [contextPlace, setContextPlace] = useState<ContextPlace>(contextRoot)
  const files = useWorkspaceFiles(api, session.id, onFilesUploaded)
  const { refresh } = files
  const projectFiles = useProjectFiles(api, session.project_id)
  const projectId = project && session.project_id === project.id ? project.id : undefined
  const projectSave = useProjectSharing({ api, session, projectId, files, projectFiles, onPublished })
  const { sharing, publishUploads } = projectSave
  const [projectChoice, setProjectChoice] = useState<ReadonlyMap<string, ProjectFile>>(
    () => new Map(launch?.files.map((file) => [file.id, file])),
  )
  const launched = useRef(!launch)
  const location = useLocation()
  const navigate = useNavigate()
  const targetRun = new URLSearchParams(location.search).get('run')
  const incomingDraft: unknown = location.state?.skillDraft
  if (visible && typeof incomingDraft === 'string' && receivedDraftKey !== location.key) {
    setReceivedDraftKey(location.key)
    setSkillDraft(incomingDraft)
  }

  useEffect(() => {
    if (!visible || typeof incomingDraft !== 'string') return
    const { pathname, search, hash } = location
    void navigate({ pathname, search, hash }, { replace: true, state: null })
  }, [incomingDraft, location, navigate, visible])

  const chat = useSessionChat({
    id: session.id, token, initialMessages, recentStops,
    onAccepted: onTurnAccepted,
    onComplete: () => {
      refresh()
      projectFiles.refresh()
      onTurnComplete()
    },
  })
  const { messages: currentMessages, status, error, preparing, waitingForStop, sendError, active, stream } = chat
  const messages = olderMessages.length ? [...olderMessages, ...currentMessages] : currentMessages
  const model = useChatModel({
    api, session, visible, settingsOpen, isBusy: chat.isBusy, onChange: onChatSettingsChange,
  })
  const { info: modelInfo } = model
  useRunTarget({ runId: targetRun, messages, visible, transcript })
  const observer = stream && <stream.Observer chat={stream.chat} onChange={chat.setSnapshot} />
  const latestMessage = messages.at(-1)
  const waitingForActivity = status === 'streaming' && (latestMessage?.role !== 'assistant'
    || !latestMessage.parts.some(part => part.type.startsWith('tool-') || part.type === 'reasoning'
      || part.type === 'data-web-call' || part.type === 'data-run-activity' || part.type === 'text' && part.text.trim()))
  const latestPromptIndex = messages.findLastIndex((message) => message.role === 'user')

  useEffect(() => {
    if (!active) return
    onActivity(session.id)
    return () => onActivity(null)
  }, [active, onActivity, session.id])

  async function submit(text: string, requestPins = pinned) {
    if (!text || active || sharing || model.resolving || model.isSaving() || files.isUploading() || files.hasFailed) return
    const chosen = [...projectChoice.keys()]
    await chat.send(text, requestPins, () => {
      lastAcceptedPins.current = requestPins
      if (skillDraft === null) setPrompt((current) => current.trim() === text ? '' : current)
      else setSkillDraft((current) => current?.trim() === text ? null : current)
      setPinned((current) => current.filter((skill) => !requestPins.includes(skill)))
      setProjectChoice((current) => new Map([...current].filter(([id]) => !chosen.includes(id))))
      files.clearCompleted()
    }, chosen)
  }

  const turnOf = (runId?: string | null) => runId
    ? messages.filter(({ role }) => role === 'assistant').findIndex(({ id }) => id === runId) + 1 : 0

  // Send the task from the project page once the thread can accept it. A refusal leaves it in the composer.
  useEffect(() => {
    if (launched.current || !launch || initialMessages === null || model.resolving || active) return
    launched.current = true
    onLaunched?.()
    const text = launch.prompt.trim()
    if (!launch.uploads?.length) void submit(text)
    else void files.add(launch.uploads, true).then(async (entries) => {
      const shared = await publishUploads(entries)
      if (shared && entries.length === launch.uploads?.length) await submit(text)
    })
  })

  if (!visible) return <>{observer}</>

  const canUpload = !active && !files.uploading && !sharing
  const upload = (batch: File[]) => {
    if (canUpload && !chat.isBusy()) void files.add(batch, Boolean(projectId)).then(publishUploads)
  }
  const retryUpload = (id: number) => {
    if (canUpload && !chat.isBusy()) void files.retry(id).then(publishUploads)
  }
  const attachments = (
    <WorkspaceAttachments
      attachments={files.attachments} canUpload={canUpload} onRetry={retryUpload} onDismiss={files.dismiss}
      onShare={projectId ? (id) => {
        const entry = files.attachments.find((item) => item.id === id)
        if (entry) projectSave.reviewUpload(entry)
      } : undefined}
    />
  )
  const projectContext = projectId && projectChoice.size > 0 && (
    <ProjectChoiceChips
      choice={projectChoice} label="Project files for the next message"
      onRemove={(id) => setProjectChoice((current) => withoutChoice(current, id))}
    />
  )
  const filesOpen = dockFiles || drawerOpen

  function openFromChat(path: string) {
    panel.openFromChat(path)
    onThreadsTabChange?.(false)
  }

  const inline = selection.inline
  const inlinePart = inline && messages.find(({ id }) => id === inline.messageId)?.parts[inline.partIndex]
  const previewPath = selection.path
  // A just-published chat artifact already has its digest before the Files panel refreshes.
  const publishedTree = previewPath && latestMessage?.parts.findLast(part => part.type === 'data-file-tree')
  const previewFile = files.files?.find(({ path }) => path === previewPath)
    ?? (publishedTree ? publishedTree.data.files.find(file => file.path === previewPath) : undefined)
  const filesToggle = (
    <Tooltip>
      <TooltipTrigger render={<Button
        ref={panel.toggleButton} variant={filesOpen ? 'secondary' : 'ghost'} size="icon-sm"
        aria-label="Toggle Files panel" aria-expanded={filesOpen} aria-haspopup={canDock && !drawerOpen ? undefined : 'dialog'}
        onClick={panel.toggle}
      />}>
        <PanelRight aria-hidden="true" />
      </TooltipTrigger>
      <TooltipContent>Toggle Files panel</TooltipContent>
    </Tooltip>
  )
  const filePreview = previewPath && (
    <Deferred fallback={<Skeleton role="status" aria-label="Loading preview" className="m-3 h-32 motion-reduce:animate-none" />}>
      <FilePreview
        key={`${previewPath}:${previewFile?.sha256 ?? previewFile?.revision ?? ''}`} api={api} projectId={projectId} sessionId={session.id} path={previewPath}
        heading={projectId && (previewFile ? `Thread file · ${formatFileSize(previewFile.size_bytes)}` : 'Thread file')}
        onClose={dockFiles && !projectId ? panel.closePreview : undefined}
        onDownload={() => api.downloadFile(session.id, previewPath)}
        onSkillInstalled={onSkillInstalled}
        actions={projectId && previewFile && isRegistered(previewFile) && (
          <Button variant="ghost" size="icon-sm" aria-label={`Save ${previewPath} to project`} title="Save to project"
            onClick={(event) => projectSave.review(fileDraft(api, session, previewFile, turnOf(previewFile.origin_run_id)), event.currentTarget)}>
            <FolderUp />
          </Button>
        )}
      />
    </Deferred>
  )
  const projectViews = projectId && project ? {
    tab: threadsTab ? 'threads' as const : 'context' as const,
    onTabChange: (tab: 'threads' | 'context') => {
      if (selection.inline) panel.close()
      onThreadsTabChange?.(tab === 'threads')
    },
    threads: (
      <ProjectThreads sessions={projectThreads ?? []} running={running ?? null} disabled={creatingThread} onNewThread={onNewThread} />
    ),
    context: (
      <ProjectContext
        api={api} project={project} files={projectFiles} place={contextPlace} onPlaceChange={setContextPlace}
        file={selection.projectFile} onOpenFile={panel.openProjectFile} onCloseFile={panel.close}
        selected={projectChoice} onToggle={(file) => setProjectChoice((current) => toggleProjectChoice(current, file))}
        onRecompute={(file) => {
          setPrompt(`Recompute ${file.path} from the current project sources and cite the revisions you used.`)
          panel.leaveToComposer()
        }}
        thread={{
          id: session.id, files: files.files, failed: Boolean(files.error),
          open: previewPath ? { path: previewPath, preview: filePreview } : undefined,
          onOpen: panel.openFile, onDownload: files.download,
        }}
      >
        {!dockFiles && attachments}
        {files.error && <Alert variant="destructive"><AlertDescription>{files.error}</AlertDescription></Alert>}
      </ProjectContext>
    ),
  } : undefined
  const inspector = (
    <WorkspaceSidePanel
      session={session} files={files.files} error={files.error} canUpload={canUpload}
      attachments={dockFiles ? undefined : attachments}
      wide={dockFiles} tab={selection.tab} selectedPath={previewPath}
      reveal={selection.reveal} focusPath={selection.focus} onFocusRestored={panel.onFocusRestored}
      folderOverrides={panel.folders}
      project={projectViews}
      onFolderChange={panel.setFolder}
      onTabChange={panel.showTab}
      onBack={panel.closePreview}
      filesToggle={dockFiles ? filesToggle : undefined}
      onUpload={upload} onPreview={panel.openFile} onDownload={files.download}
      inlinePreview={inlinePart?.type === 'text'}
      preview={inline && inlinePart?.type === 'text' ? (
        <InlineMessagePreview key={`${inline.messageId}:${inline.partIndex}`} text={inlinePart.text}
          onClose={dockFiles ? panel.closePreview : undefined} />
      ) : filePreview || undefined}
    />
  )

  return (
    <>
      {observer}
      <span ref={panel.rem} aria-hidden="true" className="invisible absolute h-px w-[1rem]" />
      <ResizablePanelGroup elementRef={panel.shell} orientation="horizontal" className="min-h-0 min-w-0 flex-1">
        <ResizablePanel id="chat" minSize={dockFiles ? chatMinSize : undefined}>
          <section className={paneLayout} aria-label="Chat">
            <PageHeader title={session.title} parent={project && projectId && !project.archived_at ? { label: project.name, to: `/projects/${project.id}` } : undefined}>
              {projectId && onDeleteThread && (
                <Deferred fallback={null}><ThreadMenu session={session} disabled={active || files.uploading || sharing}
                  rename={(title) => onChatSettingsChange({ title })} remove={onDeleteThread} /></Deferred>
              )}
              {!dockFiles && filesToggle}
            </PageHeader>
            {initialMessages === null ? (
              <ChatPlaceholder showHeader={false} loading={!transcript.error} error={transcript.error} actionLabel="Retry" onAction={transcript.retry} />
            ) : <Deferred fallback={(
              <div role="status" aria-label="Loading transcript" className="chat-content-rail min-h-0 flex-1 pt-5 sm:pt-7">
                <Skeleton className="h-24 w-full motion-reduce:animate-none" />
              </div>
            )}>
              <MessageScrollerProvider autoScroll defaultScrollPosition="last-anchor">
                <MessageScroller className="flex-1">
                  <MessageScrollerViewport>
                    {(hasOlder || olderError) && (
                      <div className="chat-content-rail flex flex-col gap-2 pt-5 sm:pt-7">
                        {hasOlder && (
                          <Button variant="ghost" size="sm" className="self-center" disabled={loadingOlder} onClick={() => void transcript.loadOlder()}>
                            {loadingOlder ? 'Loading older messages…' : 'Load older messages'}
                          </Button>
                        )}
                        {olderError && <Alert variant="destructive"><AlertDescription>{olderError}</AlertDescription></Alert>}
                      </div>
                    )}
                    <MessageScrollerContent className="chat-content-rail py-5 sm:py-7" aria-label="Conversation">
                      {messages.length ? messages.map((message, index) => {
                        const user = message.role === 'user'
                        return (
                          <MessageScrollerItem
                            key={message.id}
                            messageId={message.id}
                            scrollAnchor={user}
                            // Measure the latest turn at its real height before positioning the saved transcript.
                            className={latestPromptIndex >= 0 && index >= latestPromptIndex ? '[content-visibility:visible]' : undefined}
                          >
                            <Message id={`exchange-${message.id}`} tabIndex={targetRun === message.id ? -1 : undefined} align={user ? 'end' : 'start'} role="article" aria-label={user ? 'You' : 'Fleet'}>
                              <MessageContent>
                                {user ? (
                                  <Bubble variant="muted" align="end" className="max-w-[90%] sm:max-w-[80%]">
                                    <BubbleContent>
                                      <MessageParts parts={message.parts} preview={openFromChat} download={files.download}
                                        openInline={(partIndex, trigger) => panel.openInline({ messageId: message.id, partIndex }, trigger)} />
                                    </BubbleContent>
                                  </Bubble>
                                ) : (
                                  <>
                                    <MessageHeader className="gap-2 px-0">
                                      <Terminal className="size-4" aria-hidden="true" /> Fleet
                                      {projectId && !(status !== 'ready' && index === messages.length - 1) && answerText(message) && (
                                        <Button variant="ghost" size="xs" className="ml-auto"
                                          aria-label={`Save answer ${turnOf(message.id)} to project as a note`}
                                          onClick={(event) => {
                                            const text = answerText(message) ?? ''
                                            const trigger = event.currentTarget
                                            void answerDraft(session, message.id, turnOf(message.id), text).then((draft) => projectSave.review(draft, trigger))
                                          }}>
                                          <FolderUp data-icon="inline-start" /> Save to project
                                        </Button>
                                      )}
                                    </MessageHeader>
                                    <MessageParts
                                      parts={message.parts} live={status === 'streaming' && index === messages.length - 1}
                                      preview={openFromChat} download={files.download}
                                      resolveTraceLink={api.resolveTraceLink}
                                      downloadSource={projectId ? (id, path) => api.downloadProjectFile(projectId, { id, path }) : undefined}
                                      loadRecordedTrace={signal => api.getRunTrace(session.id, message.id, signal)}
                                      refine={() => api.refineTurn(session.id, message.id)}
                                    />
                                  </>
                                )}
                              </MessageContent>
                            </Message>
                          </MessageScrollerItem>
                        )
                      }) : (
                        <MessageScrollerItem className="flex flex-1 items-center">
                          <Empty>
                            <EmptyHeader>
                              <EmptyMedia variant="icon"><Terminal /></EmptyMedia>
                              <EmptyTitle>Start a conversation</EmptyTitle>
                              <EmptyDescription>
                                Ask Fleet a question or attach files from your device.
                                {skills.length > 0 && ' Type @ to pin a skill.'}
                              </EmptyDescription>
                            </EmptyHeader>
                          </Empty>
                        </MessageScrollerItem>
                      )}
                    </MessageScrollerContent>
                  </MessageScrollerViewport>
                  <MessageScrollerButton aria-label="Jump to latest message" />
                </MessageScroller>
              </MessageScrollerProvider>
            </Deferred>}
            <div className="chat-content-rail flex shrink-0 flex-col gap-2 pb-3 sm:pb-5">
              {(model.error || sendError || error || skillsError || projectSave.error) && (
                <Alert variant="destructive"><AlertDescription>{model.error || sendError || error?.message || skillsError || projectSave.error}
                  {(sendError || error?.message)?.includes('Choose another model and retry') && latestPromptIndex >= 0 && (
                    <Button variant="outline" size="sm" disabled={active || model.saving} onClick={() => {
                      const text = messages[latestPromptIndex].parts.flatMap(part => part.type === 'text' ? [part.text] : []).join(' ')
                      void submit(text, lastAcceptedPins.current)
                    }}>Retry last request with selected model</Button>
                  )}</AlertDescription></Alert>
              )}
              {active && (
                <p role="status" className="px-1 text-xs text-muted-foreground">
                  <span className={preparing || status === 'submitted' ? 'shimmer motion-reduce:shimmer-none' : undefined}>
                    {preparing ? 'Loading chat client…' : waitingForStop ? 'Stopping previous run…' : status === 'submitted' ? 'Starting run…' : waitingForActivity ? 'Request accepted. Waiting for first activity…' : 'Run in progress…'}
                  </span>
                </p>
              )}
              {skillDraft !== null && (
                <Button className="self-end" variant="ghost" size="sm" onClick={() => setSkillDraft(null)}>
                  Cancel skill draft
                </Button>
              )}
              <ChatComposer
                skills={skills} pinned={pinned} setPinned={setPinned} value={skillDraft ?? prompt}
                onValueChange={skillDraft === null ? setPrompt : setSkillDraft}
                onSubmit={submit} onStop={chat.stop} loading={active}
                submitDisabled={initialMessages === null || model.resolving || model.saving || sharing || files.uploading || files.hasFailed}
                attachments={attachments} onUpload={canUpload ? upload : undefined}
                projectUpload={Boolean(projectId)}
                context={projectContext || undefined} inputRef={composer}
                modelSelector={<div className="flex min-w-0 items-center gap-1">
                  {modelInfo && !model.unavailable && modelInfo.efforts.length > 0 && (
                    <Select value={modelInfo.effort ?? 'default'} disabled={active || model.saving} onValueChange={(value) => {
                      const effort = modelInfo.efforts.find((item) => item === value)
                      if (value === 'default') void model.save({ reasoning_override: null })
                      else if (effort) void model.save({ reasoning_override: { model: modelInfo.id, effort } })
                    }}>
                      <SelectTrigger
                        icon={Brain}
                        variant="borderless"
                        size="compact"
                        aria-label={`Thinking effort: ${effortLabels[modelInfo.effort ?? 'default']}`}
                        title={`Thinking effort: ${effortLabels[modelInfo.effort ?? 'default']}`}
                        className="h-8 min-w-0 max-w-28 text-xs"
                      />
                      <SelectContent>
                        <SelectItem index={0} value="default">Default</SelectItem>
                        {modelInfo.efforts.map((effort, index) => (
                          <SelectItem key={effort} index={index + 1} value={effort}>{effortLabels[effort]}</SelectItem>
                        ))}
                      </SelectContent>
                    </Select>
                  )}
                  <ModelSelector
                    api={api} model={session.model_override} disabled={active || model.saving} saving={model.saving}
                    resolvedLabel={modelInfo?.label ?? (session.model_override ? undefined : model.unavailable ? 'Model unavailable' : 'Loading model…')}
                    onChange={(choice) => {
                      if (choice !== session.model_override) void model.save({ model_override: choice })
                    }}
                  />
                </div>}
              />
            </div>
          </section>
        </ResizablePanel>
        {dockFiles && (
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
        open={drawerOpen} onOpenChange={(open) => { if (!open) panel.closeDrawer() }} title="Workspace"
        headerClassName="sr-only"
        content={{
          ref: panel.drawer, side: 'right', initialFocus: panel.drawerInitialFocus, finalFocus: panel.drawerFinalFocus,
          className: 'w-[min(100%,32rem)] gap-0 data-[side=right]:w-[min(100%,32rem)] data-[side=right]:sm:max-w-none [&>[data-slot=sheet-close]]:top-2',
        }}
      >
        {drawerOpen && inspector}
      </DeferredSheet>
      {projectId && (
        <DeferredOverlay open={Boolean(projectSave.draft)}>
          <SaveToProjectDialog
            api={api} projectId={projectId} draft={projectSave.draft} heads={projectFiles.page?.files ?? []}
            onRefresh={projectFiles.reload} finalFocus={projectSave.reviewTrigger}
            onClose={projectSave.closeReview} onSaved={projectSave.onSaved}
          />
        </DeferredOverlay>
      )}
    </>
  )
}
