// @vitest-environment jsdom
import '@/test/dom'
import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { describe, expect, it, vi } from 'vitest'
import { createBearerApi } from '@/lib/api'
import { ModelPicker } from './ModelPicker'

describe('ModelPicker', () => {
  it('hides decision-only models from the chat model picker', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () =>
        new Response(
          JSON.stringify({
            workspace_default: 'claude-sonnet-5-5',
            models: [
              {
                id: 'provider/p1/claude-sonnet-5-5',
                label: 'Claude Sonnet 5.5',
                provider: 'Neon AI Gateway',
                dialect: 'neon_ai_gateway',
                role: 'chat',
              },
              {
                id: 'provider/p1/typesafeai-jev-1-14-0',
                label: 'TypeSafe Jev',
                provider: 'Neon AI Gateway',
                dialect: 'neon_ai_gateway',
                role: 'decision',
              },
            ],
          }),
          { status: 200, headers: { 'content-type': 'application/json' } },
        ),
      ),
    )

    try {
      render(
        <ModelPicker
          api={createBearerApi('token')}
          model={null}
          disabled={false}
          saving={false}
          onChange={vi.fn()}
          trigger={<button type="button">Choose model</button>}
        >
          Choose model
        </ModelPicker>,
      )

      expect(await screen.findByText('Claude Sonnet 5.5')).toBeTruthy()
      expect(screen.queryByText('TypeSafe Jev')).toBeNull()
    } finally {
      vi.unstubAllGlobals()
    }
  })

  it('shows empty-catalog guidance when only decision or TypeSafe models exist', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () =>
        new Response(
          JSON.stringify({
            workspace_default: 'openai/gpt-5-mini',
            models: [
              {
                id: 'provider/p1/typesafeai-jev-1-14-0',
                label: 'TypeSafe Jev',
                provider: 'Neon AI Gateway',
                dialect: 'neon_ai_gateway',
                role: 'decision',
              },
              {
                id: 'provider/p2/jev-1.14.0',
                label: 'Direct Jev',
                provider: 'TypeSafe',
                dialect: 'typesafe',
                role: 'chat',
              },
            ],
          }),
          { status: 200, headers: { 'content-type': 'application/json' } },
        ),
      ),
    )

    try {
      render(
        <ModelPicker
          api={createBearerApi('token')}
          model={null}
          disabled={false}
          saving={false}
          onChange={vi.fn()}
          trigger={<button type="button">Choose model</button>}
        >
          Choose model
        </ModelPicker>,
      )

      expect(await screen.findByText('Only the workspace default is available.')).toBeTruthy()
      expect(screen.queryByText('TypeSafe Jev')).toBeNull()
      expect(screen.queryByText('Direct Jev')).toBeNull()
    } finally {
      vi.unstubAllGlobals()
    }
  })

  it('lists environment chat models and shows Retry when refresh fails after caching options', async () => {
    const user = userEvent.setup()
    let calls = 0
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => {
        calls += 1
        if (calls === 2) return new Response(JSON.stringify({ detail: 'offline' }), { status: 503 })
        return new Response(
          JSON.stringify({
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
                id: 'openai/gpt-5-nano',
                label: 'GPT-5-nano',
                provider: 'Environment',
                dialect: null,
                role: 'chat',
              },
            ],
          }),
          { status: 200, headers: { 'content-type': 'application/json' } },
        )
      }),
    )

    try {
      render(
        <ModelPicker
          api={createBearerApi('token')}
          model={null}
          disabled={false}
          saving={false}
          onChange={vi.fn()}
          trigger={<button type="button" aria-label="Choose model">Choose model</button>}
        >
          Choose model
        </ModelPicker>,
      )

      expect(await screen.findByText('GPT-5-nano')).toBeTruthy()
      // Close and reopen: second fetch fails, yet Retry banner must still appear with cached options.
      await user.keyboard('{Escape}')
      await user.click(screen.getByRole('combobox', { name: 'Choose model' }))
      expect(await screen.findByText('The model list could not load.')).toBeTruthy()
      await user.click(screen.getByRole('button', { name: 'Retry' }))
      expect(await screen.findByText('GPT-5-nano')).toBeTruthy()
      expect(calls).toBe(3)
    } finally {
      vi.unstubAllGlobals()
    }
  })

  it('keeps a working saved model selected after it leaves the catalog', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response(
      JSON.stringify({ workspace_default: 'openai/gpt-5-mini', models: [] }),
    )))

    try {
      const pin = { id: 'openai/gpt-4.1-mini', label: 'GPT-4.1-mini', efforts: [], effort: null }
      render(
        <ModelPicker api={createBearerApi()} model={pin.id} disabled={false} saving={false}
          onChange={vi.fn()} effort={{ model: pin, onChange: vi.fn() }} trigger={<button type="button" />}>
          Choose model
        </ModelPicker>,
      )
      const current = await screen.findByRole('option', { name: pin.label })
      expect(current.getAttribute('aria-selected')).toBe('true')
      expect(screen.queryByText(/is unavailable/)).toBeNull()
    } finally {
      vi.unstubAllGlobals()
    }
  })

  it('surfaces an unavailable saved override and offers resetting to the workspace default', async () => {
    const user = userEvent.setup()
    const onChange = vi.fn()
    vi.stubGlobal(
      'fetch',
      vi.fn(async () =>
        new Response(
          JSON.stringify({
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
                id: 'openai/gpt-5-nano',
                label: 'GPT-5-nano',
                provider: 'Environment',
                dialect: 'openai',
                role: 'chat',
              },
            ],
          }),
          { status: 200, headers: { 'content-type': 'application/json' } },
        ),
      ),
    )

    try {
      render(
        <ModelPicker
          api={createBearerApi('token')}
          model="openai/gpt-retired"
          disabled={false}
          saving={false}
          onChange={onChange}
          trigger={<button type="button">Choose model</button>}
        >
          Choose model
        </ModelPicker>,
      )

      expect(await screen.findByText('GPT-retired is unavailable.')).toBeTruthy()
      await user.click(screen.getByRole('button', { name: 'Reset to default' }))
      expect(onChange).toHaveBeenCalledWith(null)
    } finally {
      vi.unstubAllGlobals()
    }
  })
})
