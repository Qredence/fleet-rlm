// @vitest-environment jsdom
import '@/test/dom'
import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { describe, expect, it, vi } from 'vitest'
import { TooltipProvider } from '@/components/ui/tooltip'
import type { OptimizationJobDetail } from '@/lib/api'
import { optimizationJob } from '@/test/optimization-job'
import { RunInspectorPanel } from './RunInspectorPanel'

Element.prototype.getAnimations ??= () => []

const CONFIRM = 'I understand and confirm promoting a non-qualifying candidate'
const PIN = 'Pin decision model to typesafe:jev-1.14.0'

function renderPanel(changes: Partial<OptimizationJobDetail> = {}, onPromote = vi.fn(async () => {})) {
  render(
    <TooltipProvider>
      <RunInspectorPanel job={optimizationJob(changes)} loading={false} activePromotionJobId={null}
        onPromote={onPromote} onRerun={() => {}} />
    </TooltipProvider>,
  )
  return { user: userEvent.setup(), onPromote }
}

async function openDialog(...args: Parameters<typeof renderPanel>) {
  const { user, onPromote } = renderPanel(...args)
  await user.click(screen.getByTestId('promote-run-button'))
  return { user, onPromote, dialog: within(await screen.findByRole('alertdialog')) }
}

const closed = () => waitFor(() => expect(screen.queryByRole('alertdialog')).toBeNull())

describe('Promoting from the run inspector', () => {
  it('says why a run cannot be promoted instead of opening the dialog', async () => {
    const reason = 'Candidate lacks an incumbent snapshot. Start a new optimization job.'
    const { user } = renderPanel({ target: 'rlm', promotion_blocked_reason: reason })
    screen.getByText(reason)
    const promote = screen.getByTestId<HTMLButtonElement>('promote-run-button')
    expect(promote.disabled).toBe(true)
    await user.click(promote)
    expect(screen.queryByRole('alertdialog')).toBeNull()
  })

  it('promotes a qualifying candidate without asking for confirmation, then closes', async () => {
    const { user, onPromote, dialog } = await openDialog()
    expect(dialog.queryByRole('switch', { name: CONFIRM })).toBeNull()
    await user.click(dialog.getByRole('button', { name: 'Promote live' }))
    expect(onPromote).toHaveBeenCalledExactlyOnceWith('job-1', {
      confirm_non_qualifying: false, pin_decision_model: true,
    })
    await closed()
  })

  it.each([
    ['an ineligible candidate', { report_json: { eligible: false } }],
    ['a legacy run without an eligibility verdict', { report_json: {} }],
    ['an unsaved candidate', { saved: false }],
  ])('requires explicit confirmation for %s', async (_, changes) => {
    const { user, onPromote, dialog } = await openDialog(changes)
    const promote = dialog.getByRole<HTMLButtonElement>('button', { name: 'Promote live' })
    expect(promote.disabled).toBe(true)
    await user.click(dialog.getByRole('switch', { name: CONFIRM }))
    await user.click(promote)
    expect(onPromote).toHaveBeenCalledExactlyOnceWith('job-1', {
      confirm_non_qualifying: true, pin_decision_model: true,
    })
  })

  it('always pins the Skill Selector decision model', async () => {
    const { user, onPromote, dialog } = await openDialog({ target: 'skills' })
    expect(dialog.queryByRole('switch')).toBeNull()
    dialog.getByText(/Skill Selector requires its evaluated decision model/)
    await user.click(dialog.getByRole('button', { name: 'Promote live' }))
    expect(onPromote).toHaveBeenCalledWith('job-1', expect.objectContaining({ pin_decision_model: true }))
  })

  it('lets Memory Gate promote without pinning its decision model', async () => {
    const { user, onPromote, dialog } = await openDialog()
    await user.click(dialog.getByRole('switch', { name: PIN }))
    await user.click(dialog.getByRole('button', { name: 'Promote live' }))
    expect(onPromote).toHaveBeenCalledWith('job-1', expect.objectContaining({ pin_decision_model: false }))
  })

  it('stays open while the request runs', async () => {
    let finish = () => {}
    const { user, dialog } = await openDialog({}, vi.fn(() => new Promise<void>(resolve => { finish = resolve })))
    await user.click(dialog.getByRole('button', { name: 'Promote live' }))
    expect(dialog.getByRole<HTMLButtonElement>('button', { name: 'Promoting…' }).disabled).toBe(true)
    expect(dialog.getByRole<HTMLButtonElement>('button', { name: 'Cancel' }).disabled).toBe(true)
    await user.keyboard('{Escape}')
    dialog.getByRole('button', { name: 'Promoting…' })
    finish()
    await closed()
  })

  it('shows a failure inside the dialog and starts fresh when reopened', async () => {
    const { user, dialog } = await openDialog(
      { report_json: { eligible: false } },
      vi.fn(async () => { throw new Error('Artifact validation failed') }),
    )
    await user.click(dialog.getByRole('switch', { name: CONFIRM }))
    await user.click(dialog.getByRole('switch', { name: PIN }))
    await user.click(dialog.getByRole('button', { name: 'Promote live' }))
    await dialog.findByText('Artifact validation failed')
    expect(dialog.getByRole<HTMLButtonElement>('button', { name: 'Promote live' }).disabled).toBe(false)

    await user.click(dialog.getByRole('button', { name: 'Cancel' }))
    await closed()
    await user.click(screen.getByTestId('promote-run-button'))
    const reopened = within(await screen.findByRole('alertdialog'))
    expect(reopened.queryByText('Artifact validation failed')).toBeNull()
    expect(reopened.getByRole('switch', { name: CONFIRM }).getAttribute('aria-checked')).toBe('false')
    expect(reopened.getByRole('switch', { name: PIN }).getAttribute('aria-checked')).toBe('true')
  })
})
