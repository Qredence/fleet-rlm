// @vitest-environment jsdom
import '@/test/dom'
import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter } from 'react-router'
import { describe, expect, it, vi } from 'vitest'
import { SidebarProvider } from '@/components/ui/sidebar'
import { ApiError } from '@/lib/api'
import type { FleetApi, Project, ProjectFile, Session, Skill } from '@/lib/api'
import { ProjectPage } from './ProjectPage'

Element.prototype.getAnimations ??= () => []

const project: Project = { id: 'p1', name: 'Quarterly', revision: 1, archived_at: null, created_at: '2026-12-01T00:00:00Z', instructions: '', skill_allowlist: null, default_pins: [], policy_version: 0 }
const file: ProjectFile = {
  id: 'v1', project_id: 'p1', request_id: 'r1', state: 'committed', path: 'sources/data.csv', revision: 1,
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

function renderPage(onStart = vi.fn(async () => {}), running: string | null = null, onEditPolicy = vi.fn(async () => {})) {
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
          api={api} project={project} sessions={sessions} running={running} changing={false}
          onStart={onStart} onNewThread={onNewThread} onRename={vi.fn()} onArchive={vi.fn()}
          onEditPolicy={onEditPolicy} onSkillInstalled={vi.fn()}
        />
      </SidebarProvider>
    </MemoryRouter>,
  )
  return { user, api, onStart, onNewThread, onEditPolicy }
}

const task = () => screen.getByRole<HTMLTextAreaElement>('textbox', { name: 'Task for the new thread' })

describe('ProjectPage', () => {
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

  it('starts a thread with the task and the files chosen from Context', async () => {
    const { user, onStart } = renderPage()

    await user.click(screen.getByRole('tab', { name: 'Context' }))
    await user.click(await screen.findByRole('button', { name: 'sources' }))
    await user.click(screen.getByRole('button', { name: 'Use sources/data.csv in the next message' }))
    const chips = screen.getByRole('list', { name: 'Project files for the new thread' })
    expect(within(chips).getByText('sources/data.csv')).toBeTruthy()

    await user.type(task(), 'Total the rows{Enter}')
    expect(onStart).toHaveBeenCalledWith('Total the rows', [file], { uploads: [], pins: [], settings: {} })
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
})
