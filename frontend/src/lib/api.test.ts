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

describe('project file endpoints', () => {
  afterEach(() => vi.unstubAllGlobals())

  it('sends an edited file as a new version and returns it', async () => {
    const file = { id: 'v4', path: 'results/book.csv', revision: 4 }
    const fetch = vi.fn<typeof globalThis.fetch>(async () => Response.json(file, { status: 201 }))
    vi.stubGlobal('fetch', fetch)
    await expect(createApi('tok').saveProjectFileVersion('p/1', 'v/3', new Blob(['a,b']), 'book.csv')).resolves.toEqual(file)

    expect(fetch).toHaveBeenCalledExactlyOnceWith('/api/projects/p%2F1/files/v%2F3/versions', {
      method: 'POST', headers: { Authorization: 'Bearer tok' }, body: expect.any(FormData),
    })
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

  it('sends project_id on createSession and scope on installSkill', async () => {
    const fetch = vi.fn<typeof globalThis.fetch>(async () => Response.json({ id: 's1', project_id: 'p1', name: 'my-skill', description: 'desc' }, { status: 201 }))
    vi.stubGlobal('fetch', fetch)
    const api = createApi('tok')

    await api.createSession('p1')
    await api.createSession('p1', 'Budget')
    await api.installSkill('s1', 'artifacts/my-skill/SKILL.md', 'a'.repeat(64))
    await api.installSkill('s1', 'artifacts/my-skill/SKILL.md', 'a'.repeat(64), 'global')

    expect(JSON.parse(String(fetch.mock.calls[0]?.[1]?.body))).toEqual({ project_id: 'p1' })
    expect(JSON.parse(String(fetch.mock.calls[1]?.[1]?.body))).toEqual({ project_id: 'p1', title: 'Budget' })
    expect(JSON.parse(String(fetch.mock.calls[2]?.[1]?.body))).toEqual({
      session_id: 's1', path: 'artifacts/my-skill/SKILL.md', sha256: 'a'.repeat(64), scope: 'project',
    })
    expect(JSON.parse(String(fetch.mock.calls[3]?.[1]?.body))).toEqual({
      session_id: 's1', path: 'artifacts/my-skill/SKILL.md', sha256: 'a'.repeat(64), scope: 'global',
    })
  })
})
