import { useEffect, useReducer, useState } from 'react'
import { errorMessage, type FleetApi, type Memory, type Project, type Skill } from '@/lib/api'

export const SKILLS_CHANGED_EVENT = 'fleet-skills-changed'

export type ProjectHit = Awaited<ReturnType<FleetApi['searchProject']>>[number]

export interface Knowledge {
  memories: Memory[]
  skills: Skill[]
  /** Names of the Skills installed in this project only. */
  owned: string[]
}

/** The project's latest finished exchanges. `hits` is null until the first load succeeds. */
export interface Conversations {
  hits: ProjectHit[] | null
  error: string
}

/** The memories, Skills and past exchanges that a project's threads share. */
export function useProjectKnowledge(api: FleetApi, project: Project) {
  const [knowledge, setKnowledge] = useState<Knowledge | null>(null)
  const [error, setError] = useState('')
  const [conversations, setConversations] = useState<Conversations>({ hits: null, error: '' })
  const [attempt, refresh] = useReducer((count: number) => count + 1, 0)

  useEffect(() => {
    const request = new AbortController()
    const { signal } = request
    void Promise.all([
      api.listMemories({ project_id: project.id, limit: 500 }, signal),
      api.listSkills(signal, project.id),
      api.projectSkills(project.id, signal),
    ]).then(([memories, skills, owned]) => {
      if (signal.aborted) return
      setKnowledge({ memories, skills, owned })
      setError('')
    }).catch((failure) => {
      if (!signal.aborted) setError(errorMessage(failure))
    })
    // Search can fail on its own, so it never hides memories or Skills.
    void api.searchProject(project.id, '', signal).then((hits) => {
      if (!signal.aborted) setConversations({ hits: hits.filter(({ kind }) => kind === 'exchange'), error: '' })
    }).catch((failure) => {
      if (!signal.aborted) setConversations(({ hits }) => ({ hits, error: errorMessage(failure) }))
    })
    return () => request.abort()
  }, [api, project.id, project.policy_version, attempt])

  useEffect(() => {
    window.addEventListener(SKILLS_CHANGED_EVENT, refresh)
    return () => window.removeEventListener(SKILLS_CHANGED_EVENT, refresh)
  }, [])

  return { knowledge, error, conversations, refresh }
}

export interface ProjectSearch {
  query: string
  hits: ProjectHit[]
  error: string
}

/** Searches project files, memories and chats once typing pauses. */
export function useProjectSearch(api: FleetApi, projectId: string, query: string) {
  const [result, setResult] = useState<ProjectSearch>()
  useEffect(() => {
    if (!query) return
    const request = new AbortController()
    const timer = setTimeout(() => {
      void api.searchProject(projectId, query, request.signal).then((hits) => {
        if (!request.signal.aborted) setResult({ query, hits, error: '' })
      }).catch((failure) => {
        if (!request.signal.aborted) setResult({ query, hits: [], error: errorMessage(failure) })
      })
    }, 250)
    return () => { clearTimeout(timer); request.abort() }
  }, [api, projectId, query])
  return result?.query === query ? result : undefined
}
