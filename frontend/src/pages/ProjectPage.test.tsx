// @vitest-environment jsdom
import '@/test/dom'
import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter } from 'react-router'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { SidebarProvider } from '@/components/ui/sidebar'
import { ApiError } from '@/lib/api'
import type { ChatModel, FleetApi, Project, ProjectFile, Session, Skill } from '@/lib/api'
import { ProjectPage } from './ProjectPage'

Element.prototype.getAnimations ??= () => []

const editorDraftsMock = vi.hoisted(() => ({ externalSavingKey: null as string | null }))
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

const project: Project = { id: 'p1', name: 'Quarterly', revision: 1, archived_at: null, created_at: '2026-12-01T00:00:00Z', instructions: '', skill_allowlist: null, default_pins: [], policy_version: 0 }
const file: ProjectFile = {
  id: 'v1', project_id: 'p1', path: 'sources/data.csv', revision: 1,
  sha256: 'a'.repeat(64), size_bytes: 12, source_kind: 'input', source_session_id: 's0', source_file_id: 'f0',
  source_run_id: null, dependency_ids: null, created_at: '2026-12-01T00:00:00Z', freshness: 'source',
}
const thread = (id: string, title: string, changes: Partial<Session> = {}): Session => ({
  id, title, project_id: 'p1', model_override: null, daytona_sandbox_id: null, deleting: false,
  created_at: '2026-12-01T00:00:00Z', updated_at: '2026-12-01T00:00:00Z', ...changes,
})

const skills: Skill[] = [
  { name: 'report-writing', description: 'Write reports' },
  { name: 'xlsx', description: 'Edit workbooks' },
  { name: 'pdf', description: 'Read PDF files' },
]

function renderPage(onStart = vi.fn(async () => {}), running: string | null = null, onEditPolicy = vi.fn(async () => {}), { shown = project, ...calls }: Partial<FleetApi> & { shown?: Project } = {}) {
  const user = userEvent.setup()
  const onNewThread = vi.fn()
  const api = {
    getProject: vi.fn(async () => ({ ...project, policy_version: 1, instructions: 'Latest', skill_allowlist: ['web-research'], default_pins: ['web-research'] })),
    previewChatModel: vi.fn(async () => ({ id: 'm', label: 'Default', efforts: [] })),
    projectSkills: vi.fn(async () => []),
    searchProject: vi.fn(async () => []),
    listMemories: vi.fn(async () => []),
    listProjectFiles: vi.fn(async () => ({ revision: 1, files: [file] })),
    listSkills: vi.fn(async () => skills),
    ...calls,
  } as unknown as FleetApi
  const sessions = [
    thread('s1', 'Draft totals', { updated_at: '2026-12-02T00:00:00Z' }),
    thread('s2', 'Broken import', { last_run_status: 'failed' }),
    thread('s3', 'Live run'),
    thread('other', 'Elsewhere', { project_id: 'p2' }),
  ]
  render(
    <MemoryRouter>
      <SidebarProvider>
        <ProjectPage
          api={api} project={shown} skills={skills} sessions={sessions} running={running} changing={false}
          onStart={onStart} onNewThread={onNewThread} onRename={vi.fn()} onArchive={vi.fn()}
          onEditPolicy={onEditPolicy}
        />
      </SidebarProvider>
    </MemoryRouter>,
  )
  return { user, api, onStart, onNewThread, onEditPolicy }
}

const task = () => screen.getByRole<HTMLTextAreaElement>('textbox', { name: 'Task for the new thread' })

describe('ProjectPage', () => {
  beforeEach(() => {
    editorDraftsMock.externalSavingKey = null
  })

  it('groups this project\'s threads by what they need', () => {
    renderPage(undefined, 's3')

    const overview = screen.getByRole('complementary', { name: 'Project overview' })
    const groups = within(overview).getAllByRole('region').map((region) => [
      region.getAttribute('aria-label'),
      within(region).getAllByRole('link').map((link) => link.getAttribute('href')),
    ])
    expect(groups).toEqual([
      ['Needs you', ['/sessions/s2']],
      ['Working', ['/sessions/s3']],
      ['Idle', ['/sessions/s1']],
    ])
  })

  it('creates a thread and searches threads from the top of the list', async () => {
    const { user, onNewThread } = renderPage()

    await user.click(screen.getByRole('button', { name: 'New thread' }))
    expect(onNewThread).toHaveBeenCalledOnce()

    const toggle = screen.getByRole('button', { name: 'Search threads' })
    await user.click(toggle)
    const links = () => screen.queryAllByRole('link').map((link) => link.getAttribute('href'))
    await user.type(screen.getByRole('searchbox', { name: 'Search threads' }), 'import')
    expect(links()).toEqual(['/sessions/s2'])
    await user.type(screen.getByRole('searchbox', { name: 'Search threads' }), ' nothing')
    expect(screen.getByRole('status').textContent).toBe('No matching threads')

    await user.keyboard('{Escape}')
    expect(screen.queryByRole('searchbox', { name: 'Search threads' })).toBeNull()
    expect(document.activeElement).toBe(toggle)
    expect(links()).toHaveLength(3)
  })

  it.each([false, true])('Recompute keeps only unrelated choices (selected: %s)', async (selected) => {
    const report = { ...file, id: 'v2', path: 'results/data.csv', freshness: 'stale' as const }
    const { user, onStart } = renderPage(undefined, null, undefined, {
      listProjectFiles: async () => ({ revision: 2, files: [file, report] }),
    })
    await user.type(task(), '@data')
    await user.click(await screen.findByRole('option', { name: /sources\/data\.csv/ }))
    await user.click(screen.getByRole('tab', { name: 'Context' }))
    await user.click(await screen.findByRole('button', { name: 'results' }))
    if (selected) await user.click(screen.getByRole('button', { name: 'Use results/data.csv in the next message' }))
    await user.click(screen.getByRole('button', { name: 'More options for results/data.csv' }))
    await user.click(await screen.findByRole('menuitem', { name: 'Recompute' }))
    await waitFor(() => expect(document.activeElement).toBe(task()))
    expect(onStart).not.toHaveBeenCalled()
    expect(within(screen.getByRole('list', { name: 'Project files for the new thread' })).queryByText(report.path)).toBeNull()
    await user.keyboard('{Enter}')
    expect(onStart).toHaveBeenCalledWith(expect.stringContaining(report.path), [file], expect.anything())
  })

  it('starts a thread with the task and the files chosen from Context', async () => {
    const { user, onStart } = renderPage()

    await user.click(screen.getByRole('tab', { name: 'Context' }))
    await user.click(await screen.findByRole('button', { name: 'sources' }))
    await user.click(screen.getByRole('button', { name: 'Use sources/data.csv in the next message' }))
    const chips = screen.getByRole('list', { name: 'Project files for the new thread' })
    expect(within(chips).getByText('sources/data.csv')).toBeTruthy()

    await user.type(task(), 'Total the rows{Enter}')
    expect(onStart).toHaveBeenCalledWith('Total the rows', [file], { uploads: [], settings: {}, threads: [] })
  })

  it('starts a thread with a project file picked after @', async () => {
    const { user, onStart } = renderPage()

    await user.type(task(), 'Total @data')
    await user.click(await screen.findByRole('option', { name: /sources\/data\.csv/ }))
    expect(task().value).toBe('Total ')
    const chips = screen.getByRole('list', { name: 'Project files for the new thread' })
    expect(within(chips).getByText('sources/data.csv')).toBeTruthy()

    // A chosen file is not offered twice.
    await user.type(task(), 'the rows @data')
    expect(await screen.findByText('No matches for “data”.')).toBeTruthy()
    await user.keyboard('{Backspace>5/}{Enter}')
    expect(onStart).toHaveBeenCalledWith('Total the rows', [file], { uploads: [], settings: {}, threads: [] })
  })

  it('starts a thread that refers to another thread picked after @', async () => {
    const { user, onStart } = renderPage()

    await user.type(task(), 'Fix what broke in @import')
    await user.click(await screen.findByRole('option', { name: /Broken import/ }))
    expect(task().value).toBe('Fix what broke in ')
    const chips = screen.getByRole('list', { name: 'Threads for the new thread' })
    expect(within(chips).getByText('Broken import')).toBeTruthy()

    await user.keyboard('{Enter}')
    expect(onStart).toHaveBeenCalledWith('Fix what broke in', [], {
      uploads: [], settings: {}, threads: [expect.objectContaining({ id: 's2' })],
    })
  })

  it('starts a thread with uploads and the Skills the project allows', async () => {
    const { user, onStart } = renderPage(undefined, null, undefined, {
      shown: { ...project, skill_allowlist: ['report-writing', 'xlsx'] },
    })
    const kept = new File(['a'], 'kept.csv')
    await user.upload(screen.getByLabelText('Attach workspace files'), [kept, new File(['b'], 'dropped.csv')])

    const chips = screen.getByRole('list', { name: 'Uploads for the new thread' })
    expect(within(chips).getAllByRole('listitem').map((chip) => chip.textContent)).toEqual(['kept.csv', 'dropped.csv'])
    await user.click(within(chips).getByRole('button', { name: 'Remove dropped.csv' }))

    await user.type(task(), 'Total the rows with /')
    const skills = await screen.findByRole('listbox', { name: 'Skills' })
    expect(within(skills).getAllByRole('option').map((option) => option.textContent)).toEqual([
      expect.stringContaining('/report-writing'), expect.stringContaining('/xlsx'),
    ])
    await user.click(within(skills).getByRole('option', { name: /xlsx/ }))
    await user.keyboard('{Enter}')
    expect(onStart).toHaveBeenCalledWith('Total the rows with /xlsx', [], { uploads: [kept], settings: {}, threads: [] })
  })

  it('starts a thread with the chosen model and thinking effort', async () => {
    const previewChatModel = vi.fn(async (model: string | null): Promise<ChatModel> => (
      { id: model ?? 'openai/gpt-5', label: model ? 'Big' : 'GPT-5', efforts: ['low', 'high'], effort: null }
    ))
    const { user, onStart } = renderPage(undefined, null, undefined, {
      previewChatModel,
      listModels: async () => ({ workspace_default: 'openai/gpt-5', models: [{ id: 'provider/p/big', label: 'Big', provider: 'Acme', dialect: 'openai_compatible' }] }),
    })
    const chooseHigh = async (model: string) => {
      await user.click(await screen.findByRole('combobox', { name: `Model: ${model}` }))
      const effortSlider = await screen.findByRole('slider', { name: 'Thinking effort' })
      effortSlider.focus()
      await user.keyboard('{End}')
      await user.keyboard('{Escape}')
      expect(await screen.findByRole('combobox', { name: `Model: ${model}, thinking effort: High` })).toBeTruthy()
    }
    await chooseHigh('GPT-5')

    // A new model starts from its own default effort.
    await user.click(screen.getByRole('combobox', { name: 'Model: GPT-5, thinking effort: High' }))
    const search = await screen.findByRole('combobox', { name: 'Search models' })
    await user.type(search, 'acme')
    expect(screen.getAllByRole('option').map((option) => option.textContent)).toEqual(['BigAcme'])
    await user.click(screen.getByRole('option', { name: /Big/ }))
    await waitFor(() => expect(document.activeElement).toBe(task()))
    await chooseHigh('Big')
    expect(previewChatModel).toHaveBeenLastCalledWith('provider/p/big', expect.anything())

    await user.type(task(), 'Total the rows{Enter}')
    expect(onStart).toHaveBeenCalledWith('Total the rows', [], {
      uploads: [],
      settings: { model_override: 'provider/p/big', reasoning_override: { model: 'provider/p/big', effort: 'high' } },
      threads: [],
    })
  })

  it('starts once, and takes no more choices while the thread is starting', async () => {
    const { user, onStart } = renderPage(vi.fn(() => new Promise<void>(() => {})), null, undefined, {
      previewChatModel: async () => ({ id: 'm', label: 'GPT-5', efforts: ['low'], effort: null }),
    })
    await screen.findByRole('combobox', { name: 'Model: GPT-5' })

    await user.type(task(), 'Total the rows{Enter}{Enter}')
    expect(onStart).toHaveBeenCalledOnce()
    expect(screen.getByRole<HTMLButtonElement>('button', { name: 'Start thread' }).disabled).toBe(true)
    expect(screen.getByRole<HTMLButtonElement>('combobox', { name: 'Model: GPT-5' }).disabled).toBe(true)
    await user.click(screen.getByRole('button', { name: 'Add to chat' }))
    const upload = await screen.findByRole('option', { name: /Files and attachments/ })
    expect(upload.getAttribute('aria-disabled')).toBe('true')
  })

  it('says to add a provider when no provider has models', async () => {
    const { user } = renderPage(undefined, null, undefined, {
      previewChatModel: async () => ({ id: 'openai/gpt-5', label: 'GPT-5', efforts: [], effort: null }),
      listModels: async () => ({ workspace_default: 'openai/gpt-5', models: [] }),
    })
    await user.click(await screen.findByRole('combobox', { name: 'Model: GPT-5' }))

    expect(await screen.findByText('To choose another model, add a provider in Settings and fetch its models.')).toBeTruthy()
    expect(screen.getAllByRole('option').map((option) => option.textContent)).toEqual(['Default modelGPT-5'])
  })

  it('shows why the model could not be read and still starts a thread', async () => {
    const { user, onStart } = renderPage(undefined, null, undefined, {
      previewChatModel: async () => { throw new Error('Gateway offline') },
    })
    expect(await screen.findByText('Gateway offline')).toBeTruthy()
    expect(screen.getByRole('combobox', { name: 'Model: Model unavailable' })).toBeTruthy()

    await user.type(task(), 'Total the rows{Enter}')
    expect(onStart).toHaveBeenCalledWith('Total the rows', [], { uploads: [], settings: {}, threads: [] })
  })

  it('reads the model again once the user has finished setting up', async () => {
    const previewChatModel = vi.fn()
      .mockRejectedValueOnce(new Error('Enter your provider key again.'))
      .mockResolvedValue({ id: 'm', label: 'Default', efforts: [] })
    const api = {
      previewChatModel, projectSkills: async () => [], searchProject: async () => [], listMemories: async () => [],
      listProjectFiles: async () => ({ revision: 1, files: [] }),
    } as unknown as FleetApi
    const page = (setup?: string) => (
      <MemoryRouter>
        <SidebarProvider>
          <ProjectPage
            setup={setup} defaultModel="provider/p1/m" api={api} project={project} sessions={[]} running={null} changing={false}
            onStart={vi.fn()} onNewThread={vi.fn()} onRename={vi.fn()} onArchive={vi.fn()} onEditPolicy={vi.fn()}
          />
        </SidebarProvider>
      </MemoryRouter>
    )
    const { rerender } = render(page('Add a key'))
    expect(await screen.findByText('Model unavailable')).toBeTruthy()
    rerender(page())
    await waitFor(() => expect(screen.queryByText('Model unavailable')).toBeNull())
    expect(screen.queryByText('Enter your provider key again.')).toBeNull()
  })

  it('edits the instructions and Skills every new turn starts with', async () => {
    const { user, onEditPolicy } = renderPage()

    await user.click(screen.getByRole('tab', { name: 'Context' }))
    expect(await screen.findByText('Tell Fleet how to work in this project.')).toBeTruthy()
    await user.click(screen.getByRole('button', { name: 'Edit instructions and Skills' }))
    const dialog = await screen.findByRole('dialog', { name: 'Instructions and Skills' })
    await user.type(within(dialog).getByRole('textbox', { name: 'Instructions' }), 'Report amounts in euros.')
    await user.click(within(dialog).getByRole('switch', { name: 'Allow every Skill, including ones installed later' }))
    const use = (name: string) => within(dialog).getByRole('group', { name: `Use of ${name}` })
    await user.click(within(await waitFor(() => use('pdf'))).getByRole('button', { name: 'Off' }))
    await user.click(within(use('report-writing')).getByRole('button', { name: 'Always' }))
    await user.click(within(dialog).getByRole('button', { name: 'Save' }))

    expect(onEditPolicy).toHaveBeenCalledWith(project, {
      instructions: 'Report amounts in euros.',
      skill_allowlist: ['report-writing', 'xlsx'],
      default_pins: ['report-writing'],
    })
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
  })

  it('requires a reload before saving a conflicting policy', async () => {
    const save = vi.fn(async () => {}).mockRejectedValueOnce(new ApiError(409, 'changed'))
    const { user } = renderPage(undefined, null, save)
    await user.click(screen.getByRole('tab', { name: 'Context' }))
    await user.click(await screen.findByRole('button', { name: 'Edit instructions and Skills' }))
    const dialog = within(await screen.findByRole('dialog'))
    const input = dialog.getByRole<HTMLTextAreaElement>('textbox')
    await user.type(input, 'Draft')
    const submit = dialog.getByRole<HTMLButtonElement>('button', { name: 'Save' })
    await user.click(submit)
    expect(input.value).toBe('Draft')
    expect(submit.disabled).toBe(true)
    await user.click(dialog.getByRole('button', { name: 'Reload latest settings' }))
    await waitFor(() => expect(submit.disabled).toBe(false))
    expect(input.value).toBe('Latest')
    await user.click(submit)
    expect(save).toHaveBeenLastCalledWith(expect.objectContaining({ policy_version: 1 }),
      { instructions: 'Latest', skill_allowlist: ['web-research'], default_pins: ['web-research'] })
  })

  it('keeps the task when the thread cannot start', async () => {
    const { user } = renderPage(vi.fn(async () => { throw new Error('Could not load projects') }))

    await user.type(task(), 'Total the rows')
    await user.click(screen.getByRole('button', { name: 'Start thread' }))
    expect(await screen.findByText('Could not load projects')).toBeTruthy()
    await waitFor(() => expect(screen.getByRole<HTMLButtonElement>('button', { name: 'Start thread' }).disabled).toBe(false))
    expect(task().value).toBe('Total the rows')
  })

  it('guards leaving a dirty edit and keeps Discard enabled while another file saves', async () => {
    editorDraftsMock.externalSavingKey = 'project:other-file'
    try {
      const report: ProjectFile = { ...file, id: 'v2', path: 'results/report.md', revision: 2 }
      const { user } = renderPage(undefined, null, undefined, {
        listProjectFiles: async () => ({ revision: 2, files: [file, report] }),
        getProjectFile: vi.fn(async () => new Response('# Report\n')),
      })

      await user.click(screen.getByRole('tab', { name: 'Context' }))
      await user.click(await screen.findByRole('button', { name: 'results' }))
      await user.click(await screen.findByRole('button', { name: 'Preview results/report.md' }))
      await user.click(await screen.findByRole('button', { name: 'Edit' }))
      await user.click(await screen.findByRole('button', { name: 'Source' }))
      const sourceBox = await screen.findByRole<HTMLTextAreaElement>('textbox', { name: 'Markdown source editor' })
      await user.type(sourceBox, '\nUnsaved edit')
      expect(await screen.findByText('Unsaved')).toBeTruthy()

      await user.click(screen.getByRole('tab', { name: 'Threads' }))
      const tabDialog = await screen.findByRole('alertdialog', { name: 'Discard unsaved changes?' })
      expect(within(tabDialog).getByRole<HTMLButtonElement>('button', { name: 'Discard' }).disabled).toBe(false)
      await user.keyboard('{Escape}')
      await waitFor(() => expect(screen.queryByRole('alertdialog')).toBeNull())
      expect(screen.getByText('Unsaved')).toBeTruthy()

      // Breadcrumb navigation (nested ProjectContext.go -> onCloseFile) closes after one confirmation.
      await user.click(screen.getByRole('button', { name: 'results' }))
      const crumbDialog = await screen.findByRole('alertdialog', { name: 'Discard unsaved changes?' })
      await user.click(within(crumbDialog).getByRole('button', { name: 'Discard' }))
      await waitFor(() => expect(screen.queryByRole('alertdialog')).toBeNull())
      expect(await screen.findByRole('button', { name: 'Preview results/report.md' })).toBeTruthy()

      // Switching tabs after discarding switches cleanly to Threads.
      await user.click(screen.getByRole('button', { name: 'Preview results/report.md' }))
      await user.click(await screen.findByRole('button', { name: 'Edit' }))
      await user.click(await screen.findByRole('button', { name: 'Source' }))
      await user.type(await screen.findByRole('textbox', { name: 'Markdown source editor' }), '\nAnother edit')
      expect(await screen.findByText('Unsaved')).toBeTruthy()
      await user.click(screen.getByRole('tab', { name: 'Threads' }))
      const confirmTab = await screen.findByRole('alertdialog', { name: 'Discard unsaved changes?' })
      await user.click(within(confirmTab).getByRole('button', { name: 'Discard' }))
      await waitFor(() => expect(screen.queryByRole('alertdialog')).toBeNull())
      expect(await screen.findByRole('region', { name: 'Needs you' })).toBeTruthy()
    } finally {
      editorDraftsMock.externalSavingKey = null
    }
  })
})
