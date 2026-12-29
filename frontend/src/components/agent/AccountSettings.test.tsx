// @vitest-environment jsdom
import '@/test/dom'
import { act, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { Dialog } from '@/components/ui/dialog'
import { SidebarProvider } from '@/components/ui/sidebar'
import { useAccount } from '@/hooks/use-account'
import { createBearerApi, type AccountView, type LLMProviderView } from '@/lib/api'
import type { MeResponse } from '@/lib/auth'
import { AccountNotice } from './AccountNotice'
import { SettingsDialogBody, type SettingsTab } from './SettingsDialogBody'

const alice: MeResponse = {
  user_id: 'neon:alice', auth_mode: 'neon_auth', auth_kind: 'neon_jwt', is_admin: false, email: 'alice@example.com', name: 'Alice',
}

const nothing: AccountView = {
  uses_own_keys: true, can_store_keys: true,
  models: { llm_model: null, sub_llm_model: null, decision_model: null },
  tavily_key_hint: null, daytona_key_hint: null, sandbox_image: null,
  missing: ['provider', 'primary_model', 'daytona_key', 'sandbox_image'],
}

const provider = (id: string, name: string, dialect: LLMProviderView['dialect'], models: string[]): LLMProviderView => ({
  id, name, dialect, api_mode: 'auto', base_url: null, has_api_key: true, api_key_hint: 'sk-…9a4f', default_model: models[0],
  cached_models: models.map((model) => ({ id: model, label: model })), last_tested_at: null,
  created_at: '2026-12-29T00:00:00Z', updated_at: '2026-12-29T00:00:00Z',
}) as LLMProviderView

const dialects = [{
  dialect: 'openai', label: 'OpenAI', default_base_url: 'https://api.openai.com/v1', default_api_mode: 'responses',
  requires_api_key: true, requires_base_url: false, supports_api_mode: true,
}]

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } })

/** Settings for a user with their own keys. Each test changes `state.account` as the server would. */
function renderOwnSettings(tab: SettingsTab, start: Partial<AccountView> = {}, providers: LLMProviderView[] = []) {
  const state = { account: { ...nothing, ...start } }
  const replies = new Map<string, (body: any) => Response>()
  const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const key = `${init?.method ?? 'GET'} ${String(input)}`
    const reply = replies.get(key)
    if (reply) return reply(init?.body ? JSON.parse(String(init.body)) : undefined)
    if (key === 'GET /api/account') return json(state.account)
    if (key === 'GET /api/settings') return json({ effective: {}, defaults: {}, overrides: {}, status: null })
    if (key === 'GET /api/providers') return json({ dialects, providers, encryption_configured: state.account.can_store_keys, allow_private_endpoints: false })
    throw new Error(`Unexpected request: ${key}`)
  })
  vi.stubGlobal('fetch', fetchMock)
  const api = createBearerApi('jwt')
  function Settings() {
    const account = useAccount(api, true)
    return (
      <Dialog open>
        <SidebarProvider>
          <SettingsDialogBody
            api={api} principal={alice} authMode="neon_auth" token="" onTokenChange={vi.fn()}
            theme="system" systemTheme="light" onThemeChange={vi.fn()} onUpdateSession={vi.fn(async () => true)}
            account={account} initialTab={tab}
          />
        </SidebarProvider>
      </Dialog>
    )
  }
  render(<Settings />)
  const calls = (key: string) => fetchMock.mock.calls.filter(([input, init]) => `${init?.method ?? 'GET'} ${String(input)}` === key)
  return { user: userEvent.setup(), state, replies, calls }
}

beforeEach(() => { vi.stubGlobal('isSecureContext', true) })
afterEach(() => {
  vi.unstubAllGlobals()
  vi.useRealTimers()
})

describe('settings for a user with their own keys', () => {
  it('offers only official addresses, and sends none', async () => {
    const { user, replies } = renderOwnSettings('providers')
    let sent: Record<string, unknown> = {}
    replies.set('POST /api/providers', (body) => { sent = body; return json(provider('p1', body.name, 'openai', [])) })

    expect(await screen.findByText('No model provider yet')).toBeTruthy()
    expect(screen.queryByText('Public HTTPS endpoints only')).toBeNull()
    await user.click(screen.getByRole('button', { name: 'Add first provider' }))
    expect(screen.queryByLabelText(/Base URL/)).toBeNull()
    await user.type(screen.getByLabelText('Provider name'), 'Mine')
    await user.type(screen.getByLabelText('API key'), 'my-openai-key')
    await user.click(screen.getByTestId('save-provider-button'))
    await waitFor(() => expect(sent).toMatchObject({ name: 'Mine', dialect: 'openai', base_url: null, api_key: 'my-openai-key' }))
  })

  it('saves models chosen from the user’s own providers', async () => {
    const { user, replies } = renderOwnSettings('models', {}, [
      provider('p1', 'Mine', 'openai', ['gpt-5', 'gpt-5-mini']), provider('p2', 'Gates', 'typesafe', ['jev-latest']),
    ])
    let sent: unknown
    replies.set('PATCH /api/account/models', (body) => {
      sent = body
      return json({ ...nothing, models: { ...nothing.models, ...body } })
    })
    const primary = await screen.findByRole('combobox', { name: 'Primary model' })
    await waitFor(() => expect((primary as HTMLButtonElement).disabled).toBe(false))
    expect(screen.getByRole('combobox', { name: 'Sub-model' }).textContent).toContain('Same as the primary model')
    expect(screen.getByRole('combobox', { name: 'Decision model' }).textContent).toContain('Off')

    await user.click(primary)
    expect(screen.queryByRole('option', { name: 'Gates · jev-latest' })).toBeNull()
    await user.click(await screen.findByRole('option', { name: 'Mine · gpt-5' }))
    await user.click(screen.getByRole('button', { name: 'Save changes' }))
    expect(await screen.findByText('Settings saved.')).toBeTruthy()
    expect(sent).toEqual({ llm_model: 'provider/p1/gpt-5' })
    expect((screen.getByRole('button', { name: 'Save changes' }) as HTMLButtonElement).disabled).toBe(true)
  })

  it('saves a Daytona key on Enter, forgets it, and follows the image build', async () => {
    const { user, state, replies } = renderOwnSettings('sandbox')
    let sent: unknown
    replies.set('PUT /api/account/daytona-key', (body) => {
      sent = body
      state.account = { ...nothing, daytona_key_hint: 'dtn_…9a4f', sandbox_image: { status: 'building', error: null } }
      return json(state.account)
    })
    vi.useFakeTimers({ shouldAdvanceTime: true })
    const input = await screen.findByLabelText('Daytona key') as HTMLInputElement
    expect(input.type).toBe('password')
    await user.type(input, 'my-daytona-key{Enter}')
    expect(await screen.findByText('Building')).toBeTruthy()
    expect(sent).toEqual({ api_key: 'my-daytona-key' })
    expect(input.value).toBe('')
    expect(input.placeholder).toBe('Saved (dtn_…9a4f)')
    expect(screen.queryByRole('button', { name: 'Build image' })).toBeNull()

    state.account = { ...state.account, sandbox_image: { status: 'ready', error: null } }
    await act(() => vi.advanceTimersByTimeAsync(10_000))
    expect(await screen.findByText('Ready')).toBeTruthy()
  })

  it('lets a slow status check finish', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    const { state, replies, calls } = renderOwnSettings('sandbox', {
      daytona_key_hint: 'dtn_…9a4f', sandbox_image: { status: 'building', error: null },
    })
    expect(await screen.findByText('Building')).toBeTruthy()
    let answer!: () => void
    replies.set('GET /api/account', () => new Promise<Response>((resolve) => {
      answer = () => resolve(json({ ...state.account, sandbox_image: { status: 'ready', error: null } }))
    }) as never)
    await act(() => vi.advanceTimersByTimeAsync(10_000))
    const checks = calls('GET /api/account').length
    await act(() => vi.advanceTimersByTimeAsync(20_000))
    expect(calls('GET /api/account')).toHaveLength(checks)
    answer()
    expect(await screen.findByText('Ready')).toBeTruthy()
  })

  it('keeps a refused key in the field and says why', async () => {
    const { user, replies } = renderOwnSettings('sandbox')
    replies.set('PUT /api/account/daytona-key', () => json({ detail: 'This Daytona key also needs: write:images' }, 422))
    const input = await screen.findByLabelText('Daytona key') as HTMLInputElement
    await user.type(input, 'weak-key')
    await user.click(screen.getByRole('button', { name: 'Save' }))
    expect(await screen.findByText('This Daytona key also needs: write:images')).toBeTruthy()
    expect(input.value).toBe('weak-key')
  })

  it('shows why a build failed and starts another', async () => {
    const { user, replies, calls } = renderOwnSettings('sandbox', {
      daytona_key_hint: 'dtn_…9a4f', sandbox_image: { status: 'failed', error: 'the build ran out of time' },
    })
    replies.set('POST /api/account/sandbox-image', () =>
      json({ ...nothing, daytona_key_hint: 'dtn_…9a4f', sandbox_image: { status: 'building', error: null } }))
    expect(await screen.findByText('the build ran out of time')).toBeTruthy()
    await user.click(screen.getByRole('button', { name: 'Build image' }))
    expect(await screen.findByText('Building')).toBeTruthy()
    expect(calls('POST /api/account/sandbox-image')).toHaveLength(1)
  })

  it('removes a key only after it is confirmed', async () => {
    const { user, replies, calls } = renderOwnSettings('providers', { tavily_key_hint: 'tvly…1234' })
    replies.set('DELETE /api/account/tavily-key', () => json(nothing))
    await user.click(await screen.findByRole('button', { name: 'Remove Tavily key' }))
    expect(calls('DELETE /api/account/tavily-key')).toHaveLength(0)
    await user.click(await screen.findByRole('button', { name: 'Remove key' }))
    await waitFor(() => expect(screen.queryByRole('button', { name: 'Remove Tavily key' })).toBeNull())
    expect(calls('DELETE /api/account/tavily-key')).toHaveLength(1)
  })

  it('says when the server cannot store keys', async () => {
    renderOwnSettings('sandbox', { can_store_keys: false })
    expect(await screen.findByText(/This server can’t store keys yet/)).toBeTruthy()
    expect((screen.getByLabelText('Daytona key') as HTMLInputElement).disabled).toBe(true)
  })
})

describe('AccountNotice', () => {
  const ready = { ...nothing, daytona_key_hint: 'dtn', missing: ['sandbox_image' as const] }
  it.each([
    [nothing, 'Before Fleet can answer, add a model provider, a primary model, and a Daytona key.', 'providers'],
    [{ ...ready, sandbox_image: { status: 'building' as const, error: null } }, 'Daytona is building your sandbox image. This takes several minutes.', null],
    [{ ...ready, sandbox_image: { status: 'failed' as const, error: 'x' } }, 'Your sandbox image is not ready.', 'sandbox'],
    [{ ...ready, sandbox_image: { status: 'outdated' as const, error: null } }, 'Fleet needs a new sandbox image in your Daytona account.', 'sandbox'],
    [{ ...nothing, can_store_keys: false }, 'This server can’t store your keys yet. Ask your administrator to set FLEET_CREDENTIALS_ENCRYPTION_KEY.', null],
  ])('names the next step', async (account, text, tab) => {
    const open = vi.fn()
    render(<AccountNotice account={account} onOpenSettings={open} />)
    expect(screen.getByText(text)).toBeTruthy()
    const button = screen.queryByRole('button')
    expect(Boolean(button)).toBe(tab !== null)
    if (button) await userEvent.click(button)
    if (tab) expect(open).toHaveBeenCalledWith(tab)
  })
})
