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

describe('thread result endpoints', () => {
  afterEach(() => vi.unstubAllGlobals())

  it('fetches thread results with URL encoding and AbortSignal', async () => {
    const rows = [{ id: 'r1', run_id: 'a1', path: 'artifacts/book.xlsx', published_id: null }]
    const fetch = vi.fn<typeof globalThis.fetch>(async () => Response.json(rows))
    vi.stubGlobal('fetch', fetch)
    const { signal } = new AbortController()
    await expect(createApi('tok').threadResults('p/1', 's 1', signal)).resolves.toEqual(rows)
    expect(fetch).toHaveBeenCalledExactlyOnceWith(
      '/api/projects/p%2F1/threads/s%201/results',
      { headers: { Authorization: 'Bearer tok' }, signal },
    )
  })

  it('retries a result and maps HTTP 200 and 202 to pending state', async () => {
    const file = { id: 'v4', path: 'results/book.xlsx', revision: 4 }
    const fetch = vi.fn<typeof globalThis.fetch>()
      .mockResolvedValueOnce(Response.json(file, { status: 200 }))
      .mockResolvedValueOnce(Response.json({ ...file, state: 'staging', revision: null }, { status: 202 }))
    vi.stubGlobal('fetch', fetch)
    const { signal } = new AbortController()
    const api = createApi('tok')

    await expect(api.retryResult('p/1', 's 1', 'item/1', signal)).resolves.toEqual({ file, pending: false })
    await expect(api.retryResult('p/1', 's 1', 'item/1', signal)).resolves.toEqual({
      file: { ...file, state: 'staging', revision: null },
      pending: true,
    })
    expect(fetch).toHaveBeenNthCalledWith(
      1,
      '/api/projects/p%2F1/threads/s%201/results/item%2F1/retry',
      { method: 'POST', headers: { Authorization: 'Bearer tok' }, signal },
    )
  })
})

describe('skill endpoints', () => {
  afterEach(() => vi.unstubAllGlobals())

  it('fetches skill detail with optional project_id and AbortSignal', async () => {
    const detail = { name: 'data-analysis', description: 'Analyze data', body: '# Steps' }
    const fetch = vi.fn<typeof globalThis.fetch>(async () => Response.json(detail))
    vi.stubGlobal('fetch', fetch)
    const { signal } = new AbortController()
    const api = createApi('tok')

    await expect(api.getSkill('data-analysis', signal)).resolves.toEqual(detail)
    await expect(api.getSkill('custom-skill', signal, 'p1')).resolves.toEqual(detail)

    expect(fetch).toHaveBeenNthCalledWith(
      1,
      '/api/skills/data-analysis',
      { headers: { Authorization: 'Bearer tok' }, signal },
    )
    expect(fetch).toHaveBeenNthCalledWith(
      2,
      '/api/skills/custom-skill?project_id=p1',
      { headers: { Authorization: 'Bearer tok' }, signal },
    )
  })
})
