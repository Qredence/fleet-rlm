// @vitest-environment jsdom
import '@/test/dom'
import { render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter } from 'react-router'
import { expect, it, vi } from 'vitest'
import { SidebarProvider } from '@/components/ui/sidebar'
import { ApiError, type FleetApi, type Memory, type MemoryEdit } from '@/lib/api'
import { MemoriesPage } from './MemoriesPage'

Element.prototype.getAnimations ??= () => []

const procedure: Memory = {
  id: 'm1', kind: 'procedure', scope: 'session', suggested_scope: 'global', origin_session_id: 's1', project_id: 'p1',
  skill_name: null, content: 'Check the currency first.', approved: false, created_at: '2026-12-01T00:00:00Z',
}

const projectFact: Memory = {
  id: 'f1', kind: 'fact', scope: 'project', suggested_scope: null, origin_session_id: 's1', project_id: 'p1',
  skill_name: null, content: 'All ledger amounts are reported in EUR.', approved: false, created_at: '2026-12-01T00:00:00Z',
}

function renderPage(memory: Memory, canManageGlobal = true) {
  const editMemory = vi.fn(async (_id: string, edit: MemoryEdit) => ({ ...memory, ...edit }))
  const listMemories = vi.fn(async () => [memory])
  const api = { listMemories, editMemory } as unknown as FleetApi
  render(<MemoryRouter><SidebarProvider><MemoriesPage api={api} sessions={[]} completedAt={0} canManageGlobal={canManageGlobal} /></SidebarProvider></MemoryRouter>)
  return { editMemory, listMemories }
}

const actions = async () => within(await screen.findByRole('listitem')).getAllByRole('button').map((button) => button.textContent?.trim())

it('approves a procedure for its session, its project or every project', async () => {
  const { editMemory } = renderPage(procedure)
  expect(await actions()).toEqual(['Approve for this session', 'Approve for this project', 'Approve globally', 'Edit', 'Delete'])
  expect(screen.getByText(/any project on this Fleet instance/i)).toBeTruthy()

  await userEvent.click(screen.getByRole('button', { name: 'Approve for this project' }))
  expect(editMemory).toHaveBeenCalledWith('m1', {
    approved: true,
    scope: 'project',
    expected_content: procedure.content,
    expected_scope: 'session',
  })
  expect(await screen.findByText('Project scope')).toBeTruthy()
  expect(await actions()).toEqual(['Revoke approval', 'Approve globally', 'Draft a skill', 'Edit', 'Delete'])
})

it('keeps a shared procedure after its thread is deleted', async () => {
  renderPage({ ...procedure, scope: 'global', origin_session_id: null, project_id: null, approved: true })
  expect(await screen.findByText('Global memory')).toBeTruthy()
  expect(await actions()).toEqual(['Revoke approval', 'Edit', 'Delete'])
  expect(screen.queryByRole('link')).toBeNull()
})

it('approves a project fact locally or promotes it globally, and can return it to project scope', async () => {
  const { editMemory } = renderPage(projectFact)
  expect(await screen.findByText('Project scope')).toBeTruthy()
  expect(screen.queryByText(/Suggested scope/)).toBeNull()
  expect(await actions()).toEqual(['Approve', 'Approve globally', 'Edit', 'Delete'])

  await userEvent.click(screen.getByRole('button', { name: 'Approve' }))
  expect(editMemory).toHaveBeenCalledWith('f1', {
    approved: true,
    expected_content: projectFact.content,
    expected_scope: 'project',
  })
  expect(await actions()).toEqual(['Revoke approval', 'Approve globally', 'Edit', 'Delete'])

  await userEvent.click(screen.getByRole('button', { name: 'Approve globally' }))
  expect(editMemory).toHaveBeenCalledWith('f1', {
    approved: true,
    scope: 'global',
    expected_content: projectFact.content,
    expected_scope: 'project',
  })
  expect(await screen.findByText('Global scope')).toBeTruthy()
  expect(await actions()).toEqual(['Revoke approval', 'Approve for this project', 'Edit', 'Delete'])

  await userEvent.click(screen.getByRole('button', { name: 'Approve for this project' }))
  expect(editMemory).toHaveBeenCalledWith('f1', {
    approved: true,
    scope: 'project',
    expected_content: projectFact.content,
    expected_scope: 'global',
  })
  expect(await screen.findByText('Project scope')).toBeTruthy()
})

it('reloads the list and shows an error on 409 conflict when approving a stale memory', async () => {
  const updated: Memory = { ...projectFact, content: 'Updated by background consolidation.' }
  const listMemories = vi.fn()
    .mockResolvedValueOnce([projectFact])
    .mockResolvedValueOnce([updated])
  const editMemory = vi.fn(async () => {
    throw new ApiError(409, 'Memory changed since it was opened; refresh to review the latest version')
  })
  const api = { listMemories, editMemory } as unknown as FleetApi
  render(<MemoryRouter><SidebarProvider><MemoriesPage api={api} sessions={[]} completedAt={0} canManageGlobal /></SidebarProvider></MemoryRouter>)

  await userEvent.click(await screen.findByRole('button', { name: 'Approve globally' }))
  expect(await screen.findByText(updated.content)).toBeTruthy()
  expect(listMemories).toHaveBeenCalledTimes(2)
})

it('omits project scope offer for a global fact whose source project was deleted', async () => {
  renderPage({ ...projectFact, scope: 'global', origin_session_id: null, project_id: null, approved: true })
  expect(await screen.findByText('Global scope')).toBeTruthy()
  expect(await actions()).toEqual(['Revoke approval', 'Edit', 'Delete'])
})

it('hides global mutation controls and Approve globally copy for non-admins', async () => {
  renderPage({ ...procedure, scope: 'global', origin_session_id: null, project_id: null, approved: true }, false)
  expect(await screen.findByText('Global memory')).toBeTruthy()
  expect(within(screen.getByRole('listitem')).queryAllByRole('button')).toHaveLength(0)
})

it('hides Approve globally and global helper copy on project and session rows for non-admins', async () => {
  renderPage(procedure, false)
  expect(await actions()).toEqual(['Approve for this session', 'Approve for this project', 'Edit', 'Delete'])
  expect(screen.queryByRole('button', { name: 'Approve globally' })).toBeNull()
  expect(screen.queryByText(/any project on this Fleet instance/i)).toBeNull()
  expect(screen.queryByText(/Suggested scope is Global/i)).toBeNull()
})

it('does not render an empty approval helper paragraph for non-admin session-only procedures suggested global', async () => {
  renderPage({ ...procedure, project_id: null, suggested_scope: 'global', approved: false }, false)
  expect(await actions()).toEqual(['Approve for this session', 'Edit', 'Delete'])
  const paragraphs = Array.from(screen.getByRole('listitem').querySelectorAll('p'))
  expect(paragraphs.every((p) => p.textContent?.trim())).toBe(true)
})
