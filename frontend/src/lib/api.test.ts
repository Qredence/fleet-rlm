import { afterEach, describe, expect, it, vi } from 'vitest'
import { createApi } from './api'

describe('listSessions', () => {
  afterEach(() => vi.unstubAllGlobals())

  it('reads the next page only after a full one', async () => {
    const pages = [Array.from({ length: 500 }, (_, id) => ({ id: String(id) })), [{ id: '500' }]]
    const fetch = vi.fn<(path: string) => Promise<Response>>(async () => Response.json(pages.shift()))
    vi.stubGlobal('fetch', fetch)
    await expect(createApi().listSessions()).resolves.toHaveLength(501)
    expect(fetch.mock.calls.map(([path]) => path)).toEqual([
      '/api/sessions?limit=500&offset=0', '/api/sessions?limit=500&offset=500',
    ])
  })
})
