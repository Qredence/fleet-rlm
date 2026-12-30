// @vitest-environment jsdom
import { act, renderHook, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { FleetApi, Session } from '@/lib/api'
import { useSessions } from './use-sessions'

const session = (id: string, last_run_status: Session['last_run_status']): Session => ({
  id,
  project_id: 'p1',
  title: 'Thread',
  model_override: null,
  daytona_sandbox_id: null,
  deleting: false,
  last_run_status,
  created_at: '2026-12-15T00:00:00Z',
  updated_at: '2026-12-15T00:00:00Z',
})

describe('useSessions stop reconciliation', () => {
  beforeEach(() => {
    localStorage.clear()
  })

  afterEach(() => {
    vi.useRealTimers()
  })

  it.each(['running', 'cancelled'] as const)('preserves the server status %s when stop polls fail', async (status) => {
    const listSessions = vi.fn().mockResolvedValueOnce([session('s1', status)]).mockRejectedValue(new Error('offline'))
    const api = { listSessions, getSession: async () => session('s1', status) } as unknown as FleetApi
    const { result } = renderHook(() => useSessions(api, 's1'))
    await waitFor(() => expect(result.current.session?.last_run_status).toBe(status))
    vi.useFakeTimers()
    act(() => result.current.markStopped('s1'))
    await act(async () => { await vi.advanceTimersByTimeAsync(11_000) })
    expect(result.current.session?.last_run_status).toBe(status)
  })

  it('clears a stale running status immediately on markStopped and reconciles with the server', async () => {
    const listSessions = vi.fn()
      .mockResolvedValueOnce([session('s1', 'running')])
      .mockResolvedValueOnce([session('s1', 'running')])
      .mockResolvedValueOnce([session('s1', 'cancelled')])
    const api = {
      listSessions,
      getSession: vi.fn(async () => session('s1', 'running')),
    } as unknown as FleetApi

    const { result } = renderHook(() => useSessions(api, 's1'))
    await waitFor(() => expect(result.current.session?.last_run_status).toBe('running'))

    vi.useFakeTimers()
    act(() => result.current.markStopped('s1'))
    expect(result.current.session?.last_run_status).toBe('cancelled')

    // First poll still returns stale 'running' while backend commits; UI stays cleared.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(350)
    })
    expect(listSessions).toHaveBeenCalledTimes(2)
    expect(result.current.session?.last_run_status).toBe('cancelled')

    // Second poll sees server-committed 'cancelled' and stops further reconciliation polls.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(750)
    })
    expect(listSessions).toHaveBeenCalledTimes(3)
    expect(result.current.session?.last_run_status).toBe('cancelled')

    await act(async () => {
      await vi.advanceTimersByTimeAsync(5000)
    })
    expect(listSessions).toHaveBeenCalledTimes(3)
  })

  it('unmasks a session on clearStoppedAndRefresh when a new run starts', async () => {
    const listSessions = vi.fn()
      .mockResolvedValueOnce([session('s1', 'running')])
      .mockResolvedValueOnce([session('s1', 'running')])
    const api = {
      listSessions,
      getSession: vi.fn(async () => session('s1', 'running')),
    } as unknown as FleetApi

    const { result } = renderHook(() => useSessions(api, 's1'))
    await waitFor(() => expect(result.current.session?.last_run_status).toBe('running'))

    act(() => result.current.markStopped('s1'))
    expect(result.current.session?.last_run_status).toBe('cancelled')

    act(() => result.current.clearStoppedAndRefresh('s1'))
    await waitFor(() => expect(result.current.session?.last_run_status).toBe('running'))
  })

  it('continues reconciling after a concurrent refresh or transient poll failure', async () => {
    const listSessions = vi.fn()
      .mockResolvedValueOnce([session('s1', 'running')])
      .mockRejectedValueOnce(new Error('503 temporary'))
      .mockResolvedValueOnce([session('s1', 'running')])
      .mockResolvedValueOnce([session('s1', 'cancelled')])
    const api = {
      listSessions,
      getSession: vi.fn(async () => session('s1', 'running')),
    } as unknown as FleetApi

    const { result } = renderHook(() => useSessions(api, 's1'))
    await waitFor(() => expect(result.current.session?.last_run_status).toBe('running'))

    vi.useFakeTimers()
    act(() => result.current.markStopped('s1'))
    expect(result.current.session?.last_run_status).toBe('cancelled')

    // First reconcile poll fails transiently; schedule still advances to step 1.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(350)
    })
    expect(listSessions).toHaveBeenCalledTimes(2)
    expect(result.current.session?.last_run_status).toBe('cancelled')

    // Second reconcile poll still sees stale 'running', so step 2 runs.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(750)
    })
    expect(listSessions).toHaveBeenCalledTimes(3)
    expect(result.current.session?.last_run_status).toBe('cancelled')

    // Third poll observes server-committed 'cancelled' and stops further polls.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1500)
    })
    expect(listSessions).toHaveBeenCalledTimes(4)
    expect(result.current.session?.last_run_status).toBe('cancelled')

    await act(async () => {
      await vi.advanceTimersByTimeAsync(10000)
    })
    expect(listSessions).toHaveBeenCalledTimes(4)
  })

  it('masks stopped sessions returned by updateSession and clears the mask on remove', async () => {
    let title = 'Thread'
    const listSessions = vi.fn(async () => [{ ...session('s1', 'running'), title }])
    const updateSession = vi.fn(async () => {
      title = 'Renamed'
      return { ...session('s1', 'running'), title }
    })
    const deleteSession = vi.fn(async () => {})
    const api = {
      listSessions,
      getSession: vi.fn(async () => ({ ...session('s1', 'running'), title })),
      updateSession,
      deleteSession,
    } as unknown as FleetApi

    const { result } = renderHook(() => useSessions(api, 's1'))
    await waitFor(() => expect(result.current.session?.last_run_status).toBe('running'))

    vi.useFakeTimers()
    act(() => result.current.markStopped('s1'))
    expect(result.current.session?.last_run_status).toBe('cancelled')

    let updated!: Session
    await act(async () => {
      updated = await result.current.update('s1', { title: 'Renamed' })
    })
    expect(updated.last_run_status).toBe('cancelled')
    expect(result.current.session?.title).toBe('Renamed')
    expect(result.current.session?.last_run_status).toBe('cancelled')

    await act(async () => {
      await result.current.remove('s1')
    })
    const callsAfterDelete = listSessions.mock.calls.length
    await act(async () => {
      await vi.advanceTimersByTimeAsync(10000)
    })
    expect(listSessions).toHaveBeenCalledTimes(callsAfterDelete)
  })
})
