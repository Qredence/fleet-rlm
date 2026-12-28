// @vitest-environment jsdom
import '@/test/dom'
import { render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter } from 'react-router'
import { expect, it, vi } from 'vitest'
import { SidebarProvider } from '@/components/ui/sidebar'
import type { FleetApi, Memory, MemoryEdit } from '@/lib/api'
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

function renderPage(memory: Memory) {
  const editMemory = vi.fn(async (_id: string, edit: MemoryEdit) => ({ ...memory, ...edit }))
  const api = { listMemories: vi.fn(async () => [memory]), editMemory } as unknown as FleetApi
  render(<MemoryRouter><SidebarProvider><MemoriesPage api={api} sessions={[]} completedAt={0} /></SidebarProvider></MemoryRouter>)
  return editMemory
}

const actions = async () => within(await screen.findByRole('listitem')).getAllByRole('button').map((button) => button.textContent?.trim())

it('approves a procedure for its session, its project or every project', async () => {
  const editMemory = renderPage(procedure)
  expect(await actions()).toEqual(['Approve for this session', 'Approve for this project', 'Approve globally', 'Edit', 'Delete'])
  expect(screen.getByText(/any project on this Fleet instance/i)).toBeTruthy()

  await userEvent.click(screen.getByRole('button', { name: 'Approve for this project' }))
  expect(editMemory).toHaveBeenCalledWith('m1', { approved: true, scope: 'project' })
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
  const editMemory = renderPage(projectFact)
  expect(await screen.findByText('Project scope')).toBeTruthy()
  expect(screen.queryByText(/Suggested scope/)).toBeNull()
  expect(await actions()).toEqual(['Approve', 'Approve globally', 'Edit', 'Delete'])

  await userEvent.click(screen.getByRole('button', { name: 'Approve' }))
  expect(editMemory).toHaveBeenCalledWith('f1', { approved: true })
  expect(await actions()).toEqual(['Revoke approval', 'Approve globally', 'Edit', 'Delete'])

  await userEvent.click(screen.getByRole('button', { name: 'Approve globally' }))
  expect(editMemory).toHaveBeenCalledWith('f1', { approved: true, scope: 'global' })
  expect(await screen.findByText('Global scope')).toBeTruthy()
  expect(await actions()).toEqual(['Revoke approval', 'Approve for this project', 'Edit', 'Delete'])

  await userEvent.click(screen.getByRole('button', { name: 'Approve for this project' }))
  expect(editMemory).toHaveBeenCalledWith('f1', { approved: true, scope: 'project' })
  expect(await screen.findByText('Project scope')).toBeTruthy()
})

it('omits project scope offer for a global fact whose source thread was deleted', async () => {
  renderPage({ ...projectFact, scope: 'global', origin_session_id: null, project_id: null, approved: true })
  expect(await screen.findByText('Global scope')).toBeTruthy()
  expect(await actions()).toEqual(['Revoke approval', 'Edit', 'Delete'])
})
