import type { ProjectFile } from './api'
import type { WorkspaceFileEntry } from './messages'

export type WorkspaceTab = 'workspace' | 'artifacts' | 'threads' | 'project'
export const isInlineDocument = (path?: string) => path?.startsWith('files/inline-message-') === true
export type InlineMessageSelection = { messageId: string; partIndex: number }

type WorkspaceSelection = {
  tab: WorkspaceTab
  projectFile?: ProjectFile
  path?: string
  inline?: InlineMessageSelection
  reveal?: { path: string }
  focus?: string
}

type WorkspaceAction =
  | { type: 'tab'; tab: WorkspaceTab }
  | { type: 'open-project'; file: ProjectFile }
  | { type: 'open'; path: string; fromChat?: boolean }
  | { type: 'open-inline'; inline: InlineMessageSelection }
  | { type: 'close'; restoreFocus?: boolean }
  | { type: 'focus-restored'; path: string }

export const initialWorkspaceSelection: WorkspaceSelection = { tab: 'workspace' }

type FilesPanel = { canDock: boolean; drawerOpen: boolean }

export function resizeFilesPanel(panel: FilesPanel, canDock: boolean, preferDock: boolean): FilesPanel {
  if (panel.canDock === canDock) return panel
  return {
    canDock,
    drawerOpen: panel.drawerOpen || (panel.canDock && !canDock && preferDock),
  }
}

export function tabForFile(path: string): WorkspaceTab {
  return path.startsWith('artifacts/') ? 'artifacts' : 'workspace'
}

export function revealFileFolders(current: ReadonlyMap<string, boolean>, path: string): Map<string, boolean> {
  const overrides = new Map(current)
  const segments = path.split('/').filter(Boolean)
  segments.pop()
  let folder = ''
  for (const segment of segments) {
    folder += `${segment}/`
    overrides.set(folder, true)
  }
  return overrides
}

export function workspaceSelection(state: WorkspaceSelection, action: WorkspaceAction): WorkspaceSelection {
  switch (action.type) {
    case 'tab':
      if (state.tab === action.tab && !state.projectFile) return state
      return {
        tab: action.tab,
        // Project versions have their own selection. Session paths stay with session views.
        path: action.tab === 'project' || action.tab === 'threads' || (action.tab === 'artifacts' && state.path && tabForFile(state.path) !== 'artifacts')
          ? undefined : state.path,
      }
    case 'open-project':
      return { tab: state.tab, projectFile: action.file }
    case 'open':
      return {
        tab: action.fromChat || state.tab === 'project' ? tabForFile(action.path) : state.tab,
        path: action.path,
        reveal: action.fromChat ? { path: action.path } : undefined,
      }
    case 'open-inline':
      return { tab: 'workspace', inline: action.inline }
    case 'close':
      return { tab: state.tab, focus: action.restoreFocus ? state.path : undefined }
    case 'focus-restored':
      return state.focus === action.path ? { ...state, focus: undefined } : state
  }
}

export function filesInWorkspaceTab<T extends WorkspaceFileEntry>(files: T[], tab: WorkspaceTab): T[] {
  return tab === 'artifacts' ? files.filter(({ kind }) => kind === 'artifact') : files
}
