import { useEffectEvent, useLayoutEffect, useReducer, useRef, useState, type RefObject } from 'react'
import type { ProjectFile } from '@/lib/api'

export const isInlineDocument = (path?: string) => path?.startsWith('files/inline-message-') === true
export type InlineMessageSelection = { messageId: string; partIndex: number }

type WorkspaceSelection = {
  projectFile?: ProjectFile
  path?: string
  inline?: InlineMessageSelection
}

type WorkspaceAction =
  | { type: 'open-project'; file: ProjectFile }
  | { type: 'open'; path: string }
  | { type: 'open-inline'; inline: InlineMessageSelection }
  | { type: 'close' }

const initialWorkspaceSelection: WorkspaceSelection = {}

function workspaceSelection(_state: WorkspaceSelection, action: WorkspaceAction): WorkspaceSelection {
  switch (action.type) {
    case 'open-project':
      return { projectFile: action.file }
    case 'open':
      return { path: action.path }
    case 'open-inline':
      return { inline: action.inline }
    case 'close':
      return initialWorkspaceSelection
  }
}

type FilesPanelLayout = { canDock: boolean; drawerOpen: boolean }

export function resizeFilesPanel(
  panel: FilesPanelLayout,
  canDock: boolean,
  preferDock: boolean,
  carryToDrawer = true,
): FilesPanelLayout {
  if (panel.canDock === canDock) return panel
  return {
    canDock,
    drawerOpen: panel.drawerOpen || (panel.canDock && !canDock && preferDock && carryToDrawer),
  }
}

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
export function useFilesPanel({ visible, preferDock, setPreferDock, listsThreads, settingsOpen = false, composer }: {
  visible: boolean
  preferDock: boolean
  setPreferDock: (value: boolean) => void
  /** Whether the panel shows the project's threads, which the person can follow from here. */
  listsThreads: boolean
  settingsOpen?: boolean
  composer: RefObject<HTMLTextAreaElement | null>
}) {
  const [layout, setLayout] = useState<FilesPanelLayout>({ canDock: false, drawerOpen: false })
  const { canDock, drawerOpen } = layout
  const docked = canDock && preferDock && !drawerOpen
  const [selection, select] = useReducer(workspaceSelection, initialWorkspaceSelection)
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

  const measurePanel = useEffectEvent(() => {
    const element = shell.current
    const unit = rem.current
    if (!element || !unit) return
    const fits = fitsDock(element, unit)
    const active = document.activeElement
    const focusInDock = Boolean(active && dock.current?.contains(active))
    const hasSelection = Boolean(selection.path || selection.inline || selection.projectFile)
    if (docked && !fits && focusInDock) {
      drawerFocus.current = active?.getAttribute('data-files-focus') ?? active?.getAttribute('aria-label') ?? undefined
    }
    const carryToDrawer = !settingsOpen && (hasSelection || focusInDock)
    setLayout((current) => resizeFilesPanel(current, fits, preferDock, carryToDrawer))
  })

  useLayoutEffect(() => {
    const element = shell.current
    const unit = rem.current
    if (!element || !unit) return
    measurePanel()
    let frameId: number | null = null
    const scheduleMeasure = () => {
      if (frameId !== null) return
      frameId = window.requestAnimationFrame(() => {
        frameId = null
        measurePanel()
      })
    }
    const observer = new ResizeObserver(scheduleMeasure)
    observer.observe(element)
    observer.observe(unit)
    return () => {
      observer.disconnect()
      if (frameId !== null) window.cancelAnimationFrame(frameId)
    }
  }, [visible])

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
      select({ type: 'close' })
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
    canDock, docked, drawerOpen, selection,
    shell, rem, dock, drawer, toggleButton,
    toggle, closeDrawer, closePreview,
    close: () => select({ type: 'close' }),
    openProjectFile: (file: ProjectFile) => select({ type: 'open-project', file }),
    openFile(path: string) {
      inlineTrigger.current = null
      select({ type: 'open', path })
    },
    /** Opens a file named in the chat inside the panel. */
    openFromChat(path: string) {
      inlineTrigger.current = null
      select({ type: 'open', path })
      show()
    },
    openInline(inline: InlineMessageSelection, trigger: HTMLButtonElement) {
      inlineTrigger.current = trigger
      select({ type: 'open-inline', inline })
      show()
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
