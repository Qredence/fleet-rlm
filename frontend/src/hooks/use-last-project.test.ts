// @vitest-environment jsdom
import { act, cleanup, renderHook } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { Project } from '@/lib/api'
import { clearBrowserAuthStorage } from '@/lib/auth'
import { LAST_PROJECT_STORAGE_KEY, useLastProject } from './use-last-project'

const project = (id: string, name: string, archived_at: string | null = null): Project => ({
  id, name, revision: 0, archived_at, created_at: '2026-12-15T00:00:00Z',
  instructions: '', skill_allowlist: null, default_pins: [], policy_version: 0,
})

describe('useLastProject', () => {
  afterEach(cleanup)
  beforeEach(() => {
    localStorage.clear()
  })

  it('persists the active project and resolves it across remounts', () => {
    const p1 = project('p1', 'Alpha')
    const p2 = project('p2', 'Beta')
    const { result, unmount } = renderHook(() => useLastProject([p1, p2], p2))
    expect(result.current?.id).toBe('p2')
    expect(localStorage.getItem(LAST_PROJECT_STORAGE_KEY)).toBe('p2')
    unmount()

    const remounted = renderHook(() => useLastProject([p1, p2], undefined))
    expect(remounted.result.current?.id).toBe('p2')
  })

  it('falls back to the first active project and clears stale storage once projects load', () => {
    localStorage.setItem(LAST_PROJECT_STORAGE_KEY, 'archived-p')
    const archived = project('archived-p', 'Old', '2026-12-20T00:00:00Z')
    const active = project('p2', 'Beta')
    const { result } = renderHook(() => useLastProject([archived, active], undefined, { loaded: true }))
    expect(result.current?.id).toBe('p2')
    expect(localStorage.getItem(LAST_PROJECT_STORAGE_KEY)).toBeNull()
  })

  it('syncs across tabs via storage events and clears on auth logout', () => {
    const p1 = project('p1', 'Alpha')
    const p2 = project('p2', 'Beta')
    const { result } = renderHook(() => useLastProject([p1, p2], undefined))
    expect(result.current?.id).toBe('p1')

    act(() => {
      localStorage.setItem(LAST_PROJECT_STORAGE_KEY, 'p2')
      window.dispatchEvent(new StorageEvent('storage', { key: LAST_PROJECT_STORAGE_KEY, newValue: 'p2' }))
    })
    expect(result.current?.id).toBe('p2')

    clearBrowserAuthStorage()
    expect(localStorage.getItem(LAST_PROJECT_STORAGE_KEY)).toBeNull()
  })

  it('returns undefined when no active projects exist', () => {
    const archived = project('archived-p', 'Old', '2026-12-20T00:00:00Z')
    const { result } = renderHook(() => useLastProject([archived], undefined))
    expect(result.current).toBeUndefined()
  })

  it('does not overwrite navigation in another tab', () => {
    const projects = [project('p1', 'Alpha'), project('p2', 'Beta')]
    renderHook(() => useLastProject(projects, projects[0]))
    act(() => {
      localStorage.setItem(LAST_PROJECT_STORAGE_KEY, 'p2')
      window.dispatchEvent(new StorageEvent('storage', { key: LAST_PROJECT_STORAGE_KEY }))
    })
    expect(localStorage.getItem(LAST_PROJECT_STORAGE_KEY)).toBe('p2')
  })

  it('uses the latest project when only writes fail', () => {
    const projects = [project('p1', 'Alpha'), project('p2', 'Beta')]
    localStorage.setItem(LAST_PROJECT_STORAGE_KEY, 'p1')
    const write = vi.spyOn(Storage.prototype, 'setItem').mockImplementationOnce(() => { throw new Error('quota') })
    const { result, rerender } = renderHook((active: boolean) => useLastProject(projects, active ? projects[1] : undefined), { initialProps: true })
    write.mockRestore()
    rerender(false)
    expect(result.current?.id).toBe('p2')
    act(() => window.dispatchEvent(new StorageEvent('storage', { key: LAST_PROJECT_STORAGE_KEY })))
  })
})
