import type { Editor, JSONContent } from '@tiptap/core'

export type DocumentFormat = 'md' | 'docx'

export type EditorMode = 'rich' | 'source'

export interface EditorDraft {
  format: DocumentFormat
  mode: EditorMode
  /** Preserved verbatim YAML frontmatter for `.md` files. */
  frontmatter: string
  /** Serialized ProseMirror JSON when in rich mode (survives dock<->drawer remounts). */
  doc?: JSONContent
  /** Raw Markdown body when in source mode (or latest serialized Markdown). */
  source?: string
  /** File SHA-256 captured when Edit mode began, for conflict checking on save. */
  expectedSha256?: string
  dirty: boolean
}

export interface SlashCommandItem {
  id: string
  title: string
  description: string
  keywords: string[]
  run: (editor: Editor) => void
}
