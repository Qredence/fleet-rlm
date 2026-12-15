// @vitest-environment jsdom
import '@/test/dom'
import { render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter, useNavigate } from 'react-router'
import { describe, expect, it, vi } from 'vitest'
import { SidebarProvider } from '@/components/ui/sidebar'
import type { Project, Session } from '@/lib/api'
import { AppSidebar } from './AppSidebar'

const project = (id: string, name: string): Project => ({ id, name, revision: 0, archived_at: null, created_at: '2026-12-15T00:00:00Z' })
const session = (id: string, title: string, projectId: string | null = null): Session => ({
  id, title, project_id: projectId, model_override: null, daytona_sandbox_id: null, deleting: false,
  created_at: '2026-12-15T00:00:00Z', updated_at: '2026-12-15T00:00:00Z',
})

const projects = [project('p1', 'Alpha'), project('p2', 'Empty')]
const sessions = [session('s1', 'Draft plan', 'p1'), session('s2', 'Review data', 'p1'), session('s3', 'Loose chat')]

function GoTo({ to }: { to: string }) {
  const navigate = useNavigate()
  return <button type="button" onClick={() => navigate(to)}>Go to {to}</button>
}

function renderSidebar() {
  const user = userEvent.setup()
  const onCreateInProject = vi.fn()
  render(
    <MemoryRouter>
      <SidebarProvider>
        <AppSidebar
          sessions={sessions} loading={false} changing={false} error="" running={null} theme="system"
          onThemeChange={vi.fn()} onCreate={vi.fn()} onRename={vi.fn()} onDelete={vi.fn()} onSettings={vi.fn()}
          projects={projects} onCreateProject={vi.fn()} onRenameProject={vi.fn()} onArchiveProject={vi.fn()}
          onCreateInProject={onCreateInProject}
        />
        <GoTo to="/sessions/s1" />
      </SidebarProvider>
    </MemoryRouter>,
  )
  return { user, onCreateInProject }
}

const projectsNav = () => screen.getByRole('navigation', { name: 'Projects' })
const alpha = () => within(projectsNav()).getByRole('button', { name: 'Alpha, 2 chats' })

describe('AppSidebar projects', () => {
  it('nests project chats under their project and keeps standalone chats apart', () => {
    renderSidebar()

    const chats = within(projectsNav()).getByRole('list', { name: 'Chats in Alpha' })
    expect(within(chats).getAllByRole('link').map((link) => link.textContent)).toEqual(['Draft plan', 'Review data'])
    const standalone = screen.getByRole('navigation', { name: 'Sessions' })
    expect(within(standalone).getAllByRole('link').map((link) => link.textContent)).toEqual(['Loose chat'])
    expect(screen.getByRole('button', { name: 'Standalone' }).getAttribute('aria-expanded')).toBe('true')
  })

  it('folds a project away from the keyboard and pointer, and unfolds it when one of its chats opens', async () => {
    const { user } = renderSidebar()

    await user.click(alpha())
    expect(alpha().getAttribute('aria-expanded')).toBe('false')
    expect(within(projectsNav()).queryByRole('link', { name: 'Draft plan' })).toBeNull()
    expect(document.getElementById(alpha().getAttribute('aria-controls') ?? '')?.hasAttribute('inert')).toBe(true)

    await user.click(screen.getByRole('button', { name: 'Go to /sessions/s1' }))
    expect(alpha().getAttribute('aria-expanded')).toBe('true')
    expect(within(projectsNav()).getByRole('link', { name: 'Draft plan' }).hasAttribute('data-active')).toBe(true)
  })

  it('offers a new chat inside an empty project', async () => {
    const { user, onCreateInProject } = renderSidebar()

    await user.click(within(projectsNav()).getByRole('button', { name: 'New chat in Empty' }))
    expect(onCreateInProject).toHaveBeenCalledWith(projects[1])
  })

  it('opens the new project dialog from the section action', async () => {
    const { user } = renderSidebar()

    await user.click(screen.getByRole('button', { name: 'New project' }))
    expect(await screen.findByRole('dialog', { name: 'New project' })).toBeTruthy()
  })

  it('filters projects by name or by their chats while searching', async () => {
    const { user } = renderSidebar()

    await user.type(screen.getByRole('searchbox', { name: 'Filter sessions' }), 'review')
    expect(within(projectsNav()).getAllByRole('link').map((link) => link.textContent)).toEqual(['Review data'])
    expect(within(projectsNav()).queryByRole('button', { name: /^Empty/ })).toBeNull()

    await user.clear(screen.getByRole('searchbox', { name: 'Filter sessions' }))
    await user.type(screen.getByRole('searchbox', { name: 'Filter sessions' }), 'empty')
    expect(within(projectsNav()).getByRole('button', { name: 'New chat in Empty' })).toBeTruthy()
    expect(within(projectsNav()).queryByRole('button', { name: /^Alpha/ })).toBeNull()
  })

  it('collapses the whole projects section from its label', async () => {
    const { user } = renderSidebar()

    await user.click(screen.getByRole('button', { name: 'Projects' }))
    expect(screen.getByRole('button', { name: 'Projects' }).getAttribute('aria-expanded')).toBe('false')
    expect(screen.queryByRole('navigation', { name: 'Projects' })).toBeNull()
  })
})
