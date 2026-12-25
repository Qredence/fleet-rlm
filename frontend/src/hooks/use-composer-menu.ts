import { FileText, MessageSquare, Package, Paperclip } from 'lucide-react'
import { useId, useLayoutEffect, useRef, useState, type KeyboardEvent, type RefObject } from 'react'
import type { ComposerRow } from '@/components/agent/ComposerMenu'
import type { ProjectFile, Session, Skill } from '@/lib/api'
import { replaceToken, tokenAt } from '@/lib/composer-text'
import { ago } from '@/lib/relative-time'

/** The threads listed before a search, the most recent ones. */
const recentThreads = 5

/** The composer's menu: files and threads after @ or from the plus button, Skills after /. */
export function useComposerMenu({ value, onValueChange, textarea, skills, projectFiles, onPickFile, projectThreads, onPickThread, projectUpload, onBrowse }: {
  value: string
  onValueChange: (value: string) => void
  textarea: RefObject<HTMLTextAreaElement | null>
  skills: Skill[]
  projectFiles: ProjectFile[]
  onPickFile?: (file: ProjectFile) => void
  projectThreads: Session[]
  onPickThread?: (thread: Session) => void
  projectUpload?: boolean
  /** Opens the file picker. Missing while uploads are not accepted. */
  onBrowse?: () => void
}) {
  const listId = useId()
  // Where the last edit left the caret. Null once the menu is dismissed, until the next edit.
  const [caret, setCaret] = useState<number | null>(null)
  const [browsing, setBrowsing] = useState(false)
  const [activeIndex, setActiveIndex] = useState(0)
  const [now, setNow] = useState(() => Date.now())
  const pendingCaret = useRef<number | null>(null)

  const token = caret === null ? null : tokenAt(value, caret)
  const showsSkills = token?.trigger === '/' && skills.length > 0
  const open = browsing || token?.trigger === '@' || showsSkills
  const query = token?.query ?? ''
  const rows = open ? matchingRows() : []
  const active = rows.at(Math.min(activeIndex, rows.length - 1))

  useLayoutEffect(() => {
    if (pendingCaret.current === null) return
    textarea.current?.setSelectionRange(pendingCaret.current, pendingCaret.current)
    pendingCaret.current = null
  }, [value, textarea])

  function matchingRows() {
    const all: ComposerRow[] = showsSkills
      ? skills.map(({ name, description }) => ({
          id: `${listId}-${name}`, label: `/${name}`, description, icon: Package, insert: `/${name}`,
        }))
      : [
          {
            id: `${listId}-upload`, label: 'Files and attachments', icon: Paperclip, insert: '', disabled: !onBrowse,
            description: projectUpload ? 'Upload to the project' : 'Upload from your computer',
          },
          ...threadRows(),
          ...projectFiles.map((file) => ({
            id: `${listId}-${file.id}`, label: file.path, description: `Project file, revision ${file.revision}`, icon: FileText, insert: '', file,
          })),
        ]
    return all.filter((row) => row.label.toLowerCase().includes(query))
  }

  function threadRows(): ComposerRow[] {
    const matching = projectThreads.filter(({ title }) => title.toLowerCase().includes(query))
    return matching.slice(0, query ? undefined : recentThreads).map((thread) => ({
      id: `${listId}-${thread.id}`, label: thread.title, description: `Thread, ${ago(thread.updated_at, now)}`,
      icon: MessageSquare, insert: '', thread,
    }))
  }

  function show(at: number | null, files: boolean) {
    setNow(Date.now())
    setCaret(at)
    setBrowsing(files)
    setActiveIndex(0)
  }

  const close = () => show(null, false)
  const focusText = () => textarea.current?.focus({ preventScroll: true })

  function pick(row: ComposerRow) {
    if (row.disabled) return
    if (token) {
      const next = replaceToken(value, token, row.insert)
      if (next.text === value) textarea.current?.setSelectionRange(next.caret, next.caret)
      else {
        pendingCaret.current = next.caret
        onValueChange(next.text)
      }
    }
    close()
    focusText()
    if (row.file) onPickFile?.(row.file)
    else if (row.thread) onPickThread?.(row.thread)
    else if (!showsSkills) onBrowse?.()
  }

  /** Handles a key the open menu uses, and says whether it did. */
  function handleKey(event: KeyboardEvent) {
    if (!open) return false
    if (event.key === 'Escape') {
      event.stopPropagation()
      close()
      return true
    }
    if (!active || event.shiftKey || event.ctrlKey || event.metaKey || event.altKey) return false
    if (event.key === 'Enter' || event.key === 'Tab') pick(active)
    else if (event.key === 'ArrowDown') setActiveIndex((rows.indexOf(active) + 1) % rows.length)
    else if (event.key === 'ArrowUp') setActiveIndex((rows.indexOf(active) - 1 + rows.length) % rows.length)
    else return false
    return true
  }

  return {
    open, active, close, handleKey,
    /** Follows an edit that left the caret here. */
    edited: (at: number) => show(at, false),
    /** Moving within the word keeps its menu. Moving into another word does not open one. */
    moved(start: number, end: number) {
      // Reads the latest caret, because React can report a move on the same key that closed the menu.
      setCaret((current) => (
        current !== null && start === end && tokenAt(value, end)?.start === tokenAt(value, current)?.start ? end : null
      ))
    },
    browse() {
      show(null, true)
      focusText()
    },
    popup: {
      id: listId, label: showsSkills ? 'Skills' : projectThreads.length ? 'Files and threads' : 'Files',
      rows, active, query, onActive: setActiveIndex, onPick: pick,
    },
  }
}
