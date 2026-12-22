import { useEditorState, type Editor } from '@tiptap/react'
import {
  Bold,
  Code,
  CodeSquare,
  Heading1,
  Heading2,
  Heading3,
  Italic,
  Link as LinkIcon,
  List,
  ListChecks,
  ListOrdered,
  Minus,
  Pilcrow,
  Plus,
  Quote,
  Redo2,
  Sigma,
  Table as TableIcon,
  Trash2,
  Undo2,
} from 'lucide-react'
import { useState } from 'react'
import { Button } from '@/components/ui/button'
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from '@/components/ui/dropdown-menu'
import { Input } from '@/components/ui/input'
import { Popover, PopoverContent, PopoverTrigger } from '@/components/ui/popover'
import { Separator } from '@/components/ui/separator'
import { isSafeLinkHref } from '@/lib/markdown-document'
import type { DocumentFormat, EditorMode } from './types'

interface EditorToolbarProps {
  editor: Editor | null
  format: DocumentFormat
  mode: EditorMode
  onModeChange: (mode: EditorMode) => void
  onRequestMath: (kind: 'inline' | 'block') => void
}

function LinkControl({ editor }: { editor: Editor }) {
  const [open, setOpen] = useState(false)
  const [href, setHref] = useState('')
  const isLink = useEditorState({
    editor,
    selector: (ctx) => ctx.editor?.isActive('link') ?? false,
  })

  function openPopover(nextOpen: boolean) {
    if (nextOpen) {
      const current = editor.getAttributes('link').href
      setHref(typeof current === 'string' ? current : '')
    }
    setOpen(nextOpen)
  }

  function applyLink() {
    const trimmed = href.trim()
    if (!trimmed) {
      editor.chain().focus().extendMarkRange('link').unsetLink().run()
      setOpen(false)
      return
    }
    if (!isSafeLinkHref(trimmed)) return
    editor.chain().focus().extendMarkRange('link').setLink({ href: trimmed }).run()
    setOpen(false)
  }

  return (
    <Popover open={open} onOpenChange={openPopover}>
      <PopoverTrigger
        render={
          <Button
            type="button"
            variant={isLink ? 'secondary' : 'ghost'}
            size="icon-xs"
            aria-label="Edit link"
            aria-pressed={isLink}
            title="Link"
          />
        }
      >
        <LinkIcon />
      </PopoverTrigger>
      <PopoverContent align="start" className="w-64 p-2.5">
        <div className="flex flex-col gap-2">
          <Input
            type="url"
            aria-label="Link URL"
            placeholder="https://example.com"
            value={href}
            onChange={(event) => setHref(event.target.value)}
            onKeyDown={(event) => {
              if (event.key === 'Enter') {
                event.preventDefault()
                applyLink()
              }
            }}
          />
          <div className="flex items-center justify-between gap-2">
            <Button
              type="button"
              variant="ghost"
              size="xs"
              onClick={() => {
                editor.chain().focus().extendMarkRange('link').unsetLink().run()
                setOpen(false)
              }}
            >
              Remove
            </Button>
            <Button type="button" size="xs" onClick={applyLink} disabled={Boolean(href.trim()) && !isSafeLinkHref(href)}>
              Apply
            </Button>
          </div>
        </div>
      </PopoverContent>
    </Popover>
  )
}

function TableMenuItems({ editor, inTable }: { editor: Editor; inTable: boolean }) {
  if (!inTable) {
    return (
      <DropdownMenuItem
        onClick={() => editor.chain().focus().insertTable({ rows: 3, cols: 3, withHeaderRow: true }).run()}
      >
        <TableIcon /> Insert 3 × 3 table
      </DropdownMenuItem>
    )
  }
  return (
    <>
      <DropdownMenuItem onClick={() => editor.chain().focus().addRowAfter().run()}>
        <Plus /> Add row below
      </DropdownMenuItem>
      <DropdownMenuItem onClick={() => editor.chain().focus().addColumnAfter().run()}>
        <Plus /> Add column right
      </DropdownMenuItem>
      <DropdownMenuItem onClick={() => editor.chain().focus().deleteRow().run()}>
        <Trash2 /> Delete row
      </DropdownMenuItem>
      <DropdownMenuItem onClick={() => editor.chain().focus().deleteColumn().run()}>
        <Trash2 /> Delete column
      </DropdownMenuItem>
      <DropdownMenuItem variant="destructive" onClick={() => editor.chain().focus().deleteTable().run()}>
        <Trash2 /> Delete table
      </DropdownMenuItem>
    </>
  )
}

export function EditorToolbar({ editor, format, mode, onModeChange, onRequestMath }: EditorToolbarProps) {
  const state = useEditorState({
    editor,
    selector: (ctx) => {
      const current = ctx.editor
      if (!current) return null
      return {
        canUndo: current.can().undo(),
        canRedo: current.can().redo(),
        bold: current.isActive('bold'),
        italic: current.isActive('italic'),
        code: current.isActive('code'),
        inTable: current.isActive('table'),
      }
    },
  })

  return (
    <div
      role="toolbar"
      aria-label="Formatting toolbar"
      className="flex shrink-0 flex-wrap items-center gap-0.5 border-b bg-surface-2 px-2 py-1.5"
    >
      {mode === 'rich' && editor && state && (
        <>
          <Button
            type="button"
            variant="ghost"
            size="icon-xs"
            aria-label="Undo"
            title="Undo"
            disabled={!state.canUndo}
            onClick={() => editor.chain().focus().undo().run()}
          >
            <Undo2 />
          </Button>
          <Button
            type="button"
            variant="ghost"
            size="icon-xs"
            aria-label="Redo"
            title="Redo"
            disabled={!state.canRedo}
            onClick={() => editor.chain().focus().redo().run()}
          >
            <Redo2 />
          </Button>
          <Separator orientation="vertical" className="mx-1 h-4" />
          <DropdownMenu>
            <DropdownMenuTrigger
              render={<Button type="button" variant="ghost" size="xs" aria-label="Block type" />}
            >
              <Pilcrow data-icon="inline-start" /> Block
            </DropdownMenuTrigger>
            <DropdownMenuContent align="start">
              <DropdownMenuItem onClick={() => editor.chain().focus().setParagraph().run()}>
                <Pilcrow /> Paragraph
              </DropdownMenuItem>
              <DropdownMenuItem onClick={() => editor.chain().focus().toggleHeading({ level: 1 }).run()}>
                <Heading1 /> Heading 1
              </DropdownMenuItem>
              <DropdownMenuItem onClick={() => editor.chain().focus().toggleHeading({ level: 2 }).run()}>
                <Heading2 /> Heading 2
              </DropdownMenuItem>
              <DropdownMenuItem onClick={() => editor.chain().focus().toggleHeading({ level: 3 }).run()}>
                <Heading3 /> Heading 3
              </DropdownMenuItem>
              <DropdownMenuItem onClick={() => editor.chain().focus().toggleBlockquote().run()}>
                <Quote /> Quote
              </DropdownMenuItem>
              <DropdownMenuItem onClick={() => editor.chain().focus().toggleCodeBlock().run()}>
                <CodeSquare /> Code block
              </DropdownMenuItem>
            </DropdownMenuContent>
          </DropdownMenu>
          <Button
            type="button"
            variant={state.bold ? 'secondary' : 'ghost'}
            size="icon-xs"
            aria-label="Bold"
            aria-pressed={state.bold}
            title="Bold"
            onClick={() => editor.chain().focus().toggleBold().run()}
          >
            <Bold />
          </Button>
          <Button
            type="button"
            variant={state.italic ? 'secondary' : 'ghost'}
            size="icon-xs"
            aria-label="Italic"
            aria-pressed={state.italic}
            title="Italic"
            onClick={() => editor.chain().focus().toggleItalic().run()}
          >
            <Italic />
          </Button>
          <Button
            type="button"
            variant={state.code ? 'secondary' : 'ghost'}
            size="icon-xs"
            aria-label="Inline code"
            aria-pressed={state.code}
            title="Inline code"
            onClick={() => editor.chain().focus().toggleCode().run()}
          >
            <Code />
          </Button>
          <LinkControl editor={editor} />
          <DropdownMenu>
            <DropdownMenuTrigger
              render={<Button type="button" variant="ghost" size="icon-xs" aria-label="Lists" title="Lists" />}
            >
              <List />
            </DropdownMenuTrigger>
            <DropdownMenuContent align="start">
              <DropdownMenuItem onClick={() => editor.chain().focus().toggleBulletList().run()}>
                <List /> Bullet list
              </DropdownMenuItem>
              <DropdownMenuItem onClick={() => editor.chain().focus().toggleOrderedList().run()}>
                <ListOrdered /> Numbered list
              </DropdownMenuItem>
              <DropdownMenuItem onClick={() => editor.chain().focus().toggleTaskList().run()}>
                <ListChecks /> Task list
              </DropdownMenuItem>
            </DropdownMenuContent>
          </DropdownMenu>
          <DropdownMenu>
            <DropdownMenuTrigger
              render={<Button type="button" variant="ghost" size="xs" aria-label="Insert block" />}
            >
              <Plus data-icon="inline-start" /> Insert
            </DropdownMenuTrigger>
            <DropdownMenuContent align="start">
              <TableMenuItems editor={editor} inTable={state.inTable} />
              <DropdownMenuSeparator />
              <DropdownMenuItem onClick={() => onRequestMath('block')}>
                <Sigma /> Math block
              </DropdownMenuItem>
              <DropdownMenuItem onClick={() => onRequestMath('inline')}>
                <Sigma /> Inline math
              </DropdownMenuItem>
              <DropdownMenuItem onClick={() => editor.chain().focus().setHorizontalRule().run()}>
                <Minus /> Divider
              </DropdownMenuItem>
            </DropdownMenuContent>
          </DropdownMenu>
        </>
      )}
      {format === 'md' && (
        <Button
          type="button"
          variant={mode === 'source' ? 'secondary' : 'ghost'}
          size="xs"
          className="ml-auto"
          aria-pressed={mode === 'source'}
          onClick={() => onModeChange(mode === 'rich' ? 'source' : 'rich')}
        >
          {mode === 'rich' ? 'Source' : 'Rich'}
        </Button>
      )}
    </div>
  )
}
