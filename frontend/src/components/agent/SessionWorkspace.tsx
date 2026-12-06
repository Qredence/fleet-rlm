import { Brain, PanelRight, Terminal } from 'lucide-react'
import { lazy, useCallback, useEffect, useLayoutEffect, useReducer, useRef, useState, type RefObject } from 'react'
import { useLocation, useNavigate } from 'react-router'
import { Deferred } from '@/components/Deferred'
import { PageHeader } from '@/components/PageHeader'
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
import { useSessionChat } from '@/hooks/use-session-chat'
import { useWorkspaceFiles } from '@/hooks/use-workspace-files'
import { errorMessage, type ChatModel, type FleetApi, type ReasoningEffort, type Session, type SessionUpdate, type Skill } from '@/lib/api'
import type { FleetMessage } from '@/lib/messages'
import { initialWorkspaceSelection, resizeFilesPanel, revealFileFolders, tabForFile, workspaceSelection } from '@/lib/workspace-browser'
import { ChatComposer } from './ChatComposer'
import { ChatPlaceholder } from './ChatPlaceholder'
import { InlineMessagePreview } from './InlineMessagePreview'
import { ModelSelector } from './ModelSelector'
import { WorkspaceAttachments } from './WorkspaceAttachments'
import { WorkspaceSidePanel } from './WorkspaceSidePanel'

const FilePreview = lazy(() => import('./FilePreview').then(({ FilePreview }) => ({ default: FilePreview })))
const MessageParts = lazy(() => import('./MessageParts').then(({ MessageParts }) => ({ default: MessageParts })))
const paneLayout = 'flex size-full min-h-0 min-w-0 flex-col overflow-hidden'
const chatMinRem = 22
const filesMinRem = 32
const dockBudgetRem = chatMinRem + filesMinRem + 1 // Separator and resize slack.
const filesMinSize = `${filesMinRem}rem`

interface SessionWorkspaceProps {
  api: FleetApi
  token: string
  session: Session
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
  onChatSettingsChange: (changes: SessionUpdate) => Promise<Session>
}

const effortLabels: Record<ReasoningEffort | 'default', string> = {
  default: 'Default', none: 'None', minimal: 'Minimal', low: 'Low', medium: 'Medium',
  high: 'High', xhigh: 'Extra high', max: 'Max',
}

export function SessionWorkspace({
  api, token, session, skills, skillsError, visible, recentStops, preferFilesDock, setPreferFilesDock,
  onActivity, onTurnAccepted, onTurnComplete, onFilesUploaded, onSkillInstalled, settingsOpen, onChatSettingsChange,
}: SessionWorkspaceProps) {
  const [initialMessages, setInitialMessages] = useState<FleetMessage[] | null>(null)
  const [transcriptError, setTranscriptError] = useState('')
  const [olderMessages, setOlderMessages] = useState<FleetMessage[]>([])
  const [olderBefore, setOlderBefore] = useState<string | null>(null)
  const [loadingOlder, setLoadingOlder] = useState(false)
  const [olderError, setOlderError] = useState('')
  const olderRequest = useRef<AbortController | null>(null)
  const [attempt, retry] = useState(0)
  const [prompt, setPrompt] = useState('')
  const [skillDraft, setSkillDraft] = useState<string | null>(null)
  const [receivedDraftKey, setReceivedDraftKey] = useState<string | null>(null)
  const [pinned, setPinned] = useState<string[]>([])
  const lastAcceptedPins = useRef<string[]>([])
  const [modelSaving, setModelSaving] = useState(false)
  const [modelError, setModelError] = useState('')
  const [modelInfo, setModelInfo] = useState<ChatModel>()
  const [modelReload, reloadModel] = useState(0)
  const [modelInfoError, setModelInfoError] = useState(false)
  const modelSavePending = useRef(false)
  const [filesPanel, setFilesPanel] = useState({ canDock: false, drawerOpen: false })
  const { canDock, drawerOpen } = filesPanel
  const dockFiles = canDock && preferFilesDock && !drawerOpen
  const [selection, selectWorkspace] = useReducer(workspaceSelection, initialWorkspaceSelection)
  const onFocusRestored = useCallback((path: string) => selectWorkspace({ type: 'focus-restored', path }), [])
  const shell = useRef<HTMLDivElement>(null)
  const rem = useRef<HTMLSpanElement>(null)
  const dock = useRef<HTMLElement>(null)
  const drawer = useRef<HTMLDivElement>(null)
  const drawerFocus = useRef<string>(undefined)
  const [folderOverrides, setFolderOverrides] = useState(() => ({
    workspace: new Map<string, boolean>(), artifacts: new Map<string, boolean>(),
  }))
  const filesTrigger = useRef<HTMLButtonElement>(null)
  const inlineTrigger = useRef<HTMLButtonElement>(null)
  const restoreFilesFocus = useRef(false)
  const files = useWorkspaceFiles(api, session.id, onFilesUploaded)
  const { refresh } = files
  const location = useLocation()
  const navigate = useNavigate()
  const incomingDraft: unknown = location.state?.skillDraft
  if (visible && typeof incomingDraft === 'string' && receivedDraftKey !== location.key) {
    setReceivedDraftKey(location.key)
    setSkillDraft(incomingDraft)
  }
  if (settingsOpen && (modelInfo || modelInfoError)) {
    setModelInfo(undefined)
    setModelInfoError(false)
  }

  useEffect(() => {
    if (!visible || typeof incomingDraft !== 'string') return
    const { pathname, search, hash } = location
    void navigate({ pathname, search, hash }, { replace: true, state: null })
  }, [incomingDraft, location, navigate, visible])

  useEffect(() => {
    const request = new AbortController()
    void api.getMessagePage(session.id, null, request.signal).then((page) => {
      if (request.signal.aborted) return
      setInitialMessages(page.messages)
      setOlderMessages([])
      setOlderBefore(page.before)
      setLoadingOlder(false)
      setOlderError('')
    }).catch((failure) => {
      if (!request.signal.aborted) setTranscriptError(errorMessage(failure))
    })
    return () => {
      request.abort()
      olderRequest.current?.abort()
      olderRequest.current = null
    }
  }, [api, session.id, attempt])

  async function loadOlderMessages() {
    if (!olderBefore || olderRequest.current) return
    const request = new AbortController()
    olderRequest.current = request
    setLoadingOlder(true)
    setOlderError('')
    try {
      const page = await api.getMessagePage(session.id, olderBefore, request.signal)
      if (request.signal.aborted) return
      setOlderMessages((messages) => [...page.messages, ...messages])
      setOlderBefore(page.before)
    } catch (failure) {
      if (!request.signal.aborted) setOlderError(errorMessage(failure))
    } finally {
      if (olderRequest.current === request) {
        olderRequest.current = null
        setLoadingOlder(false)
      }
    }
  }

  useEffect(() => {
    if (!visible || settingsOpen) return
    let request: AbortController
    function refreshModel() {
      request?.abort()
      const next = new AbortController()
      request = next
      void api.getChatModel(session.id, next.signal).then((model) => {
        if (next.signal.aborted) return
        setModelInfo(model)
        setModelInfoError(false)
      }).catch(() => {
        if (next.signal.aborted) return
        setModelInfo(undefined)
        setModelInfoError(true)
      })
    }
    refreshModel()
    window.addEventListener('focus', refreshModel)
    return () => {
      window.removeEventListener('focus', refreshModel)
      request?.abort()
    }
  }, [api, session.id, session.model_override, session.reasoning_override?.effort, visible, settingsOpen, modelReload])

  const chat = useSessionChat({
    id: session.id, token, initialMessages, recentStops,
    onAccepted: onTurnAccepted,
    onComplete: () => {
      refresh()
      onTurnComplete()
    },
  })
  const { messages: currentMessages, status, error, preparing, waitingForStop, sendError, active, stream } = chat
  const messages = olderMessages.length ? [...olderMessages, ...currentMessages] : currentMessages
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

  if (!visible && (canDock || drawerOpen)) setFilesPanel({ canDock: false, drawerOpen: false })
  if (!visible && (selection.path || selection.inline)) selectWorkspace({ type: 'close' })

  const modelResolving = !modelInfo && !modelInfoError

  async function submit(text: string, requestPins = pinned) {
    if (!text || active || modelResolving || modelSavePending.current || files.isUploading() || files.hasFailed) return
    await chat.send(text, requestPins, () => {
      lastAcceptedPins.current = requestPins
      if (skillDraft === null) setPrompt((current) => current.trim() === text ? '' : current)
      else setSkillDraft((current) => current?.trim() === text ? null : current)
      setPinned((current) => current.filter((skill) => !requestPins.includes(skill)))
      files.clearCompleted()
    })
  }

  async function saveChatSettings(changes: SessionUpdate) {
    if (modelSavePending.current || chat.isBusy()) return
    modelSavePending.current = true
    setModelSaving(true)
    setModelError('')
    try {
      await onChatSettingsChange(changes)
      if ('model_override' in changes) {
        setModelInfo(undefined)
        setModelInfoError(false)
      }
    } catch (failure) {
      setModelError(errorMessage(failure))
    } finally {
      reloadModel((previous) => previous + 1)
      modelSavePending.current = false
      setModelSaving(false)
    }
  }

  useLayoutEffect(() => {
    const element = shell.current
    const unit = rem.current
    if (!element || !unit) return
    function measure() {
      if (!element || !unit) return
      const fits = element.getBoundingClientRect().width >= dockBudgetRem * unit.getBoundingClientRect().width
      if (dockFiles && !fits) {
        const active = document.activeElement
        drawerFocus.current = active && dock.current?.contains(active)
          ? active.getAttribute('data-files-focus') ?? active.getAttribute('aria-label') ?? undefined
          : undefined
      }
      setFilesPanel((current) => resizeFilesPanel(current, fits, preferFilesDock))
    }
    measure()
    const observer = new ResizeObserver(measure)
    observer.observe(element)
    observer.observe(unit)
    return () => observer.disconnect()
  }, [dockFiles, preferFilesDock, visible])

  useLayoutEffect(() => {
    if (!visible || !restoreFilesFocus.current) return
    restoreFilesFocus.current = false
    filesTrigger.current?.focus({ preventScroll: true })
  }, [dockFiles, visible])

  if (!visible) return <>{observer}</>

  const canUpload = !active && !files.uploading
  const upload = (batch: File[]) => {
    if (canUpload && !chat.isBusy()) files.add(batch)
  }
  const retryUpload = (id: number) => {
    if (canUpload && !chat.isBusy()) files.retry(id)
  }
  const attachments = (
    <WorkspaceAttachments attachments={files.attachments} canUpload={canUpload} onRetry={retryUpload} onDismiss={files.dismiss} />
  )
  const filesOpen = dockFiles || drawerOpen

  function closeFilesDrawer() {
    if (selection.inline) selectWorkspace({ type: 'close' })
    setPreferFilesDock(false)
    setFilesPanel((current) => ({ ...current, drawerOpen: false }))
  }

  function openFromChat(path: string) {
    inlineTrigger.current = null
    const tab = tabForFile(path)
    setFolderOverrides((current) => ({ ...current, [tab]: revealFileFolders(current[tab], path) }))
    selectWorkspace({ type: 'open', path, fromChat: true })
    showWorkspace()
  }

  function showWorkspace() {
    if (canDock && !drawerOpen) {
      setPreferFilesDock(true)
    } else {
      setFilesPanel((current) => ({ ...current, drawerOpen: true }))
    }
  }

  function closePreview() {
    if (selection.inline) {
      if (drawerOpen) {
        closeFilesDrawer()
      } else {
        selectWorkspace({ type: 'close' })
        inlineTrigger.current?.focus({ preventScroll: true })
      }
      return
    }
    selectWorkspace({ type: 'close', restoreFocus: true })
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
        ref={filesTrigger} variant={filesOpen ? 'secondary' : 'ghost'} size="icon-sm"
        aria-label="Toggle Files panel" aria-expanded={filesOpen} aria-haspopup={canDock && !drawerOpen ? undefined : 'dialog'}
        onClick={() => {
          if (!selection.inline) inlineTrigger.current = null
          if (drawerOpen) {
            closeFilesDrawer()
          } else if (dockFiles && selection.inline) {
            closePreview()
            setPreferFilesDock(false)
          } else if (canDock) {
            restoreFilesFocus.current = true
            setPreferFilesDock(!dockFiles)
          } else {
            setFilesPanel((current) => ({ ...current, drawerOpen: true }))
          }
        }}
      />}>
        <PanelRight aria-hidden="true" />
      </TooltipTrigger>
      <TooltipContent>Toggle Files panel</TooltipContent>
    </Tooltip>
  )
  const inspector = (
    <WorkspaceSidePanel
      session={session} files={files.files} error={files.error} canUpload={canUpload}
      attachments={dockFiles ? undefined : attachments}
      wide={dockFiles} tab={selection.tab} selectedPath={previewPath}
      reveal={selection.reveal} focusPath={selection.focus} onFocusRestored={onFocusRestored}
      folderOverrides={folderOverrides[selection.tab]}
      onFolderChange={(path, open) => {
        const { tab } = selection
        setFolderOverrides((current) => ({ ...current, [tab]: new Map(current[tab]).set(path, open) }))
      }}
      onTabChange={(tab) => selectWorkspace({ type: 'tab', tab })}
      onBack={closePreview}
      filesToggle={dockFiles ? filesToggle : undefined}
      onUpload={upload} onPreview={(path) => {
        inlineTrigger.current = null
        selectWorkspace({ type: 'open', path })
      }} onDownload={files.download}
      inlinePreview={inlinePart?.type === 'text'}
      preview={inline && inlinePart?.type === 'text' ? (
        <InlineMessagePreview key={`${inline.messageId}:${inline.partIndex}`} text={inlinePart.text}
          onClose={dockFiles ? closePreview : undefined} />
      ) : previewPath ? (
        <Deferred fallback={<Skeleton role="status" aria-label="Loading preview" className="m-3 h-32 motion-reduce:animate-none" />}>
          <FilePreview
            key={`${previewPath}:${previewFile?.sha256 ?? previewFile?.revision ?? ''}`} api={api} sessionId={session.id} path={previewPath}
            onClose={dockFiles ? closePreview : undefined}
            onDownload={() => api.downloadFile(session.id, previewPath)}
            onSkillInstalled={onSkillInstalled}
          />
        </Deferred>
      ) : undefined}
    />
  )

  return (
    <>
      {observer}
      <span ref={rem} aria-hidden="true" className="invisible absolute h-px w-[1rem]" />
      <ResizablePanelGroup elementRef={shell} orientation="horizontal" className="min-h-0 min-w-0 flex-1">
        <ResizablePanel id="chat" minSize={dockFiles ? `${chatMinRem}rem` : undefined}>
          <section className={paneLayout} aria-label="Chat">
            <PageHeader title={session.title}>
              {!dockFiles && filesToggle}
            </PageHeader>
            {initialMessages === null ? (
              <ChatPlaceholder showHeader={false} loading={!transcriptError} error={transcriptError} actionLabel="Retry" onAction={() => {
                setTranscriptError('')
                retry((current) => current + 1)
              }} />
            ) : <Deferred fallback={(
              <div role="status" aria-label="Loading transcript" className="chat-content-rail min-h-0 flex-1 pt-5 sm:pt-7">
                <Skeleton className="h-24 w-full motion-reduce:animate-none" />
              </div>
            )}>
              <MessageScrollerProvider autoScroll defaultScrollPosition="last-anchor">
                <MessageScroller className="flex-1">
                  <MessageScrollerViewport>
                    {(olderBefore || olderError) && (
                      <div className="chat-content-rail flex flex-col gap-2 pt-5 sm:pt-7">
                        {olderBefore && (
                          <Button variant="ghost" size="sm" className="self-center" disabled={loadingOlder} onClick={() => void loadOlderMessages()}>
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
                            <Message align={user ? 'end' : 'start'} role="article" aria-label={user ? 'You' : 'Fleet'}>
                              <MessageContent>
                                {user ? (
                                  <Bubble variant="muted" align="end" className="max-w-[90%] sm:max-w-[80%]">
                                    <BubbleContent>
                                      <MessageParts parts={message.parts} preview={openFromChat} download={files.download}
                                        openInline={(partIndex, trigger) => {
                                          inlineTrigger.current = trigger
                                          selectWorkspace({ type: 'open-inline', inline: { messageId: message.id, partIndex } })
                                          showWorkspace()
                                        }} />
                                    </BubbleContent>
                                  </Bubble>
                                ) : (
                                  <>
                                    <MessageHeader className="gap-2 px-0">
                                      <Terminal className="size-4" aria-hidden="true" /> Fleet
                                    </MessageHeader>
                                    <MessageParts
                                      parts={message.parts} live={status === 'streaming' && index === messages.length - 1}
                                      preview={openFromChat} download={files.download}
                                      resolveTraceLink={api.resolveTraceLink}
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
              {(modelError || sendError || error || skillsError) && (
                <Alert variant="destructive"><AlertDescription>{modelError || sendError || error?.message || skillsError}
                  {(sendError || error?.message)?.includes('Choose another model and retry') && latestPromptIndex >= 0 && (
                    <Button variant="outline" size="sm" disabled={active || modelSaving} onClick={() => {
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
                submitDisabled={initialMessages === null || modelResolving || modelSaving || files.uploading || files.hasFailed}
                attachments={attachments} onUpload={canUpload ? upload : undefined}
                modelSelector={<div className="flex min-w-0 items-center gap-1">
                  {modelInfo && !modelInfoError && modelInfo.efforts.length > 0 && (
                    <Select value={modelInfo.effort ?? 'default'} disabled={active || modelSaving} onValueChange={(value) => {
                      const effort = modelInfo.efforts.find((item) => item === value)
                      if (value === 'default') void saveChatSettings({ reasoning_override: null })
                      else if (effort) void saveChatSettings({ reasoning_override: { model: modelInfo.id, effort } })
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
                    api={api} model={session.model_override} disabled={active || modelSaving} saving={modelSaving}
                    resolvedLabel={modelInfo?.label ?? (session.model_override ? undefined : modelInfoError ? 'Model unavailable' : 'Loading model…')}
                    onChange={(model) => {
                      if (model !== session.model_override) void saveChatSettings({ model_override: model })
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
              <aside ref={dock} aria-label="Workspace files" className={paneLayout}>
                {inspector}
              </aside>
            </ResizablePanel>
          </>
        )}
      </ResizablePanelGroup>
      <DeferredSheet
        open={drawerOpen} onOpenChange={(open) => { if (!open) closeFilesDrawer() }} title="Workspace"
        headerClassName="sr-only"
        content={{
          ref: drawer, side: 'right', finalFocus: () => inlineTrigger.current?.isConnected ? inlineTrigger.current : filesTrigger.current,
          initialFocus: () => {
            const name = drawerFocus.current
            drawerFocus.current = undefined
            if (!name || !drawer.current) return undefined
            const escaped = CSS.escape(name)
            const match = drawer.current.querySelector<HTMLElement>(`[data-files-focus="${escaped}"], [aria-label="${escaped}"]`)
            return match?.checkVisibility({ visibilityProperty: true }) ? match : undefined
          },
          className: 'w-[min(100%,32rem)] gap-0 data-[side=right]:w-[min(100%,32rem)] data-[side=right]:sm:max-w-none [&>[data-slot=sheet-close]]:top-2',
        }}
      >
        {drawerOpen && inspector}
      </DeferredSheet>
    </>
  )
}
