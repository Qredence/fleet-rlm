import type { ProjectFile } from './api'

export type ProjectChoice = ReadonlyMap<string, ProjectFile>

const maxChoices = 16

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

export function withoutChoice(current: ProjectChoice, id: string): ProjectChoice {
  const next = new Map(current)
  next.delete(id)
  return next
}
