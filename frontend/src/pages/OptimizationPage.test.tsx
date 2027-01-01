// @vitest-environment jsdom
import '@/test/dom'
import { act, render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter } from 'react-router'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { SidebarProvider } from '@/components/ui/sidebar'
import type { FleetApi, OptimizationOverview, OptimizationReport, OptimizationRun } from '@/lib/api'
import { OptimizationPage } from './OptimizationPage'

Element.prototype.getAnimations ??= () => []
afterEach(() => vi.useRealTimers())

const models = { agent: 'openai/chat', skills: 'typesafe:jev-1.14.0', memory: 'typesafe:jev-1.14.0' }
const run = (id: string, changes: Partial<OptimizationRun> = {}): OptimizationRun => ({
  id, program: 'agent', kind: 'evaluate', dataset: 'Built-in cases',
  settings: { model: models.agent, version: null }, status: 'completed', progress: {},
  scores: { cases: 11, before: 85.27 }, active: false, error: null,
  created_at: '2026-12-24T09:40:00Z', finished_at: '2026-12-24T09:50:00Z', ...changes,
})
const better = run('better', { kind: 'optimize', scores: { cases: 3, before: 60, after: 80 } })
const report: OptimizationReport = {
  ...better, mlflow_url: 'http://127.0.0.1:5001/#/run',
  cases: [
    { id: 'same', task: 'Stays right', before: 100, after: 100, feedback: 'Fine.' },
    { id: 'worse', task: 'Got worse', before: 100, after: 40, feedback: 'Wrong total.' },
    { id: 'better', task: 'Got better', before: 0, after: 100, feedback: 'Right.' },
  ],
  changes: [{ name: 'instructions', before: 'Old words', after: 'New words' }],
}

function renderPage(overview: Partial<OptimizationOverview> = {}, path = '/optimization', overrides: Partial<FleetApi> = {}) {
  const api = {
    getOptimizations: vi.fn(async () => ({ models, ignored: [], datasets: [], runs: [], ...overview })),
    getOptimization: vi.fn(async () => report),
    startOptimization: vi.fn(async () => 'new'),
    cancelOptimization: vi.fn(async () => {}),
    chooseVersion: vi.fn(async () => {}),
    uploadDataset: vi.fn(async (program: string, file: File) => ({ id: 'd2', program, name: file.name })),
    deleteDataset: vi.fn(async () => {}),
    ...overrides,
  }
  render(
    <MemoryRouter initialEntries={[path]}>
      <SidebarProvider><OptimizationPage api={api as unknown as FleetApi} /></SidebarProvider>
    </MemoryRouter>,
  )
  return { api, user: userEvent.setup() }
}

describe('OptimizationPage', () => {
  it('starts an evaluation or an optimization with the chosen budget', async () => {
    const { api, user } = renderPage()
    await user.click(await screen.findByRole('button', { name: 'Evaluate' }))
    expect(api.startOptimization).toHaveBeenLastCalledWith({
      program: 'agent', kind: 'evaluate', budget: 'light', dataset_id: null, model: null,
    })
    await user.click(screen.getByRole('button', { name: 'Quick' }))
    await user.click(screen.getByRole('button', { name: 'Optimize' }))
    expect(api.startOptimization).toHaveBeenLastCalledWith(expect.objectContaining({ kind: 'optimize', budget: 'quick' }))
    expect(api.getOptimizations).toHaveBeenCalledTimes(3)
  })

  it('shows the score of the version in use, on the model chats use', async () => {
    renderPage({ runs: [
      run('other-model', { settings: { model: 'openai/other', version: null }, scores: { cases: 11, before: 10 } }),
      run('default', { scores: { cases: 11, before: 85.27 } }),
    ] })
    expect(await screen.findByText('Held-out score 85.3 (11 cases, Built-in cases)')).toBeTruthy()
    expect(screen.getByText('default')).toBeTruthy()
  })

  it('puts a version in use and goes back to the default', async () => {
    const { api, user } = renderPage({ runs: [better, run('active', { ...better, id: 'active', active: true })] })
    expect(await screen.findByText('Held-out score 80 (3 cases, Built-in cases)')).toBeTruthy()
    await user.click(screen.getByRole('button', { name: 'Use this version' }))
    expect(api.chooseVersion).toHaveBeenLastCalledWith('agent', 'better')
    await user.click(screen.getByRole('button', { name: 'Back to default' }))
    expect(api.chooseVersion).toHaveBeenLastCalledWith('agent', null)
  })

  it('opens a run and lists the cases that changed first', async () => {
    const { user } = renderPage({ runs: [better] })
    await user.click(await screen.findByRole('link', { name: /^Optimize,/ }))
    expect(await screen.findByText('1 better, 1 worse, 1 same.')).toBeTruthy()
    const rows = within(screen.getByRole('table', { name: 'Held-out cases' })).getAllByRole('row').slice(1)
    expect(rows.map((row) => row.textContent)).toEqual([
      expect.stringContaining('Got worse'), expect.stringContaining('Got better'), expect.stringContaining('Stays right'),
    ])
    expect(screen.getByText('New words')).toBeTruthy()
    expect(screen.getByRole('link', { name: 'Open in MLflow' }).getAttribute('href')).toBe(report.mlflow_url)
  })

  it('follows a running run, lets you cancel it, and allows no second one', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    const running = run('live', { status: 'running', scores: {}, progress: { stage: 'Scoring', cases: 4, total: 11 } })
    const getOptimizations = vi.fn<FleetApi['getOptimizations']>()
      .mockResolvedValueOnce({ models, ignored: [], datasets: [], runs: [running] })
      .mockResolvedValue({ models, ignored: [], datasets: [], runs: [run('live')] })
    const { api } = renderPage({}, '/optimization', { getOptimizations })
    expect(await screen.findByText('Scoring: 4 of 11 cases')).toBeTruthy()
    expect((screen.getByRole('button', { name: 'Evaluate' }) as HTMLButtonElement).disabled).toBe(true)
    await act(() => vi.advanceTimersByTimeAsync(3000))
    expect(screen.queryByText('Scoring: 4 of 11 cases')).toBeNull()
    await act(() => vi.advanceTimersByTimeAsync(9000))
    expect(getOptimizations).toHaveBeenCalledTimes(2)
    expect(api.cancelOptimization).not.toHaveBeenCalled()
  })

  it('cancels the running run from any tab', async () => {
    const running = run('live', { program: 'memory', status: 'running', scores: {} })
    const { api, user } = renderPage({ runs: [running] })
    expect(await screen.findByText('Memory gate: Starting…')).toBeTruthy()
    await user.click(screen.getByRole('button', { name: 'Cancel run' }))
    expect(api.cancelOptimization).toHaveBeenCalledWith('live')
  })

  it('uploads a dataset for the open tab and shows why one is refused', async () => {
    const uploadDataset = vi.fn(async () => { throw new Error('Row:2: task is missing') })
    const { user } = renderPage({}, '/optimization?program=skills', { uploadDataset })
    await screen.findByRole('button', { name: 'Upload' })
    const file = new File(['{}'], 'mine.jsonl')
    await user.upload(document.querySelector<HTMLInputElement>('input[type=file]')!, file)
    expect(uploadDataset).toHaveBeenCalledWith('skills', file)
    expect(await screen.findByText('Row:2: task is missing')).toBeTruthy()
  })

  it('says when chats leave a gate version out', async () => {
    renderPage({
      ignored: ['memory'],
      ignored_reasons: { memory: 'invalid_calibration' },
      runs: [run('stale', { program: 'memory', active: true, settings: { model: 'other-provider', version: null } })],
    }, '/optimization?program=memory')
    expect(await screen.findByText(
      'Chats skip this version because its calibration is outdated or invalid. Run Optimize and select the new version.',
    )).toBeTruthy()
    expect(screen.getByText('typesafe:jev-1.14.0')).toBeTruthy()
    expect(screen.queryByRole('group', { name: 'Budget' })).toBeNull()
  })

  it('offers switching models when an ignored gate version was tuned for another model', async () => {
    renderPage({
      ignored: ['memory'],
      ignored_reasons: { memory: 'model_mismatch' },
      runs: [run('mismatch', { program: 'memory', active: true, settings: { model: 'typesafe:jev-1.13.0', version: null } })],
    }, '/optimization?program=memory')
    expect(await screen.findByText(
      'Chats skip this version because it was tuned for another decision model. Switch back to that model in Settings or run Optimize again.',
    )).toBeTruthy()
  })

  it('offers a retry when the page cannot load', async () => {
    const getOptimizations = vi.fn<FleetApi['getOptimizations']>()
      .mockRejectedValueOnce(new Error('Database unavailable'))
      .mockResolvedValue({ models, ignored: [], datasets: [], runs: [] })
    const { user } = renderPage({}, '/optimization', { getOptimizations })
    await user.click(await screen.findByRole('button', { name: 'Retry' }))
    expect(await screen.findByText('No runs yet')).toBeTruthy()
  })

  it('selects an environment model for agent optimization and disables the selector while running', async () => {
    const listModels = vi.fn(async () => ({
      workspace_default: 'openai/chat',
      models: [
        {
          id: 'openai/chat',
          label: 'chat',
          provider: 'Environment',
          dialect: 'openai' as const,
          role: 'chat' as const,
        },
        {
          id: 'openai/gpt-5-nano',
          label: 'GPT-5-nano',
          provider: 'Environment',
          dialect: 'openai' as const,
          role: 'chat' as const,
        },
      ],
    }))
    const { api, user } = renderPage({}, '/optimization', { listModels })
    await user.click(await screen.findByRole('combobox', { name: 'Model: Workspace default' }))
    await user.click(await screen.findByText('GPT-5-nano'))
    await user.click(screen.getByRole('button', { name: 'Evaluate' }))
    expect(api.startOptimization).toHaveBeenLastCalledWith({
      program: 'agent',
      kind: 'evaluate',
      budget: 'light',
      dataset_id: null,
      model: 'openai/gpt-5-nano',
    })
  })
})
