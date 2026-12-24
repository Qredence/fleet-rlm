// @vitest-environment jsdom
import '@/test/dom'
import { act, renderHook, waitFor } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'
import { ApiError, type FleetApi, type Project } from '@/lib/api'
import { isSaveConflict, useProjects } from './use-projects'

const project = { id: 'p1', name: 'Alpha', revision: 3, policy_version: 1 } as Project

it('treats only a moved target as a save conflict', () => {
  expect(isSaveConflict(new ApiError(412, 'Target changed'))).toBe(true)
  expect(isSaveConflict(new ApiError(409, 'Source file changed'))).toBe(false)
})

describe('useProjects edits', () => {
  it('resolves a project added in another tab when opening its thread', async () => {
    const listProjects = vi.fn().mockResolvedValueOnce([]).mockResolvedValue([project])
    const api = { listProjects, getProject: vi.fn().mockResolvedValue(project) } as unknown as FleetApi
    const { result, rerender } = renderHook((id: string) => useProjects(api, id), { initialProps: '' })
    await waitFor(() => expect(result.current.loading).toBe(false))
    rerender(project.id)
    await waitFor(() => expect(result.current.projects).toEqual([project]))
    expect(listProjects).toHaveBeenCalledTimes(2)
  })

  it('keeps archived thread metadata available after archive and on a fresh load', async () => {
    const archived = { ...project, revision: 4, archived_at: '2026-12-16T00:00:00Z' }
    const listProjects = vi.fn().mockResolvedValueOnce([project]).mockResolvedValue([])
    const editProject = vi.fn().mockResolvedValue(archived)
    const getProject = vi.fn().mockResolvedValue(archived)
    const api = { listProjects, editProject, getProject } as unknown as FleetApi
    const open = renderHook(() => useProjects(api, project.id))
    await waitFor(() => expect(open.result.current.projects).toEqual([project]))
    await act(() => open.result.current.archive(project))
    expect(open.result.current.projects).toEqual([])
    expect(open.result.current.retained).toEqual(archived)
    open.unmount()

    const { result } = renderHook(() => useProjects(api, project.id))
    await waitFor(() => expect(result.current.retained).toEqual(archived))
    expect(result.current.projects).toEqual([])
  })

  it.each(['rename', 'archive'] as const)('reloads the revision after a %s conflict', async (edit) => {
    const listProjects = vi.fn()
      .mockResolvedValueOnce([project])
      .mockResolvedValue([{ ...project, revision: 4 }])
    const editProject = vi.fn()
      .mockRejectedValueOnce(new ApiError(409, 'Project revision changed'))
      .mockImplementation(async (_id: string, edit: { expected_revision: number }) => ({ ...project, revision: edit.expected_revision + 1 }))
    const api = { listProjects, editProject } as unknown as FleetApi
    const { result } = renderHook(() => useProjects(api))
    await waitFor(() => expect(result.current.projects).toEqual([project]))
    const loads = listProjects.mock.calls.length

    await act(async () => {
      const attempt = edit === 'rename' ? result.current.rename(project, 'Beta') : result.current.archive(project)
      await expect(attempt).rejects.toMatchObject({ status: 409 })
    })

    // A file saved elsewhere moved the revision. The next attempt sends the current one.
    await waitFor(() => expect(result.current.projects[0]?.revision).toBe(4))
    expect(listProjects.mock.calls.length).toBeGreaterThan(loads)

    // The dialog still holds revision 3. The retry sends the reloaded revision instead.
    await act(async () => {
      await (edit === 'rename' ? result.current.rename(project, 'Beta') : result.current.archive(project))
    })
    expect(editProject.mock.calls.map(([, body]) => body.expected_revision)).toEqual([3, 4])
  })
})
