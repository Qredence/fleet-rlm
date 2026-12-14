// @vitest-environment jsdom
import '@/test/dom'
import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { describe, expect, it, vi } from 'vitest'
import { Dialog } from '@/components/ui/dialog'
import { SidebarProvider } from '@/components/ui/sidebar'
import { createApi, type GateCalibration, type Session, type WorkspaceSettingsFields, type WorkspaceSettingsView } from '@/lib/api'
import { SettingsDialogBody } from './SettingsDialogBody'

const defaults: WorkspaceSettingsFields = {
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
}

const noGate: GateCalibration = {
  state: 'none',
  source: null,
  calibrated_model: null,
  calibrated_provider: null,
  active_model: null,
  active_provider: null,
  detail: 'No gate artifact is loaded.',
}

function settingsView(
  overrides: Partial<WorkspaceSettingsFields> = {},
  status: Partial<WorkspaceSettingsView['status']> = {},
): WorkspaceSettingsView {
  return {
    effective: { ...defaults, ...overrides },
    defaults,
    overrides,
    status: {
      database_configured: true,
      daytona_configured: true,
      daytona_image: 'fleet:latest',
      daytona_region: null,
      daytona_idle_timeout_minutes: 15,
      daytona_max_lifetime_minutes: 60,
      storage_bucket: 'fleet-files',
      llm_api_key_configured: true,
      llm_base_url: null,
      bearer_auth_enabled: false,
      max_concurrent_turns_per_worker: 1,
      mlflow_tracking_uri: null,
      mlflow_experiment: 'fleet',
      optimized_program_path: null,
      skill_selector_path: null,
      memory_gate_path: null,
      skill_selector_calibration: noGate,
      memory_gate_calibration: noGate,
      skills_count: 2,
      ...status,
    },
  }
}

function json(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } })
}

function mockBackend(overrides: Record<string, (body: unknown) => Response> = {}) {
  const routes: typeof overrides = {
    'GET /api/settings': () => json(settingsView()),
    'GET /readyz': () => json({ status: 'ok' }),
    ...overrides,
  }
  const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const key = `${init?.method ?? 'GET'} ${String(input)}`
    const route = routes[key]
    if (!route) throw new Error(`Unexpected request: ${key}`)
    return route(init?.body ? JSON.parse(String(init.body)) : undefined)
  })
  vi.stubGlobal('fetch', fetchMock)
  const requests = (method: string) => fetchMock.mock.calls
    .filter(([, init]) => (init?.method ?? 'GET') === method)
    .map(([input, init]) => ({ url: String(input), body: init?.body ? JSON.parse(String(init.body)) : undefined }))
  return { fetchMock, requests }
}

const session: Session = {
  id: 's1',
  title: 'Research',
  model_override: null,
  daytona_sandbox_id: null,
  deleting: false,
  created_at: '2026-11-01T00:00:00Z',
  updated_at: '2026-11-01T00:00:00Z',
}

function renderSettings({ withSession = false } = {}) {
  const user = userEvent.setup()
  const onUpdateSession = vi.fn(async () => true)
  render(
    <Dialog open>
      <SidebarProvider>
        <SettingsDialogBody
          api={createApi('secret')} token="secret" onTokenChange={vi.fn()}
          theme="system" systemTheme="light" onThemeChange={vi.fn()}
          session={withSession ? session : undefined} onUpdateSession={onUpdateSession}
        />
      </SidebarProvider>
    </Dialog>,
  )
  return { user, onUpdateSession }
}

const saveButton = () => screen.getByRole('button', { name: 'Save changes' }) as HTMLButtonElement
const resetButton = () => screen.getByRole('button', { name: 'Reset defaults' }) as HTMLButtonElement

describe('SettingsDialogBody', () => {
  it('loads settings and readiness with the bearer token', async () => {
    const { fetchMock } = mockBackend()
    renderSettings()

    expect(await screen.findByText('Ready (/readyz)')).toBeTruthy()
    expect(await screen.findByText('2 skills')).toBeTruthy()
    expect(saveButton().disabled).toBe(true)
    expect(resetButton().disabled).toBe(true)
    const settingsCall = fetchMock.mock.calls.find(([input]) => input === '/api/settings')
    expect(settingsCall?.[1]?.headers).toEqual({ Authorization: 'Bearer secret' })
  })

  it('flags gates whose calibration does not match the active model', async () => {
    mockBackend({
      'GET /api/settings': () => json(settingsView({}, {
        skill_selector_path: '/models/skills.json',
        skill_selector_calibration: {
          ...noGate,
          state: 'mismatch',
          source: 'local',
          calibrated_model: 'typesafe:jev-1.14.0',
          active_model: 'typesafe:jev-1.15.0',
          detail: 'Calibrated on typesafe:jev-1.14.0, but runs on typesafe:jev-1.15.0.',
        },
        memory_gate_path: 'promoted:abc123',
        memory_gate_calibration: {
          ...noGate,
          state: 'unknown',
          source: 'promoted',
          detail: "The artifact doesn't record which model it was calibrated on.",
        },
      })),
    })
    renderSettings()

    expect(await screen.findByText('/models/skills.json · Calibration mismatch')).toBeTruthy()
    expect(screen.getByText('Calibrated on typesafe:jev-1.14.0, but runs on typesafe:jev-1.15.0.')).toBeTruthy()
    // Unknown provenance is never shown as compatible.
    expect(screen.getByText('promoted:abc123 · Calibration unverified')).toBeTruthy()
    expect(screen.queryByText(/Calibration verified/)).toBeNull()
  })

  it('shows a readiness failure', async () => {
    mockBackend({
      'GET /readyz': () => json({ detail: 'Database unavailable' }, 503),
    })
    renderSettings()

    expect(await screen.findByText('Unavailable')).toBeTruthy()
    expect(screen.getByText('Readiness check failed: Database unavailable')).toBeTruthy()
  })
})
