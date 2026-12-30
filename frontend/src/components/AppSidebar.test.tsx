// @vitest-environment jsdom
import '@/test/dom'
import { render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter, useNavigate } from 'react-router'
import { describe, expect, it, vi } from 'vitest'
import { SidebarProvider } from '@/components/ui/sidebar'
import type { Project, Session } from '@/lib/api'
import type { AuthMode, MeResponse } from '@/lib/auth'
import { AppSidebar } from './AppSidebar'

const project = (id: string, name: string): Project => ({ id, name, revision: 0, archived_at: null, created_at: '2026-12-15T00:00:00Z', instructions: '', skill_allowlist: null, default_pins: [], policy_version: 0 })
const session = (id: string, title: string, projectId: string): Session => ({
  id, title, project_id: projectId, model_override: null, daytona_sandbox_id: null, deleting: false,
  created_at: '2026-12-15T00:00:00Z', updated_at: '2026-12-15T00:00:00Z',
})

const projects = [project('p1', 'Alpha'), project('p2', 'Empty')]
const sessions = [session('s1', 'Draft plan', 'p1'), session('s2', 'Review data', 'p1')]

function GoTo({ to }: { to: string }) {
  const navigate = useNavigate()
  return <button type="button" onClick={() => navigate(to)}>Go to {to}</button>
}

const adminPrincipal: MeResponse = {
  user_id: 'fleet:workspace',
  auth_mode: 'local',
  auth_kind: 'local',
  is_admin: true,
  email: null,
  name: null,
}

function renderSidebar(
  projectRows = projects,
  options: { principal?: MeResponse; authMode?: AuthMode; onSignOut?: () => void } = {},
) {
  const user = userEvent.setup()
  const onCreateInProject = vi.fn()
  const onNewThread = vi.fn()
  const onSettings = vi.fn()
  const onThemeChange = vi.fn()
  const onSignOut = options.onSignOut ?? vi.fn()
  render(
    <MemoryRouter>
      <SidebarProvider>
        <AppSidebar
          principal={options.principal ?? adminPrincipal}
          authMode={options.authMode ?? 'local'}
          onSignOut={onSignOut}
          sessions={sessions} changing={false} error="" running={null} theme="system"
          onThemeChange={onThemeChange} onSettings={onSettings} onNewThread={onNewThread}
          projects={projectRows} onCreateProject={vi.fn()} onRenameProject={vi.fn()} onArchiveProject={vi.fn()}
          onCreateInProject={onCreateInProject}
        />
        <GoTo to="/sessions/s1" />
      </SidebarProvider>
    </MemoryRouter>,
  )
  return { user, onCreateInProject, onNewThread, onSettings, onThemeChange, onSignOut }
}

const projectsNav = () => screen.getByRole('navigation', { name: 'Projects' })
const projectLinks = () => within(projectsNav()).queryAllByRole('link').map((link) => link.getAttribute('href'))

describe('AppSidebar projects', () => {
  it('shows Projects and its create action with an empty project list and no standalone controls', () => {
    renderSidebar([])

    expect(within(projectsNav()).getByText('No projects yet.')).toBeTruthy()
    expect(screen.getByRole('button', { name: 'New project' })).toBeTruthy()
    expect(screen.queryByRole('button', { name: 'New' })).toBeNull()
    expect(screen.queryByRole('navigation', { name: 'Standalone threads' })).toBeNull()
  })

  it('lists each project as one row that opens its page', () => {
    renderSidebar()

    const alpha = within(projectsNav()).getByRole('link', { name: 'Alpha, 2 threads' })
    expect(alpha.getAttribute('href')).toBe('/projects/p1')
    expect(projectLinks()).toEqual(['/projects/p1', '/projects/p2'])
    expect(screen.queryByRole('navigation', { name: 'Standalone threads' })).toBeNull()
  })

  it('keeps a project selected inside any of its threads', async () => {
    const { user } = renderSidebar()

    const alpha = () => within(projectsNav()).getByRole('link', { name: 'Alpha, 2 threads' })
    expect(alpha().hasAttribute('data-active')).toBe(false)
    await user.click(screen.getByRole('button', { name: 'Go to /sessions/s1' }))
    expect(alpha().hasAttribute('data-active')).toBe(true)
  })

  it('starts a new thread from the project menu', async () => {
    const { user, onCreateInProject } = renderSidebar()

    await user.click(within(projectsNav()).getByRole('button', { name: 'More options for project Empty' }))
    await user.click(await screen.findByRole('menuitem', { name: 'New thread' }))
    expect(onCreateInProject).toHaveBeenCalledWith(projects[1])
  })

  it('opens the new project dialog from the section action', async () => {
    const { user } = renderSidebar()

    await user.click(screen.getByRole('button', { name: 'New project' }))
    expect(await screen.findByRole('dialog', { name: 'New project' })).toBeTruthy()
  })

  it('collapses the whole projects section from its label', async () => {
    const { user } = renderSidebar()

    await user.click(screen.getByRole('button', { name: 'Projects' }))
    expect(screen.getByRole('button', { name: 'Projects' }).getAttribute('aria-expanded')).toBe('false')
    expect(screen.queryByRole('navigation', { name: 'Projects' })).toBeNull()
  })

  it('places New thread first in Main navigation and triggers onNewThread on click', async () => {
    const { user, onNewThread } = renderSidebar()
    const mainNav = screen.getByRole('navigation', { name: 'Main navigation' })
    const items = within(mainNav).getAllByRole('listitem')
    expect(items[0].textContent).toContain('New thread')

    await user.click(within(mainNav).getByRole('button', { name: 'New thread' }))
    expect(onNewThread).toHaveBeenCalledOnce()
  })

  it('hides Optimization for non-admins and exposes Settings, Theme, and Log out from the user dropdown in neon_auth mode', async () => {
    const { user, onSignOut, onSettings } = renderSidebar(projects, {
      authMode: 'neon_auth',
      principal: {
        user_id: 'neon:usr_1',
        auth_mode: 'neon_auth',
        auth_kind: 'neon_jwt',
        is_admin: false,
        email: 'alice@example.com',
        name: 'Alice',
      },
    })

    expect(screen.queryByRole('link', { name: 'Optimization' })).toBeNull()
    expect(screen.queryByRole('button', { name: 'Sign out' })).toBeNull()
    expect(screen.getByText('Alice')).toBeTruthy()
    expect(screen.getByText('alice@example.com')).toBeTruthy()

    const accountTrigger = screen.getByRole('button', { name: /Alice/ })
    await user.click(accountTrigger)
    expect(await screen.findByRole('menuitem', { name: 'Settings' })).toBeTruthy()
    expect(screen.getByRole('menuitem', { name: /Theme/ })).toBeTruthy()
    await user.click(screen.getByRole('menuitem', { name: 'Log out' }))
    expect(onSignOut).toHaveBeenCalledOnce()
    expect(onSettings).not.toHaveBeenCalled()
  })

  it('shows Optimization for admins, switches Theme from the submenu, and hides Log out in local mode', async () => {
    const { user, onThemeChange } = renderSidebar(projects, {
      authMode: 'local',
      principal: {
        user_id: 'fleet:workspace',
        auth_mode: 'local',
        auth_kind: 'local',
        is_admin: true,
        email: null,
        name: null,
      },
    })
    expect(screen.getByRole('link', { name: 'Optimization' })).toBeTruthy()
    expect(screen.queryByRole('button', { name: 'Sign out' })).toBeNull()

    await user.click(screen.getByRole('button', { name: 'Preferences' }))
    expect(await screen.findByRole('menuitem', { name: 'Settings' })).toBeTruthy()
    const themeTrigger = screen.getByRole('menuitem', { name: /Theme/ })
    expect(screen.queryByRole('menuitem', { name: 'Log out' })).toBeNull()
    themeTrigger.focus()
    await user.keyboard('{ArrowRight}')
    const darkOption = await screen.findByRole('menuitemradio', { name: 'Dark' })
    darkOption.focus()
    await user.keyboard('{Enter}')
    expect(onThemeChange).toHaveBeenCalledWith('dark')
  })
})
