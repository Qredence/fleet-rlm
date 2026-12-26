import type { ProjectFile, Session } from './api'

export type ProjectChoice = ReadonlyMap<string, ProjectFile>

const maxChoices = 16

export function recomputePrompt(path: string) {
  return `Recompute ${path} from the current project sources and cite the revisions you used.`
}

export function withoutProjectPath(current: ProjectChoice, path: string): ProjectChoice {
  for (const [id, file] of current) if (file.path === path) return withoutChoice(current, id)
  return current
}

/** Adds or removes one saved version. One version per path keeps the request unambiguous. */
export function toggleProjectChoice(current: ProjectChoice, file: ProjectFile): ProjectChoice {
  const next = new Map(current)
  if (next.has(file.id)) {
    next.delete(file.id)
    return next
  }
  for (const [id, chosen] of next) if (chosen.path === file.path) next.delete(id)
  if (next.size < maxChoices) next.set(file.id, file)
  return next
}

/** The project's other threads the next message refers to. */
export type ThreadChoice = ReadonlyMap<string, Session>

const maxThreads = 8

export function withThread(current: ThreadChoice, thread: Session): ThreadChoice {
  return current.size < maxThreads ? new Map(current).set(thread.id, thread) : current
}

/** The threads a message can refer to: they have run, and are not already chosen. */
export function mentionableThreads(threads: Session[], choice: ThreadChoice, current?: string) {
  return threads.filter(({ id, deleting, last_run_status }) => id !== current && !deleting && last_run_status && !choice.has(id))
}

export function withoutChoice<T>(current: ReadonlyMap<string, T>, id: string): ReadonlyMap<string, T> {
  const next = new Map(current)
  next.delete(id)
  return next
}
