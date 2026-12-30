import { useEffect, useSyncExternalStore } from 'react'
import type { Project } from '@/lib/api'
import { LAST_PROJECT_STORAGE_KEY } from '@/lib/auth'

export { LAST_PROJECT_STORAGE_KEY }

let fallbackProjectId = ''
let writeFailed = false
const listeners = new Set<() => void>()

function readStoredProjectId(): string {
  if (writeFailed) return fallbackProjectId
  try {
    return localStorage.getItem(LAST_PROJECT_STORAGE_KEY) ?? ''
  } catch {
    return fallbackProjectId
  }
}

function writeStoredProjectId(id: string) {
  fallbackProjectId = id
  try {
    if (id) localStorage.setItem(LAST_PROJECT_STORAGE_KEY, id)
    else localStorage.removeItem(LAST_PROJECT_STORAGE_KEY)
    writeFailed = false
  } catch {
    writeFailed = true
  }
  for (const listener of listeners) listener()
}

function subscribeLastProject(listener: () => void) {
  listeners.add(listener)
  const onStorage = (event: StorageEvent) => {
    if (event.key === LAST_PROJECT_STORAGE_KEY || event.key === null) {
      writeFailed = false
      listener()
    }
  }
  window.addEventListener('storage', onStorage)
  return () => {
    listeners.delete(listener)
    window.removeEventListener('storage', onStorage)
  }
}

/** Tracks the last opened active project and resolves the target for top-level "New thread". */
export function useLastProject(
  projects: Project[],
  activeProject?: Project,
  { loaded = true }: { loaded?: boolean } = {},
): Project | undefined {
  const storedId = useSyncExternalStore(subscribeLastProject, readStoredProjectId, () => '')
  const activeId = activeProject && !activeProject.archived_at ? activeProject.id : ''
  const activeProjects = projects.filter((project) => !project.archived_at)
  const hasStored = Boolean(storedId && activeProjects.some(({ id }) => id === storedId))

  useEffect(() => {
    if (activeId && activeId !== readStoredProjectId()) writeStoredProjectId(activeId)
  }, [activeId])

  useEffect(() => {
    if (!activeId && loaded && storedId && !hasStored) writeStoredProjectId('')
  }, [activeId, loaded, storedId, hasStored])

  const preferredId = activeId || storedId
  return activeProjects.find(({ id }) => id === preferredId) ?? activeProjects[0]
}
