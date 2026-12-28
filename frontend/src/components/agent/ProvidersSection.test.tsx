import { renderToStaticMarkup } from 'react-dom/server'
import { expect, it, vi } from 'vitest'
import { TooltipProvider } from '@/components/ui/tooltip'
import { createBearerApi, type LLMProviderView } from '@/lib/api'
import { ModelCombobox } from './ModelCombobox'
import { ProvidersSection } from './ProvidersSection'

const times = { created_at: '2026-11-25T10:00:00Z', updated_at: '2026-11-26T08:30:00Z' }
const providers: LLMProviderView[] = [
  {
    ...times,
    id: 'prov-openai',
    name: 'OpenAI Prod',
    dialect: 'openai',
    api_mode: 'responses',
    base_url: 'https://api.openai.com/v1',
    has_api_key: true,
    api_key_hint: 'sk-...9a4f',
    default_model: 'gpt-5',
    cached_models: [{ id: 'gpt-5', label: 'GPT-5', owned_by: 'openai' }],
    last_tested_at: '2026-11-26T08:30:00Z',
  },
  {
    ...times,
    id: 'prov-ollama',
    name: 'Local Ollama',
    dialect: 'ollama',
    api_mode: 'chat',
    base_url: 'http://localhost:11434/v1',
    has_api_key: false,
    api_key_hint: null,
    default_model: 'qwen2.5-coder:32b',
    cached_models: [],
    last_tested_at: null,
  },
  {
    ...times,
    id: 'prov-neon',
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
    last_tested_at: '2026-11-26T08:30:00Z',
  },
]

function section(props: Partial<Parameters<typeof ProvidersSection>[0]> = {}) {
  return renderToStaticMarkup(
    <TooltipProvider>
      <ProvidersSection dialects={[]} api={createBearerApi('token')} providers={providers} loading={false}
        encryptionConfigured allowPrivateEndpoints={false}
        neonAiGatewayConfigured neonAiGatewayHost="https://br-branch-123-api.ai.us-east-2.aws.neon.tech"
        loadError={null}
        onRetry={() => {}} onChanged={() => {}} onOpenModels={() => {}} {...props} />
    </TooltipProvider>,
  )
}

it('lists each provider with a masked key and its actions', () => {
  const html = section()
  for (const text of [
    'provider-row-prov-openai', 'sk-...9a4f', 'Responses API', 'Fetch /models', 'Open Models',
    'Edit provider OpenAI Prod', 'Delete provider OpenAI Prod', 'Local Ollama', 'No API key',
    'provider-row-prov-neon', 'Branch Neon Gateway', 'Branch env',
    'https://br-branch-123-api.ai.us-east-2.aws.neon.tech',
  ]) expect(html).toContain(text)
  expect(html).not.toContain('FLEET_CREDENTIALS_ENCRYPTION_KEY')
})

it('explains how to create a missing encryption key', () => {
  const html = section({ encryptionConfigured: false })
  expect(html).toContain('FLEET_CREDENTIALS_ENCRYPTION_KEY is not configured')
  expect(html).toContain('Fernet.generate_key()')
  expect(html).toContain('Neon AI Gateway branch-env providers still work without it.')
})

it('shows API mode badge on Neon AI Gateway cards when dialect supports api mode', () => {
  const html = section({
    dialects: [
      {
        dialect: 'neon_ai_gateway',
        label: 'Neon AI Gateway',
        default_api_mode: 'auto',
        default_base_url: null,
        requires_api_key: false,
        requires_base_url: false,
        supports_api_mode: true,
      },
    ],
    providers: [
      {
        ...providers[2],
        api_mode: 'chat',
      },
    ],
  })
  expect(html).toContain('Chat Completions')
})

it('shows a load error with a retry instead of an empty list', () => {
  const html = section({ providers: null, loadError: 'Service unavailable' })
  expect(html).toContain('Service unavailable')
  expect(html).toContain('Retry')
  expect(html).not.toContain('No custom LLM providers registered yet')
})

it('labels the model field as an accessible combobox', () => {
  const html = renderToStaticMarkup(
    <TooltipProvider>
      <ModelCombobox id="root-lm" ariaLabel="Root LM model" value="openai/gpt-5" onChange={() => {}}
        models={[{ id: 'openai/gpt-5', label: 'GPT-5', owned_by: 'openai' }]}
        onRefresh={() => {}} placeholder="Select root LM" />
    </TooltipProvider>,
  )
  for (const text of [
    'id="root-lm"', 'role="combobox"', 'aria-autocomplete="list"', 'aria-label="Root LM model"',
    'value="openai/gpt-5"', 'aria-label="Refresh models"', 'aria-label="Browse models"',
  ]) expect(html).toContain(text)
})

it('calls the provider routes', async () => {
  const fetchMock = vi.fn<typeof fetch>().mockImplementation(async () => Response.json({}))
  vi.stubGlobal('fetch', fetchMock)
  try {
    const api = createBearerApi('secret-bearer')
    await api.listProviders()
    await api.createProvider({ name: 'OpenAI Prod', dialect: 'openai', api_key: 'sk-test-1234' })
    await api.updateProvider('prov-openai', { api_key: null })
    await api.probeProvider({ dialect: 'openai_compatible', base_url: 'https://gateway.example.com/v1' })
    await api.refreshProviderModels('prov-openai')
    await api.deleteProvider('prov-openai')
    expect(fetchMock.mock.calls.map(([url, init]) => [url, init?.method ?? 'GET'])).toEqual([
      ['/api/providers', 'GET'],
      ['/api/providers', 'POST'],
      ['/api/providers/prov-openai', 'PATCH'],
      ['/api/providers/probe', 'POST'],
      ['/api/providers/prov-openai/models', 'POST'],
      ['/api/providers/prov-openai', 'DELETE'],
    ])
  } finally {
    vi.unstubAllGlobals()
  }
})
