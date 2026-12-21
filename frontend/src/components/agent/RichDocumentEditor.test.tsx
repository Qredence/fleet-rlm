// @vitest-environment jsdom
import '@/test/dom'
import { act, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { createRef } from 'react'
import { describe, expect, it, vi } from 'vitest'
import RichDocumentEditor, { type RichDocumentEditorHandle } from './RichDocumentEditor'

describe('RichDocumentEditor', () => {
  it('edits markdown, toggles raw source, and preserves YAML frontmatter and mermaid fences', async () => {
    const user = userEvent.setup()
    const ref = createRef<RichDocumentEditorHandle>()
    const onDraftChange = vi.fn()
    const raw = '---\ntitle: Notes\n---\n# Title\n\n```mermaid\ngraph TD\n  A-->B\n```\n'

    render(
      <RichDocumentEditor
        ref={ref}
        format="md"
        initialMarkdown={raw}
        onDraftChange={onDraftChange}
        onSaveShortcut={() => {}}
      />,
    )

    expect(await screen.findByRole('toolbar', { name: 'Formatting toolbar' })).toBeTruthy()
    await user.click(screen.getByRole('button', { name: 'Source' }))

    const sourceBox = await screen.findByRole<HTMLTextAreaElement>('textbox', {
      name: 'Markdown source editor',
    })
    expect(sourceBox.value).toContain('# Title')
    expect(sourceBox.value).toContain('mermaid')
    expect(sourceBox.value).not.toContain('title: Notes')

    await user.type(sourceBox, '\nAdded line')
    expect(onDraftChange).toHaveBeenCalled()

    const built = await ref.current!.buildBlob()
    const text = await built.blob.text()
    expect(text.startsWith('---\ntitle: Notes\n---\n')).toBe(true)
    expect(text).toContain('Added line')
    expect(text).toContain('mermaid')
  })

  it('shows the fidelity notice when editing a .docx file', async () => {
    const { tiptapToDocxBytes } = await import('@/lib/docx-codec')
    const bytes = await tiptapToDocxBytes({
      type: 'doc',
      content: [{ type: 'paragraph', content: [{ type: 'text', text: 'Initial Word text' }] }],
    })

    render(
      <RichDocumentEditor
        format="docx"
        initialDocxBytes={bytes}
        isProjectFile
        onDraftChange={() => {}}
        onSaveShortcut={() => {}}
      />,
    )

    expect(await screen.findByText(/previous revision stays in Versions/i)).toBeTruthy()
    expect(screen.getByText(/raw LaTeX text in \.docx/i)).toBeTruthy()
    await waitFor(() => {
      expect(screen.getByRole('textbox', { name: 'Word document editor' }).textContent).toContain(
        'Initial Word text',
      )
    })
  })

  it('preserves untouched raw markdown on Rich -> Source toggle and does not parse currency prose as math', async () => {
    const user = userEvent.setup()
    const raw = 'Cost is $100 to $200, range $10-$20, escaped \\$x\\$, math $x^2 + 1$.\n\n*   loose item\n'

    render(
      <RichDocumentEditor
        format="md"
        initialMarkdown={raw}
        onDraftChange={() => {}}
        onSaveShortcut={() => {}}
      />,
    )

    const editorEl = await screen.findByRole('textbox', { name: 'Markdown document editor' })
    expect(editorEl.textContent).toContain('$100 to $200')
    expect(editorEl.textContent).toContain('$10-$20')

    await user.click(screen.getByRole('button', { name: 'Source' }))
    const sourceBox = await screen.findByRole<HTMLTextAreaElement>('textbox', {
      name: 'Markdown source editor',
    })
    expect(sourceBox.value).toBe(raw)
  })

  it('rejects unsafe SVG and remote images and blocks javascript: links with aria-pressed state', async () => {
    const user = userEvent.setup()
    const md = [
      '![bad-svg](data:image/svg+xml;base64,PHN2Zz4=)',
      '![remote](https://evil.example/a.png)',
      '![ok](data:image/png;base64,iVBORw0KGgo=)',
    ].join('\n\n')

    render(
      <RichDocumentEditor
        format="md"
        initialMarkdown={md}
        onDraftChange={() => {}}
        onSaveShortcut={() => {}}
      />,
    )

    await screen.findByRole('textbox', { name: 'Markdown document editor' })
    const imgs = Array.from(document.querySelectorAll('img')).map((img) => img.getAttribute('alt'))
    expect(imgs).toEqual(['ok'])
    expect(screen.getByText('bad-svg')).toBeTruthy()
    expect(screen.getByText('remote')).toBeTruthy()

    const linkBtn = screen.getByRole('button', { name: 'Edit link' })
    expect(linkBtn.getAttribute('aria-pressed')).toBe('false')
    await user.click(linkBtn)
    const urlInput = await screen.findByRole('textbox', { name: 'Link URL' })
    await user.type(urlInput, 'javascript:alert(1)')
    expect((screen.getByRole('button', { name: 'Apply' }) as HTMLButtonElement).disabled).toBe(true)
  })

  it('mounts SlashCommandMenu inside a modal sheet drawer with aria-activedescendant and cleans up on Escape', async () => {
    const user = userEvent.setup()
    render(
      <div data-slot="sheet-content">
        <RichDocumentEditor
          format="md"
          initialMarkdown=""
          onDraftChange={() => {}}
          onSaveShortcut={() => {}}
        />
      </div>,
    )

    const editorEl = await screen.findByRole('textbox', { name: 'Markdown document editor' })
    editorEl.focus()
    await user.keyboard('/')

    const listbox = await screen.findByRole('listbox', { name: 'Insert block' })
    expect(listbox.closest('[data-slot="sheet-content"]')).toBeTruthy()
    const activeId = listbox.getAttribute('aria-activedescendant')
    expect(activeId).toBeTruthy()
    expect(document.getElementById(activeId!)?.getAttribute('aria-selected')).toBe('true')

    const ancestorKeyDown = vi.fn()
    const documentKeyDown = vi.fn()
    const sheetContent = listbox.closest('[data-slot="sheet-content"]')!
    sheetContent.addEventListener('keydown', ancestorKeyDown)
    document.addEventListener('keydown', documentKeyDown)
    try {
      const escapeEvent = new KeyboardEvent('keydown', {
        key: 'Escape',
        bubbles: true,
        cancelable: true,
      })
      act(() => {
        editorEl.dispatchEvent(escapeEvent)
      })
      expect(escapeEvent.defaultPrevented).toBe(true)
      expect(ancestorKeyDown).not.toHaveBeenCalled()
      expect(documentKeyDown).not.toHaveBeenCalled()
      await waitFor(() => {
        expect(screen.queryByRole('listbox', { name: 'Insert block' })).toBeNull()
      })

      const nextEscapeEvent = new KeyboardEvent('keydown', {
        key: 'Escape',
        bubbles: true,
        cancelable: true,
      })
      act(() => {
        editorEl.dispatchEvent(nextEscapeEvent)
      })
      expect(ancestorKeyDown).toHaveBeenCalledTimes(1)
      expect(documentKeyDown).toHaveBeenCalledTimes(1)
    } finally {
      sheetContent.removeEventListener('keydown', ancestorKeyDown)
      document.removeEventListener('keydown', documentKeyDown)
    }
  })
})
