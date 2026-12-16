// @vitest-environment jsdom
import '@/test/dom'
import { act, renderHook, waitFor } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'
import { ApiError, type FleetApi, type Project } from '@/lib/api'
import { useProjects } from './use-projects'

const project = { id: 'p1', name: 'Alpha', revision: 3, policy_version: 1 } as Project

describe('useProjects edits', () => {
  it('resolves a project added in another tab when opening its thread', async () => {
    const listProjects = vi.fn().mockResolvedValueOnce([]).mockResolvedValue([project])
    const api = { listProjects } as unknown as FleetApi
    const { result, rerender } = renderHook((id: string) => useProjects(api, id), { initialProps: '' })
    await waitFor(() => expect(result.current.enabled).toBe(true))
    rerender(project.id)
    await waitFor(() => expect(result.current.projects).toEqual([project]))
    expect(listProjects).toHaveBeenCalledTimes(2)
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
