import { describe, expect, it } from 'vitest'
import { isInlineDocument, resizeFilesPanel } from './use-files-panel'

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

  it('closes the dock without opening the drawer when carryToDrawer is false', () => {
    const closed = resizeFilesPanel({ canDock: true, drawerOpen: false }, false, true, false)
    expect(closed).toEqual({ canDock: false, drawerOpen: false })
  })

  it('identifies inline message documents', () => {
    expect(isInlineDocument('files/inline-message-abc.txt')).toBe(true)
    expect(isInlineDocument('files/report.md')).toBe(false)
    expect(isInlineDocument(undefined)).toBe(false)
  })
})
