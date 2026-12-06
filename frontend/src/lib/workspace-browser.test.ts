import { describe, expect, it } from 'vitest'
import { filesInWorkspaceTab, initialWorkspaceSelection, resizeFilesPanel, revealFileFolders, workspaceSelection } from './workspace-browser'
import type { WorkspaceFileEntry } from './messages'

const input = { path: 'files/report.md', kind: 'input', sha256: 'input', size_bytes: 90 } satisfies WorkspaceFileEntry
const artifact = { path: 'artifacts/charts/sales.svg', kind: 'artifact', sha256: 'output', size_bytes: 410 } satisfies WorkspaceFileEntry

describe('workspace browser selection', () => {
  it('filters artifacts without changing their paths', () => {
    expect(filesInWorkspaceTab([input, artifact], 'workspace')).toEqual([input, artifact])
    expect(filesInWorkspaceTab([input, artifact], 'artifacts')).toEqual([artifact])
  })

  it('reveals transcript files in the correct tab', () => {
    const output = workspaceSelection(initialWorkspaceSelection, {
      type: 'open', path: artifact.path, fromChat: true,
    })
    expect(output).toEqual({ tab: 'artifacts', path: artifact.path, reveal: { path: artifact.path } })
    const upload = workspaceSelection(output, { type: 'open', path: input.path, fromChat: true })
    expect(upload).toEqual({ tab: 'workspace', path: input.path, reveal: { path: input.path } })
  })

  it('remembers the folders opened by a transcript reveal after the panel remounts', () => {
    const collapsed = new Map([['artifacts/charts/', false], ['artifacts/notes/', false]])
    expect(revealFileFolders(collapsed, artifact.path)).toEqual(new Map([
      ['artifacts/', true], ['artifacts/charts/', true], ['artifacts/notes/', false],
    ]))
    expect(collapsed.get('artifacts/charts/')).toBe(false)
  })

  it('keeps visible selections and clears an upload hidden by the artifact filter', () => {
    const current = workspaceSelection(initialWorkspaceSelection, { type: 'open', path: artifact.path })
    expect(workspaceSelection(current, { type: 'tab', tab: 'artifacts' }).path).toBe(artifact.path)
    const upload = workspaceSelection(initialWorkspaceSelection, { type: 'open', path: input.path })
    expect(workspaceSelection(upload, { type: 'tab', tab: 'artifacts' }).path).toBeUndefined()
  })

  it('opens inline text in Workspace and replaces it on file selection, tab change, or close', () => {
    const file = workspaceSelection(initialWorkspaceSelection, { type: 'open', path: artifact.path, fromChat: true })
    const inline = { messageId: 'message', partIndex: 2 }
    const selected = workspaceSelection(file, { type: 'open-inline', inline })

    expect(selected).toEqual({ tab: 'workspace', inline })
    expect(workspaceSelection(selected, { type: 'open', path: input.path })).toEqual({ tab: 'workspace', path: input.path })
    expect(workspaceSelection(selected, { type: 'tab', tab: 'artifacts' }).inline).toBeUndefined()
    expect(workspaceSelection(selected, { type: 'close' })).toEqual(initialWorkspaceSelection)
  })

  it('returns focus to the previous file and starts each fresh session unselected', () => {
    const opened = workspaceSelection(initialWorkspaceSelection, { type: 'open', path: artifact.path, fromChat: true })
    const closed = workspaceSelection(opened, { type: 'close', restoreFocus: true })
    expect(closed).toEqual({
      tab: 'artifacts', focus: artifact.path,
    })
    expect(workspaceSelection(closed, { type: 'focus-restored', path: input.path })).toBe(closed)
    expect(workspaceSelection(closed, { type: 'focus-restored', path: artifact.path }).focus).toBeUndefined()
    expect(initialWorkspaceSelection).toEqual({ tab: 'workspace' })
  })
})

describe('responsive Files panel', () => {
  it('moves an open dock to a drawer and keeps it there when the pane grows', () => {
    const drawer = resizeFilesPanel({ canDock: true, drawerOpen: false }, false, true)
    expect(drawer).toEqual({ canDock: false, drawerOpen: true })
    expect(resizeFilesPanel(drawer, true, true)).toEqual({ canDock: true, drawerOpen: true })
  })

  it('keeps explicitly closed Files closed as the pane shrinks or grows', () => {
    const closed = resizeFilesPanel({ canDock: true, drawerOpen: false }, false, false)
    expect(closed).toEqual({ canDock: false, drawerOpen: false })
    expect(resizeFilesPanel(closed, true, false)).toEqual({ canDock: true, drawerOpen: false })
  })
})
