import { describe, expect, it } from 'vitest'
import { contextTrail, placeKey, projectFolder, sortEntries, threadFolder, workspaceEntries, type ContextPlace } from './context-place'
import type { WorkspaceFileEntry } from './messages'

const labels = (place: ContextPlace) => contextTrail(place).map(({ label }) => label)

describe('contextTrail', () => {
  it('names every step from the root to the place', () => {
    expect(labels({ kind: 'root' })).toEqual(['All files'])
    expect(labels(projectFolder('sources/data.csv'))).toEqual(['All files', 'sources'])
    expect(labels(threadFolder('files/raw/a.csv'))).toEqual(['All files', 'Workspace', 'files', 'raw'])
    expect(labels(threadFolder('a.csv'))).toEqual(['All files', 'Workspace'])
    expect(labels({ kind: 'skill', name: 'data-analysis' })).toEqual(['All files', 'Skills', 'data-analysis'])
    expect(placeKey({ kind: 'skill', name: 'data-analysis' })).toBe('skill:data-analysis')
  })
})

describe('workspaceEntries', () => {
  const files = ['artifacts/report.md', 'files/raw/a.csv', 'notes.txt'].map((path) => ({ path, size_bytes: 1 }) as WorkspaceFileEntry)

  it('lists only what sits directly in a folder', () => {
    expect(workspaceEntries(files, '').map(({ name }) => name).toSorted()).toEqual(['artifacts', 'files', 'notes.txt'])
    expect(workspaceEntries(files, 'files/raw').map(({ name }) => name)).toEqual(['a.csv'])
  })

  it('is empty for a folder that no longer exists', () => {
    expect(workspaceEntries(files, 'files/gone')).toEqual([])
  })
})

describe('sortEntries', () => {
  const entries = [
    { title: 'b', rank: 1, edited: '2026-12-02T00:00:00Z' },
    { title: 'a', rank: 1, edited: '2026-12-01T00:00:00Z' },
    { title: 'undated', rank: 1 },
    { title: 'z', rank: 0 },
  ]
  const titles = (sort: Parameters<typeof sortEntries>[1]) => sortEntries(entries, sort).map(({ title }) => title)

  it('keeps ranks together and undated entries last', () => {
    expect(titles({ by: 'edited', descending: true })).toEqual(['z', 'b', 'a', 'undated'])
    expect(titles({ by: 'edited', descending: false })).toEqual(['z', 'a', 'b', 'undated'])
    expect(titles({ by: 'name', descending: true })).toEqual(['z', 'undated', 'b', 'a'])
  })
})
