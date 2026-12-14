// @vitest-environment jsdom
import '@/test/dom'
import { fireEvent, render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { useState } from 'react'
import { expect, it, vi } from 'vitest'
import type { Skill } from '@/lib/api'
import { ChatComposer } from './ChatComposer'

const skills: Skill[] = [
  { name: 'pdf-reader', description: 'Read PDF files' },
  { name: 'pdf-writer', description: 'Write PDF files' },
]

function Harness({ onSubmit }: { onSubmit: (value: string) => Promise<void> }) {
  const [value, setValue] = useState('')
  const [pinned, setPinned] = useState<string[]>([])
  return (
    <>
      <ChatComposer
        skills={skills} pinned={pinned} setPinned={setPinned} value={value} onValueChange={setValue}
        onSubmit={onSubmit} onStop={() => {}} loading={false} attachments={null}
        submitDisabled={false} modelSelector={null}
      />
      <output aria-label="Pinned skills">{pinned.join(',')}</output>
    </>
  )
}

function setup() {
  const user = userEvent.setup()
  const onSubmit = vi.fn(async (_value: string) => {})
  render(<Harness onSubmit={onSubmit} />)
  const textarea = screen.getByRole<HTMLTextAreaElement>('textbox', { name: 'Message Fleet' })
  return { user, onSubmit, textarea }
}

const pinnedSkills = () => screen.getByLabelText('Pinned skills').textContent

// Simulates an IME commit: the text arrives while composing, then the composition ends.
function compose(textarea: HTMLTextAreaElement, value: string) {
  fireEvent.compositionStart(textarea)
  fireEvent.input(textarea, { target: { value }, isComposing: true })
  fireEvent.keyDown(textarea, { key: 'Enter', isComposing: true })
  fireEvent.compositionEnd(textarea)
}

it('does not send the prompt on Enter while an IME composition is active', async () => {
  const { user, onSubmit, textarea } = setup()

  textarea.focus()
  compose(textarea, '東京について')

  expect(onSubmit).not.toHaveBeenCalled()
  expect(textarea.value).toBe('東京について')

  await user.keyboard('{Enter}')
  expect(onSubmit).toHaveBeenCalledExactlyOnceWith('東京について')
})

it('does not confirm a skill mention on Enter while an IME composition is active', async () => {
  const { user, onSubmit, textarea } = setup()

  await user.type(textarea, '@pdf')
  await screen.findByRole('listbox', { name: 'Skills' })
  fireEvent.keyDown(textarea, { key: 'Enter', isComposing: true })

  expect(textarea.value).toBe('@pdf')
  expect(pinnedSkills()).toBe('')
  expect(screen.getByRole('listbox', { name: 'Skills' })).toBeTruthy()
  expect(onSubmit).not.toHaveBeenCalled()

  await user.keyboard('{ArrowDown}{Enter}')
  expect(textarea.value).toBe('@pdf-writer ')
  expect(pinnedSkills()).toBe('pdf-writer')
  expect(onSubmit).not.toHaveBeenCalled()

  await user.keyboard('{Enter}')
  expect(onSubmit).toHaveBeenCalledExactlyOnceWith('@pdf-writer')
})

it('opens the skill picker only after an IME composition ends', async () => {
  const { user, onSubmit, textarea } = setup()

  textarea.focus()
  fireEvent.compositionStart(textarea)
  fireEvent.input(textarea, { target: { value: '@pdf' }, isComposing: true })
  expect(screen.queryByRole('listbox')).toBeNull()

  fireEvent.keyDown(textarea, { key: 'Enter', isComposing: true })
  fireEvent.compositionEnd(textarea)
  const options = await screen.findAllByRole('option')
  expect(options.map((option) => option.getAttribute('aria-label'))).toEqual(['Pdf reader', 'Pdf writer'])
  expect(pinnedSkills()).toBe('')

  await user.keyboard('{Enter}')
  expect(textarea.value).toBe('@pdf-reader ')
  expect(pinnedSkills()).toBe('pdf-reader')

  await user.type(textarea, 'summarize{Enter}')
  expect(onSubmit).toHaveBeenCalledExactlyOnceWith('@pdf-reader summarize')
})
