// @vitest-environment jsdom
import '@/test/dom'
import { render, screen } from '@testing-library/react'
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

      expect(
        await screen.findByText(
          'To choose another model, add a provider in Settings and fetch its models.',
        ),
      ).toBeTruthy()
      expect(screen.queryByText('TypeSafe Jev')).toBeNull()
      expect(screen.queryByText('Direct Jev')).toBeNull()
    } finally {
      vi.unstubAllGlobals()
    }
  })
})
