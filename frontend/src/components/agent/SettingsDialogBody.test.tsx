// @vitest-environment jsdom
import '@/test/dom'
import { render, screen, waitFor, waitForElementToBeRemoved, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { describe, expect, it, vi } from 'vitest'
import { Dialog } from '@/components/ui/dialog'
import { SidebarProvider } from '@/components/ui/sidebar'
import { createBearerApi, type Session, type WorkspaceSettingsFields, type WorkspaceSettingsStatus, type WorkspaceSettingsView } from '@/lib/api'
import type { AuthMode, MeResponse } from '@/lib/auth'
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

function settingsView(
  overrides: Partial<WorkspaceSettingsFields> = {},
  status: Partial<WorkspaceSettingsStatus> | null = {},
): WorkspaceSettingsView {
  return {
    effective: { ...defaults, ...overrides },
    defaults,
    overrides,
    status: status === null ? null : {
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
  project_id: 'p1',
  title: 'Research',
  model_override: null,
  daytona_sandbox_id: null,
  deleting: false,
  created_at: '2026-11-01T00:00:00Z',
  updated_at: '2026-11-01T00:00:00Z',
}

const adminPrincipal: MeResponse = {
  user_id: 'fleet:workspace',
  auth_mode: 'bearer',
  auth_kind: 'provider_admin',
  is_admin: true,
  email: null,
  name: null,
}

function renderSettings({
  withSession = false,
  principal = adminPrincipal,
  authMode = 'bearer' as AuthMode,
} = {}) {
  const user = userEvent.setup()
  const onUpdateSession = vi.fn(async () => true)
  const view = render(
    <Dialog open>
      <SidebarProvider>
        <SettingsDialogBody
          api={createBearerApi('secret')} principal={principal} authMode={authMode}
          token="secret" onTokenChange={vi.fn()}
          theme="system" systemTheme="light" onThemeChange={vi.fn()}
          session={withSession ? session : undefined} onUpdateSession={onUpdateSession}
        />
      </SidebarProvider>
    </Dialog>,
  )
  return { ...view, user, onUpdateSession }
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

  it('lets an administrator reset settings after the initial load returns a conflict', async () => {
    let needsReset = true
    const detail = 'Saved workspace settings are invalid. Reset Settings.'
    const { requests } = mockBackend({
      'GET /api/settings': () => needsReset ? json({ detail }, 409) : json(settingsView()),
      'DELETE /api/settings': () => {
        needsReset = false
        return json(settingsView())
      },
    })
    const { user } = renderSettings()

    await screen.findByText(detail)
    await waitFor(() => expect(resetButton().disabled).toBe(false))
    await user.click(resetButton())

    expect(await screen.findByText('Reset workspace settings to .env defaults.')).toBeTruthy()
    expect(requests('DELETE')).toHaveLength(1)
    expect(resetButton().disabled).toBe(true)
  })

  it('shows a readiness failure', async () => {
    mockBackend({
      'GET /readyz': () => json({ detail: 'Database unavailable' }, 503),
    })
    renderSettings()

    expect(await screen.findByText('Unavailable')).toBeTruthy()
    expect(screen.getByText('Readiness check failed: Database unavailable')).toBeTruthy()
  })

  it('displays Neon AI Gateway branch-env status, billing recovery link, and Jev decision models', async () => {
    const gatewayHost = 'https://br-branch-123-api.ai.us-east-2.aws.neon.tech'
    const providerId = 'prov-neon-gw'
    const neonProvider = {
      id: providerId,
      name: 'Branch Neon Gateway',
      dialect: 'neon_ai_gateway',
      credential_source: 'branch_env',
      api_mode: 'auto',
      base_url: null,
      has_api_key: true,
      api_key_hint: null,
      default_model: 'claude-sonnet-5-5',
      cached_models: [
        { id: 'claude-sonnet-5-5', label: 'Claude Sonnet 5.5', role: 'chat' },
        { id: 'typesafeai-jev-1-14-0', label: 'TypeSafe Jev', role: 'decision' },
      ],
      last_tested_at: '2026-12-28T10:00:00Z',
      created_at: '2026-12-28T10:00:00Z',
      updated_at: '2026-12-28T10:00:00Z',
    }
    const dialects = [
      {
        dialect: 'openai',
        label: 'OpenAI',
        default_base_url: 'https://api.openai.com/v1',
        default_api_mode: 'responses',
        requires_api_key: true,
        requires_base_url: false,
        supports_api_mode: true,
      },
      {
        dialect: 'neon_ai_gateway',
        label: 'Neon AI Gateway',
        default_base_url: null,
        default_api_mode: 'auto',
        requires_api_key: false,
        requires_base_url: false,
        supports_api_mode: true,
      },
    ]

    mockBackend({
      'GET /api/settings': () =>
        json(
          settingsView(
            {},
            {
              llm_api_key_configured: false,
              llm_credential_source: 'neon_ai_gateway',
              neon_ai_gateway_configured: true,
              neon_ai_gateway_host: gatewayHost,
            },
          ),
        ),
      'GET /api/providers': () =>
        json({
          dialects,
          providers: [neonProvider],
          encryption_configured: false,
          allow_private_endpoints: false,
          neon_ai_gateway_configured: true,
          neon_ai_gateway_host: gatewayHost,
        }),
      'POST /api/providers/probe': () =>
        json({
          ok: false,
          models: [],
          count: 0,
          error: 'Neon AI Gateway requires prepaid credits.',
          unavailable_reason: 'paid_plan_required',
          recovery_url: 'https://console.neon.tech/app/billing',
        }),
    })

    const { user } = renderSettings()

    expect(await screen.findByText('Neon AI Gateway (branch env)')).toBeTruthy()
    expect(screen.getByText(gatewayHost)).toBeTruthy()

    // Providers tab: edit branch_env provider and verify billing recovery link renders safely.
    await user.click(screen.getByRole('tab', { name: 'Providers' }))
    expect(await screen.findByText('Branch Neon Gateway')).toBeTruthy()
    await user.click(screen.getByRole('button', { name: 'Edit provider Branch Neon Gateway' }))
    expect(screen.queryByLabelText('API key')).toBeNull()
    await user.click(screen.getByTestId('probe-provider-button'))
    const link = await screen.findByRole('link', {
      name: 'Open Neon AI Gateway billing recovery (opens in a new tab)',
    })
    expect(link.getAttribute('href')).toBe('https://console.neon.tech/app/billing')
    await user.click(screen.getByRole('button', { name: 'Cancel' }))

    // Models tab: decision model includes gateway Jev while chat selectors hide decision models.
    await user.click(screen.getByRole('tab', { name: 'Models' }))
    const decisionTrigger = await screen.findByLabelText('Decision Model (TypeSafe Jev)')
    await user.click(decisionTrigger)
    const decisionListbox = await screen.findByRole('listbox')
    expect(
      within(decisionListbox).getByRole('option', {
        name: 'Branch Neon Gateway · typesafeai-jev-1-14-0',
      }),
    ).toBeTruthy()
    expect(
      within(decisionListbox).queryByRole('option', {
        name: 'Branch Neon Gateway · claude-sonnet-5-5',
      }),
    ).toBeNull()
    await user.keyboard('{Escape}')
    await waitForElementToBeRemoved(() =>
      screen.queryByRole('option', { name: 'Branch Neon Gateway · typesafeai-jev-1-14-0' }),
    )

    const primaryTrigger = screen.getByLabelText('Primary LLM Model')
    await user.click(primaryTrigger)
    const primaryListbox = await screen.findByRole('listbox')
    expect(
      within(primaryListbox).getByRole('option', {
        name: 'Branch Neon Gateway · claude-sonnet-5-5',
      }),
    ).toBeTruthy()
    expect(
      within(primaryListbox).queryByRole('option', {
        name: 'Branch Neon Gateway · typesafeai-jev-1-14-0',
      }),
    ).toBeNull()
  })

  it('filters decision-only Jev models from chat selectors and matches backend regex parity', async () => {
    const timestamps = {
      last_tested_at: '2026-12-28T10:00:00Z',
      created_at: '2026-12-28T10:00:00Z',
      updated_at: '2026-12-28T10:00:00Z',
    }
    mockBackend({
      'GET /api/providers': () =>
        json({
          dialects: [],
          providers: [
            {
              ...timestamps,
              id: 'prov-typesafe',
              name: 'Direct TypeSafe',
              dialect: 'typesafe',
              credential_source: 'explicit',
              api_mode: 'auto',
              base_url: 'https://api.typesafe.ai',
              has_api_key: true,
              api_key_hint: 'ts-...1234',
              default_model: 'jev-1.14.0',
              cached_models: [
                { id: 'jev-1.14.0', label: 'Jev 1.14.0', role: 'chat' },
                { id: 'typesafeai-jev-1-14-0', label: 'Neon Jev', role: 'decision' },
              ],
            },
            {
              ...timestamps,
              id: 'prov-neon-uncached',
              name: 'Uncached Neon',
              dialect: 'neon_ai_gateway',
              credential_source: 'branch_env',
              api_mode: 'auto',
              base_url: null,
              has_api_key: true,
              api_key_hint: null,
              default_model: 'openjev-1.0',
              cached_models: [],
            },
            {
              ...timestamps,
              id: 'prov-legacy-oai',
              name: 'Legacy Gateway',
              dialect: 'openai_compatible',
              credential_source: 'explicit',
              api_mode: 'chat',
              base_url: 'https://gateway.example.com/v1',
              has_api_key: true,
              api_key_hint: 'sk-...5678',
              default_model: 'gpt-5',
              cached_models: [
                { id: 'gpt-5', label: 'GPT-5', role: 'chat' },
                { id: 'typesafeai-jev-1-14-0', label: 'Legacy Jev', role: 'chat' },
              ],
            },
          ],
          encryption_configured: true,
          allow_private_endpoints: false,
          neon_ai_gateway_configured: true,
          neon_ai_gateway_host: 'https://br-branch-123-api.ai.us-east-2.aws.neon.tech',
        }),
    })

    const { user } = renderSettings()
    await user.click(screen.getByRole('tab', { name: 'Models' }))

    const decisionTrigger = await screen.findByLabelText('Decision Model (TypeSafe Jev)')
    await user.click(decisionTrigger)
    const decisionListbox = await screen.findByRole('listbox')
    expect(
      within(decisionListbox).getByRole('option', { name: 'Direct TypeSafe · jev-1.14.0' }),
    ).toBeTruthy()
    expect(
      within(decisionListbox).getByRole('option', { name: 'Uncached Neon · openjev-1.0' }),
    ).toBeTruthy()
    expect(
      within(decisionListbox).queryByRole('option', {
        name: 'Direct TypeSafe · typesafeai-jev-1-14-0',
      }),
    ).toBeNull()
    expect(
      within(decisionListbox).queryByRole('option', {
        name: 'Legacy Gateway · typesafeai-jev-1-14-0',
      }),
    ).toBeNull()
    await user.keyboard('{Escape}')
    await waitForElementToBeRemoved(() =>
      screen.queryByRole('option', { name: 'Direct TypeSafe · jev-1.14.0' }),
    )

    const primaryTrigger = screen.getByLabelText('Primary LLM Model')
    await user.click(primaryTrigger)
    const primaryListbox = await screen.findByRole('listbox')
    expect(
      within(primaryListbox).getByRole('option', { name: 'Legacy Gateway · gpt-5' }),
    ).toBeTruthy()
    expect(
      within(primaryListbox).queryByRole('option', { name: 'Direct TypeSafe · jev-1.14.0' }),
    ).toBeNull()
    expect(
      within(primaryListbox).queryByRole('option', { name: 'Uncached Neon · openjev-1.0' }),
    ).toBeNull()
    expect(
      within(primaryListbox).getByRole('option', {
        name: 'Legacy Gateway · typesafeai-jev-1-14-0',
      }),
    ).toBeTruthy()
  })

  it('does not show neon_ai_gateway_host when workspace_env is active', async () => {
    const gatewayHost = 'https://br-branch-123-api.ai.us-east-2.aws.neon.tech'
    mockBackend({
      'GET /api/settings': () =>
        json(
          settingsView(
            {},
            {
              llm_api_key_configured: true,
              llm_base_url: null,
              llm_credential_source: 'workspace_env',
              neon_ai_gateway_configured: true,
              neon_ai_gateway_host: gatewayHost,
            },
          ),
        ),
      'GET /api/providers': () =>
        json({
          dialects: [],
          providers: [],
          encryption_configured: true,
          allow_private_endpoints: false,
          neon_ai_gateway_configured: true,
          neon_ai_gateway_host: gatewayHost,
        }),
    })

    const { user } = renderSettings()

    expect(await screen.findByText('Ready (/readyz)')).toBeTruthy()
    expect(screen.queryByText('Neon AI Gateway (branch env)')).toBeNull()
    expect(screen.queryByText(gatewayHost)).toBeNull()

    await user.click(screen.getByRole('tab', { name: 'Models' }))
    expect(await screen.findByText('Configured via FLEET_LLM_BASE_URL in .env')).toBeTruthy()
    expect(screen.getByText('Provider default')).toBeTruthy()
    expect(screen.queryByText(gatewayHost)).toBeNull()
  })

  it('guards llmCredentialDisplay when neon_ai_gateway_configured is false', async () => {
    mockBackend({
      'GET /api/settings': () =>
        json(
          settingsView(
            {},
            {
              llm_api_key_configured: false,
              llm_base_url: null,
              llm_credential_source: 'neon_ai_gateway',
              neon_ai_gateway_configured: false,
              neon_ai_gateway_host: null,
            },
          ),
        ),
    })

    renderSettings()

    expect(await screen.findByText('Missing')).toBeTruthy()
    expect(screen.queryByText('Neon AI Gateway (branch env)')).toBeNull()
  })

  it('blocks non-HTTPS billing recovery URLs in probe errors', async () => {
    const recoveryUrls = ['javascript:alert(1)', 'http://console.neon.tech/app/billing']
    let callCount = 0
    const dialects = [
      {
        dialect: 'neon_ai_gateway',
        label: 'Neon AI Gateway',
        default_base_url: null,
        default_api_mode: 'auto',
        requires_api_key: false,
        requires_base_url: false,
        supports_api_mode: true,
      },
    ]
    const neonProvider = {
      id: 'prov-neon-gw',
      name: 'Branch Neon Gateway',
      dialect: 'neon_ai_gateway',
      credential_source: 'branch_env',
      api_mode: 'auto',
      base_url: null,
      has_api_key: true,
      api_key_hint: null,
      default_model: null,
      cached_models: [],
      last_tested_at: null,
      created_at: '2026-12-28T10:00:00Z',
      updated_at: '2026-12-28T10:00:00Z',
    }
    mockBackend({
      'GET /api/providers': () =>
        json({
          dialects,
          providers: [neonProvider],
          encryption_configured: false,
          allow_private_endpoints: false,
          neon_ai_gateway_configured: true,
          neon_ai_gateway_host: 'https://br-branch-123-api.ai.us-east-2.aws.neon.tech',
        }),
      'POST /api/providers/probe': () =>
        json({
          ok: false,
          models: [],
          count: 0,
          error: `Blocked recovery URL #${callCount + 1}`,
          unavailable_reason: 'paid_plan_required',
          recovery_url: recoveryUrls[callCount++] ?? null,
        }),
    })

    const { user } = renderSettings()
    await user.click(screen.getByRole('tab', { name: 'Providers' }))
    await user.click(await screen.findByRole('button', { name: 'Edit provider Branch Neon Gateway' }))

    await user.click(screen.getByTestId('probe-provider-button'))
    expect(await screen.findByText('Blocked recovery URL #1')).toBeTruthy()
    expect(screen.queryByRole('link')).toBeNull()

    await user.click(screen.getByTestId('probe-provider-button'))
    expect(await screen.findByText('Blocked recovery URL #2')).toBeTruthy()
    expect(screen.queryByRole('link')).toBeNull()
  })

  it('validates explicit Neon AI Gateway credentials, clears stale probe state, and handles branch_env delete copy', async () => {
    const gatewayHost = 'https://br-branch-123-api.ai.us-east-2.aws.neon.tech'
    const dialects = [
      {
        dialect: 'openai',
        label: 'OpenAI',
        default_base_url: 'https://api.openai.com/v1',
        default_api_mode: 'responses',
        requires_api_key: true,
        requires_base_url: false,
        supports_api_mode: true,
      },
      {
        dialect: 'neon_ai_gateway',
        label: 'Neon AI Gateway',
        default_base_url: null,
        default_api_mode: 'auto',
        requires_api_key: false,
        requires_base_url: false,
        supports_api_mode: true,
      },
    ]
    const neonProvider = {
      id: 'prov-neon-gw',
      name: 'Branch Neon Gateway',
      dialect: 'neon_ai_gateway',
      credential_source: 'branch_env',
      api_mode: 'auto',
      base_url: null,
      has_api_key: true,
      api_key_hint: null,
      default_model: null,
      cached_models: [],
      last_tested_at: null,
      created_at: '2026-12-28T10:00:00Z',
      updated_at: '2026-12-28T10:00:00Z',
    }

    let resolveProbe: ((response: Response) => void) | null = null
    const { requests } = mockBackend({
      'GET /api/providers': () =>
        json({
          dialects,
          providers: [
            neonProvider,
            {
              ...neonProvider,
              id: 'prov-explicit',
              name: 'Explicit Gateway',
              credential_source: 'explicit',
              base_url: gatewayHost,
              api_key_hint: 'nt_...1234',
            },
          ],
          encryption_configured: false,
          allow_private_endpoints: false,
          neon_ai_gateway_configured: true,
          neon_ai_gateway_host: gatewayHost,
        }),
      'POST /api/providers/probe': () =>
        new Promise<Response>((resolve) => {
          resolveProbe = resolve
        }) as unknown as Response,
    })

    const { user } = renderSettings()
    await user.click(screen.getByRole('tab', { name: 'Providers' }))
    await user.click(await screen.findByRole('button', { name: 'Edit provider Branch Neon Gateway' }))

    // Neon AI Gateway uses gateway-specific API dialect label.
    expect(screen.getByLabelText('Neon AI Gateway API dialect')).toBeTruthy()

    // While probing, dialect and credential-source selects are disabled.
    const probeButton = screen.getByTestId('probe-provider-button')
    await user.click(probeButton)
    expect(
      (screen.getByLabelText('Provider dialect preset') as HTMLButtonElement).disabled,
    ).toBe(true)
    expect(
      (screen.getByLabelText('Neon AI Gateway credential source') as HTMLButtonElement).disabled,
    ).toBe(true)

    resolveProbe!(
      json({
        ok: true,
        count: 2,
        models: [
          { id: 'typesafeai-jev-1-14-0', label: 'TypeSafe Jev', role: 'decision' },
          { id: 'claude-sonnet-5-5', label: 'Claude Sonnet 5.5', role: 'chat' },
        ],
      }),
    )

    expect(await screen.findByText('Connected — discovered 2 models from /models.')).toBeTruthy()
    expect(
      (screen.getByRole('combobox', { name: 'Default provider model' }) as HTMLInputElement).value,
    ).toBe('claude-sonnet-5-5')

    // Switch branch_env -> explicit without FLEET_CREDENTIALS_ENCRYPTION_KEY.
    await user.click(screen.getByLabelText('Neon AI Gateway credential source'))
    const sourceListbox = await screen.findByRole('listbox')
    await user.click(
      within(sourceListbox).getByRole('option', {
        name: 'Explicit URL & token (stored encrypted)',
      }),
    )
    await waitForElementToBeRemoved(() =>
      screen.queryByRole('option', { name: 'Explicit URL & token (stored encrypted)' }),
    )

    // Stale probe banner cleared, label is 'API key' (not optional), and encryption alert shows.
    expect(screen.queryByText('Connected — discovered 2 models from /models.')).toBeNull()
    expect(screen.getByLabelText('API key')).toBeTruthy()
    expect(screen.queryByLabelText('API key (optional for local / keyless)')).toBeNull()
    expect(
      screen.getByText(/in the backend environment to store encrypted API keys/),
    ).toBeTruthy()

    // Submitting explicit without an API key is blocked even when editing a branch_env provider.
    await user.type(
      screen.getByLabelText('Base URL (required)'),
      'https://br-explicit-api.ai.us-east-2.aws.neon.tech',
    )
    await user.click(screen.getByTestId('save-provider-button'))
    expect(
      await screen.findByText(/Neon AI Gateway requires an API key/),
    ).toBeTruthy()
    expect(requests('PATCH')).toHaveLength(0)

    // Toggle back explicit -> branch_env clears validation error and hides API key field.
    await user.click(screen.getByLabelText('Neon AI Gateway credential source'))
    const backListbox = await screen.findByRole('listbox')
    await user.click(
      within(backListbox).getByRole('option', {
        name: 'Branch environment (NEON_AI_GATEWAY_*)',
      }),
    )
    await waitForElementToBeRemoved(() =>
      screen.queryByRole('option', { name: 'Branch environment (NEON_AI_GATEWAY_*)' }),
    )
    expect(screen.queryByLabelText('API key')).toBeNull()
    expect(screen.queryByText(/Neon AI Gateway requires an API key/)).toBeNull()

    await user.click(screen.getByRole('button', { name: 'Cancel' }))

    await user.click(screen.getByRole('button', { name: 'Edit provider Explicit Gateway' }))
    expect(await screen.findByPlaceholderText(/Saved .*1234/)).toBeTruthy()
    expect(screen.queryByRole('switch', { name: 'Clear saved API key' })).toBeNull()
    await user.click(screen.getByRole('button', { name: 'Cancel' }))

    // Delete confirmation for branch_env rows does not mention encrypted credentials.
    await user.click(screen.getByRole('button', { name: 'Delete provider Branch Neon Gateway' }))
    expect(await screen.findByText(/Branch environment variables in/)).toBeTruthy()
    expect(screen.queryByText(/and its encrypted credentials/)).toBeNull()
  })

  it('allows clearing the saved API key on an existing key-requiring provider', async () => {
    const providerId = 'prov-openai-1'
    const existingProvider = {
      id: providerId,
      name: 'Work OpenAI',
      dialect: 'openai',
      credential_source: 'explicit',
      api_mode: 'responses',
      base_url: 'https://api.openai.com/v1',
      has_api_key: true,
      api_key_hint: 'sk-...1234',
      default_model: 'gpt-5',
      cached_models: [],
      last_tested_at: null,
      created_at: '2026-12-28T10:00:00Z',
      updated_at: '2026-12-28T10:00:00Z',
    }
    const { requests } = mockBackend({
      'GET /api/providers': () =>
        json({
          dialects: [
            {
              dialect: 'openai',
              label: 'OpenAI',
              default_base_url: 'https://api.openai.com/v1',
              default_api_mode: 'responses',
              requires_api_key: true,
              requires_base_url: false,
              supports_api_mode: true,
            },
          ],
          providers: [existingProvider],
          encryption_configured: true,
          allow_private_endpoints: false,
          neon_ai_gateway_configured: false,
          neon_ai_gateway_host: null,
        }),
      [`PATCH /api/providers/${providerId}`]: () =>
        json({ ...existingProvider, has_api_key: false, api_key_hint: null }),
    })

    const { user } = renderSettings()
    await user.click(screen.getByRole('tab', { name: 'Providers' }))
    await user.click(await screen.findByRole('button', { name: 'Edit provider Work OpenAI' }))
    await user.click(await screen.findByRole('switch', { name: 'Clear saved API key' }))
    await user.click(screen.getByTestId('save-provider-button'))

    await waitFor(() => {
      expect(screen.queryByTestId('save-provider-button')).toBeNull()
      expect(requests('PATCH')).toEqual([
        {
          url: `/api/providers/${providerId}`,
          body: expect.objectContaining({ api_key: null }),
        },
      ])
    })
  })

  it('hides admin tabs, status, and reset for non-admins and saves only session model override', async () => {
    const { fetchMock, requests } = mockBackend({
      'GET /api/settings': () => json(settingsView({ llm_model: 'openai/gpt-5-mini' }, null)),
      'GET /api/settings/models': () =>
        json({
          workspace_default: 'openai/gpt-5-mini',
          models: [
            {
              id: 'provider/p1/claude-sonnet-5-5',
              label: 'Claude Sonnet 5.5',
              provider: 'Neon AI Gateway',
              dialect: 'neon_ai_gateway',
              role: 'chat',
            },
          ],
        }),
    })
    const nonAdmin: MeResponse = {
      user_id: 'neon:usr_alice',
      auth_mode: 'bearer',
      auth_kind: 'workspace_bearer',
      is_admin: false,
      email: 'alice@example.com',
      name: 'Alice',
    }
    const { user, onUpdateSession } = renderSettings({ withSession: true, principal: nonAdmin, authMode: 'bearer' })

    expect(screen.queryByRole('tab', { name: 'Providers' })).toBeNull()
    expect(screen.queryByRole('tab', { name: 'Sandbox & Tracing' })).toBeNull()
    expect(screen.queryByText('Infrastructure Status')).toBeNull()
    expect(screen.queryByText('Status unavailable.')).toBeNull()
    expect(screen.queryByRole('button', { name: 'Reset defaults' })).toBeNull()
    // Bearer input remains visible in bearer mode even for non-admins so they can enter admin token.
    expect(screen.getByLabelText('API Bearer Token')).toBeTruthy()
    expect(saveButton().disabled).toBe(true)

    await user.click(screen.getByRole('tab', { name: 'RLM Limits' }))
    expect((await screen.findByLabelText('Max output chars exact value') as HTMLInputElement).disabled).toBe(true)

    await user.click(screen.getByRole('tab', { name: 'Models' }))
    const primarySelect = await screen.findByLabelText('Primary LLM Model') as HTMLButtonElement
    expect(primarySelect.disabled).toBe(true)
    // Env-default model omitted from catalog falls back to raw model ID label.
    expect(primarySelect.textContent).toContain('openai/gpt-5-mini')
    expect(fetchMock.mock.calls.some(([url]) => String(url) === '/api/providers')).toBe(false)
    expect(fetchMock.mock.calls.some(([url]) => String(url) === '/readyz')).toBe(false)

    // Choose a session model override and save: only onUpdateSession runs, never api.updateSettings.
    await user.click(await screen.findByRole('combobox', { name: 'Model: Default model' }))
    await user.click(await screen.findByText('Claude Sonnet 5.5'))
    expect(saveButton().disabled).toBe(false)
    await user.click(saveButton())

    await waitFor(() => expect(onUpdateSession).toHaveBeenCalledWith('s1', {
      model_override: 'provider/p1/claude-sonnet-5-5',
    }))
    expect(requests('PATCH')).toHaveLength(0)
  })

  it('hides bearer input in local mode and shows unclaimed_workspace_projects banner only for neon_auth admins', async () => {
    mockBackend({
      'GET /api/settings': () => json(settingsView({}, { unclaimed_workspace_projects: 3 })),
    })
    const adminNeon: MeResponse = {
      user_id: 'neon:usr_carol',
      auth_mode: 'neon_auth',
      auth_kind: 'neon_jwt',
      is_admin: true,
      email: 'carol@example.com',
      name: 'Carol',
    }
    const first = renderSettings({ principal: adminNeon, authMode: 'neon_auth' })
    expect(await screen.findByText(/3 unclaimed projects belong to/)).toBeTruthy()
    expect(screen.getByText('fleet-rlm auth transfer-projects')).toBeTruthy()
    expect(screen.queryByLabelText('API Bearer Token')).toBeNull()
    first.unmount()

    const second = renderSettings({ principal: adminNeon, authMode: 'local' })
    await screen.findByText('Ready (/readyz)')
    expect(screen.queryByLabelText('API Bearer Token')).toBeNull()
    expect(screen.queryByText(/unclaimed projects/)).toBeNull()
    second.unmount()

    renderSettings({ principal: adminNeon, authMode: 'bearer' })
    await screen.findByText('Ready (/readyz)')
    expect(screen.queryByText(/unclaimed projects/)).toBeNull()
    expect(screen.getByLabelText('API Bearer Token')).toBeTruthy()
  })

  it('includes environment and gateway catalog models in admin Settings selectors', async () => {
    let savedOverrides: Partial<WorkspaceSettingsFields> = {}
    const { requests } = mockBackend({
      'GET /api/settings': () => json(settingsView(savedOverrides)),
      'GET /api/providers': () => json({
        providers: [],
        dialects: [],
        encryption_configured: true,
        allow_private_endpoints: false,
        neon_ai_gateway_configured: true,
        neon_ai_gateway_host: 'https://br-branch-123-api.ai.us-east-2.aws.neon.tech',
      }),
      'GET /api/settings/models': () => json({
        workspace_default: 'openai/gpt-5-mini',
        models: [
          {
            id: 'openai/gpt-5-mini',
            label: 'GPT-5-mini',
            provider: 'Environment',
            dialect: 'openai',
            role: 'chat',
          },
          {
            id: 'claude-sonnet-5-5',
            label: 'claude-sonnet-5-5',
            provider: 'Neon AI Gateway',
            dialect: 'neon_ai_gateway',
            role: 'chat',
          },
          {
            id: 'typesafeai-jev-1-14-0',
            label: 'typesafeai-jev-1-14-0',
            provider: 'Neon AI Gateway',
            dialect: 'neon_ai_gateway',
            role: 'decision',
          },
        ],
      }),
      'GET /api/settings/models?role=sub_llm_model': () => json({
        workspace_default: 'openai/gpt-5-nano',
        models: [{ id: 'openai/gpt-4.1-mini', label: 'GPT-4.1-mini', provider: 'Environment', dialect: 'openai' }],
      }),
      'PATCH /api/settings': (body) => {
        savedOverrides = { ...savedOverrides, ...(body as Partial<WorkspaceSettingsFields>) }
        return json(settingsView(savedOverrides))
      },
    })

    const { user } = renderSettings()
    await user.click(await screen.findByRole('tab', { name: 'Models' }))
    const primary = await screen.findByLabelText('Primary LLM Model')
    await user.click(await screen.findByLabelText('Sub-LLM Model'))
    expect(await screen.findByRole('option', { name: 'Environment · GPT-4.1-mini' })).toBeTruthy()
    expect(screen.queryByRole('option', { name: /claude-sonnet-5-5/ })).toBeNull()
    await user.keyboard('{Escape}')
    await user.click(primary)

    expect(await screen.findByRole('option', { name: 'Neon AI Gateway · claude-sonnet-5-5' })).toBeTruthy()
    expect(screen.queryByRole('option', { name: /typesafeai-jev/ })).toBeNull()
    await user.click(screen.getByRole('option', { name: 'Neon AI Gateway · claude-sonnet-5-5' }))
    await user.click(saveButton())

    await waitFor(() => expect(requests('PATCH')).toEqual([
      { url: '/api/settings', body: { llm_model: 'claude-sonnet-5-5' } },
    ]))
  })
})
