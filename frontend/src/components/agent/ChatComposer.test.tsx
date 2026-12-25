// @vitest-environment jsdom
import '@/test/dom'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { useState, type ComponentProps } from 'react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import type { FleetApi, ProjectFile, Session, Skill } from '@/lib/api'
import { ChatComposer } from './ChatComposer'

const effects = vi.hoisted(() => ({ beam: vi.fn(), sweep: vi.fn() }))
vi.mock('./ComposerBeam', () => ({ default: ({ active }: { active: boolean }) => { effects.beam(active); return null } }))
vi.mock('./ComposerSweep', () => ({ default: () => { effects.sweep(); return null } }))

const skills: Skill[] = [
  { name: 'pdf-reader', description: 'Read PDF files' },
  { name: 'pdf-writer', description: 'Write PDF files' },
  { name: 'web_search', description: 'Search the web' },
]
const files = ['sources/data.csv', 'notes.md'].map((path) => ({ id: path, path, revision: 2 }) as ProjectFile)

type Props = Partial<ComponentProps<typeof ChatComposer>>

function Harness(props: Props) {
  const [value, setValue] = useState('')
  return <ChatComposer skills={skills} value={value} onValueChange={setValue} onSubmit={async () => {}} {...props} />
}

function setup(props: Props = {}) {
  const user = userEvent.setup()
  const onSubmit = vi.fn(async (_value: string) => {})
  const view = render(<Harness onSubmit={onSubmit} {...props} />)
  const textarea = screen.getByRole<HTMLTextAreaElement>('textbox', { name: 'Message Fleet' })
  return { user, onSubmit, textarea, rerender: (next: Props) => view.rerender(<Harness onSubmit={onSubmit} {...next} />) }
}

const rows = () => screen.queryAllByRole('option').map((option) => option.firstElementChild?.nextElementSibling?.textContent)

function activeRow() {
  const id = screen.getByRole('textbox', { name: 'Message Fleet' }).getAttribute('aria-activedescendant')
  return id && document.getElementById(id)?.querySelector('span')?.textContent
}

afterEach(() => vi.clearAllMocks())

describe('the / menu', () => {
  it('filters Skills and moves with the arrow keys', async () => {
    const { user, textarea } = setup()

    await user.type(textarea, 'Use /pdf')
    expect(await screen.findByRole('listbox', { name: 'Skills' })).toBeTruthy()
    expect(rows()).toEqual(['/pdf-reader', '/pdf-writer'])
    expect(activeRow()).toBe('/pdf-reader')

    await user.keyboard('{ArrowDown}')
    expect(activeRow()).toBe('/pdf-writer')
    await user.keyboard('{ArrowDown}')
    expect(activeRow()).toBe('/pdf-reader')
    await user.keyboard('{ArrowUp}')
    expect(activeRow()).toBe('/pdf-writer')
  })

  it.each(['{Enter}', '{Tab}'])('completes the active Skill on %s without sending', async (key) => {
    const { user, onSubmit, textarea } = setup()

    await user.type(textarea, 'Use /pdf')
    await user.keyboard(`{ArrowDown}${key}`)

    expect(textarea.value).toBe('Use /pdf-writer ')
    expect(textarea.selectionStart).toBe(textarea.value.length)
    expect(document.activeElement).toBe(textarea)
    expect(screen.queryByRole('listbox')).toBeNull()
    expect(onSubmit).not.toHaveBeenCalled()
  })

  it('completes a Skill on click', async () => {
    const { user, textarea } = setup()

    await user.type(textarea, '/web')
    await user.click(await screen.findByRole('option', { name: /web_search/ }))
    expect(textarea.value).toBe('/web_search ')
  })

  it('closes on Escape, and Enter then sends', async () => {
    const { user, onSubmit, textarea } = setup()

    await user.type(textarea, 'Hi /pdf')
    await user.keyboard('{Escape}')
    expect(screen.queryByRole('listbox')).toBeNull()

    await user.keyboard('{Enter}')
    expect(onSubmit).toHaveBeenCalledWith('Hi /pdf')
  })

  it('stays closed when the Escape key also reports a caret move', async () => {
    const { user, textarea } = setup()

    await user.type(textarea, '/pdf')
    textarea.setSelectionRange(2, 2)
    fireEvent.keyDown(textarea, { key: 'Escape' })
    expect(screen.queryByRole('listbox')).toBeNull()
  })

  it('says when nothing matches, and Enter still sends', async () => {
    const { user, onSubmit, textarea } = setup()

    await user.type(textarea, '/zzz')
    expect((await screen.findByText('No matches for “zzz”.')).getAttribute('role')).toBe('status')
    await user.keyboard('{Enter}')
    expect(onSubmit).toHaveBeenCalledWith('/zzz')
  })
})

describe('the @ menu', () => {
  it('adds a project file and takes its word out of the text', async () => {
    const onPickFile = vi.fn()
    const { user, textarea } = setup({ projectFiles: files, projectUpload: true, onPickFile, onUpload: vi.fn() })

    await user.type(textarea, 'Total @')
    expect(await screen.findByRole('listbox', { name: 'Files' })).toBeTruthy()
    expect(rows()).toEqual(['Files and attachments', 'sources/data.csv', 'notes.md'])

    await user.keyboard('data{Enter}')
    expect(onPickFile).toHaveBeenCalledExactlyOnceWith(files[0])
    expect(textarea.value).toBe('Total ')
  })

  it('opens from the plus button with focus in the text, and opens the file picker', async () => {
    const { user, textarea } = setup({ onUpload: vi.fn() })
    const open = vi.spyOn(screen.getByLabelText<HTMLInputElement>('Attach workspace files'), 'click')

    await user.click(screen.getByRole('button', { name: 'Add to chat' }))
    expect(await screen.findByRole('listbox', { name: 'Files' })).toBeTruthy()
    expect(document.activeElement).toBe(textarea)

    await user.click(screen.getByRole('button', { name: 'Add to chat' }))
    expect(screen.queryByRole('listbox')).toBeNull()

    await user.click(screen.getByRole('button', { name: 'Add to chat' }))
    await user.keyboard('{Enter}')
    expect(open).toHaveBeenCalledOnce()
    expect(screen.queryByRole('listbox')).toBeNull()
  })

  it('lists recent threads before a search, finds any of them and picks one', async () => {
    const onPickThread = vi.fn()
    const projectThreads = ['Budget', 'Forecast', 'Hiring', 'Pricing', 'Roadmap', 'Churn audit'].map((title) => (
      { id: title, title, updated_at: '2026-12-01T00:00:00Z' }) as Session)
    const { user, textarea } = setup({ projectThreads, onPickThread, projectFiles: files })

    await user.type(textarea, 'See @')
    expect(await screen.findByRole('listbox', { name: 'Files and threads' })).toBeTruthy()
    expect(rows()).toEqual(['Files and attachments', 'Budget', 'Forecast', 'Hiring', 'Pricing', 'Roadmap', 'sources/data.csv', 'notes.md'])

    await user.keyboard('audit')
    expect(rows()).toEqual(['Churn audit'])
    await user.keyboard('{Enter}')
    expect(onPickThread).toHaveBeenCalledExactlyOnceWith(projectThreads[5])
    expect(textarea.value).toBe('See ')
  })

  it('offers no upload while uploads are not accepted', async () => {
    const { user, textarea } = setup()
    const open = vi.spyOn(screen.getByLabelText<HTMLInputElement>('Attach workspace files'), 'click')

    await user.type(textarea, '@')
    const row = await screen.findByRole('option', { name: /Files and attachments/ })
    expect(row.getAttribute('aria-disabled')).toBe('true')
    await user.click(row)
    expect(open).not.toHaveBeenCalled()
  })
})

describe('sending', () => {
  it('sends trimmed text on Enter and keeps Shift+Enter as a new line', async () => {
    const { user, onSubmit, textarea } = setup()

    await user.type(textarea, '  hello{Shift>}{Enter}{/Shift}')
    expect(onSubmit).not.toHaveBeenCalled()
    await user.keyboard('{Enter}')
    expect(onSubmit).toHaveBeenCalledWith('hello')
  })

  it('stops a turn from the same button', async () => {
    const onStop = vi.fn()
    const { user, onSubmit } = setup({ loading: true, onStop })

    await user.click(screen.getByRole('button', { name: 'Stop' }))
    expect(onStop).toHaveBeenCalledOnce()
    expect(onSubmit).not.toHaveBeenCalled()
  })

  it('passes picked files to the upload handler', async () => {
    const onUpload = vi.fn()
    const { user } = setup({ onUpload })
    const file = new File(['a,b'], 'data.csv', { type: 'text/csv' })

    await user.upload(screen.getByLabelText<HTMLInputElement>('Attach workspace files'), file)
    expect(onUpload).toHaveBeenCalledWith([file])
  })
})

// The text arrives while composing, then the composition ends.
describe('Chinese and Japanese input', () => {
  it('does not send on the Enter that ends a composition', async () => {
    const { user, onSubmit, textarea } = setup()

    textarea.focus()
    fireEvent.compositionStart(textarea)
    fireEvent.input(textarea, { target: { value: '東京について' }, isComposing: true })
    fireEvent.keyDown(textarea, { key: 'Enter', isComposing: true })
    fireEvent.compositionEnd(textarea)
    // Safari ends the composition first and reports the key as 229.
    fireEvent.keyDown(textarea, { key: 'Enter', keyCode: 229 })
    expect(onSubmit).not.toHaveBeenCalled()

    await user.keyboard('{Enter}')
    expect(onSubmit).toHaveBeenCalledExactlyOnceWith('東京について')
  })

  it('does not pick a row on the Enter that ends a composition', async () => {
    const { user, onSubmit, textarea } = setup()

    await user.type(textarea, '/pdf')
    fireEvent.keyDown(textarea, { key: 'Enter', isComposing: true })
    expect(textarea.value).toBe('/pdf')
    expect(screen.getByRole('listbox', { name: 'Skills' })).toBeTruthy()
    expect(onSubmit).not.toHaveBeenCalled()
  })

  it('opens a menu only after the composition ends', async () => {
    const { textarea } = setup()

    textarea.focus()
    fireEvent.compositionStart(textarea)
    fireEvent.input(textarea, { target: { value: '/pdf' }, isComposing: true })
    expect(screen.queryByRole('listbox')).toBeNull()

    fireEvent.compositionEnd(textarea)
    expect(await screen.findByRole('listbox', { name: 'Skills' })).toBeTruthy()
    expect(rows()).toEqual(['/pdf-reader', '/pdf-writer'])
  })
})

describe('effects', () => {
  const pick = async (user: ReturnType<typeof userEvent.setup>, name: RegExp) => {
    await user.click(screen.getByRole('combobox', { name: /^Model:/ }))
    await user.click(await screen.findByRole('option', { name }))
  }
  const save = vi.fn(async () => {})
  const model = {
    api: {
      listModels: async () => ({
        workspace_default: 'openai/gpt-5',
        models: ['gpt-6.2-sol', 'gpt-6.2-sol-mini'].map((name) => (
          { id: `provider/p/${name}`, label: name, provider: 'CommandCode', dialect: 'openai_compatible' as const }
        )),
      }),
    } as unknown as FleetApi,
    override: null, disabled: false, settings: { info: undefined, unavailable: false, saving: false, save },
  }

  it('runs the beam only while Fleet works', async () => {
    const { rerender } = setup()
    expect(effects.beam).not.toHaveBeenCalled()

    rerender({ loading: true })
    await waitFor(() => expect(effects.beam).toHaveBeenLastCalledWith(true))
    rerender({ loading: false })
    await waitFor(() => expect(effects.beam).toHaveBeenLastCalledWith(false))
  })

  it('plays the sweep when the featured model is picked, and for no other', async () => {
    const { user } = setup({ model })

    await pick(user, /^gpt-6\.2-sol-mini/)
    expect(save).toHaveBeenLastCalledWith({ model_override: 'provider/p/gpt-6.2-sol-mini' })
    expect(effects.sweep).not.toHaveBeenCalled()

    await pick(user, /^gpt-6\.2-solCommand|^gpt-6\.2-sol Command/)
    expect(save).toHaveBeenLastCalledWith({ model_override: 'provider/p/gpt-6.2-sol' })
    await waitFor(() => expect(effects.sweep).toHaveBeenCalled())
  })

  it('shows neither with reduced motion', async () => {
    const matchMedia = window.matchMedia
    vi.spyOn(window, 'matchMedia').mockImplementation((query) => (
      { ...matchMedia(query), matches: query.includes('prefers-reduced-motion'), addEventListener: () => {}, removeEventListener: () => {} } as MediaQueryList
    ))
    const { user } = setup({ model, loading: true })

    await pick(user, /^gpt-6\.2-solCommand|^gpt-6\.2-sol Command/)
    await waitFor(() => expect(save).toHaveBeenCalled())
    expect(effects.beam).not.toHaveBeenCalled()
    expect(effects.sweep).not.toHaveBeenCalled()
    vi.mocked(window.matchMedia).mockRestore()
  })
})
