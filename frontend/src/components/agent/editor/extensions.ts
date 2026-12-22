import { Extension, type Editor } from '@tiptap/core'
import CodeBlockLowlight from '@tiptap/extension-code-block-lowlight'
import Image from '@tiptap/extension-image'
import { ListKit } from '@tiptap/extension-list'
import { BlockMath, InlineMath } from '@tiptap/extension-mathematics'
import { TableKit } from '@tiptap/extension-table'
import { Placeholder } from '@tiptap/extensions'
import { Markdown } from '@tiptap/markdown'
import { ReactNodeViewRenderer, ReactRenderer } from '@tiptap/react'
import StarterKit from '@tiptap/starter-kit'
import Suggestion, { type SuggestionProps } from '@tiptap/suggestion'
import { common, createLowlight } from 'lowlight'
import { isSafeLinkHref } from '@/lib/markdown-document'
import { CspSafeImageView } from './CspSafeImageView'
import { SlashCommandMenu, type SlashCommandMenuHandle } from './SlashCommandMenu'
import type { SlashCommandItem } from './types'

const lowlight = createLowlight(common)

const blockMathPattern = /^\$\$\s*\n?([\s\S]*?)\n?\$\$(?:\n+|$)/
const inlineMathPattern = /^\$([^\s$](?:[^$\n]*?[^\s$\\])?)\$(?!\d)/

function findUnescapedDollar(src: string): number {
  for (let index = 0; index < src.length; index++) {
    if (src[index] !== '$') continue
    let backslashes = 0
    for (let j = index - 1; j >= 0 && src[j] === '\\'; j--) backslashes++
    if (backslashes % 2 === 0) return index
  }
  return -1
}

const CspSafeImage = Image.extend({
  addNodeView() {
    return ReactNodeViewRenderer(CspSafeImageView)
  },
})

const MarkdownBlockMath = BlockMath.extend({
  markdownTokenName: 'blockMath',
  markdownTokenizer: {
    name: 'blockMath',
    level: 'block',
    start: (src: string) => src.indexOf('$$'),
    tokenize(src: string) {
      const match = blockMathPattern.exec(src)
      if (!match) return undefined
      return { type: 'blockMath', raw: match[0], latex: match[1].trim() }
    },
  },
  parseMarkdown(token) {
    const latex = typeof token.latex === 'string' ? token.latex : ''
    return { type: 'blockMath', attrs: { latex } }
  },
  renderMarkdown(node: { attrs?: Record<string, unknown> }) {
    const latex = typeof node.attrs?.latex === 'string' ? node.attrs.latex : ''
    return `$$\n${latex}\n$$`
  },
})

const MarkdownInlineMath = InlineMath.extend({
  markdownTokenName: 'inlineMath',
  markdownTokenizer: {
    name: 'inlineMath',
    level: 'inline',
    start: findUnescapedDollar,
    tokenize(src: string) {
      if (src.startsWith('$$')) return undefined
      const match = inlineMathPattern.exec(src)
      if (!match) return undefined
      const candidate = match[1].trim()
      if (/^\d+(?:[.,]\d+)?$/.test(candidate)) return undefined
      return { type: 'inlineMath', raw: match[0], latex: candidate }
    },
  },
  parseMarkdown(token) {
    const latex = typeof token.latex === 'string' ? token.latex : ''
    return { type: 'inlineMath', attrs: { latex } }
  },
  renderMarkdown(node: { attrs?: Record<string, unknown> }) {
    const latex = typeof node.attrs?.latex === 'string' ? node.attrs.latex : ''
    return `$${latex}$`
  },
})

const slashItems: SlashCommandItem[] = [
  {
    id: 'paragraph',
    title: 'Text',
    description: 'Plain paragraph',
    keywords: ['text', 'p', 'paragraph'],
    run: (editor) => editor.chain().focus().setParagraph().run(),
  },
  {
    id: 'h1',
    title: 'Heading 1',
    description: 'Large section heading',
    keywords: ['h1', 'heading', 'title'],
    run: (editor) => editor.chain().focus().toggleHeading({ level: 1 }).run(),
  },
  {
    id: 'h2',
    title: 'Heading 2',
    description: 'Medium section heading',
    keywords: ['h2', 'heading', 'subtitle'],
    run: (editor) => editor.chain().focus().toggleHeading({ level: 2 }).run(),
  },
  {
    id: 'h3',
    title: 'Heading 3',
    description: 'Small section heading',
    keywords: ['h3', 'heading'],
    run: (editor) => editor.chain().focus().toggleHeading({ level: 3 }).run(),
  },
  {
    id: 'bullet-list',
    title: 'Bullet list',
    description: 'Simple unordered list',
    keywords: ['ul', 'bullet', 'list'],
    run: (editor) => editor.chain().focus().toggleBulletList().run(),
  },
  {
    id: 'ordered-list',
    title: 'Numbered list',
    description: 'Ordered sequence',
    keywords: ['ol', 'ordered', 'number', 'list'],
    run: (editor) => editor.chain().focus().toggleOrderedList().run(),
  },
  {
    id: 'task-list',
    title: 'Task list',
    description: 'Checkable to-do items',
    keywords: ['todo', 'task', 'check'],
    run: (editor) => editor.chain().focus().toggleTaskList().run(),
  },
  {
    id: 'blockquote',
    title: 'Quote',
    description: 'Block quotation',
    keywords: ['quote', 'blockquote'],
    run: (editor) => editor.chain().focus().toggleBlockquote().run(),
  },
  {
    id: 'code-block',
    title: 'Code block',
    description: 'Fenced code or Mermaid diagram',
    keywords: ['code', 'pre', 'mermaid'],
    run: (editor) => editor.chain().focus().toggleCodeBlock().run(),
  },
  {
    id: 'table',
    title: 'Table',
    description: '3 × 3 table with header row',
    keywords: ['table', 'grid'],
    run: (editor) => editor.chain().focus().insertTable({ rows: 3, cols: 3, withHeaderRow: true }).run(),
  },
  {
    id: 'block-math',
    title: 'Math block',
    description: 'Display KaTeX equation ($$)',
    keywords: ['math', 'latex', 'equation', 'katex'],
    run: (editor) => editor.chain().focus().insertBlockMath({ latex: 'E = mc^2' }).run(),
  },
  {
    id: 'divider',
    title: 'Divider',
    description: 'Horizontal rule',
    keywords: ['hr', 'rule', 'divider', 'line'],
    run: (editor) => editor.chain().focus().setHorizontalRule().run(),
  },
]

function createSlashRenderer() {
  let component: ReactRenderer<SlashCommandMenuHandle> | null = null
  let unmount: (() => void) | null = null
  let customMounted = false

  function cleanup() {
    unmount?.()
    unmount = null
    if (customMounted) {
      component?.element.remove()
      customMounted = false
    }
    component?.destroy()
    component = null
  }

  return {
    onStart(props: SuggestionProps<SlashCommandItem, SlashCommandItem>) {
      cleanup()
      component = new ReactRenderer(SlashCommandMenu, {
        props: { items: props.items, command: props.command },
        editor: props.editor,
      })
      component.element.classList.add('z-[var(--z-popover,60)]')
      const drawer = props.editor.view.dom.closest('[data-slot="sheet-content"]')
      if (drawer) {
        drawer.appendChild(component.element)
        customMounted = true
      }
      unmount = props.mount(component.element)
    },
    onUpdate(props: SuggestionProps<SlashCommandItem, SlashCommandItem>) {
      component?.updateProps({ items: props.items, command: props.command })
    },
    onKeyDown({ event }: { event: KeyboardEvent }) {
      if (event.key === 'Escape') {
        event.preventDefault()
        event.stopPropagation()
        cleanup()
        return true
      }
      return component?.ref?.onKeyDown(event) ?? false
    },
    onExit: cleanup,
  }
}

const SlashCommand = Extension.create({
  name: 'slashCommand',
  addProseMirrorPlugins() {
    return [
      Suggestion<SlashCommandItem, SlashCommandItem>({
        editor: this.editor,
        char: '/',
        startOfLine: false,
        items({ query }) {
          const term = query.trim().toLowerCase()
          if (!term) return slashItems
          return slashItems.filter(
            (item) =>
              item.title.toLowerCase().includes(term) ||
              item.keywords.some((keyword) => keyword.includes(term)),
          )
        },
        command({ editor, range, props }) {
          editor.chain().focus().deleteRange(range).run()
          props.run(editor)
        },
        render: createSlashRenderer,
      }),
    ]
  },
})

export type OnEditMath = (kind: 'inline' | 'block', latex: string, pos: number) => void

export function buildEditorExtensions(onEditMath: OnEditMath) {
  return [
    StarterKit.configure({
      codeBlock: false,
      bulletList: false,
      orderedList: false,
      listItem: false,
      listKeymap: false,
      link: {
        openOnClick: false,
        isAllowedUri: (uri) => isSafeLinkHref(uri),
      },
    }),
    ListKit.configure({
      taskItem: { nested: true },
    }),
    CodeBlockLowlight.configure({ lowlight }),
    TableKit.configure({
      table: { resizable: false },
    }),
    CspSafeImage.configure({ allowBase64: true }),
    MarkdownBlockMath.configure({
      katexOptions: { throwOnError: false, displayMode: true },
      onClick: (node, pos) => onEditMath('block', String(node.attrs.latex ?? ''), pos),
    }),
    MarkdownInlineMath.configure({
      katexOptions: { throwOnError: false, displayMode: false },
      onClick: (node, pos) => onEditMath('inline', String(node.attrs.latex ?? ''), pos),
    }),
    Markdown.configure({
      indentation: { style: 'space', size: 2 },
    }),
    Placeholder.configure({
      placeholder: 'Type / for blocks, tables, code, or math…',
    }),
    SlashCommand,
  ]
}

export function serializeEditorMarkdown(editor: Editor): string {
  return typeof editor.getMarkdown === 'function' ? editor.getMarkdown() : editor.getText()
}
