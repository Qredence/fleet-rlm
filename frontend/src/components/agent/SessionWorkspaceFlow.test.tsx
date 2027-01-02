// @vitest-environment jsdom
import '@/test/dom'
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { useState, type ComponentProps } from 'react'
import { MemoryRouter } from 'react-router'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { ConfirmNavigationDialog } from '@/components/ConfirmNavigationDialog'
import { SidebarProvider } from '@/components/ui/sidebar'
import { ApiError, type ChatModel, type FleetApi, type Project, type ProjectFile, type Session, type Skill, type WorkspaceFile } from '@/lib/api'
import type { ChatSnapshot, createStreamingChat } from '@/lib/chat-stream'
import type { FleetMessage } from '@/lib/messages'
import { SessionWorkspace, type Launch } from './SessionWorkspace'

type FakeChat = ChatSnapshot & {
  subscribe: (listener: (snapshot: ChatSnapshot) => void) => () => void
  emit: (changes: Partial<ChatSnapshot>) => void
  sendMessage: ReturnType<typeof vi.fn>
  stop: ReturnType<typeof vi.fn>
}

// Base UI waits for exit animations before it unmounts a closed dialog.
Element.prototype.getAnimations ??= () => []

const stream = vi.hoisted(() => ({ createStreamingChat: vi.fn() }))
const editorDraftsMock = vi.hoisted(() => ({ externalSavingKey: null as string | null }))
vi.mock('@/lib/chat-stream', async () => {
  const { useLayoutEffect } = await import('react')
  return {
    createStreamingChat: stream.createStreamingChat,
    ChatObserver({ chat, onChange }: { chat: FakeChat; onChange: (snapshot: ChatSnapshot) => void }) {
      useLayoutEffect(() => chat.subscribe(onChange), [chat, onChange])
      return null
    },
  }
})
vi.mock('@/hooks/use-editor-drafts', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/hooks/use-editor-drafts')>()
  return {
    ...actual,
    useEditorDrafts() {
      const store = actual.useEditorDrafts()
      const externalKey = editorDraftsMock.externalSavingKey
      if (!externalKey) return store
      return {
        ...store,
        savingKey: store.savingKey ?? externalKey,
        isSaving(key?: string | null) {
          const active = store.savingKey ?? externalKey
          return key ? active === key : active !== null
        },
      }
    },
  }
})

function fakeChat(messages: FleetMessage[], onRequestAccepted?: () => void): FakeChat {
  const listeners = new Set<(snapshot: ChatSnapshot) => void>()
  const chat: FakeChat = {
    messages,
    status: 'ready',
    error: undefined,
    subscribe(listener) {
      listeners.add(listener)
      return () => listeners.delete(listener)
    },
    emit(changes) {
      Object.assign(chat, changes)
      for (const listener of listeners) listener({ messages: chat.messages, status: chat.status, error: chat.error })
    },
    sendMessage: vi.fn(({ text }: { text: string }) => {
      chat.messages = [...chat.messages, { id: 'u2', role: 'user', parts: [{ type: 'text', text }] }]
      chat.status = 'submitted'
      onRequestAccepted?.()
      return new Promise(() => {})
    }),
    stop: vi.fn(async () => {}),
  }
  return chat
}

const defaultProject: Project = {
  id: 'p1',
  name: 'Quarterly',
  revision: 0,
  archived_at: null,
  created_at: '2026-11-01T00:00:00Z',
  instructions: '',
  skill_allowlist: null,
  default_pins: [],
  policy_version: 0,
}

const session: Session = {
  id: 's1',
  project_id: 'p1',
  title: 'Research',
  model_override: null,
  daytona_sandbox_id: null,
  deleting: false,
  created_at: '2026-11-01T00:00:00Z',
  updated_at: '2026-11-01T00:00:00Z',
}
const skills: Skill[] = [{ name: 'pdf-reader', description: 'Read PDF files' }]
const transcript: FleetMessage[] = [
  { id: 'u1', role: 'user', parts: [{ type: 'text', text: 'Summarize the report' }] },
  { id: 'a1', role: 'assistant', parts: [{ type: 'text', text: 'The report covers Q3.' }] },
]

function uploadedFile(name: string): WorkspaceFile {
  return {
    id: name, session_id: 's1', path: `files/${name}`, kind: 'input', sha256: 'abc', size_bytes: 3,
    created_at: '2026-11-01T00:00:00Z',
  }
}

function page(messages: FleetMessage[]) {
  return { messages, before: null }
}

function fakeApi(overrides: Partial<FleetApi> = {}) {
  return {
    getMessagePage: vi.fn(async () => page(transcript)),
    getChatModel: vi.fn(async () => { throw new Error('No model info') }),
    listModels: vi.fn(async () => ({ workspace_default: 'openai/gpt-5', models: [] })),
    listFiles: vi.fn(async () => []),
    listWorkspace: vi.fn(async () => []),
    listProjectFiles: vi.fn(async () => ({ revision: 0, files: [] })),
    saveProjectFile: vi.fn(async (_id: string, save: { path: string }) => ({
      id: 'saved-1', project_id: 'p1', path: save.path, revision: 1, sha256: 'abc', size_bytes: 3,
      source_kind: 'input', source_session_id: 's1', source_file_id: 'f1', source_run_id: null,
      dependency_ids: null, created_at: '2026-11-01T00:00:00Z', freshness: 'source',
    })),
    listMemories: vi.fn(async () => []),
    projectSkills: vi.fn(async () => []),
    listSkills: vi.fn(async () => []),
    searchProject: vi.fn(async () => []),
    uploadFile: vi.fn(async (_id: string, file: File) => uploadedFile(file.name)),
    downloadFile: vi.fn(async () => {}),
    refineTurn: vi.fn(async () => null),
    ...overrides,
  } as unknown as FleetApi
}

/** The app keeps the open project tab and the dock preference, so they survive a change of thread. */
function Workspace(props: ComponentProps<typeof SessionWorkspace>) {
  const [threadsTab, setThreadsTab] = useState(props.threadsTab ?? false)
  const [preferFilesDock, setPreferFilesDock] = useState(props.preferFilesDock)
  return (
    <SessionWorkspace
      {...props} threadsTab={threadsTab} onThreadsTabChange={setThreadsTab}
      preferFilesDock={preferFilesDock} setPreferFilesDock={setPreferFilesDock}
    />
  )
}

function renderWorkspace(api = fakeApi(), scope: {
  skillDraft?: string; session?: Session; project?: Project; dock?: boolean; settingsOpen?: boolean; threads?: Session[]; threadsTab?: boolean; visible?: boolean; launch?: Launch; onLaunched?: () => void; search?: string
  onChatSettingsChange?: ComponentProps<typeof SessionWorkspace>['onChatSettingsChange']
} = {}) {
  const user = userEvent.setup()
  const props = {
    onPublished: vi.fn(), onActivity: vi.fn(), onTurnComplete: vi.fn(), onTurnStopped: vi.fn(), onFilesUploaded: vi.fn(), onSkillInstalled: vi.fn(),
  }
  // Stable across renders, as in the app. A new ref would stop the run.
  const recentStops = { current: new Map<string, number>() }
  const view = (visible: boolean) => (
    <MemoryRouter initialEntries={[{ pathname: `/sessions/${(scope.session ?? session).id}`, search: scope.search, state: { skillDraft: scope.skillDraft } }]}>
      <SidebarProvider>
        <Workspace
          api={api} token="secret" session={scope.session ?? session} project={scope.project ?? defaultProject} skills={skills} skillsError="" visible={visible}
          projectThreads={scope.threads ?? [scope.session ?? session]} onDeleteThread={vi.fn(async () => {})}
          threadsTab={scope.threadsTab} running={null} launch={scope.launch} onLaunched={scope.onLaunched}
          recentStops={recentStops} preferFilesDock={scope.dock ?? false} setPreferFilesDock={vi.fn()}
          onTurnAccepted={vi.fn()} settingsOpen={scope.settingsOpen ?? false}
          onChatSettingsChange={scope.onChatSettingsChange ?? vi.fn(async () => session)} {...props}
        />
      </SidebarProvider>
    </MemoryRouter>
  )
  const { rerender, unmount } = render(view(scope.visible ?? true))
  return { user, api, unmount, setVisible: (visible: boolean) => rerender(view(visible)), ...props }
}

const composer = () => screen.getByRole<HTMLTextAreaElement>('textbox', { name: 'Message Fleet' })
const sendButton = () => screen.getByRole<HTMLButtonElement>('button', { name: 'Send' })

describe('SessionWorkspace', () => {
  let chat: FakeChat

  beforeEach(() => {
    editorDraftsMock.externalSavingKey = null
    stream.createStreamingChat.mockImplementation((options: Parameters<typeof createStreamingChat>[0]) => {
      chat = fakeChat(options.messages, options.onRequestAccepted)
      return chat
    })
  })

  it('renders the saved transcript with Save to project in the assistant footer and no Fleet header', async () => {
    renderWorkspace()

    const prompt = await screen.findByRole('article', { name: 'You' })
    const answer = screen.getByRole('article', { name: 'Fleet' })
    expect(await within(prompt).findByText('Summarize the report')).toBeTruthy()
    expect(await within(answer).findByText('The report covers Q3.')).toBeTruthy()
    expect(answer.querySelector('[data-slot="message-header"]')).toBeNull()
    const footer = answer.querySelector('[data-slot="message-footer"]')
    expect(footer).toBeTruthy()
    expect(within(footer as HTMLElement).getByRole('button', { name: 'Save answer 1 to project as a note' })).toBeTruthy()
  })

  it('shows the empty state with the skill hint', async () => {
    renderWorkspace(fakeApi({ getMessagePage: vi.fn(async () => page([])) }))

    expect(await screen.findByText('Start a conversation')).toBeTruthy()
    expect(screen.getByText('Type / to pin a Skill.', { exact: false })).toBeTruthy()
  })

  it('retries a failed transcript load', async () => {
    const getMessagePage = vi.fn()
      .mockRejectedValueOnce(new Error('Database unavailable'))
      .mockResolvedValueOnce(page(transcript))
    const { user } = renderWorkspace(fakeApi({ getMessagePage }))

    expect(await screen.findByText('Database unavailable')).toBeTruthy()
    expect(sendButton().disabled).toBe(true)
    await user.click(screen.getByRole('button', { name: 'Retry' }))

    expect(await screen.findByText('Summarize the report')).toBeTruthy()
    expect(getMessagePage).toHaveBeenCalledTimes(2)
  })

  describe('with older messages', () => {
    const older: FleetMessage[] = [
      { id: 'u0', role: 'user', parts: [{ type: 'text', text: 'Open the first report' }] },
      { id: 'a0', role: 'assistant', parts: [{ type: 'text', text: 'It is open.' }] },
    ]
    const pagedApi = (loadOlder: () => Promise<{ messages: FleetMessage[]; before: string | null }>) => fakeApi({
      getMessagePage: vi.fn((_id: string, before: string | null) => before
        ? loadOlder() : Promise.resolve({ messages: transcript, before: 'cursor' })) as FleetApi['getMessagePage'],
    })

    it('adds an older page above the transcript', async () => {
      const { user, api } = renderWorkspace(pagedApi(async () => page(older)))
      await user.click(await screen.findByRole('button', { name: 'Load older messages' }))

      await screen.findByText('Open the first report')
      expect(api.getMessagePage).toHaveBeenLastCalledWith('s1', 'cursor', expect.any(AbortSignal))
      expect(screen.getAllByRole('article').map(({ id }) => id)).toEqual(['exchange-u0', 'exchange-a0', 'exchange-u1', 'exchange-a1'])
      expect(screen.queryByRole('button', { name: 'Load older messages' })).toBeNull()
    })

    it('keeps the transcript when an older page fails, and loads it on the next try', async () => {
      const loadOlder = vi.fn().mockRejectedValueOnce(new Error('Older page unavailable')).mockResolvedValueOnce(page(older))
      const { user } = renderWorkspace(pagedApi(loadOlder))
      await user.click(await screen.findByRole('button', { name: 'Load older messages' }))

      expect(await screen.findByText('Older page unavailable')).toBeTruthy()
      expect(screen.getByText('Summarize the report')).toBeTruthy()
      await user.click(screen.getByRole('button', { name: 'Load older messages' }))
      expect(await screen.findByText('Open the first report')).toBeTruthy()
      expect(screen.queryByText('Older page unavailable')).toBeNull()
    })

    it('loads older pages until it reaches the linked run, then moves there', async () => {
      renderWorkspace(pagedApi(async () => page(older)), { search: '?run=a0' })

      await screen.findByText('Open the first report')
      await waitFor(() => expect(document.activeElement?.id).toBe('exchange-a0'))
    })

    it('cancels the first and older page requests when the thread closes', async () => {
      const { user, api, unmount } = renderWorkspace(pagedApi(() => new Promise(() => {})))
      await user.click(await screen.findByRole('button', { name: 'Load older messages' }))
      expect(screen.getByRole<HTMLButtonElement>('button', { name: 'Loading older messages…' }).disabled).toBe(true)

      unmount()
      const signals = vi.mocked(api.getMessagePage).mock.calls.map(([, , signal]) => signal?.aborted)
      expect(signals).toEqual([true, true])
    })
  })

  it('sends a prompt, shows run progress, and stops the run', async () => {
    const { user, onActivity, onTurnComplete, onTurnStopped, api } = renderWorkspace()
    await screen.findByText('Summarize the report')

    await user.type(composer(), 'Find the totals{Enter}')

    await waitFor(() => expect(chat.sendMessage).toHaveBeenCalledWith({ text: 'Find the totals' }, { body: { pinned_skills: [], selected_project_file_ids: [], selected_project_thread_ids: [] } }))
    expect(composer().value).toBe('')
    expect(screen.getByText('Starting run…').closest('[data-slot="status-pill"]')).toBeTruthy()
    expect(onActivity).toHaveBeenCalledWith('s1')

    chat.emit({
      status: 'streaming',
      messages: [...chat.messages, { id: 'a2', role: 'assistant', parts: [{ type: 'text', text: 'Totals are 42.' }] }],
    })
    expect(await screen.findByText('Totals are 42.')).toBeTruthy()
    expect(screen.getByText('Run in progress…').closest('[data-slot="status-pill"]')).toBeTruthy()

    const cancel = vi.fn(async () => new Response(null, { status: 204 }))
    vi.stubGlobal('fetch', cancel)
    const options = stream.createStreamingChat.mock.calls[0][0]
    options.onRun('run-1')
    await user.click(screen.getByRole('button', { name: 'Stop' }))
    expect(cancel).toHaveBeenCalledWith('/api/sessions/s1/runs/run-1/cancel', expect.objectContaining({ method: 'POST' }))
    expect(screen.getByText('Stopping…')).toBeTruthy()
    // The server owns the run, so it is only reported stopped once its last frame says so.
    expect(chat.stop).not.toHaveBeenCalled()
    expect(onTurnStopped).not.toHaveBeenCalled()

    chat.emit({ status: 'ready' })
    stream.createStreamingChat.mock.calls[0][0].onComplete()
    await waitFor(() => expect(screen.queryByText('Run in progress…')).toBeNull())
    // The effect cleanup that reports this can run just after the text is removed.
    await waitFor(() => expect(onActivity).toHaveBeenLastCalledWith(null))
    expect(onTurnComplete).toHaveBeenCalledOnce()
    expect(api.listFiles).toHaveBeenCalledTimes(2)
  })

  it('keeps following a run while the workspace is hidden', async () => {
    const { user, onActivity, setVisible } = renderWorkspace()
    await screen.findByText('Summarize the report')
    await user.type(composer(), 'Find the totals{Enter}')
    await waitFor(() => expect(chat.sendMessage).toHaveBeenCalled())

    setVisible(false)
    expect(screen.queryByRole('textbox')).toBeNull()
    act(() => chat.emit({
      status: 'ready',
      messages: [...chat.messages, { id: 'a2', role: 'assistant', parts: [{ type: 'text', text: 'Totals are 42.' }] }],
    }))
    expect(onActivity).toHaveBeenLastCalledWith(null)
    expect(chat.stop).not.toHaveBeenCalled()

    setVisible(true)
    expect(await screen.findByText('Totals are 42.')).toBeTruthy()
    expect(screen.queryByText('Run in progress…')).toBeNull()
  })

  it('sends pinned skills with the prompt', async () => {
    const { user } = renderWorkspace()
    await screen.findByText('Summarize the report')

    await user.type(composer(), 'Use /pdf')
    await user.keyboard('{Enter}')
    await user.keyboard('now{Enter}')

    await waitFor(() => expect(chat.sendMessage).toHaveBeenCalledWith(
      { text: 'Use /pdf-reader now' }, { body: { pinned_skills: ['pdf-reader'], selected_project_file_ids: [], selected_project_thread_ids: [] } },
    ))
  })

  describe('with model settings', () => {
    const model = (changes: Partial<ChatModel> = {}) => ({
      id: 'openai/gpt-5', label: 'GPT-5', efforts: ['low', 'high'], effort: 'low', ...changes,
    }) as ChatModel

    async function chooseHighEffort(user: ReturnType<typeof userEvent.setup>) {
      await user.click(await screen.findByRole('combobox', { name: 'Model: GPT-5, thinking effort: Low' }))
      const effortSlider = await screen.findByRole('slider', { name: 'Thinking effort' })
      effortSlider.focus()
      await user.keyboard('{End}')
      return effortSlider
    }

    it('holds sending until the model loads, and reads it again when the window regains focus', async () => {
      let resolveModel!: (value: ChatModel) => void
      const getChatModel = vi.fn()
        .mockImplementationOnce(() => new Promise<ChatModel>((resolve) => { resolveModel = resolve }))
        .mockResolvedValue(model({ label: 'GPT-5 mini' }))
      const { user } = renderWorkspace(fakeApi({ getChatModel }))
      await screen.findByText('Summarize the report')
      await user.type(composer(), 'Hello')
      expect(sendButton().disabled).toBe(true)

      resolveModel(model())
      await waitFor(() => expect(sendButton().disabled).toBe(false))
      expect(screen.getByRole('combobox', { name: 'Model: GPT-5, thinking effort: Low' })).toBeTruthy()

      fireEvent.focus(window)
      expect(await screen.findByRole('combobox', { name: 'Model: GPT-5 mini, thinking effort: Low' })).toBeTruthy()
    })

    it('saves the thinking effort and holds sending until the save finishes', async () => {
      let finishSave!: (value: Session) => void
      const onChatSettingsChange = vi.fn(() => new Promise<Session>((resolve) => { finishSave = resolve }))
      const getChatModel = vi.fn().mockResolvedValueOnce(model()).mockResolvedValue(model({ effort: 'high' }))
      const { user } = renderWorkspace(fakeApi({ getChatModel }), { onChatSettingsChange })
      await screen.findByText('Summarize the report')
      await user.type(composer(), 'Hello')
      const effortSlider = await chooseHighEffort(user)

      expect(onChatSettingsChange).toHaveBeenCalledWith({ reasoning_override: { model: 'openai/gpt-5', effort: 'high' } })
      await waitFor(() => expect(sendButton().disabled).toBe(true))
      expect(document.activeElement).toBe(effortSlider)

      finishSave(session)
      await waitFor(() => expect(sendButton().disabled).toBe(false))
      expect(await screen.findByRole('combobox', { name: 'Model: GPT-5, thinking effort: High' })).toBeTruthy()
    })

    it('reports a failed save and reads the stored model again', async () => {
      const getChatModel = vi.fn().mockResolvedValueOnce(model()).mockResolvedValue(model({ effort: 'high' }))
      const onChatSettingsChange = vi.fn(async () => { throw new Error('Settings unavailable') })
      const { user } = renderWorkspace(fakeApi({ getChatModel }), { onChatSettingsChange })
      await chooseHighEffort(user)

      expect(await screen.findByText('Settings unavailable')).toBeTruthy()
      expect(await screen.findByRole('combobox', { name: 'Model: GPT-5, thinking effort: High' })).toBeTruthy()
      expect(getChatModel).toHaveBeenCalledTimes(2)
    })
  })

  it('ignores uploads while a turn is active', async () => {
    const { user, api } = renderWorkspace()
    await screen.findByText('Summarize the report')

    await user.type(composer(), 'Hello{Enter}')
    await waitFor(() => expect(chat.sendMessage).toHaveBeenCalled())
    await user.upload(screen.getByLabelText('Attach workspace files'), new File(['a'], 'a.csv'))

    expect(api.uploadFile).not.toHaveBeenCalled()
  })

  it('disables model retry until a failed upload is dismissed', async () => {
    chat = fakeChat(transcript)
    chat.sendMessage.mockRejectedValueOnce(new Error('Choose another model and retry'))
    stream.createStreamingChat.mockReturnValueOnce(chat)
    const { user } = renderWorkspace(fakeApi({ uploadFile: vi.fn().mockRejectedValue(new Error('Upload failed')) }))
    await screen.findByText('Summarize the report')
    await user.type(composer(), 'Hello{Enter}')
    const retry = await screen.findByRole<HTMLButtonElement>('button', { name: 'Retry last request with selected model' })
    expect(retry.disabled).toBe(false)

    await user.upload(screen.getByLabelText('Attach workspace files'), new File(['a'], 'a.csv'))
    const dismiss = await screen.findByRole('button', { name: 'Dismiss a.csv' })
    expect(retry.disabled).toBe(true)
    await user.click(dismiss)
    expect(retry.disabled).toBe(false)
  })

  it('blocks sending until an upload finishes', async () => {
    let finishUpload!: (file: WorkspaceFile) => void
    const uploadFile = vi.fn(() => new Promise<WorkspaceFile>((resolve) => {
      finishUpload = resolve
    }))
    const { user, onFilesUploaded } = renderWorkspace(fakeApi({ uploadFile }))
    await screen.findByText('Summarize the report')

    await user.upload(screen.getByLabelText('Attach workspace files'), new File(['a'], 'a.csv'))
    await user.type(composer(), 'Read the file{Enter}')

    expect(uploadFile).toHaveBeenCalledOnce()
    expect(sendButton().disabled).toBe(true)
    expect(stream.createStreamingChat).not.toHaveBeenCalled()

    finishUpload(uploadedFile('a.csv'))
    await waitFor(() => expect(sendButton().disabled).toBe(false))
    expect(onFilesUploaded).toHaveBeenCalledOnce()

    await user.click(sendButton())
    await waitFor(() => expect(chat.sendMessage).toHaveBeenCalledWith({ text: 'Read the file' }, expect.anything()))
  })

  describe('Files panel', () => {
    const longMessage: FleetMessage = { id: 'u1', role: 'user', parts: [{ type: 'text', text: 'long '.repeat(20_000) }] }
    const artifact = { ...uploadedFile('total.csv'), path: 'artifacts/total.csv', kind: 'artifact' as const }
    const panelToggle = () => screen.getByRole('button', { name: 'Toggle Files panel' })
    const press = async (user: ReturnType<typeof userEvent.setup>, element: HTMLElement) => {
      element.focus()
      await user.keyboard('{Enter}')
    }
    let resize = () => {}

    /** Every box is one unit wide, so the panel cannot dock. */
    const makeNarrow = () => vi.spyOn(Element.prototype, 'getBoundingClientRect').mockReturnValue(new DOMRect(0, 0, 1, 1))

    beforeEach(() => {
      const observers = new Set<(entries: []) => void>()
      resize = () => act(() => observers.forEach((notify) => notify([])))
      vi.stubGlobal('ResizeObserver', class {
        notify: (entries: []) => void
        constructor(callback: (entries: []) => void) {
          this.notify = callback
        }
        observe() { observers.add(this.notify) }
        unobserve() {}
        disconnect() { observers.delete(this.notify) }
      })
      // jsdom has no layout, so it does not implement this.
      Element.prototype.checkVisibility ??= () => true
    })

    afterEach(() => {
      vi.restoreAllMocks()
      vi.unstubAllGlobals()
    })

    it('returns focus to the panel button when the docked panel closes and opens', async () => {
      const { user } = renderWorkspace(fakeApi(), { dock: true })
      await screen.findByText('Summarize the report')
      expect(screen.getByRole('complementary', { name: 'Workspace files' })).toBeTruthy()

      await press(user, panelToggle())
      expect(screen.queryByRole('complementary', { name: 'Workspace files' })).toBeNull()
      expect(document.activeElement).toBe(panelToggle())
      await press(user, panelToggle())
      expect(screen.getByRole('complementary', { name: 'Workspace files' })).toBeTruthy()
      expect(document.activeElement).toBe(panelToggle())
    })

    it('returns to the message after its docked preview closes', async () => {
      const { user } = renderWorkspace(fakeApi({ getMessagePage: vi.fn(async () => page([longMessage])) }), { dock: true })
      await press(user, await screen.findByRole('button', { name: 'Open in Workspace' }))
      await press(user, await screen.findByRole('button', { name: 'Close inline message preview' }))

      expect(screen.queryByRole('region', { name: 'Inline message preview' })).toBeNull()
      expect(document.activeElement).toBe(screen.getByRole('button', { name: 'Open in Workspace' }))
    })

    it('returns to the message after its drawer preview closes', async () => {
      makeNarrow()
      const { user } = renderWorkspace(fakeApi({ getMessagePage: vi.fn(async () => page([longMessage])) }))
      await press(user, await screen.findByRole('button', { name: 'Open in Workspace' }))
      const drawer = await screen.findByRole('dialog', { name: 'Workspace' })
      await press(user, within(drawer).getByRole('button', { name: 'Back to chat' }))

      await waitFor(() => expect(screen.queryByRole('dialog', { name: 'Workspace' })).toBeNull())
      await waitFor(() => expect(document.activeElement).toBe(screen.getByRole('button', { name: 'Open in Workspace' })))
    })

    it('keeps an open thread file when the window narrows', async () => {
      const { user } = renderWorkspace(fakeApi({
        listFiles: vi.fn(async () => [artifact]), getFile: vi.fn(async () => new Response('a,b')),
      }), { dock: true })
      await press(user, await screen.findByRole('button', { name: 'Draft artifacts' }))
      await press(user, await screen.findByRole('button', { name: /^Preview artifacts\/total\.csv/ }))
      await screen.findByRole('region', { name: 'File preview' })

      makeNarrow()
      resize()
      const drawer = await screen.findByRole('dialog', { name: 'Workspace' })
      expect(await within(drawer).findByRole('region', { name: 'File preview' })).toBeTruthy()
      await waitFor(() => expect(drawer.contains(document.activeElement)).toBe(true))
    })

    it('keeps focus on the same control when the window narrows', async () => {
      const { user } = renderWorkspace(fakeApi(), { dock: true })
      await press(user, await screen.findByRole('tab', { name: 'Context' }))
      expect(document.activeElement).toBe(screen.getByRole('tab', { name: 'Context' }))

      makeNarrow()
      resize()
      const drawer = await screen.findByRole('dialog', { name: 'Workspace' })
      await waitFor(() => expect(document.activeElement).toBe(within(drawer).getByRole('tab', { name: 'Context' })))
    })

    it('closes the dock without opening the drawer when narrowing with no active file or focus', async () => {
      renderWorkspace(fakeApi(), { dock: true })
      await screen.findByRole('complementary', { name: 'Workspace files' })
      expect(document.activeElement).toBe(document.body)

      makeNarrow()
      resize()
      await waitFor(() => expect(screen.queryByRole('complementary', { name: 'Workspace files' })).toBeNull())
      expect(screen.queryByRole('dialog', { name: 'Workspace' })).toBeNull()
    })

    it('closes the dock without opening the drawer when Settings is open', async () => {
      const { user } = renderWorkspace(fakeApi({
        listFiles: vi.fn(async () => [artifact]), getFile: vi.fn(async () => new Response('a,b')),
      }), { dock: true, settingsOpen: true })
      await press(user, await screen.findByRole('button', { name: 'Draft artifacts' }))
      await press(user, await screen.findByRole('button', { name: /^Preview artifacts\/total\.csv/ }))
      await screen.findByRole('region', { name: 'File preview' })

      makeNarrow()
      resize()
      await waitFor(() => expect(screen.queryByRole('complementary', { name: 'Workspace files' })).toBeNull())
      expect(screen.queryByRole('dialog', { name: 'Workspace' })).toBeNull()
    })

    it('confirms leaving a dirty docked thread file and clears clean edit mode on navigation', async () => {
      const note = uploadedFile('note.md')
      const api = fakeApi({
        listFiles: vi.fn(async () => [note]),
        getFile: vi.fn(async () => new Response('# Notes\n')),
      })
      const { user } = renderWorkspace(api, { dock: true })
      await press(user, await screen.findByRole('button', { name: 'Workspace' }))
      await press(user, await screen.findByRole('button', { name: 'files' }))
      await press(user, await screen.findByRole('button', { name: /^Preview files\/note\.md/ }))
      await screen.findByRole('region', { name: 'File preview' })

      // Leaving a clean file in edit mode exits edit mode cleanly on reopen.
      await press(user, await screen.findByRole('button', { name: 'Edit' }))
      await screen.findByRole('textbox', { name: 'Markdown document editor' })
      await press(user, screen.getByRole('button', { name: 'files' }))
      await waitFor(() => expect(screen.queryByRole('region', { name: 'File preview' })).toBeNull())
      await waitFor(() => expect(screen.queryByRole('alertdialog')).toBeNull())

      await press(user, await screen.findByRole('button', { name: /^Preview files\/note\.md/ }))
      await press(user, await screen.findByRole('button', { name: 'Edit' }))
      await press(user, await screen.findByRole('button', { name: 'Source' }))
      const sourceBox = await screen.findByRole<HTMLTextAreaElement>('textbox', { name: 'Markdown source editor' })
      sourceBox.focus()
      await user.type(sourceBox, '\nUnsaved draft', { skipClick: true })
      expect(await screen.findByText('Unsaved')).toBeTruthy()

      await press(user, screen.getByRole('button', { name: 'files' }))
      const dialog = await screen.findByRole('alertdialog', { name: 'Discard unsaved changes?' })
      expect(dialog.textContent).toContain('Leaving this file will discard your unsaved edits.')
      await press(user, within(dialog).getByRole('button', { name: 'Discard' }))

      await waitFor(() => expect(screen.queryByRole('region', { name: 'File preview' })).toBeNull())
      await waitFor(() => expect(screen.queryByRole('alertdialog')).toBeNull())
    })
  })

  describe('in a project', () => {
    const project: Project = { id: 'p1', name: 'Quarterly', revision: 3, archived_at: null, created_at: '2026-11-01T00:00:00Z', instructions: '', skill_allowlist: null, default_pins: [], policy_version: 0 }
    const projectSession = { ...session, project_id: 'p1' }
    const saved = (changes: Partial<ProjectFile>): ProjectFile => ({
      id: 'v1', project_id: 'p1', path: 'sources/data.csv', revision: 1,
      sha256: 'a'.repeat(64), size_bytes: 12, source_kind: 'input', source_session_id: 's0', source_file_id: 'f0',
      source_run_id: null, dependency_ids: null, created_at: '2026-11-01T00:00:00Z', freshness: 'source', ...changes,
    })
    const heads = [
      saved({}),
      saved({ id: 'v2', path: 'results/total.md', revision: 2, source_kind: 'artifact', freshness: 'stale', dependency_ids: ['v0'] }),
    ]
    const projectApi = (overrides: Partial<FleetApi> = {}) => fakeApi({
      listSkills: vi.fn(async () => []),
      projectSkills: vi.fn(async () => []),
      searchProject: vi.fn(async () => []),
      listMemories: vi.fn(async () => []),
      listProjectFiles: vi.fn(async () => ({ revision: 3, files: heads })),
      getProjectFile: vi.fn(async () => new Response('a,b')),
      saveProjectFile: vi.fn(async (_id: string, save: { path: string }) => saved({ id: 'v3', path: save.path, revision: 4 })),
      ...overrides,
    })

    // The resize group claims pointer presses in jsdom, so the keyboard opens rows.
    async function openRow(user: ReturnType<typeof userEvent.setup>, name: string | RegExp) {
      (await screen.findByRole('button', { name })).focus()
      await user.keyboard('{Enter}')
    }

    const trail = () => within(screen.getByRole('navigation', { name: 'Context path' })).getAllByRole('listitem').map((step) => step.textContent)

    async function openProjectTab(user: ReturnType<typeof userEvent.setup>) {
      await user.click(await screen.findByRole('tab', { name: 'Context' }))
    }

    it('previews project files from the default Context view', async () => {
      const { user, api } = renderWorkspace(projectApi(), { session: projectSession, project, dock: true })
      await openRow(user, 'sources')
      await openRow(user, 'Preview sources/data.csv')
      await waitFor(() => expect(api.getProjectFile).toHaveBeenCalledWith('p1', 'v1', expect.any(AbortSignal)))
      expect(await screen.findByRole('heading', { name: 'Revision 1 · 12 B' })).toBeTruthy()
      expect(trail()).toEqual(['All files', 'sources', 'data.csv'])
      expect(document.activeElement?.textContent).toBe('data.csv')

      // Each step back returns focus to the row that led down.
      await openRow(user, 'sources')
      expect(document.activeElement).toBe(screen.getByRole('button', { name: 'Preview sources/data.csv' }))
      expect(screen.queryByRole('heading', { name: 'Revision 1 · 12 B' })).toBeNull()
      await openRow(user, 'All files')
      expect(document.activeElement).toBe(screen.getByRole('button', { name: 'sources' }))
      expect(trail()).toEqual(['All files'])
    })

    it('browses the thread workspace below the project context', async () => {
      const api = projectApi({
        listFiles: vi.fn(async () => [{ ...uploadedFile('total.csv'), path: 'artifacts/total.csv', kind: 'artifact' as const }]),
        getFile: vi.fn(async () => new Response('a,b')),
      })
      const { user } = renderWorkspace(api, { session: projectSession, project, dock: true })
      await openRow(user, 'Draft artifacts')
      await openRow(user, 'Preview artifacts/total.csv')
      expect(trail()).toEqual(['All files', 'Workspace', 'artifacts', 'total.csv'])
      expect(await screen.findByRole('button', { name: 'Save artifacts/total.csv to project' })).toBeTruthy()
      await openRow(user, 'Workspace')
      expect(document.activeElement).toBe(screen.getByRole('button', { name: 'artifacts' }))
    })

    it('searches the project from Context and opens a hit', async () => {
      const searchProject = vi.fn(async (_id: string, query?: string) => query
        ? [{ kind: 'file', id: 'v2', title: 'results/total.md', snippet: 'Total 30', link: null }] : [])
      const { user } = renderWorkspace(projectApi({ searchProject } as unknown as Partial<FleetApi>), { session: projectSession, project, dock: true })
      await openRow(user, 'Search project context')
      const field = screen.getByRole('searchbox', { name: 'Search project context' })
      field.focus()
      await user.type(field, 'total', { skipClick: true })
      const hits = await screen.findByRole('list', { name: 'Search results' })
      within(hits).getByRole('button').focus()
      await user.keyboard('{Enter}')
      expect(trail()).toEqual(['All files', 'results', 'total.md'])
      expect(screen.queryByRole('searchbox', { name: 'Search project context' })).toBeNull()
    })

    it('finds files by part of their path, which project search does not match', async () => {
      const { user } = renderWorkspace(projectApi(), { session: projectSession, project, dock: true })
      await openRow(user, 'Search project context')
      const field = screen.getByRole('searchbox', { name: 'Search project context' })
      field.focus()
      await user.type(field, 'dat', { skipClick: true })
      const hits = await screen.findByRole('list', { name: 'Search results' })
      within(hits).getByRole('button', { name: 'sources/data.csv' }).focus()
      await user.keyboard('{Enter}')
      expect(trail()).toEqual(['All files', 'sources', 'data.csv'])
    })

    it('reports a failed search without claiming there are no matches', async () => {
      const searchProject = vi.fn(async (_id: string, query?: string) => {
        if (query) throw new Error('Search is down')
        return []
      })
      const { user } = renderWorkspace(projectApi({ searchProject }), { session: projectSession, project, dock: true })
      await openRow(user, 'Search project context')
      const field = screen.getByRole('searchbox', { name: 'Search project context' })
      field.focus()
      await user.type(field, 'zebra', { skipClick: true })
      expect(await screen.findByText('Search is down')).toBeTruthy()
      expect(screen.queryByText(/No matches/)).toBeNull()

      await user.clear(field)
      await user.type(field, 'total', { skipClick: true })
      expect(within(await screen.findByRole('list', { name: 'Search results' })).getByRole('button', { name: 'results/total.md' })).toBeTruthy()
      expect(screen.getByText('Search is down')).toBeTruthy()
    })

    it('keeps memories and Skills when the conversations cannot load', async () => {
      const searchProject = vi.fn(async () => { throw new Error('Search is down') })
      const { user } = renderWorkspace(projectApi({ searchProject }), { session: projectSession, project, dock: true })
      await openRow(user, 'Memories')
      expect(await screen.findByRole('link', { name: 'Thread memories' })).toBeTruthy()
      expect(screen.queryByText('Search is down')).toBeNull()
      await openRow(user, 'All files')
      await openRow(user, 'Recent conversations')
      expect(await screen.findByText('Search is down')).toBeTruthy()
    })

    it('does not call a project empty when its files cannot load', async () => {
      const listProjectFiles = vi.fn(async () => { throw new Error('Files are down') })
      const listMemories = vi.fn(async () => { throw new Error('Memories are down') })
      renderWorkspace(projectApi({ listProjectFiles, listMemories }), { session: projectSession, project, dock: true })
      expect(await screen.findByText('Files are down')).toBeTruthy()
      expect(screen.queryByText(/Nothing saved yet/)).toBeNull()
      expect(await screen.findAllByText('Unavailable')).toHaveLength(2)
    })

    it('lists what a finished turn shared, and nothing from earlier turns', async () => {
      const older = saved({ id: 'v3', path: 'results/old.xlsx', source_kind: 'artifact', source_run_id: 'a1' })
      const result = saved({ id: 'v4', path: 'results/summary.xlsx', revision: 4, source_kind: 'artifact', source_run_id: 'a2' })
      const listProjectFiles = vi.fn()
        .mockResolvedValueOnce({ revision: 3, files: [older] })
        .mockResolvedValue({ revision: 4, files: [older, result] })
      const { user, onPublished } = renderWorkspace(projectApi({ listProjectFiles }), { session: projectSession, project })
      await screen.findByText('Summarize the report')
      await waitFor(() => expect(onPublished).toHaveBeenCalledWith('p1', 3))
      expect(screen.queryByRole('region', { name: 'Thread results' })).toBeNull()

      composer().focus()
      await user.type(composer(), 'Build summary{Enter}', { skipClick: true })
      await waitFor(() => expect(chat.sendMessage).toHaveBeenCalled())
      act(() => {
        chat.emit({
          status: 'ready',
          messages: [...chat.messages, { id: 'a2', role: 'assistant', parts: [{ type: 'text', text: 'Summary ready.' }] }],
        })
        stream.createStreamingChat.mock.calls[0][0].onComplete()
      })

      const results = await screen.findByRole('region', { name: 'Thread results' })
      expect(within(results).getAllByRole('listitem').map((item) => item.textContent)).toEqual([
        'results/summary.xlsxShared with project',
      ])
      expect(onPublished).toHaveBeenCalledWith('p1', 4)
    })

    it('forwards ProjectFilePage revision to onPublished and puts thread title after revision and freshness', async () => {
      const sourceThread: Session = { ...projectSession, id: 's0', title: 'Quarterly import' }
      const { user, onPublished } = renderWorkspace(projectApi(), {
        session: projectSession, project, threads: [projectSession, sourceThread], dock: true,
      })
      await waitFor(() => expect(onPublished).toHaveBeenCalledWith('p1', 3))
      await openRow(user, 'sources')
      const row = await screen.findByRole('button', { name: 'Preview sources/data.csv' })
      const described = document.getElementById(row.getAttribute('aria-describedby') ?? '')?.textContent ?? ''
      expect(described).toContain('Revision 1 · Quarterly import')

      cleanup()
      const fallback = renderWorkspace(projectApi(), { session: projectSession, project, dock: true })
      await openRow(fallback.user, 'sources')
      const fallbackRow = await screen.findByRole('button', { name: 'Preview sources/data.csv' })
      const fallbackDesc = document.getElementById(fallbackRow.getAttribute('aria-describedby') ?? '')?.textContent ?? ''
      expect(fallbackDesc).toContain('Revision 1 · Thread s0')
    })

    it('offers the newer revision of the open file after a refresh', async () => {
      const listProjectFiles = vi.fn(async () => ({ revision: 3, files: heads }))
      const { user } = renderWorkspace(projectApi({ listProjectFiles }), { session: projectSession, project, dock: true })
      await openRow(user, 'sources')
      await openRow(user, 'Preview sources/data.csv')
      expect(await screen.findByRole('heading', { name: 'Revision 1 · 12 B' })).toBeTruthy()

      listProjectFiles.mockResolvedValue({ revision: 4, files: [saved({ id: 'v4', revision: 4 }), heads[1]] })
      await openRow(user, 'Refresh project files')
      expect(await screen.findByText('Revision 4 is available')).toBeTruthy()
      await openRow(user, 'Show latest')
      expect(await screen.findByRole('heading', { name: 'Revision 4 · 12 B' })).toBeTruthy()
      expect(screen.queryByText('Revision 4 is available')).toBeNull()
      expect(document.activeElement?.textContent).toBe('data.csv')
    })

    it('confirms Recompute before replacing a Skill draft and removing the report', async () => {
      const { user } = renderWorkspace(projectApi(), { session: projectSession, project, dock: true, skillDraft: 'Write a skill' })
      await openRow(user, 'results')
      await openRow(user, 'Use results/total.md in the next message')
      await openRow(user, 'Preview results/total.md')
      await openRow(user, 'Recompute')
      await screen.findByRole('alertdialog', { name: 'Replace skill draft?' })
      await user.keyboard('{Escape}')
      await waitFor(() => expect(screen.queryByRole('alertdialog')).toBeNull())
      expect(composer().value).toBe('Write a skill')
      expect(screen.getByRole('list', { name: 'Project files for the next message' })).toBeTruthy()
      await openRow(user, 'Recompute')
      await openRow(user, 'Replace draft')
      await waitFor(() => expect(document.activeElement).toBe(composer()))
      expect(composer().value).toContain('Recompute results/total.md')
      expect(screen.queryByRole('list', { name: 'Project files for the next message' })).toBeNull()
      await user.keyboard('{Enter}')
      await waitFor(() => expect(chat.sendMessage).toHaveBeenCalledWith(
        expect.anything(), { body: { pinned_skills: [], selected_project_file_ids: [], selected_project_thread_ids: [] } },
      ))
    })

    it('keeps skill-draft replacement enabled when not leaving an active edit even while another edit saves', async () => {
      editorDraftsMock.externalSavingKey = 'project:other'
      try {
        const { user } = renderWorkspace(projectApi(), { session: projectSession, project, dock: true, skillDraft: 'Write a skill' })
        await openRow(user, 'results')
        await openRow(user, 'More options for results/total.md')
        ;(await screen.findByRole('menuitem', { name: 'Recompute' })).focus()
        await user.keyboard('{Enter}')
        const rowDialog = await screen.findByRole('alertdialog', { name: 'Replace skill draft?' })
        expect(rowDialog.textContent).not.toContain('Leaving this file will discard your unsaved edits.')
        expect(within(rowDialog).getByRole<HTMLButtonElement>('button', { name: 'Replace draft' }).disabled).toBe(false)
        await user.keyboard('{Escape}')
        await waitFor(() => expect(screen.queryByRole('alertdialog')).toBeNull())

        await openRow(user, 'Preview results/total.md')
        await openRow(user, 'Recompute')
        const dialog = await screen.findByRole('alertdialog', { name: 'Replace skill draft?' })
        const replaceButton = within(dialog).getByRole<HTMLButtonElement>('button', { name: 'Replace draft' })
        expect(replaceButton.disabled).toBe(false)
        await openRow(user, 'Replace draft')
        await waitFor(() => expect(document.activeElement).toBe(composer()))
        expect(composer().value).toContain('Recompute results/total.md')
      } finally {
        editorDraftsMock.externalSavingKey = null
      }
    })

    it('confirms leaving a dirty edit and disables Discard while the active edit is saving', async () => {
      let rejectSave!: (reason: Error) => void
      const saveProjectFileVersion = vi.fn(() => new Promise<ProjectFile>((_resolve, reject) => {
        rejectSave = reject
      }))
      const api = projectApi({
        getProjectFile: vi.fn(async () => new Response('# Total\n')),
        saveProjectFileVersion,
      })
      const { user } = renderWorkspace(api, { session: projectSession, project, dock: true })
      await openRow(user, 'results')
      await openRow(user, 'Preview results/total.md')
      await openRow(user, 'Edit')
      await openRow(user, 'Source')
      const sourceBox = await screen.findByRole<HTMLTextAreaElement>('textbox', { name: 'Markdown source editor' })
      sourceBox.focus()
      await user.type(sourceBox, '\nUpdated line', { skipClick: true })
      expect(await screen.findByText('Unsaved')).toBeTruthy()

      await openRow(user, 'results')
      const dirtyDialog = await screen.findByRole('alertdialog', { name: 'Discard unsaved changes?' })
      expect(within(dirtyDialog).getByRole<HTMLButtonElement>('button', { name: 'Discard' }).disabled).toBe(false)
      await user.keyboard('{Escape}')
      await waitFor(() => expect(screen.queryByRole('alertdialog')).toBeNull())
      expect(screen.getByText('Unsaved')).toBeTruthy()

      await openRow(user, 'Save')
      await waitFor(() => expect(saveProjectFileVersion).toHaveBeenCalledOnce())
      await openRow(user, 'results')
      const savingDialog = await screen.findByRole('alertdialog', { name: 'Discard unsaved changes?' })
      expect(within(savingDialog).getByRole<HTMLButtonElement>('button', { name: 'Discard' }).disabled).toBe(true)
      await openRow(user, 'Keep editing')
      await waitFor(() => expect(screen.queryByRole('alertdialog')).toBeNull())

      act(() => rejectSave(new Error('Save failed')))
      expect(await screen.findByText('Save failed')).toBeTruthy()

      await openRow(user, 'results')
      const afterDialog = await screen.findByRole('alertdialog', { name: 'Discard unsaved changes?' })
      expect(within(afterDialog).getByRole<HTMLButtonElement>('button', { name: 'Discard' }).disabled).toBe(false)
      await openRow(user, 'Discard')
      await waitFor(() => expect(screen.queryByRole('alertdialog')).toBeNull())
      expect(await screen.findByRole('button', { name: 'Preview results/total.md' })).toBeTruthy()
    })

    it('keeps Discard enabled when leaving a dirty edit while another file is saving', async () => {
      editorDraftsMock.externalSavingKey = 'project:other-file'
      try {
        const api = projectApi({ getProjectFile: vi.fn(async () => new Response('# Total\n')) })
        const { user } = renderWorkspace(api, { session: projectSession, project, dock: true })
        await openRow(user, 'results')
        await openRow(user, 'Preview results/total.md')
        await openRow(user, 'Edit')
        await openRow(user, 'Source')
        const sourceBox = await screen.findByRole<HTMLTextAreaElement>('textbox', { name: 'Markdown source editor' })
        sourceBox.focus()
        await user.type(sourceBox, '\nUnsaved edit', { skipClick: true })
        expect(await screen.findByText('Unsaved')).toBeTruthy()

        await openRow(user, 'results')
        const dialog = await screen.findByRole('alertdialog', { name: 'Discard unsaved changes?' })
        expect(within(dialog).getByRole<HTMLButtonElement>('button', { name: 'Discard' }).disabled).toBe(false)
        await openRow(user, 'Discard')
        await waitFor(() => expect(screen.queryByRole('alertdialog')).toBeNull())
        expect(await screen.findByRole('button', { name: 'Preview results/total.md' })).toBeTruthy()
      } finally {
        editorDraftsMock.externalSavingKey = null
      }
    })

    it('auto-dismisses the discard dialog when an in-flight save finishes cleanly', async () => {
      let resolveSave!: (file: ProjectFile) => void
      const saveProjectFileVersion = vi.fn(() => new Promise<ProjectFile>((resolve) => {
        resolveSave = resolve
      }))
      const api = projectApi({
        getProjectFile: vi.fn(async () => new Response('# Total\n')),
        saveProjectFileVersion,
      })
      const { user } = renderWorkspace(api, { session: projectSession, project, dock: true })
      await openRow(user, 'results')
      await openRow(user, 'Preview results/total.md')
      await openRow(user, 'Edit')
      await openRow(user, 'Source')
      const sourceBox = await screen.findByRole<HTMLTextAreaElement>('textbox', { name: 'Markdown source editor' })
      sourceBox.focus()
      await user.type(sourceBox, '\nSaved edit', { skipClick: true })
      expect(await screen.findByText('Unsaved')).toBeTruthy()

      await openRow(user, 'Save')
      await waitFor(() => expect(saveProjectFileVersion).toHaveBeenCalledOnce())
      await openRow(user, 'results')
      const dialog = await screen.findByRole('alertdialog', { name: 'Discard unsaved changes?' })
      expect(within(dialog).getByRole<HTMLButtonElement>('button', { name: 'Discard' }).disabled).toBe(true)

      act(() => resolveSave(saved({ id: 'v4', path: 'results/total.md', revision: 4, source_kind: 'edit' })))
      await waitFor(() => expect(screen.queryByRole('alertdialog')).toBeNull())
      expect(await screen.findByRole('button', { name: 'Preview results/total.md' })).toBeTruthy()
    })

    it('drops an older revision on Recompute and allows explicit reattachment', async () => {
      const older = { ...heads[1], id: 'old', revision: 1 }
      const api = projectApi({
        listProjectFiles: async (_, options) => ({ revision: 3, files: options?.path ? [heads[1], older] : heads }),
      })
      const { user } = renderWorkspace(api, { session: projectSession, project, dock: true })
      await openRow(user, 'results')
      async function pickOlder() {
        await openRow(user, 'Preview results/total.md')
        await openRow(user, 'Show versions of results/total.md')
        await openRow(user, 'Use revision 1 of results/total.md in the next message')
      }
      await pickOlder()
      await openRow(user, 'Recompute')
      await waitFor(() => expect(document.activeElement).toBe(composer()))
      expect(screen.queryByRole('list', { name: 'Project files for the next message' })).toBeNull()
      await pickOlder()
      composer().focus()
      await user.keyboard('{Enter}')
      await waitFor(() => expect(chat.sendMessage).toHaveBeenCalledWith(
        expect.anything(), { body: { pinned_skills: [], selected_project_file_ids: ['old'], selected_project_thread_ids: [] } },
      ))
    })

    it('moves to the composer after Recompute from a row menu', async () => {
      const { user } = renderWorkspace(projectApi(), { session: projectSession, project, dock: true })
      await screen.findByText('Summarize the report')
      await openRow(user, 'results')
      await openRow(user, 'More options for results/total.md')
      ;(await screen.findByRole('menuitem', { name: 'Recompute' })).focus()
      await user.keyboard('{Enter}')
      await waitFor(() => expect(screen.queryByRole('menu')).toBeNull())
      await waitFor(() => expect(document.activeElement).toBe(composer()))
      expect(composer().value).toMatch(/^Recompute results\/total\.md/)
    })

    it('closes the drawer and moves to the composer after Recompute', async () => {
      const narrow = vi.spyOn(Element.prototype, 'getBoundingClientRect').mockReturnValue(new DOMRect(0, 0, 1, 1))
      try {
        const { user } = renderWorkspace(projectApi(), { session: projectSession, project })
        await screen.findByText('Summarize the report')
        await openRow(user, 'Toggle Files panel')
        await screen.findByRole('dialog', { name: 'Workspace' })
        await openRow(user, 'results')
        await openRow(user, 'Preview results/total.md')
        await openRow(user, 'Recompute')

        await waitFor(() => expect(screen.queryByRole('dialog', { name: 'Workspace' })).toBeNull())
        await waitFor(() => expect(document.activeElement).toBe(composer()))
        expect(composer().value).toMatch(/^Recompute results\/total\.md/)
      } finally {
        narrow.mockRestore()
      }
    })

    it('takes no new threads or instruction edits in an archived project', async () => {
      const archived = { ...project, archived_at: '2026-12-01T00:00:00Z' }
      const { user } = renderWorkspace(projectApi(), { session: projectSession, project: archived, threads: [projectSession], dock: true })
      await openRow(user, /^Instructions/)
      expect(screen.getByText('No project instructions yet.')).toBeTruthy()
      expect(screen.queryByRole('link', { name: 'Edit in project' })).toBeNull()
      await user.click(screen.getByRole('tab', { name: 'Threads' }))
      expect(await screen.findByRole('link', { name: /Research/ })).toBeTruthy()
      expect(screen.queryByRole('button', { name: 'New thread' })).toBeNull()
    })

    it('selects saved files for the next message and shows freshness', async () => {
      const { user } = renderWorkspace(projectApi(), { session: projectSession, project, dock: true })
      await screen.findByText('Summarize the report')
      await openProjectTab(user)

      expect(await screen.findByText('1 file · 1 with a changed source')).toBeTruthy()
      await openRow(user, 'results')
      expect(screen.getByText('Source changed')).toBeTruthy()
      await openRow(user, 'Preview results/total.md')
      expect(await screen.findByText('Source changed since this result')).toBeTruthy()
      expect(screen.getByRole('button', { name: 'Recompute' })).toBeTruthy()
      await openRow(user, 'All files')
      await openRow(user, 'sources')
      await user.click(screen.getByRole('button', { name: 'Use sources/data.csv in the next message' }))
      expect(screen.getByRole('button', { name: 'Remove sources/data.csv from the next message' }).getAttribute('aria-pressed')).toBe('true')

      const chips = await screen.findByRole('list', { name: 'Project files for the next message' })
      expect(within(chips).getByText('sources/data.csv')).toBeTruthy()
      // The resize group claims pointer presses in jsdom, so focus the composer directly.
      composer().focus()
      await user.type(composer(), 'Total the rows{Enter}', { skipClick: true })

      await waitFor(() => expect(chat.sendMessage).toHaveBeenCalledWith(
        { text: 'Total the rows' }, { body: { pinned_skills: [], selected_project_file_ids: ['v1'], selected_project_thread_ids: [] } },
      ))
      await waitFor(() => expect(screen.queryByRole('list', { name: 'Project files for the next message' })).toBeNull())
    })

    it('refers to another thread of the project picked after @', async () => {
      const current = { ...projectSession, title: 'Totals recap', last_run_status: 'completed' as const }
      const threads: Session[] = [
        current,
        { ...projectSession, id: 's0', title: 'Totals import', last_run_status: 'completed' },
        { ...projectSession, id: 's9', title: 'Totals draft', last_run_status: null },
      ]
      const { user } = renderWorkspace(projectApi(), { session: current, project, threads })
      await screen.findByText('Summarize the report')

      await user.type(composer(), 'Compare with @totals')
      expect((await screen.findAllByRole('option')).map((option) => option.textContent)).toEqual([expect.stringContaining('Totals import')])
      await user.keyboard('{Enter}')
      const chips = screen.getByRole('list', { name: 'Threads for the next message' })
      expect(within(chips).getByText('Totals import')).toBeTruthy()

      await user.keyboard('{Enter}')
      await waitFor(() => expect(chat.sendMessage).toHaveBeenCalledWith(
        { text: 'Compare with' }, { body: { pinned_skills: [], selected_project_file_ids: [], selected_project_thread_ids: ['s0'] } },
      ))
      await waitFor(() => expect(screen.queryByRole('list', { name: 'Threads for the next message' })).toBeNull())
    })

    it('sends the task it was started with once, with the chosen project files', async () => {
      const onLaunched = vi.fn()
      renderWorkspace(projectApi({ getMessagePage: vi.fn(async () => page([])) }), {
        session: projectSession, project, launch: { prompt: 'Total the rows', files: [heads[0]] }, onLaunched,
      })

      await waitFor(() => expect(chat.sendMessage).toHaveBeenCalledWith(
        { text: 'Total the rows' }, { body: { pinned_skills: [], selected_project_file_ids: ['v1'], selected_project_thread_ids: [] } },
      ))
      expect(chat.sendMessage).toHaveBeenCalledTimes(1)
      expect(onLaunched).toHaveBeenCalledTimes(1)
      await waitFor(() => expect(composer().value).toBe(''))
    })

    it('publishes the project composer upload before sending the pinned task once', async () => {
      const api = projectApi({ getMessagePage: vi.fn(async () => page([])) })
      renderWorkspace(api, {
        session: projectSession, project,
        launch: { prompt: '/pdf-reader Check the file', files: [], uploads: [new File(['a'], 'a.csv')] },
      })
      await waitFor(() => expect(chat.sendMessage).toHaveBeenCalledWith(
        { text: '/pdf-reader Check the file' }, { body: { pinned_skills: ['pdf-reader'], selected_project_file_ids: [], selected_project_thread_ids: [] } },
      ))
      expect(api.saveProjectFile).toHaveBeenCalledOnce()
      expect(chat.sendMessage).toHaveBeenCalledOnce()
    })

    it('keeps the task in the composer when its upload cannot be shared, and opens the review', async () => {
      const api = projectApi({
        getMessagePage: vi.fn(async () => page([])),
        saveProjectFile: vi.fn(async () => { throw new ApiError(412, 'Target changed.') }),
      })
      const { user } = renderWorkspace(api, {
        session: projectSession, project, launch: { prompt: 'Check the file', files: [], uploads: [new File(['a'], 'a.csv')] },
      })

      const dialog = await screen.findByRole('dialog', { name: 'Save to project' })
      await user.click(within(dialog).getByRole('button', { name: 'Cancel' }))
      await waitFor(() => expect(screen.queryByRole('dialog', { name: 'Save to project' })).toBeNull())
      expect(screen.getByText('Uploaded to this thread. Review before sharing. Target changed.')).toBeTruthy()
      expect(composer().value).toBe('Check the file')
      expect(stream.createStreamingChat).not.toHaveBeenCalled()
    })

    it('keeps the task in the composer when its upload fails', async () => {
      const api = projectApi({
        getMessagePage: vi.fn(async () => page([])),
        uploadFile: vi.fn(async () => { throw new Error('Upload refused') }),
      })
      renderWorkspace(api, {
        session: projectSession, project, launch: { prompt: 'Check the file', files: [], uploads: [new File(['a'], 'a.csv')] },
      })

      expect(await screen.findByText(/Upload refused/)).toBeTruthy()
      expect(composer().value).toBe('Check the file')
      expect(sendButton().disabled).toBe(true)
      expect(api.saveProjectFile).not.toHaveBeenCalled()
      expect(stream.createStreamingChat).not.toHaveBeenCalled()
    })

    it('lists the project threads beside the chat, grouped by what they need', async () => {
      const threads: Session[] = [
        projectSession,
        { ...session, id: 's2', project_id: 'p1', title: 'Broken import', last_run_status: 'failed' },
      ]
      const { user } = renderWorkspace(projectApi(), { session: projectSession, project, threads, dock: true })
      await screen.findByText('Summarize the report')

      await user.click(await screen.findByRole('tab', { name: 'Threads' }))
      const attention = screen.getByRole('region', { name: 'Needs you' })
      expect(within(attention).getByRole('link', { name: /Broken import/ }).getAttribute('href')).toBe('/sessions/s2')
      expect(within(screen.getByRole('region', { name: 'Idle' })).getByRole('link', { name: /Research/ })).toBeTruthy()
    })

    it('returns focus to the followed thread, or to the panel button when the panel closed', async () => {
      const scope = { session: projectSession, project, threads: [projectSession], threadsTab: true, dock: true }
      renderWorkspace(projectApi(), scope)
      await waitFor(() => expect(document.activeElement).toBe(screen.getByRole('link', { name: /Research/ })))

      cleanup()
      // Every box is one unit wide, so the panel cannot dock.
      const narrow = vi.spyOn(Element.prototype, 'getBoundingClientRect').mockReturnValue(new DOMRect(0, 0, 1, 1))
      try {
        const { user } = renderWorkspace(projectApi(), scope)
        expect(screen.queryByRole('tab', { name: 'Threads' })).toBeNull()
        expect(document.activeElement).toBe(screen.getByRole('button', { name: 'Toggle Files panel' }))

        await user.keyboard('{Enter}')
        const panel = await screen.findByRole('dialog', { name: 'Workspace' })
        await waitFor(() => expect(panel.contains(document.activeElement)).toBe(true))

        cleanup()
        // Following the open thread from its project page shows the workspace that stayed mounted.
        const { setVisible } = renderWorkspace(projectApi(), { ...scope, visible: false })
        expect(document.activeElement).toBe(document.body)
        setVisible(true)
        expect(document.activeElement).toBe(screen.getByRole('button', { name: 'Toggle Files panel' }))
      } finally {
        narrow.mockRestore()
      }
    })

    it('numbers project answers independently of user messages', async () => {
      const messages = [...transcript, { ...transcript[0], id: 'u2' }, { ...transcript[1], id: 'a2' }]
      const api = projectApi({ getMessagePage: vi.fn(async () => page(messages)) })
      renderWorkspace(api, { session: projectSession, project })
      const buttons = await screen.findAllByRole('button', { name: /Save answer/ })
      expect(buttons.map((button) => button.getAttribute('aria-label'))).toEqual([
        'Save answer 1 to project as a note', 'Save answer 2 to project as a note',
      ])
    })

    it('saves an answer as a reviewed note with its exact digest', async () => {
      const api = projectApi()
      const { user } = renderWorkspace(api, { session: projectSession, project })
      await screen.findByText('The report covers Q3.')

      await user.click(screen.getByRole('button', { name: 'Save answer 1 to project as a note' }))
      const dialog = await screen.findByRole('dialog', { name: 'Save to project' })
      expect(within(dialog).getByText('Final answer only. No prompt, trace or reasoning is saved.')).toBeTruthy()
      await user.click(within(dialog).getByRole('button', { name: 'Save to project' }))

      const digest = Array.from(
        new Uint8Array(await crypto.subtle.digest('SHA-256', new TextEncoder().encode('The report covers Q3.'))),
        (byte) => byte.toString(16).padStart(2, '0'),
      ).join('')
      await waitFor(() => expect(api.saveProjectFile).toHaveBeenCalledWith('p1', expect.objectContaining({
        path: 'notes/answer-turn-1.md', expected_file_id: null,
        source: { kind: 'answer', session_id: 's1', run_id: 'a1', sha256: digest },
      })))
      await waitFor(() => expect(screen.queryByRole('dialog', { name: 'Save to project' })).toBeNull())
    })

    it('keeps the draft and focus after a conflicting save', async () => {
      const saveProjectFile = vi.fn()
        .mockRejectedValueOnce(new ApiError(412, 'Target changed. Review the latest version.'))
        .mockResolvedValueOnce(saved({ id: 'v4', path: 'notes/answer-turn-1.md', revision: 5 }))
      const latest = saved({ id: 'v9', path: 'notes/answer-turn-1.md', revision: 4, source_kind: 'answer', freshness: 'unknown' })
      const listProjectFiles = vi.fn()
        .mockResolvedValueOnce({ revision: 3, files: heads })
        .mockResolvedValue({ revision: 4, files: [...heads, latest] })
      const api = projectApi({ saveProjectFile, listProjectFiles })
      const { user } = renderWorkspace(api, { session: projectSession, project })
      await screen.findByText('The report covers Q3.')

      await user.click(screen.getByRole('button', { name: 'Save answer 1 to project as a note' }))
      const dialog = await screen.findByRole('dialog', { name: 'Save to project' })
      await user.click(within(dialog).getByRole('button', { name: 'Save to project' }))

      const alert = await within(dialog).findByRole('alert')
      await waitFor(() => expect(document.activeElement).toBe(alert))
      expect(within(alert).getByText('Not saved. Your draft is unchanged.')).toBeTruthy()
      expect(within(dialog).getByRole('button', { name: 'Download draft' })).toBeTruthy()

      await user.click(within(dialog).getByRole('button', { name: 'Review replacement' }))
      expect(saveProjectFile).toHaveBeenCalledTimes(1)
      await user.click(within(dialog).getByRole('button', { name: 'Save new version' }))
      await waitFor(() => expect(saveProjectFile).toHaveBeenCalledTimes(2))
      expect(saveProjectFile.mock.calls.map(([, save]) => save.expected_file_id)).toEqual([null, 'v9'])
    })

    it('shares project uploads automatically', async () => {
      const api = projectApi()
      const { user, onPublished } = renderWorkspace(api, { session: projectSession, project })
      await screen.findByText('Summarize the report')

      await user.upload(screen.getByLabelText('Attach workspace files'), new File(['a'], 'a.csv'))
      expect(await screen.findByText('In workspace · Saved to project as sources/a.csv')).toBeTruthy()
      expect(onPublished).toHaveBeenCalledWith('p1', 4)
      expect(api.saveProjectFile).toHaveBeenCalledWith('p1', expect.objectContaining({
        path: 'sources/a.csv', source: { kind: 'file', session_id: 's1', file_id: 'a.csv', sha256: 'abc' },
      }))
    })
  })
})

describe('ConfirmNavigationDialog', () => {
  it('runs proceed only once on synchronous double-clicks', () => {
    const proceed = vi.fn()
    const onClose = vi.fn()
    render(<ConfirmNavigationDialog pending={{ leavingEdit: true, editKey: 'project:v1', proceed }} saving={false} onClose={onClose} />)

    const discard = screen.getByRole('button', { name: 'Discard' })
    fireEvent.click(discard)
    fireEvent.click(discard)

    expect(proceed).toHaveBeenCalledTimes(1)
    expect(onClose).toHaveBeenCalledTimes(1)
  })
})
