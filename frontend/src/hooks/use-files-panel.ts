import { useCallback, useEffectEvent, useLayoutEffect, useReducer, useRef, useState, type RefObject } from 'react'
import type { ProjectFile } from '@/lib/api'
import {
  initialWorkspaceSelection, resizeFilesPanel, revealFileFolders, tabForFile, workspaceSelection,
  type InlineMessageSelection, type WorkspaceTab,
} from '@/lib/workspace-browser'

const chatMinRem = 22
const filesMinRem = 32
const dockBudgetRem = chatMinRem + filesMinRem + 1 // Separator and resize slack.
export const chatMinSize = `${chatMinRem}rem`
export const filesMinSize = `${filesMinRem}rem`

/** Whether the Files panel fits beside the chat, measured in rem so text zoom counts. */
function fitsDock(shell: HTMLElement, rem: HTMLElement) {
  return shell.getBoundingClientRect().width >= dockBudgetRem * rem.getBoundingClientRect().width
}

/**
 * The Files panel: docked beside the chat when it fits, otherwise a drawer. It owns what the panel shows
 * and where focus goes, because the content remounts each time the panel moves between the two.
 */
export function useFilesPanel({ visible, preferDock, setPreferDock, listsThreads, composer }: {
  visible: boolean
  preferDock: boolean
  setPreferDock: (value: boolean) => void
  /** Whether the panel shows the project's threads, which the person can follow from here. */
  listsThreads: boolean
  composer: RefObject<HTMLTextAreaElement | null>
}) {
  const [layout, setLayout] = useState({ canDock: false, drawerOpen: false })
  const { canDock, drawerOpen } = layout
  const docked = canDock && preferDock && !drawerOpen
  const [selection, select] = useReducer(workspaceSelection, initialWorkspaceSelection)
  const [folderOverrides, setFolderOverrides] = useState(() => ({
    workspace: new Map<string, boolean>(), artifacts: new Map<string, boolean>(),
  }))
  const shell = useRef<HTMLDivElement>(null)
  const rem = useRef<HTMLSpanElement>(null)
  const dock = useRef<HTMLElement>(null)
  const drawer = useRef<HTMLDivElement>(null)
  const toggleButton = useRef<HTMLButtonElement>(null)
  /** The chat button that opened an inline message, which takes focus back when the preview closes. */
  const inlineTrigger = useRef<HTMLButtonElement>(null)
  const drawerFocus = useRef<string>(undefined)
  const restoreToggleFocus = useRef(false)
  const leaveForComposer = useRef(false)

  if (!visible && (canDock || drawerOpen)) setLayout({ canDock: false, drawerOpen: false })
  if (!visible && (selection.path || selection.inline || selection.projectFile)) select({ type: 'close' })

  useLayoutEffect(() => {
    const element = shell.current
    const unit = rem.current
    if (!element || !unit) return
    function measure() {
      if (!element || !unit) return
      const fits = fitsDock(element, unit)
      if (docked && !fits) {
        const active = document.activeElement
        drawerFocus.current = active && dock.current?.contains(active)
          ? active.getAttribute('data-files-focus') ?? active.getAttribute('aria-label') ?? undefined
          : undefined
      }
      setLayout((current) => resizeFilesPanel(current, fits, preferDock))
    }
    measure()
    const observer = new ResizeObserver(measure)
    observer.observe(element)
    observer.observe(unit)
    return () => observer.disconnect()
  }, [docked, preferDock, visible])

  // Following a thread from the drawer closes it, so focus goes to the button that reopens the list.
  // Docked, the list stays open and takes focus back itself.
  const focusAfterFollowing = useEffectEvent(() => {
    if (!listsThreads || document.activeElement !== document.body || !shell.current || !rem.current) return
    if (!fitsDock(shell.current, rem.current)) toggleButton.current?.focus({ preventScroll: true })
  })
  useLayoutEffect(() => {
    if (visible) focusAfterFollowing()
  }, [visible])

  useLayoutEffect(() => {
    if (!visible || !restoreToggleFocus.current) return
    restoreToggleFocus.current = false
    toggleButton.current?.focus({ preventScroll: true })
  }, [docked, visible])

  const onFocusRestored = useCallback((path: string) => select({ type: 'focus-restored', path }), [])

  function openDrawer() {
    setLayout((current) => ({ ...current, drawerOpen: true }))
  }

  function closeDrawer() {
    if (selection.inline) select({ type: 'close' })
    setPreferDock(false)
    setLayout((current) => ({ ...current, drawerOpen: false }))
  }

  function show() {
    if (canDock && !drawerOpen) setPreferDock(true)
    else openDrawer()
  }

  function closePreview() {
    if (!selection.inline) {
      select({ type: 'close', restoreFocus: true })
    } else if (drawerOpen) {
      closeDrawer()
    } else {
      select({ type: 'close' })
      inlineTrigger.current?.focus({ preventScroll: true })
    }
  }

  function toggle() {
    if (!selection.inline) inlineTrigger.current = null
    if (drawerOpen) {
      closeDrawer()
    } else if (docked && selection.inline) {
      closePreview()
      setPreferDock(false)
    } else if (canDock) {
      restoreToggleFocus.current = true
      setPreferDock(!docked)
    } else {
      openDrawer()
    }
  }

  return {
    canDock, docked, drawerOpen, selection, folders: folderOverrides[selection.tab],
    shell, rem, dock, drawer, toggleButton,
    toggle, closeDrawer, closePreview, onFocusRestored,
    close: () => select({ type: 'close' }),
    showTab: (tab: WorkspaceTab) => select({ type: 'tab', tab }),
    openProjectFile: (file: ProjectFile) => select({ type: 'open-project', file }),
    openFile(path: string) {
      inlineTrigger.current = null
      select({ type: 'open', path })
    },
    /** Opens a file named in the chat, with its folders expanded in the tree. */
    openFromChat(path: string) {
      inlineTrigger.current = null
      const tab = tabForFile(path)
      setFolderOverrides((current) => ({ ...current, [tab]: revealFileFolders(current[tab], path) }))
      select({ type: 'open', path, fromChat: true })
      show()
    },
    openInline(inline: InlineMessageSelection, trigger: HTMLButtonElement) {
      inlineTrigger.current = trigger
      select({ type: 'open-inline', inline })
      show()
    },
    setFolder(path: string, open: boolean) {
      const { tab } = selection
      setFolderOverrides((current) => ({ ...current, [tab]: new Map(current[tab]).set(path, open) }))
    },
    /** Closes the open file and moves to the composer, leaving the drawer if it is open. */
    leaveToComposer() {
      select({ type: 'close' })
      if (drawerOpen) {
        leaveForComposer.current = true
        closeDrawer()
      } else composer.current?.focus()
    },
    drawerInitialFocus() {
      const name = drawerFocus.current
      drawerFocus.current = undefined
      // Null starts at the first control. Undefined would leave focus behind the open drawer.
      if (!name || !drawer.current) return null
      const escaped = CSS.escape(name)
      const match = drawer.current.querySelector<HTMLElement>(`[data-files-focus="${escaped}"], [aria-label="${escaped}"]`)
      return match?.checkVisibility({ visibilityProperty: true }) ? match : null
    },
    drawerFinalFocus() {
      const toComposer = leaveForComposer.current
      leaveForComposer.current = false
      if (toComposer) return composer.current
      return inlineTrigger.current?.isConnected ? inlineTrigger.current : toggleButton.current
    },
  }
}

export type FilesPanel = ReturnType<typeof useFilesPanel>
