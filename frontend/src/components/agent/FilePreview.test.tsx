// @vitest-environment jsdom
import '@/test/dom'
import { render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { describe, expect, it, vi } from 'vitest'
import { ApiError, type FleetApi, type Skill } from '@/lib/api'
import { FilePreview } from './FilePreview'

vi.mock('./XlsxPreview', () => ({
  XlsxPreview: ({ bytes }: { bytes: Uint8Array }) => <div data-testid="xlsx-preview">xlsx:{bytes.length}</div>,
}))
vi.mock('./DocxPreview', () => ({
  DocxPreview: ({ bytes }: { bytes: Uint8Array }) => <div data-testid="docx-preview">docx:{bytes.length}</div>,
}))
vi.mock('./PptxPreview', () => ({
  PptxPreview: ({ bytes }: { bytes: Uint8Array }) => <div data-testid="pptx-preview">pptx:{bytes.length}</div>,
}))
vi.mock('./RichDocumentEditor', async () => {
  const { forwardRef, useImperativeHandle } = await import('react')
  const MockEditor = forwardRef(function MockEditor(
    { format, initialMarkdown, onDraftChange }: {
      format: string
      initialMarkdown?: string
      onDraftChange: (draft: { format: string; mode: string; frontmatter: string; dirty: boolean; source?: string }) => void
    },
    ref,
  ) {
    useImperativeHandle(ref, () => ({
      buildBlob: async () => ({
        blob: new Blob(['edited'], { type: 'text/markdown' }),
        draft: { format, mode: 'rich', frontmatter: '', dirty: true, source: 'edited' },
      }),
    }))
    return (
      <div data-testid="mock-rich-editor">
        <span>{format}:{initialMarkdown?.length ?? 0}</span>
        <button
          type="button"
          onClick={() => onDraftChange({ format, mode: 'rich', frontmatter: '', dirty: true, source: 'dirty' })}
        >
          Mark dirty
        </button>
      </div>
    )
  })
  return { default: MockEditor, RichDocumentEditor: MockEditor }
})

const skillSource = '---\nname: demo\ndescription: Demo skill\n---\nSay hi.\n'
const skillDigest = 'cdd77c8dd9c2456b89c492f0006a38077a442824343f0e4ffd0341118f5d8d24'

function renderPreview(path: string, response: Response | Error, overrides: Partial<FleetApi> = {}, canInstallGlobal = true) {
  const getFile = vi.fn(async () => {
    if (response instanceof Error) throw response
    return response
  })
  const installSkill = vi.fn(async (): Promise<Skill> => ({ name: 'demo', description: 'Demo skill' }))
  const api = { getFile, installSkill, ...overrides } as unknown as FleetApi
  const onDownload = vi.fn(async () => {})
  const onSkillInstalled = vi.fn()
  const view = render(
    <FilePreview api={api} sessionId="s1" path={path} onDownload={onDownload} onSkillInstalled={onSkillInstalled} canInstallGlobal={canInstallGlobal} />,
  )
  return { ...view, getFile, installSkill, onDownload, onSkillInstalled }
}

describe('FilePreview', () => {
  it('keeps one download when the parent re-renders with a new inline loader', async () => {
    const api = { getFile: vi.fn() } as unknown as FleetApi
    const load = vi.fn(async (signal: AbortSignal) => new Response(signal.aborted ? '' : 'saved rows'))
    const preview = (version: number) => (
      <FilePreview api={api} path="results/rows.csv" load={(signal) => load(signal)}
        onDownload={async () => {}} notice={<span>Revision {version}</span>} />
    )
    const view = render(preview(1))
    expect((await screen.findByLabelText('File contents')).textContent).toBe('saved rows')

    view.rerender(preview(2))
    view.rerender(preview(3))

    expect(await screen.findByText('Revision 3')).toBeTruthy()
    expect(screen.getByLabelText('File contents').textContent).toBe('saved rows')
    expect(load).toHaveBeenCalledOnce()
  })

  it('does not offer install for a saved project file, which no thread owns', async () => {
    const api = {} as unknown as FleetApi
    render(<FilePreview api={api} path="artifacts/demo/SKILL.md" load={async () => new Response(skillSource)} onDownload={async () => {}} />)

    expect((await screen.findByLabelText('File contents')).textContent).toContain('Say hi.')
    expect(screen.queryByRole('button', { name: /Install/ })).toBeNull()
  })

  it('shows a loading state, then the text contents', async () => {
    renderPreview('files/notes.txt', new Response('line one\nline two'))

    expect(screen.getByRole('status', { name: 'Loading preview' })).toBeTruthy()
    expect((await screen.findByLabelText('File contents')).textContent).toBe('line one\nline two')
    expect(screen.queryByText('Showing the first 128 KiB.')).toBeNull()
  })

  it('shows only the first 128 KiB of a large text file', async () => {
    renderPreview('files/big.log', new Response('a'.repeat(128 * 1024 + 10)))

    expect(await screen.findByText('Showing the first 128 KiB.')).toBeTruthy()
    expect(screen.getByLabelText('File contents').textContent).toHaveLength(128 * 1024)
  })

  it('does not fetch file types that it cannot preview', async () => {
    const { getFile } = renderPreview('files/archive.zip', new Response(''))

    expect(await screen.findByText('Download this file to open it.')).toBeTruthy()
    expect(getFile).not.toHaveBeenCalled()
  })

  it('rejects media files above the size limit without reading them', async () => {
    const response = new Response('png', { headers: { 'content-length': String(21 * 1024 * 1024) } })
    const cancel = vi.spyOn(response.body as ReadableStream, 'cancel')
    renderPreview('artifacts/chart.png', response)

    expect(await screen.findByText('Files larger than 20 MB are available to download.')).toBeTruthy()
    expect(cancel).toHaveBeenCalledOnce()
  })

  it.each([
    ['artifacts/budget.xlsx', 'xlsx-preview', 'xlsx:4'],
    ['artifacts/report.docx', 'docx-preview', 'docx:4'],
    ['artifacts/slides.pptx', 'pptx-preview', 'pptx:4'],
  ])('routes %s to its Office preview component', async (path, testId, expectedText) => {
    renderPreview(path, new Response('test'))

    expect((await screen.findByTestId(testId)).textContent).toBe(expectedText)
  })

  it.each([
    'artifacts/budget.xlsx',
    'artifacts/report.docx',
    'artifacts/slides.pptx',
  ])('rejects oversized %s files above the 20 MB limit without reading them', async (path) => {
    const response = new Response('big', { headers: { 'content-length': String(21 * 1024 * 1024) } })
    const cancel = vi.spyOn(response.body as ReadableStream, 'cancel')
    renderPreview(path, response)

    expect(await screen.findByText('Files larger than 20 MB are available to download.')).toBeTruthy()
    expect(cancel).toHaveBeenCalledOnce()
  })

  it('shows an image and revokes its object URL on unmount', async () => {
    const createObjectURL = vi.fn(() => 'blob:chart')
    const revokeObjectURL = vi.fn()
    vi.stubGlobal('URL', Object.assign(class extends URL {}, { createObjectURL, revokeObjectURL }))
    const { unmount } = renderPreview('artifacts/chart.png', new Response('png'))

    expect((await screen.findByRole('img', { name: 'chart.png' })).getAttribute('src')).toBe('blob:chart')
    unmount()
    expect(revokeObjectURL).toHaveBeenCalledWith('blob:chart')
  })

  it('reports a failed fetch', async () => {
    renderPreview('files/notes.txt', new Error('File not found'))

    expect(await screen.findByText('File not found')).toBeTruthy()
  })

  it('renders markdown files as formatted text', async () => {
    renderPreview('files/readme.md', new Response('# Title'))

    expect(await screen.findByRole('heading', { name: 'Title', level: 1 })).toBeTruthy()
  })

  it('installs a SKILL.md artifact in the project with the SHA-256 of the previewed bytes', async () => {
    const user = userEvent.setup()
    const { installSkill, onSkillInstalled } = renderPreview('artifacts/demo/SKILL.md', new Response(skillSource))

    expect((await screen.findByLabelText('File contents')).textContent).toBe(skillSource)
    expect(await screen.findByRole('button', { name: 'Install globally' })).toBeTruthy()
    await user.click(screen.getByRole('button', { name: 'Install in project' }))

    expect(installSkill).toHaveBeenCalledWith('s1', 'artifacts/demo/SKILL.md', skillDigest, 'project')
    expect(onSkillInstalled).toHaveBeenCalledWith({ name: 'demo', description: 'Demo skill' })
    expect((await screen.findByRole('status')).textContent).toBe('Installed /demo. Available to threads in this project.')
    expect(screen.queryByRole('button', { name: /Install/ })).toBeNull()
  })

  it('installs a SKILL.md artifact globally when Install globally is chosen', async () => {
    const user = userEvent.setup()
    const { installSkill, onSkillInstalled } = renderPreview('artifacts/demo/SKILL.md', new Response(skillSource))

    await user.click(await screen.findByRole('button', { name: 'Install globally' }))

    expect(installSkill).toHaveBeenCalledWith('s1', 'artifacts/demo/SKILL.md', skillDigest, 'global')
    expect(onSkillInstalled).toHaveBeenCalledWith({ name: 'demo', description: 'Demo skill' })
    expect((await screen.findByRole('status')).textContent).toBe('Installed /demo. Available to threads in every project.')
    expect(screen.queryByRole('button', { name: /Install/ })).toBeNull()
  })

  it('shows an install failure and keeps both install actions', async () => {
    const user = userEvent.setup()
    const installSkill = vi.fn(async () => {
      throw new Error('Digest mismatch')
    })
    const { onSkillInstalled } = renderPreview('artifacts/demo/SKILL.md', new Response(skillSource), { installSkill })

    await user.click(await screen.findByRole('button', { name: 'Install in project' }))

    expect(await screen.findByText('Digest mismatch')).toBeTruthy()
    expect(onSkillInstalled).not.toHaveBeenCalled()
    expect(screen.getByRole('button', { name: 'Install in project' })).toBeTruthy()
    expect(screen.getByRole('button', { name: 'Install globally' })).toBeTruthy()
  })

  it('hides Install globally when canInstallGlobal is false', async () => {
    renderPreview('artifacts/demo/SKILL.md', new Response(skillSource), {}, false)

    expect((await screen.findByLabelText('File contents')).textContent).toBe(skillSource)
    expect(screen.getByRole('button', { name: 'Install in project' })).toBeTruthy()
    expect(screen.queryByRole('button', { name: 'Install globally' })).toBeNull()
  })

  it.each([
    ['a truncated SKILL.md', 'artifacts/demo/SKILL.md', 'a'.repeat(128 * 1024 + 1)],
    ['a SKILL.md above 64 KiB', 'artifacts/demo/SKILL.md', 'a'.repeat(64 * 1024 + 1)],
    ['a SKILL.md outside artifacts', 'files/demo/SKILL.md', skillSource],
  ])('does not offer install for %s', async (_, path, body) => {
    renderPreview(path, new Response(body))

    await screen.findByLabelText('File contents')
    expect(screen.queryByRole('button', { name: /Install/ })).toBeNull()
  })

  it('does not offer install without Web Crypto', async () => {
    vi.stubGlobal('crypto', {})
    renderPreview('artifacts/demo/SKILL.md', new Response(skillSource))

    await screen.findByLabelText('File contents')
    expect(screen.queryByRole('button', { name: /Install/ })).toBeNull()
  })

  it('shows a download failure', async () => {
    const user = userEvent.setup()
    const { onDownload } = renderPreview('files/notes.txt', new Response('hi'))
    onDownload.mockRejectedValueOnce(new Error('Download failed'))

    await user.click(screen.getByRole('button', { name: 'Download file' }))

    expect(await screen.findByText('Download failed')).toBeTruthy()
  })

  it('never offers Edit for SKILL.md artifacts even when editing is enabled', async () => {
    const api = { getFile: vi.fn(async () => new Response(skillSource)) } as unknown as FleetApi
    render(
      <FilePreview
        api={api}
        sessionId="s1"
        path="artifacts/demo/SKILL.md"
        canEdit
        onSaveEdit={async () => {}}
        onDownload={async () => {}}
        onSkillInstalled={() => {}}
      />,
    )
    await screen.findByLabelText('File contents')
    expect(screen.queryByRole('button', { name: 'Edit' })).toBeNull()
  })

  it('fetches full markdown when editing a truncated file and confirms discarding dirty changes', async () => {
    const user = userEvent.setup()
    const full = 'x'.repeat(128 * 1024 + 50)
    const getFile = vi.fn(async () => new Response(full))
    const onSaveEdit = vi.fn(async () => {})
    const api = { getFile } as unknown as FleetApi
    render(
      <FilePreview
        api={api}
        sessionId="s1"
        path="files/large.md"
        canEdit
        onSaveEdit={onSaveEdit}
        onDownload={async () => {}}
        onSkillInstalled={() => {}}
      />,
    )

    expect(await screen.findByText('Showing the first 128 KiB.')).toBeTruthy()
    await user.click(screen.getByRole('button', { name: 'Edit' }))
    expect(await screen.findByTestId('mock-rich-editor')).toBeTruthy()
    expect(screen.getByTestId('mock-rich-editor').textContent).toContain(`md:${full.length}`)
    expect(getFile).toHaveBeenCalledTimes(2)

    await user.click(screen.getByRole('button', { name: 'Mark dirty' }))
    expect(screen.getByText('Unsaved')).toBeTruthy()
    await user.click(screen.getByRole('button', { name: 'Cancel' }))
    expect(await screen.findByText('Discard unsaved changes?')).toBeTruthy()
    await user.click(screen.getByRole('button', { name: 'Keep editing' }))
    expect(screen.getByTestId('mock-rich-editor')).toBeTruthy()

    await user.click(screen.getByRole('button', { name: 'Save' }))
    expect(onSaveEdit).toHaveBeenCalledOnce()
    await waitFor(() => expect(getFile).toHaveBeenCalledTimes(3))
  })

  it('offers Edit for .docx files when editable', async () => {
    const user = userEvent.setup()
    const api = { getFile: vi.fn(async () => new Response('docx')) } as unknown as FleetApi
    render(
      <FilePreview
        api={api}
        sessionId="s1"
        path="artifacts/brief.docx"
        canEdit
        onSaveEdit={async () => {}}
        onDownload={async () => {}}
        onSkillInstalled={() => {}}
      />,
    )

    await screen.findByTestId('docx-preview')
    await user.click(screen.getByRole('button', { name: 'Edit' }))
    expect(await screen.findByTestId('mock-rich-editor')).toBeTruthy()
    expect(screen.getByTestId('mock-rich-editor').textContent).toContain('docx:0')
  })

  it('pins expectedSha256 when entering Edit mode, warns on drift, and handles 409 conflicts', async () => {
    const user = userEvent.setup()
    const onSaveEdit = vi.fn(async () => {
      throw new ApiError(409, 'File was modified on the server')
    })
    const api = { getFile: vi.fn(async () => new Response('# Draft')) } as unknown as FleetApi
    const view = render(
      <FilePreview
        api={api}
        sessionId="s1"
        path="files/note.md"
        canEdit
        expectedSha256="sha-1"
        onSaveEdit={onSaveEdit}
        onDownload={async () => {}}
        onSkillInstalled={() => {}}
      />,
    )

    await screen.findByRole('heading', { name: 'Draft', level: 1 })
    await user.click(screen.getByRole('button', { name: 'Edit' }))
    await screen.findByTestId('mock-rich-editor')

    view.rerender(
      <FilePreview
        api={api}
        sessionId="s1"
        path="files/note.md"
        canEdit
        expectedSha256="sha-2"
        onSaveEdit={onSaveEdit}
        onDownload={async () => {}}
        onSkillInstalled={() => {}}
      />,
    )

    expect(await screen.findByText(/This file changed since you started editing/i)).toBeTruthy()
    await user.click(screen.getByRole('button', { name: 'Save' }))
    expect(onSaveEdit).toHaveBeenCalledWith(expect.any(Blob), 'sha-1')
    expect(await screen.findByText('File was modified on the server')).toBeTruthy()
    expect(screen.getByTestId('mock-rich-editor')).toBeTruthy()
  })

  it('aborts an in-flight truncated markdown fetch on unmount without entering Edit mode', async () => {
    const user = userEvent.setup()
    let secondSignal: AbortSignal | undefined
    const getFile = vi.fn(async (_sid: string, _path: string, signal?: AbortSignal) => {
      if (getFile.mock.calls.length === 1) {
        return new Response('x'.repeat(128 * 1024 + 50))
      }
      secondSignal = signal
      return new Promise<Response>(() => {})
    })
    const onEditingChange = vi.fn()
    const api = { getFile } as unknown as FleetApi
    const { unmount } = render(
      <FilePreview
        api={api}
        sessionId="s1"
        path="files/large.md"
        canEdit
        onEditingChange={onEditingChange}
        onSaveEdit={async () => {}}
        onDownload={async () => {}}
        onSkillInstalled={() => {}}
      />,
    )

    await screen.findByText('Showing the first 128 KiB.')
    await user.click(screen.getByRole('button', { name: 'Edit' }))
    await waitFor(() => expect(getFile).toHaveBeenCalledTimes(2))
    expect(secondSignal?.aborted).toBe(false)

    unmount()
    expect(secondSignal?.aborted).toBe(true)
    expect(onEditingChange).not.toHaveBeenCalled()
  })

  it('wraps header controls and disables Cancel/Close/Download while saving', async () => {
    const user = userEvent.setup()
    let resolveSave!: () => void
    const onSaveEdit = vi.fn(() => new Promise<void>((resolve) => { resolveSave = resolve }))
    const api = { getFile: vi.fn(async () => new Response('# Draft')) } as unknown as FleetApi
    render(
      <FilePreview
        api={api}
        sessionId="s1"
        path="files/note.md"
        canEdit
        onClose={() => {}}
        onSaveEdit={onSaveEdit}
        onDownload={async () => {}}
        onSkillInstalled={() => {}}
      />,
    )

    await screen.findByRole('heading', { name: 'Draft', level: 1 })
    const header = screen.getByRole('region', { name: 'File preview' }).querySelector('header')
    expect(header?.className).toContain('flex-wrap')

    await user.click(screen.getByRole('button', { name: 'Edit' }))
    await user.click(screen.getByRole('button', { name: 'Mark dirty' }))
    await user.click(screen.getByRole('button', { name: 'Save' }))

    expect((screen.getByRole('button', { name: 'Cancel' }) as HTMLButtonElement).disabled).toBe(true)
    expect((screen.getByRole('button', { name: 'Download file' }) as HTMLButtonElement).disabled).toBe(true)
    expect((screen.getByRole('button', { name: 'Close file preview' }) as HTMLButtonElement).disabled).toBe(true)

    resolveSave()
    await waitFor(() => expect(screen.queryByRole('button', { name: 'Save' })).toBeNull())
  })
})
