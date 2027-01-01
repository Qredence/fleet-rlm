// @vitest-environment jsdom
import '@/test/dom'
import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter, useLocation } from 'react-router'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { Project, Session } from '@/lib/api'
import App from './App'

Element.prototype.getAnimations ??= () => []

const project: Project = {
  id: 'p1', name: 'Quarterly', revision: 0, archived_at: null, created_at: '2026-12-15T00:00:00Z',
  instructions: '', skill_allowlist: null, default_pins: [], policy_version: 0,
}

const session: Session = {
  id: 's1', project_id: 'p1', title: 'Budget review', model_override: null, daytona_sandbox_id: null,
  deleting: false, created_at: '2026-12-15T00:00:00Z', updated_at: '2026-12-15T00:00:00Z',
}

function LocationProbe() {
  const { pathname } = useLocation()
  return <output data-testid="location">{pathname}</output>
}

function json(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } })
}

beforeEach(() => {
  localStorage.clear()
  sessionStorage.clear()
})

afterEach(() => {
  vi.unstubAllGlobals()
})

describe('App root landing', () => {
  it('waits for sessions before falling back to the first project, then lands on the thread', async () => {
    let resolveSessions!: (value: Response) => void
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input)
      if (url.startsWith('/api/sessions?')) return new Promise<Response>((resolve) => { resolveSessions = resolve })
      if (url.startsWith('/api/projects?')) return json([project])
      if (url.startsWith('/api/skills')) return json([])
      if (url.includes('/messages')) return json([])
      if (url.includes('/chat-model')) return json({ id: 'openai/gpt-5', label: 'GPT-5', efforts: [], effort: null })
      if (url.endsWith('/files')) return json([])
      if (url.endsWith('/workspace')) return json([])
      if (url.includes('/files?')) return json({ revision: 0, files: [] })
      if (url.includes('/memories')) return json([])
      if (url.endsWith('/skills')) return json([])
      if (url.includes('/search')) return json([])
      throw new Error(`Unexpected request: ${url}`)
    }))

    render(
      <MemoryRouter initialEntries={['/']}>
        <App />
        <LocationProbe />
      </MemoryRouter>,
    )

    // Projects finished first, but `/` waits for sessions before redirecting to /projects/p1.
    expect(await screen.findByRole('link', { name: 'Quarterly' })).toBeTruthy()
    expect(screen.getByTestId('location').textContent).toBe('/')

    resolveSessions(json([session]))
    await waitFor(() => expect(screen.getByTestId('location').textContent).toBe('/sessions/s1'))
  })

  it('redirects / to the first project when there are no threads yet', async () => {
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input)
      if (url.startsWith('/api/sessions?')) return json([])
      if (url.startsWith('/api/projects?')) return json([project])
      if (url.startsWith('/api/skills')) return json([])
      if (url.includes('/files?')) return json({ revision: 0, files: [] })
      if (url.includes('/chat-model')) return json({ id: 'openai/gpt-5', label: 'GPT-5', efforts: [], effort: null })
      if (url.includes('/memories')) return json([])
      if (url.endsWith('/skills')) return json([])
      if (url.includes('/search')) return json([])
      throw new Error(`Unexpected request: ${url}`)
    }))

    render(
      <MemoryRouter initialEntries={['/']}>
        <App />
        <LocationProbe />
      </MemoryRouter>,
    )

    await waitFor(() => expect(screen.getByTestId('location').textContent).toBe('/projects/p1'))
  })

  it('shows Create your first project on / when empty and opens the create project dialog', async () => {
    const user = userEvent.setup()
    const created: Project = { ...project, id: 'p-new', name: 'Launch' }
    let createdYet = false
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input)
      const method = init?.method ?? 'GET'
      if (method === 'POST' && url === '/api/projects') {
        createdYet = true
        return json(created, 201)
      }
      if (url.startsWith('/api/sessions?')) return json([])
      if (url.startsWith('/api/projects?')) return json(createdYet ? [created] : [])
      if (url.startsWith('/api/skills')) return json([])
      if (url.includes('/files?')) return json({ revision: 0, files: [] })
      if (url.includes('/chat-model')) return json({ id: 'openai/gpt-5', label: 'GPT-5', efforts: [], effort: null })
      if (url.includes('/memories')) return json([])
      if (url.endsWith('/skills')) return json([])
      if (url.includes('/search')) return json([])
      throw new Error(`Unexpected request: ${method} ${url}`)
    }))

    render(
      <MemoryRouter initialEntries={['/']}>
        <App />
        <LocationProbe />
      </MemoryRouter>,
    )

    expect(await screen.findByText('Create your first project')).toBeTruthy()
    await user.click(within(screen.getByRole('main')).getByRole('button', { name: 'New project' }))
    const dialog = await screen.findByRole('dialog', { name: 'New project' })
    expect(dialog).toBeTruthy()
    await user.type(screen.getByLabelText('Project name'), 'Launch')
    await user.click(screen.getByRole('button', { name: 'Create project' }))

    await waitFor(() => expect(screen.getByTestId('location').textContent).toBe('/projects/p-new'))
  })

  it('recovers cleanly from a stale remembered session on / when there are no projects', async () => {
    localStorage.setItem('fleet-rlm.session', 'deleted-standalone-session')
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input)
      if (url === '/api/sessions/deleted-standalone-session') return json({ detail: 'Not found' }, 404)
      if (url.startsWith('/api/sessions?')) return json([])
      if (url.startsWith('/api/projects?')) return json([])
      if (url.startsWith('/api/skills')) return json([])
      throw new Error(`Unexpected request: ${url}`)
    }))

    render(
      <MemoryRouter initialEntries={['/']}>
        <App />
        <LocationProbe />
      </MemoryRouter>,
    )

    expect(await screen.findByText('Create your first project')).toBeTruthy()
    await waitFor(() => expect(localStorage.getItem('fleet-rlm.session')).toBeNull())
  })

  it('preserves dialog input across parent re-renders and restores focus on cancel', async () => {
    const user = userEvent.setup()
    let resolveSkills!: (value: Response) => void
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input)
      if (url.startsWith('/api/sessions?')) return json([])
      if (url.startsWith('/api/projects?')) return json([])
      if (url.startsWith('/api/skills')) return new Promise<Response>((resolve) => { resolveSkills = resolve })
      throw new Error(`Unexpected request: ${url}`)
    }))

    render(
      <MemoryRouter initialEntries={['/']}>
        <App />
      </MemoryRouter>,
    )

    const cta = within(await screen.findByRole('main')).getByRole('button', { name: 'New project' })
    await user.click(cta)
    const input = await screen.findByLabelText<HTMLInputElement>('Project name')
    await user.type(input, 'Draft name')

    // Trigger a parent Workspace/AppSidebar re-render while the dialog is open.
    resolveSkills(json([{ name: 'data-analysis', description: 'Analyze data' }]))
    await waitFor(() => expect(input.value).toBe('Draft name'))

    await user.click(screen.getByRole('button', { name: 'Cancel' }))
    await waitFor(() => expect(screen.queryByRole('dialog', { name: 'New project' })).toBeNull())
    await waitFor(() => expect(document.activeElement).toBe(cta))
  })

  it('retries failed root loads cleanly', async () => {
    const user = userEvent.setup()
    let attempts = 0
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input)
      if (url.startsWith('/api/projects?')) {
        attempts += 1
        return attempts === 1 ? json({ detail: 'Temporary outage' }, 503) : json([])
      }
      if (url.startsWith('/api/sessions?')) return json([])
      if (url.startsWith('/api/skills')) return json([])
      throw new Error(`Unexpected request: ${url}`)
    }))

    render(
      <MemoryRouter initialEntries={['/']}>
        <App />
      </MemoryRouter>,
    )

    expect(await screen.findByText('Workspace unavailable')).toBeTruthy()
    await user.click(screen.getByRole('button', { name: 'Retry' }))
    expect(await screen.findByText('Create your first project')).toBeTruthy()
  })
})
