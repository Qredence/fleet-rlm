import { useCallback, useEffect, useRef, useState } from 'react'
import { ApiError, errorMessage, type FleetApi, type Project, type ProjectFile, type ProjectFilePage, type ProjectPolicy, type ProjectSave } from '@/lib/api'

const saveRetryMs = 2000
const saveAttempts = 30

export function useProjects(api: FleetApi, activeId?: string | null) {
  const [projects, setProjects] = useState<Project[] | null>(null)
  const [error, setError] = useState('')
  const [retained, setRetained] = useState<Project>()
  const [detailFailure, setDetailFailure] = useState<{ id: string; error: string }>()
  const [detailAttempt, retryDetail] = useState(0)
  const listRequest = useRef<AbortController | null>(null)

  const refresh = useCallback(() => {
    listRequest.current?.abort()
    const request = new AbortController()
    listRequest.current = request
    void api.listProjects(request.signal).then((items) => {
      if (request.signal.aborted) return
      setProjects((previous) => {
        const revisions = new Map(previous?.map(({ id, revision }) => [id, revision]))
        return items.map((item) => ({ ...item, revision: Math.max(item.revision, revisions.get(item.id) ?? 0) }))
      })
      setError('')
    }).catch((failure) => {
      if (request.signal.aborted) return
      setError(errorMessage(failure))
    })
  }, [api])

  useEffect(() => {
    refresh()
    return () => listRequest.current?.abort()
  }, [refresh])

  // A deep link can point to a project created in another tab after the list loaded.
  const missingId = activeId && projects !== null && !projects?.some(({ id }) => id === activeId) ? activeId : undefined
  useEffect(() => {
    if (missingId) refresh()
  }, [missingId, refresh])

  const unresolvedId = missingId && retained?.id !== missingId ? missingId : undefined
  useEffect(() => {
    if (!unresolvedId) return
    const request = new AbortController()
    void api.getProject(unresolvedId, request.signal).then((project) => {
      if (!request.signal.aborted) setRetained(project)
    }).catch((failure) => {
      if (!request.signal.aborted) setDetailFailure({ id: unresolvedId, error: errorMessage(failure) })
    })
    return () => request.abort()
  }, [api, detailAttempt, unresolvedId])
  const detailError = detailFailure?.id === unresolvedId ? detailFailure?.error : undefined

  // Dialogs keep the project they opened with. Edits send the newest revision this tab has loaded.
  const loaded = useRef(projects)
  useEffect(() => {
    loaded.current = projects
  }, [projects])
  const revisionOf = (project: Project) =>
    Math.max(project.revision, loaded.current?.find(({ id }) => id === project.id)?.revision ?? 0)

  /** Load the newer version after a 409, so the next attempt starts from it. */
  async function reloadOnConflict(edit: () => Promise<Project>) {
    try {
      return replace(await edit())
    } catch (failure) {
      if (failure instanceof ApiError && failure.status === 409) refresh()
      throw failure
    }
  }

  function replace(updated: Project) {
    listRequest.current?.abort()
    if (updated.archived_at && updated.id === activeId) setRetained(updated)
    setProjects((items) => updated.archived_at
      ? items?.filter(({ id }) => id !== updated.id) ?? null
      : [updated, ...(items ?? []).filter(({ id }) => id !== updated.id)])
    refresh()
    return updated
  }

  const published = useCallback((id: string, revision: number) => {
    setProjects((items) => items?.map((item) => item.id === id && item.revision < revision
      ? { ...item, revision } : item) ?? null)
  }, [])

  return {
    projects: projects ?? [], loading: projects === null && !error, error, refresh,
    retained,
    detailError,
    detailLoading: Boolean(unresolvedId && !detailError),
    retryDetail: () => {
      setDetailFailure(undefined)
      retryDetail((attempt) => attempt + 1)
      refresh()
    },
    published,
    create: async (name: string) => replace(await api.createProject(name)),
    // File saves elsewhere also advance the revision, so a stale one must be reloaded.
    rename: (project: Project, name: string) =>
      reloadOnConflict(() => api.editProject(project.id, { expected_revision: revisionOf(project), name })),
    archive: (project: Project) =>
      reloadOnConflict(() => api.editProject(project.id, { expected_revision: revisionOf(project), archive: true })),
    editPolicy: (project: Project, policy: ProjectPolicy) =>
      reloadOnConflict(() => api.editProjectPolicy(project.id, project.policy_version, policy)),
  }
}

function wait(ms: number) {
  return new Promise((resolve) => setTimeout(resolve, ms))
}

/**
 * Replays one save receipt until it commits. A 410 means the server abandoned that receipt,
 * so it can never commit and a fresh request ID is the only safe second attempt.
 */
export async function saveToProject(api: FleetApi, projectId: string, save: ProjectSave): Promise<ProjectFile> {
  let attempt = save
  for (let tries = 0; tries < saveAttempts; tries++) {
    try {
      const { file, pending } = await api.saveProjectFile(projectId, attempt)
      if (!pending) return file
    } catch (failure) {
      if (failure instanceof ApiError && failure.status === 410) {
        attempt = { ...attempt, request_id: crypto.randomUUID() }
        continue
      }
      const retryable = failure instanceof TypeError || (failure instanceof ApiError && failure.status === 503)
      if (!retryable) throw failure
    }
    await wait(saveRetryMs)
  }
  throw new Error('The save is still in progress. Retry to check its status.')
}

export async function saveEditedProjectFile(
  api: FleetApi,
  projectId: string,
  fileId: string,
  content: Blob,
  filename: string,
): Promise<ProjectFile> {
  let requestId = crypto.randomUUID()
  for (let tries = 0; tries < saveAttempts; tries++) {
    try {
      const { file, pending } = await api.saveProjectFileVersion(projectId, fileId, content, filename, requestId)
      if (!pending) return file
    } catch (failure) {
      if (failure instanceof ApiError && failure.status === 410) {
        requestId = crypto.randomUUID()
        continue
      }
      const retryable = failure instanceof TypeError || (failure instanceof ApiError && failure.status === 503)
      if (!retryable) throw failure
    }
    await wait(saveRetryMs)
  }
  throw new Error('The save is still in progress. Retry to check its status.')
}

/** Only 412 means another session moved the target. Other 409s carry their own reason. */
export function isSaveConflict(failure: unknown) {
  return failure instanceof ApiError && failure.status === 412
}

export function useProjectFiles(
  api: FleetApi,
  projectId: string | null | undefined,
  onPublished?: (id: string, revision: number) => void,
) {
  const [page, setPage] = useState<ProjectFilePage | null>(null)
  const [error, setError] = useState('')
  const request = useRef<AbortController | null>(null)
  const onPublishedRef = useRef(onPublished)
  useEffect(() => {
    onPublishedRef.current = onPublished
  }, [onPublished])

  const refresh = useCallback(() => {
    request.current?.abort()
    if (!projectId) return
    const next = new AbortController()
    request.current = next
    void api.listProjectFiles(projectId, {}, next.signal).then((result) => {
      if (next.signal.aborted) return
      setPage(result)
      setError('')
      onPublishedRef.current?.(projectId, result.revision)
    }).catch((failure) => {
      if (!next.signal.aborted) setError(errorMessage(failure))
    })
  }, [api, projectId])

  useEffect(() => {
    refresh()
    return () => request.current?.abort()
  }, [refresh])

  const history = useCallback((path: string, signal?: AbortSignal) => projectId
    ? api.listProjectFiles(projectId, { path }, signal).then(({ files }) => files)
    : Promise.resolve([]), [api, projectId])

  /** Reads the current heads now, for a save that just met a newer version. */
  const reload = useCallback(async () => {
    if (!projectId) return []
    request.current?.abort()
    const result = await api.listProjectFiles(projectId)
    setPage(result)
    setError('')
    onPublishedRef.current?.(projectId, result.revision)
    return result.files
  }, [api, projectId])

  return { page, error, refresh, reload, history }
}
