import type { JSONContent } from '@tiptap/core'
import { EditorContent, useEditor } from '@tiptap/react'
import { AlertCircle } from 'lucide-react'
import { forwardRef, useEffect, useImperativeHandle, useMemo, useRef, useState } from 'react'
import { Alert, AlertDescription } from '@/components/ui/alert'
import { Button } from '@/components/ui/button'
import {
  Dialog,
  DialogContent,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import { Textarea } from '@/components/ui/textarea'
import { errorMessage } from '@/lib/api'
import { joinFrontmatter, splitFrontmatter } from '@/lib/markdown-document'
import { EditorToolbar } from './editor/EditorToolbar'
import { buildEditorExtensions, serializeEditorMarkdown } from './editor/extensions'
import type { DocumentFormat, EditorDraft, EditorMode } from './editor/types'

export interface RichDocumentEditorHandle {
  buildBlob: () => Promise<{ blob: Blob; draft: EditorDraft }>
}

interface RichDocumentEditorProps {
  format: DocumentFormat
  initialMarkdown?: string
  initialDocxBytes?: Uint8Array
  draft?: EditorDraft
  isProjectFile?: boolean
  onDraftChange: (draft: EditorDraft) => void
  onSaveShortcut: () => void
}

interface MathDialogState {
  kind: 'inline' | 'block'
  latex: string
  pos?: number
}

function MathEditorDialog({
  state,
  onClose,
  onSubmit,
}: {
  state: MathDialogState | null
  onClose: () => void
  onSubmit: (latex: string) => void
}) {
  const [value, setValue] = useState('')
  const activeKey = state ? `${state.kind}:${state.pos ?? 'new'}:${state.latex}` : ''
  const [syncedKey, setSyncedKey] = useState('')
  if (activeKey !== syncedKey) {
    setSyncedKey(activeKey)
    setValue(state?.latex ?? '')
  }

  return (
    <Dialog open={Boolean(state)} onOpenChange={(open) => { if (!open) onClose() }}>
      <DialogContent className="sm:max-w-md">
        <DialogHeader>
          <DialogTitle>
            {state?.pos === undefined ? 'Insert' : 'Edit'} {state?.kind === 'inline' ? 'inline' : 'block'} math
          </DialogTitle>
        </DialogHeader>
        <Textarea
          aria-label="LaTeX expression"
          placeholder="E = mc^2"
          value={value}
          onChange={(event) => setValue(event.currentTarget.value)}
          className="min-h-24 font-mono text-sm"
        />
        <DialogFooter>
          <Button type="button" variant="outline" onClick={onClose}>
            Cancel
          </Button>
          <Button type="button" onClick={() => onSubmit(value.trim())} disabled={!value.trim()}>
            Apply
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}

export const RichDocumentEditor = forwardRef<RichDocumentEditorHandle, RichDocumentEditorProps>(
  function RichDocumentEditor(
    { format, initialMarkdown, initialDocxBytes, draft, isProjectFile, onDraftChange, onSaveShortcut },
    ref,
  ) {
    const initialSplit = useMemo(
      () => splitFrontmatter(initialMarkdown ?? ''),
      [initialMarkdown],
    )
    const [frontmatter] = useState(() => draft?.frontmatter ?? initialSplit.frontmatter)
    const [mode, setMode] = useState<EditorMode>(() => (format === 'md' ? (draft?.mode ?? 'rich') : 'rich'))
    const [source, setSource] = useState(() => draft?.source ?? initialSplit.body)
    const [docxLoading, setDocxLoading] = useState(() => format === 'docx' && !draft?.doc)
    const [docxError, setDocxError] = useState('')
    const [mathDialog, setMathDialog] = useState<MathDialogState | null>(null)
    const dirtyRef = useRef(Boolean(draft?.dirty))
    const onDraftChangeRef = useRef(onDraftChange)
    useEffect(() => {
      onDraftChangeRef.current = onDraftChange
    }, [onDraftChange])

    const extensions = useMemo(
      () => buildEditorExtensions((kind, latex, pos) => setMathDialog({ kind, latex, pos })),
      [],
    )
    const initialContent = useMemo<JSONContent | string>(() => {
      if (draft?.doc) return draft.doc
      if (format === 'md') return draft?.source ?? initialSplit.body
      return { type: 'doc', content: [{ type: 'paragraph' }] }
    }, []) // oxlint-disable-line react-hooks/exhaustive-deps -- Mount-only editor seed.

    useEffect(() => {
      void import('katex/dist/katex.min.css').catch(() => {})
    }, [])

    const editor = useEditor({
      extensions,
      content: initialContent,
      contentType: typeof initialContent === 'string' ? 'markdown' : 'json',
      shouldRerenderOnTransaction: false,
      editorProps: {
        attributes: {
          class: 'fleet-tiptap min-h-48 px-4 py-3',
          'aria-label': format === 'md' ? 'Markdown document editor' : 'Word document editor',
          role: 'textbox',
          'aria-multiline': 'true',
        },
        handleKeyDown(_view, event) {
          if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === 's') {
            event.preventDefault()
            onSaveShortcut()
            return true
          }
          return false
        },
      },
      onUpdate({ editor: updated }) {
        dirtyRef.current = true
        onDraftChangeRef.current({
          format,
          mode: 'rich',
          frontmatter,
          doc: updated.getJSON(),
          source: format === 'md' ? serializeEditorMarkdown(updated) : undefined,
          dirty: true,
        })
      },
    })

    // Convert `.docx` bytes client-side inside a dedicated async chunk when entering Edit mode.
    useEffect(() => {
      if (format !== 'docx' || draft?.doc || !initialDocxBytes || !editor) return
      let closed = false
      async function loadDocx() {
        setDocxLoading(true)
        setDocxError('')
        const { docxBytesToTiptap } = await import('@/lib/docx-codec')
        const json = await docxBytesToTiptap(initialDocxBytes!.slice())
        if (closed || !editor || editor.isDestroyed) return
        editor.commands.setContent(json, { contentType: 'json', emitUpdate: false })
        setDocxLoading(false)
      }
      void loadDocx().catch((failure) => {
        if (!closed) {
          setDocxError(errorMessage(failure))
          setDocxLoading(false)
        }
      })
      return () => {
        closed = true
      }
    }, [draft?.doc, editor, format, initialDocxBytes])

    function handleModeChange(nextMode: EditorMode) {
      if (!editor || nextMode === mode) return
      if (nextMode === 'source') {
        const serialized = dirtyRef.current ? serializeEditorMarkdown(editor) : source
        setSource(serialized)
        setMode('source')
        onDraftChange({
          format,
          mode: 'source',
          frontmatter,
          source: serialized,
          doc: editor.getJSON(),
          dirty: dirtyRef.current,
        })
      } else {
        editor.commands.setContent(source, { contentType: 'markdown', emitUpdate: false })
        setMode('rich')
        onDraftChange({
          format,
          mode: 'rich',
          frontmatter,
          source,
          doc: editor.getJSON(),
          dirty: dirtyRef.current,
        })
      }
    }

    function applyMath(latex: string) {
      if (!editor || !mathDialog) return
      const { kind, pos } = mathDialog
      if (pos !== undefined) {
        if (kind === 'block') editor.chain().focus().updateBlockMath({ latex, pos }).run()
        else editor.chain().focus().updateInlineMath({ latex, pos }).run()
      } else if (kind === 'block') {
        editor.chain().focus().insertBlockMath({ latex }).run()
      } else {
        editor.chain().focus().insertInlineMath({ latex }).run()
      }
      setMathDialog(null)
    }

    useImperativeHandle(ref, () => ({
      async buildBlob() {
        if (format === 'md') {
          const body = mode === 'source' ? source : dirtyRef.current && editor ? serializeEditorMarkdown(editor) : source
          const full = joinFrontmatter(frontmatter, body)
          const nextDraft: EditorDraft = {
            format,
            mode,
            frontmatter,
            source: body,
            doc: editor?.getJSON(),
            dirty: dirtyRef.current,
          }
          return {
            blob: new Blob([full], { type: 'text/markdown;charset=utf-8' }),
            draft: nextDraft,
          }
        }
        const doc = editor?.getJSON() ?? draft?.doc ?? { type: 'doc', content: [{ type: 'paragraph' }] }
        const { tiptapToDocxBytes } = await import('@/lib/docx-codec')
        const bytes = await tiptapToDocxBytes(doc)
        return {
          blob: new Blob([bytes.buffer.slice(bytes.byteOffset, bytes.byteOffset + bytes.byteLength) as ArrayBuffer], {
            type: 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
          }),
          draft: { format, mode: 'rich', frontmatter: '', doc, dirty: dirtyRef.current },
        }
      },
    }))

    return (
      <div className="flex min-h-0 min-w-0 flex-1 flex-col">
        {format === 'docx' && (
          <div className="flex shrink-0 items-start gap-2 border-b bg-muted/60 px-3 py-2 text-xs text-muted-foreground">
            <AlertCircle className="mt-0.5 size-3.5 shrink-0" aria-hidden="true" />
            <span>
              Editing preserves headings, lists, tables, code, math, and embedded images. Equations export as raw LaTeX text in .docx, and advanced Word page layout normalizes on save
              {isProjectFile ? '; the previous revision stays in Versions.' : '.'}
            </span>
          </div>
        )}
        <EditorToolbar
          editor={editor}
          format={format}
          mode={mode}
          onModeChange={handleModeChange}
          onRequestMath={(kind) => setMathDialog({ kind, latex: '' })}
        />
        {docxError && (
          <Alert variant="destructive" className="m-3">
            <AlertDescription>{docxError}</AlertDescription>
          </Alert>
        )}
        {docxLoading ? (
          <p role="status" className="p-4 text-sm text-muted-foreground">
            Opening Word document in editor…
          </p>
        ) : mode === 'source' ? (
          <Textarea
            aria-label="Markdown source editor"
            value={source}
            onChange={(event) => {
              const next = event.currentTarget.value
              dirtyRef.current = true
              setSource(next)
              onDraftChange({ format, mode: 'source', frontmatter, source: next, dirty: true })
            }}
            onKeyDown={(event) => {
              if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === 's') {
                event.preventDefault()
                onSaveShortcut()
              }
            }}
            className="min-h-0 flex-1 resize-none rounded-none border-0 bg-background p-4 font-mono text-xs leading-relaxed shadow-none focus-visible:ring-0"
          />
        ) : (
          <div className="min-h-0 min-w-0 flex-1 overflow-auto overscroll-contain bg-background">
            <EditorContent editor={editor} />
          </div>
        )}
        <MathEditorDialog
          state={mathDialog}
          onClose={() => setMathDialog(null)}
          onSubmit={applyMath}
        />
      </div>
    )
  },
)

export default RichDocumentEditor
