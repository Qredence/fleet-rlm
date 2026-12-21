import { buildFileTree, type FileTreeNodeData } from './file-tree'
import type { WorkspaceFileEntry } from './messages'

/** Where the Context tab is open. A thread place holds a workspace folder, and '' is the workspace itself. */
export type ContextPlace =
  | { kind: 'root' | 'instructions' | 'memories' | 'skills' | 'conversations' }
  | { kind: 'folder'; folder: string }
  | { kind: 'thread'; path: string }
  | { kind: 'skill'; name: string }

export interface Crumb {
  label: string
  place: ContextPlace
}

export const contextRoot: ContextPlace = { kind: 'root' }

const labels = {
  instructions: 'Instructions', memories: 'Memories', skills: 'Skills', conversations: 'Recent conversations',
}

const segments = (path: string) => path.split('/').filter(Boolean)

export const fileName = (path: string) => segments(path).at(-1) ?? path

/** Names a place. A folder row and the trail share it, so going up can return focus to the row. */
export function placeKey(place: ContextPlace) {
  if (place.kind === 'folder') return `folder:${place.folder}`
  if (place.kind === 'thread') return `thread:${segments(place.path).join('/')}/`
  if (place.kind === 'skill') return `skill:${place.name}`
  return place.kind
}

/** The folder holding a saved project file, such as `sources` for `sources/data.csv`. */
export const projectFolder = (path: string): ContextPlace => ({ kind: 'folder', folder: segments(path)[0] })

export const threadFolder = (path: string): ContextPlace => ({ kind: 'thread', path: segments(path).slice(0, -1).join('/') })

/** Every step from the root to a place, the place included. */
export function contextTrail(place: ContextPlace): Crumb[] {
  const trail: Crumb[] = [{ label: 'All files', place: contextRoot }]
  if (place.kind === 'root') return trail
  if (place.kind === 'folder') return [...trail, { label: place.folder, place }]
  if (place.kind === 'skill') {
    return [
      ...trail,
      { label: labels.skills, place: { kind: 'skills' } },
      { label: place.name, place },
    ]
  }
  if (place.kind !== 'thread') return [...trail, { label: labels[place.kind], place }]
  trail.push({ label: 'Workspace', place: { kind: 'thread', path: '' } })
  const names = segments(place.path)
  return [...trail, ...names.map((label, index): Crumb => ({
    label, place: { kind: 'thread', path: names.slice(0, index + 1).join('/') },
  }))]
}

/** The folders and files directly inside one workspace folder. */
export function workspaceEntries(files: WorkspaceFileEntry[], path: string): FileTreeNodeData[] {
  let level = buildFileTree(files)
  for (const name of segments(path)) {
    const node = level.get(name)
    if (node?.type !== 'folder') return []
    level = node.children
  }
  return [...level.values()]
}

export interface ContextSort {
  by: 'name' | 'edited'
  descending: boolean
}

/** Sorts within each rank, so folders stay above files. Entries without a date go last. */
export function sortEntries<T extends { title: string; rank: number; edited?: string }>(entries: T[], { by, descending }: ContextSort): T[] {
  const direction = descending ? -1 : 1
  const byName = (left: T, right: T) => left.title.localeCompare(right.title, undefined, { numeric: true })
  return entries.toSorted((left, right) => {
    if (left.rank !== right.rank) return left.rank - right.rank
    if (by === 'name') return direction * byName(left, right)
    if (!left.edited || !right.edited) return Number(!left.edited) - Number(!right.edited) || byName(left, right)
    return direction * left.edited.localeCompare(right.edited) || byName(left, right)
  })
}
