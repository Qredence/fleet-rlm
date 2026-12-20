// @vitest-environment jsdom
import '@/test/dom'
import { fireEvent, render, screen } from '@testing-library/react'
import { expect, it, vi } from 'vitest'
import type { FleetPart } from '@/lib/messages'
import { MessageParts } from './MessageParts'

const preview = vi.fn()
const message = (parts: FleetPart[]) => <MessageParts parts={parts} live preview={preview} download={() => {}} />

it('turns an artifact link into a preview when the file tree arrives after the text', () => {
  const text: FleetPart = { type: 'text', state: 'streaming', text: 'See [Report](artifacts/report.csv).' }
  const tree: FleetPart = { type: 'data-file-tree', data: { files: [{ path: 'artifacts/report.csv', kind: 'artifact', size_bytes: 12 }] } }
  const view = render(message([text]))
  expect(screen.queryByRole('button', { name: 'Report' })).toBeNull()
  view.rerender(message([text, tree]))
  fireEvent.click(screen.getByRole('button', { name: 'Report' }))
  expect(preview).toHaveBeenCalledWith('artifacts/report.csv')
})
