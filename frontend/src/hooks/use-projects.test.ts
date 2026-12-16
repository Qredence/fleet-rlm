import { afterEach, describe, expect, it, vi } from 'vitest'
import { ApiError, type FleetApi, type ProjectFile, type ProjectSave } from '@/lib/api'
import { isSaveConflict, saveToProject } from './use-projects'

const save: ProjectSave = {
  request_id: 'r1', path: 'sources/data.csv', expected_file_id: null,
  source: { kind: 'file', session_id: 's1', file_id: 'f1', sha256: 'a'.repeat(64), version: 'a'.repeat(64) },
}
const committed = { id: 'v1', state: 'committed', revision: 1 } as ProjectFile

describe('saveToProject', () => {
  afterEach(() => vi.useRealTimers())

  it('replays the same receipt through staging and lost acknowledgements', async () => {
    vi.useFakeTimers()
    const saveProjectFile = vi.fn()
      .mockResolvedValueOnce({ file: { ...committed, state: 'staging' }, pending: true })
      .mockRejectedValueOnce(new TypeError('Failed to fetch'))
      .mockRejectedValueOnce(new ApiError(503, 'Retry the same request'))
      .mockResolvedValueOnce({ file: committed, pending: false })
    const result = saveToProject({ saveProjectFile } as unknown as FleetApi, 'p1', save)

    await vi.runAllTimersAsync()

    await expect(result).resolves.toBe(committed)
    expect(saveProjectFile).toHaveBeenCalledTimes(4)
    for (const [, sent] of saveProjectFile.mock.calls) expect(sent).toBe(save)
  })

  it('stops on a conflict so the caller can review a new attempt', async () => {
    const saveProjectFile = vi.fn().mockRejectedValue(new ApiError(412, 'Target changed'))
    const failure = saveToProject({ saveProjectFile } as unknown as FleetApi, 'p1', save)

    await expect(failure).rejects.toMatchObject({ status: 412 })
    await expect(failure.catch((error: unknown) => isSaveConflict(error))).resolves.toBe(true)
    expect(saveProjectFile).toHaveBeenCalledOnce()
  })

  it('reports other 409s as their own reason, not as a head conflict', async () => {
    const saveProjectFile = vi.fn().mockRejectedValue(new ApiError(409, 'Source file changed'))
    const failure = saveToProject({ saveProjectFile } as unknown as FleetApi, 'p1', save)

    await expect(failure).rejects.toMatchObject({ status: 409 })
    await expect(failure.catch((error: unknown) => isSaveConflict(error))).resolves.toBe(false)
  })

  it('starts a new receipt after the server abandons a failed save', async () => {
    vi.useFakeTimers()
    const saveProjectFile = vi.fn()
      .mockRejectedValueOnce(new ApiError(503, 'Save unavailable'))
      .mockRejectedValueOnce(new ApiError(410, 'Save abandoned'))
      .mockResolvedValueOnce({ file: committed, pending: false })
    const result = saveToProject({ saveProjectFile } as unknown as FleetApi, 'p1', save)

    await vi.runAllTimersAsync()

    await expect(result).resolves.toBe(committed)
    const sent = saveProjectFile.mock.calls.map(([, body]) => body.request_id)
    expect(sent.slice(0, 2)).toEqual(['r1', 'r1'])
    expect(sent[2]).not.toBe('r1')
    expect(saveProjectFile.mock.calls[2][1]).toMatchObject({ ...save, request_id: sent[2] })
  })
})
