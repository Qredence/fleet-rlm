// @vitest-environment jsdom
import '@/test/dom'
import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter } from 'react-router'
import { describe, expect, it, vi } from 'vitest'
import { SidebarProvider } from '@/components/ui/sidebar'
import type { FleetApi, Project, ProjectFile, Session } from '@/lib/api'
import { ProjectPage } from './ProjectPage'

Element.prototype.getAnimations ??= () => []

const project: Project = { id: 'p1', name: 'Quarterly', revision: 1, archived_at: null, created_at: '2026-12-01T00:00:00Z' }
const file: ProjectFile = {
  id: 'v1', project_id: 'p1', request_id: 'r1', state: 'committed', path: 'sources/data.csv', revision: 1,
  sha256: 'a'.repeat(64), size_bytes: 12, source_kind: 'input', source_session_id: 's0', source_file_id: 'f0',
  source_run_id: null, dependency_ids: null, created_at: '2026-12-01T00:00:00Z', freshness: 'source',
}
const thread = (id: string, title: string, changes: Partial<Session> = {}): Session => ({
  id, title, project_id: 'p1', model_override: null, daytona_sandbox_id: null, deleting: false,
  created_at: '2026-12-01T00:00:00Z', updated_at: '2026-12-01T00:00:00Z', ...changes,
})

function renderPage(onStart = vi.fn(async () => {}), running: string | null = null) {
  const user = userEvent.setup()
  const api = { listProjectFiles: vi.fn(async () => ({ revision: 1, files: [file] })) } as unknown as FleetApi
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
          onStart={onStart} onNewThread={vi.fn()} onRename={vi.fn()} onArchive={vi.fn()} onSkillInstalled={vi.fn()}
        />
      </SidebarProvider>
    </MemoryRouter>,
  )
  return { user, onStart }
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

  it('starts a thread with the task and the files chosen from Context', async () => {
    const { user, onStart } = renderPage()

    await user.click(screen.getByRole('tab', { name: 'Context' }))
    await user.click(await screen.findByRole('button', { name: 'Use sources/data.csv in the next message' }))
    const chips = screen.getByRole('list', { name: 'Project files for the new thread' })
    expect(within(chips).getByText('sources/data.csv')).toBeTruthy()

    await user.type(task(), 'Total the rows{Enter}')
    expect(onStart).toHaveBeenCalledWith('Total the rows', [file])
  })

  it('keeps the task when the thread cannot start', async () => {
    const { user } = renderPage(vi.fn(async () => { throw new Error('Projects are disabled') }))

    await user.type(task(), 'Total the rows')
    await user.click(screen.getByRole('button', { name: 'Start thread' }))
    expect(await screen.findByText('Projects are disabled')).toBeTruthy()
    await waitFor(() => expect(screen.getByRole<HTMLButtonElement>('button', { name: 'Start thread' }).disabled).toBe(false))
    expect(task().value).toBe('Total the rows')
  })
})
