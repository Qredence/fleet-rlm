// @vitest-environment jsdom
import '@/test/dom'
import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { expect, it } from 'vitest'
import type { FleetPart, RunActivity } from '@/lib/messages'
import { MessageParts } from './MessageParts'

const message = (parts: FleetPart[], live = false) => <MessageParts parts={parts} live={live} preview={() => {}} download={() => {}} />
const activity = (data: Pick<RunActivity, 'id' | 'kind'> & Partial<RunActivity>): FleetPart =>
  ({ type: 'data-run-activity', data: { parent_id: null, status: 'completed', elapsed_ms: 1000, ...data } })
const search: FleetPart = { type: 'data-web-call', id: 'web', data: {
  id: 'web', tool: 'web_search', target: 'dock times', outcome: 'results', used: 1, limit: 8, requested: true, elapsed_ms: 20,
} }
const buttons = () => screen.getAllByRole('button').map((button) => button.textContent)

it('shows each step as one row, with its model call and what it called inside', async () => {
  const user = userEvent.setup()
  render(message([
    activity({ id: '1', kind: 'worker' }),
    activity({ id: '2', kind: 'predict' }),
    activity({ id: '3', kind: 'model', parent_id: '2', role: 'primary', model: 'gateway/m', input_tokens: 1200, output_tokens: 34 }),
    { type: 'tool-python_exec', toolCallId: 'a', state: 'output-available', input: '# Check both schedules\nfound = web_search("dock times")', output: 'Two docks' },
    search,
    activity({ id: '4', kind: 'predict' }),
    { type: 'tool-python_exec', toolCallId: 'b', state: 'output-error', input: 'print(iteration)', errorText: JSON.stringify({
      name: 'NameError', message: "name 'iteration' is not defined",
      traceback: 'Traceback (most recent call last):\n  File "<workspace>", line 1\nNameError: name \'iteration\' is not defined\n',
    }) },
    activity({ id: '5', kind: 'predict' }),
    { type: 'tool-python_exec', toolCallId: 'c', state: 'output-available', input: '# Submit the answer\nSUBMIT("Two docks")', output: { answer: 'Two docks' } },
    { type: 'data-python-submission', data: { tool_call_id: 'c' } },
    activity({ id: '6', kind: 'publish', artifacts: 1, evidence: { artifacts: ['artifacts/docks.csv'] } }),
  ]))

  await user.click(screen.getByRole('button', { name: /^Activity · 3 steps/ }))
  expect(screen.getByText('Python worker ready')).toBeTruthy()
  expect(buttons().slice(1)).toEqual([
    'Check both schedules',
    "Python step 2 · NameError: name 'iteration' is not defined",
    'Submit the answer',
    'Published 1 artifact1.0 s',
  ])

  await user.click(screen.getByRole('button', { name: 'Check both schedules' }))
  expect(screen.getByText('Called primary model · gateway/m · 1,200 tokens in, 34 out')).toBeTruthy()
  expect(screen.getByText('Web search · dock times · Results found')).toBeTruthy()
  expect(screen.getByText('Two docks')).toBeTruthy()

  await user.click(screen.getByRole('button', { name: /^Python step 2/ }))
  expect(screen.getByLabelText('Error traceback').textContent).toMatch(/^Traceback[^]*NameError: name 'iteration' is not defined$/)
})

it('keeps a model step without Python as its own row', async () => {
  const user = userEvent.setup()
  render(message([
    { type: 'tool-python_exec', toolCallId: 'a', state: 'output-available', input: 'print(1)', output: '1' },
    search,
    activity({ id: '1', kind: 'predict' }),
    activity({ id: '2', kind: 'model', parent_id: '1', role: 'primary' }),
  ]))
  await user.click(screen.getByRole('button', { name: /^Activity/ }))
  expect(buttons().slice(1)).toEqual(['Python step 1', 'Model step1.0 s'])
})

it('opens a running step once it calls something', () => {
  const step: FleetPart = { type: 'tool-python_exec', toolCallId: 'a', state: 'input-available', input: '# Look up the docks\nweb_search("dock times")' }
  const view = render(message([activity({ id: '1', kind: 'predict', status: 'running' })], true))
  expect(screen.getByText('Thinking')).toBeTruthy()

  view.rerender(message([activity({ id: '1', kind: 'predict' }), step], true))
  expect(screen.getByRole('button', { name: 'Look up the docks' }).getAttribute('aria-expanded')).toBe('false')

  view.rerender(message([activity({ id: '1', kind: 'predict' }), step, search], true))
  expect(screen.getByRole('button', { name: 'Look up the docks' }).getAttribute('aria-expanded')).toBe('true')
  expect(screen.getByText('Web search · dock times · Results found')).toBeTruthy()
})
