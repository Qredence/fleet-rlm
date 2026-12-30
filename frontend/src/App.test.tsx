// @vitest-environment jsdom
import '@/test/dom'
import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter, useLocation } from 'react-router'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { AccountView, Project, Session } from '@/lib/api'
import {
  BEARER_TOKEN_KEY,
  clearAuthLandingParams,
  clearBrowserAuthStorage,
  consumeAuthLandingParams,
  type MeResponse,
  type RuntimeAuthConfig,
} from '@/lib/auth'
import App from './App'

Element.prototype.getAnimations ??= () => []

const neonClientMock = vi.hoisted(() => ({
  token: vi.fn(),
  signOut: vi.fn(async () => {}),
  signIn: { email: vi.fn() },
  signUp: { email: vi.fn() },
  emailOtp: { verifyEmail: vi.fn(), sendVerificationOtp: vi.fn() },
  requestPasswordReset: vi.fn(),
  resetPassword: vi.fn(),
}))

vi.mock('@neon/auth', () => ({
  createAuthClient: () => neonClientMock,
}))

const project: Project = {
  id: 'p1', name: 'Quarterly', revision: 0, archived_at: null, created_at: '2026-12-15T00:00:00Z',
  instructions: '', skill_allowlist: null, default_pins: [], policy_version: 0,
}

const session: Session = {
  id: 's1', project_id: 'p1', title: 'Budget review', model_override: null, daytona_sandbox_id: null,
  deleting: false, created_at: '2026-12-15T00:00:00Z', updated_at: '2026-12-15T00:00:00Z',
}

const localConfig: RuntimeAuthConfig = {
  auth_mode: 'local',
  neon_auth_url: null,
  require_email_verification: false,
}

const localMe: MeResponse = {
  user_id: 'fleet:workspace',
  auth_mode: 'local',
  auth_kind: 'local',
  is_admin: true,
  email: null,
  name: null,
}

function makeJwt(expSeconds: number, suffix = 'sig', sub = 'usr_1'): string {
  const encode = (value: object) =>
    btoa(JSON.stringify(value)).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '')
  return `${encode({ alg: 'EdDSA' })}.${encode({ sub, exp: expSeconds })}.${suffix}`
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
  clearBrowserAuthStorage()
  clearAuthLandingParams()
  window.history.replaceState(null, '', '/')
  neonClientMock.token.mockReset()
  neonClientMock.signOut.mockReset()
  neonClientMock.signOut.mockResolvedValue(undefined)
})

afterEach(() => {
  vi.unstubAllGlobals()
})

describe('App root landing', () => {
  it('waits for sessions before falling back to the first project, then lands on the thread', async () => {
    let resolveSessions!: (value: Response) => void
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input)
      if (url === '/auth-config') return json(localConfig)
      if (url === '/api/auth/me') return json(localMe)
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
      if (url === '/auth-config') return json(localConfig)
      if (url === '/api/auth/me') return json(localMe)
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
      if (url === '/auth-config') return json(localConfig)
      if (url === '/api/auth/me') return json(localMe)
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
      if (url === '/auth-config') return json(localConfig)
      if (url === '/api/auth/me') return json(localMe)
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
      if (url === '/auth-config') return json(localConfig)
      if (url === '/api/auth/me') return json(localMe)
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

    expect(await screen.findByText('Create your first project')).toBeTruthy()
    const cta = within(screen.getByRole('main')).getByRole('button', { name: 'New project' })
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
      if (url === '/auth-config') return json(localConfig)
      if (url === '/api/auth/me') return json(localMe)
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

describe('App auth bootstrap and role routing', () => {
  it('shows a retry screen when /auth-config fails', async () => {
    const user = userEvent.setup()
    let attempts = 0
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input)
      if (url === '/auth-config') {
        attempts += 1
        return attempts === 1 ? json({ detail: 'Unavailable' }, 503) : json(localConfig)
      }
      if (url === '/api/auth/me') return json(localMe)
      if (url.startsWith('/api/sessions?')) return json([])
      if (url.startsWith('/api/projects?')) return json([])
      if (url.startsWith('/api/skills')) return json([])
      throw new Error(`Unexpected request: ${url}`)
    }))

    render(
      <MemoryRouter initialEntries={['/']}>
        <App />
      </MemoryRouter>,
    )

    expect(await screen.findByText('Unable to connect')).toBeTruthy()
    await user.click(screen.getByRole('button', { name: 'Retry' }))
    expect(await screen.findByText('Create your first project')).toBeTruthy()
  })

  it('redirects non-admins from /optimization to /', async () => {
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input)
      if (url === '/auth-config') return json(localConfig)
      if (url === '/api/auth/me') return json({ ...localMe, is_admin: false, user_id: 'neon:alice', auth_kind: 'neon_jwt' })
      if (url.startsWith('/api/sessions?')) return json([])
      if (url.startsWith('/api/projects?')) return json([])
      if (url.startsWith('/api/skills')) return json([])
      throw new Error(`Unexpected request: ${url}`)
    }))

    render(
      <MemoryRouter initialEntries={['/optimization']}>
        <App />
        <LocationProbe />
      </MemoryRouter>,
    )

    await waitFor(() => expect(screen.getByTestId('location').textContent).toBe('/'))
    expect(screen.queryByRole('link', { name: 'Optimization' })).toBeNull()
  })

  it('renders reset-password view over an active session and navigates to / without 404 after reset and sign-in', async () => {
    const user = userEvent.setup()
    window.history.replaceState(null, '', '/?token=reset-token-abc')
    consumeAuthLandingParams()
    const jwt = makeJwt(Math.floor(Date.now() / 1000) + 600)
    neonClientMock.token.mockResolvedValue({ data: { token: jwt }, error: null })
    neonClientMock.resetPassword.mockResolvedValue({ data: {}, error: null })
    neonClientMock.signIn.email.mockResolvedValue({ data: {}, error: null })
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input)
      if (url === '/auth-config') {
        return json({
          auth_mode: 'neon_auth',
          neon_auth_url: 'https://auth.example.com',
          require_email_verification: false,
        })
      }
      if (url === '/api/auth/me') {
        return json({
          user_id: 'neon:alice',
          auth_mode: 'neon_auth',
          auth_kind: 'neon_jwt',
          is_admin: false,
          email: 'alice@example.com',
          name: 'Alice',
        })
      }
      if (url.startsWith('/api/sessions?')) return json([])
      if (url.startsWith('/api/projects?')) return json([])
      if (url.startsWith('/api/skills')) return json([])
      throw new Error(`Unexpected request: ${url}`)
    }))

    render(
      <MemoryRouter initialEntries={['/auth/reset-password']}>
        <App />
        <LocationProbe />
      </MemoryRouter>,
    )

    expect(await screen.findByRole('heading', { name: 'Reset password' })).toBeTruthy()
    expect(neonClientMock.token).not.toHaveBeenCalled()

    await user.type(screen.getByLabelText('New password'), 'newpass1234')
    await user.type(screen.getByLabelText('Confirm password'), 'newpass1234')
    await user.click(screen.getByRole('button', { name: 'Reset password' }))

    expect(await screen.findByText('Password updated. Sign in with your new password.')).toBeTruthy()
    await user.type(screen.getByLabelText('Email'), 'alice@example.com')
    await user.type(screen.getByLabelText('Password'), 'newpass1234')
    await user.click(screen.getByRole('button', { name: 'Sign in' }))

    expect(await screen.findByText('Create your first project')).toBeTruthy()
    expect(screen.getByTestId('location').textContent).toBe('/')
  })

  it('clears reset-password landing and navigates off /auth/reset-password in local mode', async () => {
    window.history.replaceState(null, '', '/?token=stale-token')
    consumeAuthLandingParams()
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input)
      if (url === '/auth-config') {
        return json({ auth_mode: 'local', neon_auth_url: null, require_email_verification: false })
      }
      if (url === '/api/auth/me') {
        return json({
          user_id: 'fleet:workspace',
          auth_mode: 'local',
          auth_kind: 'local',
          is_admin: true,
          email: null,
          name: null,
        })
      }
      if (url.startsWith('/api/sessions?')) return json([])
      if (url.startsWith('/api/projects?')) return json([])
      if (url.startsWith('/api/skills')) return json([])
      throw new Error(`Unexpected request: ${url}`)
    }))

    render(
      <MemoryRouter initialEntries={['/auth/reset-password']}>
        <App />
        <LocationProbe />
      </MemoryRouter>,
    )

    expect(await screen.findByText('Create your first project')).toBeTruthy()
    expect(screen.getByTestId('location').textContent).toBe('/')
  })

  it('shows account-disabled screen with Sign out on 403 from /api/auth/me', async () => {
    const user = userEvent.setup()
    const jwt = makeJwt(Math.floor(Date.now() / 1000) + 600)
    neonClientMock.token.mockResolvedValue({ data: { token: jwt }, error: null })
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input)
      if (url === '/auth-config') {
        return json({
          auth_mode: 'neon_auth',
          neon_auth_url: 'https://auth.example.com',
          require_email_verification: false,
        })
      }
      if (url === '/api/auth/me') return json({ detail: 'Account is disabled' }, 403)
      throw new Error(`Unexpected request: ${url}`)
    }))

    render(
      <MemoryRouter initialEntries={['/']}>
        <App />
      </MemoryRouter>,
    )

    expect(await screen.findByRole('heading', { name: 'Account disabled' })).toBeTruthy()
    await user.click(screen.getByRole('button', { name: 'Sign out' }))
    expect(neonClientMock.signOut).toHaveBeenCalledOnce()
    expect(await screen.findByRole('heading', { name: 'Sign in' })).toBeTruthy()
  })

  it('remounts Workspace when switching between workspace_bearer and provider_admin in bearer mode', async () => {
    const user = userEvent.setup()
    sessionStorage.setItem(BEARER_TOKEN_KEY, 'user-token')
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input)
      const auth = new Headers(init?.headers).get('Authorization')
      if (url === '/auth-config') {
        return json({ auth_mode: 'bearer', neon_auth_url: null, require_email_verification: false })
      }
      if (url === '/api/auth/me') {
        const isAdmin = auth === 'Bearer admin-token'
        return json({
          user_id: 'fleet:workspace',
          auth_mode: 'bearer',
          auth_kind: isAdmin ? 'provider_admin' : 'workspace_bearer',
          is_admin: isAdmin,
          email: null,
          name: null,
        })
      }
      if (url === '/api/settings') {
        return json({
          effective: {
            llm_model: 'openai/gpt-5-mini',
            sub_llm_model: 'openai/gpt-5-nano',
            decision_model: 'typesafe:jev-latest',
            rlm_max_iters: 20,
            rlm_max_llm_calls: 50,
            rlm_max_depth: 4,
            rlm_max_output_chars: 10_000,
            history_max_turns: 8,
            history_max_chars: 16_000,
            daytona_exec_timeout_seconds: 120,
          },
          defaults: {
            llm_model: 'openai/gpt-5-mini',
            sub_llm_model: 'openai/gpt-5-nano',
            decision_model: 'typesafe:jev-latest',
            rlm_max_iters: 20,
            rlm_max_llm_calls: 50,
            rlm_max_depth: 4,
            rlm_max_output_chars: 10_000,
            history_max_turns: 8,
            history_max_chars: 16_000,
            daytona_exec_timeout_seconds: 120,
          },
          overrides: {},
          status: auth === 'Bearer admin-token' ? {
            database_configured: true,
            daytona_configured: true,
            daytona_image: 'fleet:latest',
            daytona_region: null,
            daytona_idle_timeout_minutes: 15,
            daytona_max_lifetime_minutes: 60,
            storage_bucket: 'fleet-files',
            llm_api_key_configured: true,
            llm_base_url: null,
            bearer_auth_enabled: true,
            max_concurrent_turns_per_worker: 1,
            mlflow_tracking_uri: null,
            mlflow_experiment: 'fleet',
            skills_count: 0,
          } : null,
        })
      }
      if (url === '/readyz') return json({ status: 'ok' })
      if (url.startsWith('/api/sessions?')) return json([])
      if (url.startsWith('/api/projects?')) return json([])
      if (url.startsWith('/api/skills')) return json([])
      throw new Error(`Unexpected request: ${url}`)
    }))

    render(
      <MemoryRouter initialEntries={['/']}>
        <App />
      </MemoryRouter>,
    )

    expect(await screen.findByText('Create your first project')).toBeTruthy()
    expect(screen.queryByRole('link', { name: 'Optimization' })).toBeNull()

    await user.click(screen.getByRole('button', { name: 'Preferences' }))
    await user.click(await screen.findByRole('menuitem', { name: 'Settings' }))
    const input = await screen.findByLabelText('API Bearer Token')
    await user.clear(input)
    await user.type(input, 'admin-token')
    await user.click(screen.getByRole('button', { name: 'Apply' }))

    // Workspace remounts with provider_admin principal, revealing Optimization nav link.
    expect(await screen.findByRole('link', { name: 'Optimization' })).toBeTruthy()
    expect(screen.queryByRole('dialog')).toBeNull()
  })

  it('keeps Workspace mounted across mid-session EdDSA JWT rotation', async () => {
    const user = userEvent.setup()
    const nowSec = Math.floor(Date.now() / 1000)
    const jwt1 = makeJwt(nowSec + 600, 'rot1')
    const jwt2 = makeJwt(nowSec + 1500, 'rot2')
    neonClientMock.token
      .mockResolvedValueOnce({ data: { token: jwt1 }, error: null })
      .mockResolvedValueOnce({ data: { token: jwt2 }, error: null })
    let expireJwt1 = false
    let sawRotatedToken = false
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input)
      const auth = new Headers(init?.headers).get('Authorization')
      if (url === '/auth-config') {
        return json({
          auth_mode: 'neon_auth',
          neon_auth_url: 'https://auth.example.com',
          require_email_verification: false,
        })
      }
      if (url === '/api/auth/me') {
        return json({
          user_id: 'neon:alice',
          auth_mode: 'neon_auth',
          auth_kind: 'neon_jwt',
          is_admin: false,
          email: 'alice@example.com',
          name: 'Alice',
        })
      }
      if (url === '/api/projects' && init?.method === 'POST') {
        if (expireJwt1 && auth === `Bearer ${jwt1}`) return json({ detail: 'Expired token' }, 401)
        if (auth === `Bearer ${jwt2}`) sawRotatedToken = true
        return json({
          id: 'p-new',
          name: 'Survives rotation',
          revision: 0,
          created_at: '2026-12-28T00:00:00Z',
          archived_at: null,
          instructions: '',
          skill_allowlist: null,
          default_pins: [],
          policy_version: 0,
        }, 201)
      }
      if (url.startsWith('/api/sessions?')) return json([])
      if (url.startsWith('/api/projects?')) return json([])
      if (url.startsWith('/api/skills')) return json([])
      throw new Error(`Unexpected request: ${url}`)
    }))

    render(
      <MemoryRouter initialEntries={['/']}>
        <App />
      </MemoryRouter>,
    )

    expect(await screen.findByText('Create your first project')).toBeTruthy()
    const cta = within(screen.getByRole('main')).getByRole('button', { name: 'New project' })
    await user.click(cta)
    const input = await screen.findByLabelText<HTMLInputElement>('Project name')
    await user.type(input, 'Survives rotation')

    // Expire jwt1 AFTER dialog is open with draft text, then submit to trigger mid-session 401 rotation.
    expireJwt1 = true
    expect(sawRotatedToken).toBe(false)
    await user.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Create project' }))

    await waitFor(() => expect(sawRotatedToken).toBe(true))
  })

  it('signs out from a thread route back to / and authenticates via bearer sign-in flow', async () => {
    const user = userEvent.setup()
    sessionStorage.setItem(BEARER_TOKEN_KEY, 'stale-tok')
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input)
      const auth = new Headers(init?.headers).get('Authorization')
      if (url === '/auth-config') {
        return json({ auth_mode: 'bearer', neon_auth_url: null, require_email_verification: false })
      }
      if (url === '/api/auth/me') {
        if (auth !== 'Bearer valid-tok') return json({ detail: 'Invalid bearer token' }, 401)
        return json({
          user_id: 'fleet:workspace',
          auth_mode: 'bearer',
          auth_kind: 'workspace_bearer',
          is_admin: true,
          email: null,
          name: null,
        })
      }
      if (url.startsWith('/api/sessions?')) return json([])
      if (url.startsWith('/api/projects?')) return json([])
      if (url.startsWith('/api/skills')) return json([])
      throw new Error(`Unexpected request: ${url}`)
    }))

    render(
      <MemoryRouter initialEntries={['/sessions/old-thread']}>
        <App />
        <LocationProbe />
      </MemoryRouter>,
    )

    expect(await screen.findByRole('heading', { name: 'Workspace access' })).toBeTruthy()
    await waitFor(() => expect(screen.getByTestId('location').textContent).toBe('/'))
    await user.type(screen.getByLabelText('API bearer token'), 'wrong-tok')
    await user.click(screen.getByRole('button', { name: 'Sign in' }))
    expect(await screen.findByText('Invalid bearer token')).toBeTruthy()

    await user.clear(screen.getByLabelText('API bearer token'))
    await user.type(screen.getByLabelText('API bearer token'), 'valid-tok')
    await user.click(screen.getByRole('button', { name: 'Sign in' }))
    expect(await screen.findByText('Create your first project')).toBeTruthy()
  })

  describe('Neon Auth session lifecycle', () => {
    const alice: MeResponse = {
      user_id: 'neon:alice', auth_mode: 'neon_auth', auth_kind: 'neon_jwt',
      is_admin: false, email: 'alice@example.com', name: 'Alice',
    }

    const ready: AccountView = {
      uses_own_keys: true, can_store_keys: true,
      models: { llm_model: 'provider/p1/gpt-5', sub_llm_model: null, decision_model: null },
      tavily_key_hint: null, daytona_key_hint: 'dtn_…9a4f', sandbox_image: { status: 'ready', error: null }, missing: [],
    }

    function stubNeonBackend(me: () => Response = () => json(alice), account = ready, projects: Project[] = []) {
      const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input)
        if (url === '/auth-config') {
          return json({ auth_mode: 'neon_auth', neon_auth_url: 'https://auth.example.com', require_email_verification: false })
        }
        if (url === '/api/auth/me') return me()
        if (url === '/api/account') return json(account)
        if (url === '/api/settings') return json({ effective: {}, defaults: {}, overrides: {}, status: null })
        if (url === '/api/providers') return json({ dialects: [], providers: [], encryption_configured: true, allow_private_endpoints: false })
        if (url.startsWith('/api/projects?')) return json(projects)
        if (url.includes('/files?')) return json({ revision: 0, files: [] })
        if (url.includes('/chat-model')) return json({ detail: 'Choose a primary model in Settings.' }, 409)
        if (url.startsWith('/api/')) return json([])
        throw new Error(`Unexpected request: ${url}`)
      })
      vi.stubGlobal('fetch', fetchMock)
      return fetchMock
    }

    function renderApp(path: string) {
      render(
        <MemoryRouter initialEntries={[path]}>
          <App />
          <LocationProbe />
        </MemoryRouter>,
      )
    }

    const validToken = (sub?: string, seconds = 600) =>
      ({ data: { token: makeJwt(Math.floor(Date.now() / 1000) + seconds, 'sig', sub) }, error: null })

    it('says what a user has to add, holds the first message, and opens the right settings', async () => {
      const user = userEvent.setup()
      stubNeonBackend(undefined, {
        ...ready, models: { llm_model: null, sub_llm_model: null, decision_model: null }, daytona_key_hint: null, sandbox_image: null,
        missing: ['primary_model', 'daytona_key', 'sandbox_image'],
      }, [project])
      neonClientMock.token.mockResolvedValue(validToken())
      renderApp('/projects/p1')

      expect(await screen.findByText('Before Fleet can answer, add a primary model and a Daytona key.')).toBeTruthy()
      await user.type(screen.getByRole('textbox', { name: 'Task for the new thread' }), 'Total the budget')
      expect((screen.getByRole('button', { name: 'Start thread' }) as HTMLButtonElement).disabled).toBe(true)
      // The notice already explains the missing model.
      expect(screen.queryByText('Choose a primary model in Settings.')).toBeNull()

      await user.click(screen.getByRole('button', { name: 'Open Settings' }))
      expect(await screen.findByRole('tab', { name: 'Models', selected: true })).toBeTruthy()
    })

    it('never asks administrators for keys', async () => {
      const fetchMock = stubNeonBackend(() => json({ ...alice, is_admin: true }), undefined, [project])
      neonClientMock.token.mockResolvedValue(validToken())
      renderApp('/projects/p1')
      await screen.findByRole('textbox', { name: 'Task for the new thread' })
      expect(fetchMock.mock.calls.some(([url]) => url === '/api/account')).toBe(false)
    })

    it('stays signed out when sign-out is slower than the navigation', async () => {
      const user = userEvent.setup()
      const fetchMock = stubNeonBackend()
      neonClientMock.token.mockResolvedValue(validToken())
      let confirmSignOut!: () => void
      neonClientMock.signOut.mockImplementation(() => new Promise<void>((resolve) => { confirmSignOut = resolve }))
      renderApp('/memories')

      await user.click(await screen.findByRole('button', { name: /Alice/ }))
      await user.click(await screen.findByRole('menuitem', { name: 'Log out' }))
      expect(await screen.findByRole('status', { name: 'Signing out' })).toBeTruthy()
      expect(screen.queryByRole('heading', { name: 'Sign in' })).toBeNull()
      confirmSignOut()

      expect(await screen.findByRole('heading', { name: 'Sign in' })).toBeTruthy()
      await waitFor(() => expect(screen.getByTestId('location').textContent).toBe('/'))
      expect(neonClientMock.token).toHaveBeenCalledTimes(1)
      expect(fetchMock.mock.calls.filter(([url]) => url === '/api/auth/me')).toHaveLength(1)
    })

    it('reports a failed sign-out and lets the user retry', async () => {
      const user = userEvent.setup()
      stubNeonBackend()
      neonClientMock.token.mockResolvedValue(validToken())
      neonClientMock.signOut.mockRejectedValueOnce(new TypeError('Failed to fetch'))
      renderApp('/')

      await user.click(await screen.findByRole('button', { name: /Alice/ }))
      await user.click(await screen.findByRole('menuitem', { name: 'Log out' }))
      expect(await screen.findByText(/You are still signed in on this browser/)).toBeTruthy()
      await user.click(screen.getByRole('button', { name: 'Retry' }))
      expect(await screen.findByRole('heading', { name: 'Sign in' })).toBeTruthy()
      expect(neonClientMock.signOut).toHaveBeenCalledTimes(2)
    })

    it('keeps the session and loaded data across route changes', async () => {
      const user = userEvent.setup()
      const fetchMock = stubNeonBackend()
      neonClientMock.token.mockResolvedValue(validToken())
      renderApp('/')
      await user.click(await screen.findByRole('link', { name: 'Memories' }))
      await waitFor(() => expect(screen.getByTestId('location').textContent).toBe('/memories'))
      await user.click(screen.getByRole('link', { name: 'Capabilities' }))
      await waitFor(() => expect(screen.getByTestId('location').textContent).toBe('/capabilities'))

      const calls = (prefix: string) => fetchMock.mock.calls.filter(([url]) => String(url).startsWith(prefix))
      expect(calls('/api/auth/me')).toHaveLength(1)
      expect(calls('/api/projects?')).toHaveLength(1)
      expect(neonClientMock.token).toHaveBeenCalledTimes(1)
    })

    it('offers a retry when the auth service is down at startup', async () => {
      const user = userEvent.setup()
      stubNeonBackend()
      neonClientMock.token.mockRejectedValueOnce(new TypeError('Failed to fetch')).mockResolvedValue(validToken())
      renderApp('/')
      expect(await screen.findByText(/Unable to reach the sign-in service/)).toBeTruthy()
      await user.click(screen.getByRole('button', { name: 'Retry' }))
      expect(await screen.findByText('Create your first project')).toBeTruthy()
    })

    it.each([
      ['the browser drops the session', () => ({ data: null, error: null }), /did not keep the sign-in session/],
      ['Fleet rejects the session', () => validToken(), /Fleet did not accept this sign-in/],
    ])('explains a successful sign-in when %s', async (_case, token, message) => {
      const user = userEvent.setup()
      stubNeonBackend(() => json({ detail: 'Invalid bearer token' }, 401))
      neonClientMock.token.mockResolvedValueOnce({ data: null, error: null }).mockImplementation(async () => token())
      neonClientMock.signIn.email.mockResolvedValue({ data: {}, error: null })
      renderApp('/')
      await user.type(await screen.findByLabelText('Email'), 'alice@example.com')
      await user.type(screen.getByLabelText('Password'), 'rightpass123')
      await user.click(screen.getByRole('button', { name: 'Sign in' }))
      expect(await screen.findByText(message)).toBeTruthy()
    })

    it('reloads as the new user when another tab switches the account', async () => {
      const user = userEvent.setup()
      let me = alice
      stubNeonBackend(() => json(me))
      // The first JWT is inside the refresh margin, so the next request refreshes it.
      neonClientMock.token.mockResolvedValueOnce(validToken('alice', 30)).mockResolvedValue(validToken('alice', 30))
      renderApp('/memories')
      expect(await screen.findByText('Alice')).toBeTruthy()

      me = { ...alice, user_id: 'neon:bob', name: 'Bob', email: 'bob@example.com' }
      neonClientMock.token.mockResolvedValue(validToken('bob'))
      await user.click(screen.getByRole('link', { name: 'Capabilities' }))
      window.dispatchEvent(new Event('fleet-skills-changed'))

      expect(await screen.findByText('Bob')).toBeTruthy()
      expect(screen.queryByText('Alice')).toBeNull()
      await waitFor(() => expect(screen.getByTestId('location').textContent).toBe('/'))
    })
  })

  it('explains local-only access instead of showing a sign-in form', async () => {
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => (
      String(input) === '/auth-config' ? json(localConfig) : json({ detail: 'Invalid bearer token' }, 401)
    )))
    render(<MemoryRouter><App /></MemoryRouter>)
    expect(await screen.findByRole('heading', { name: 'Local access only' })).toBeTruthy()
    expect(screen.queryByLabelText('Email')).toBeNull()
  })

  it('unlocks administration in local mode with the administrator token', async () => {
    const user = userEvent.setup()
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input)
      const isAdmin = new Headers(init?.headers).get('Authorization') === 'Bearer admin-token'
      if (url === '/auth-config') return json(localConfig)
      if (url === '/api/auth/me') {
        return json({ ...localMe, is_admin: isAdmin, auth_kind: isAdmin ? 'provider_admin' : 'local' })
      }
      if (url === '/api/settings') return json({ detail: 'Unavailable' }, 503)
      return json([])
    }))
    render(<MemoryRouter><App /></MemoryRouter>)
    await user.click(await screen.findByRole('button', { name: 'Preferences' }))
    await user.click(await screen.findByRole('menuitem', { name: 'Settings' }))
    await user.type(await screen.findByLabelText('Administrator Token'), 'admin-token')
    await user.click(screen.getByRole('button', { name: 'Apply' }))
    expect(await screen.findByRole('link', { name: 'Optimization' })).toBeTruthy()
  })

  it('creates a new thread from the sidebar in the last opened project even after visiting non-project pages', async () => {
    const user = userEvent.setup()
    const createdProjects: string[] = []
    const projects = [
      { id: 'p1', name: 'First', revision: 0, archived_at: null, created_at: '2026-12-15T00:00:00Z', instructions: '', skill_allowlist: null, default_pins: [], policy_version: 0 },
      { id: 'p2', name: 'Second', revision: 0, archived_at: null, created_at: '2026-12-16T00:00:00Z', instructions: '', skill_allowlist: null, default_pins: [], policy_version: 0 },
    ]
    const existingSession = {
      id: 's1', project_id: 'p1', title: 'Old thread', model_override: null, daytona_sandbox_id: null,
      deleting: false, created_at: '2026-12-15T00:00:00Z', updated_at: '2026-12-15T00:00:00Z',
    }
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input)
      const method = init?.method ?? 'GET'
      if (url === '/auth-config') return json(localConfig)
      if (url === '/api/auth/me') return json({ ...localMe, is_admin: true })
      if (url === '/api/sessions' && method === 'POST') {
        const body = JSON.parse(String(init?.body ?? '{}')) as { project_id: string }
        createdProjects.push(body.project_id)
        return json({ ...existingSession, id: 's-new', project_id: body.project_id, title: 'New thread' }, 201)
      }
      if (url.startsWith('/api/sessions')) return json([existingSession])
      if (url.startsWith('/api/projects?')) return json(projects)
      if (url.startsWith('/api/projects/p2/files')) return json({ revision: 0, files: [] })
      if (url.includes('/chat-model')) return json({ id: 'openai/gpt-5', label: 'GPT-5', efforts: [], effort: null })
      return json([])
    }))

    render(<MemoryRouter initialEntries={['/projects/p2']}><App /></MemoryRouter>)
    await screen.findByRole('textbox', { name: 'Task for the new thread' })

    await user.click(screen.getByRole('link', { name: 'Memories' }))
    await screen.findByRole('heading', { name: 'Memories' })
    await user.click(screen.getByRole('button', { name: 'New thread' }))

    await waitFor(() => expect(createdProjects).toEqual(['p2']))
  })
})
