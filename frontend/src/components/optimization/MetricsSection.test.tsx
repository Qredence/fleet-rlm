import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, it, vi } from 'vitest'
import type { FleetApi, OptimizationJobDetail } from '@/lib/api'
import { loadLatestMetricsJobs } from './metrics-catalog'
import { MetricsGuide } from './MetricsSection'

function job(overrides: Partial<OptimizationJobDetail>): OptimizationJobDetail {
  return {
    id: 'job-skills',
    target: 'skills',
    program_kind: null,
    status: 'completed',
    stage: 'completed',
    dataset_source: 'custom',
    dataset_name: 'skill_routing_implicit.jsonl',
    dataset_id: 'ds-skills',
    config_json: {},
    progress_json: {},
    saved: false,
    baseline_score: 0.9667,
    optimized_score: 0.9667,
    train_size: 26,
    val_size: 0,
    holdout_size: 30,
    artifact_object_key: null,
    artifact_sha256: null,
    artifact_size_bytes: null,
    resolved_decision_model: 'typesafe:jev-1.14.0',
    mlflow_run_id: null,
    mlflow_experiment: null,
    mlflow_run_url: null,
    cancel_requested: false,
    error: null,
    created_at: '2026-12-03T13:07:00Z',
    started_at: '2026-12-03T13:07:00Z',
    finished_at: '2026-12-03T13:08:00Z',
    log_tail: '',
    promotion_blocked_reason: null,
    report_json: null,
    ...overrides,
  }
}

const SKILL_JOB = job({
  report_json: {
    eligible: false,
    gate_checks: [
      {
        name: 'parameters_changed',
        label: 'Parameters changed from baseline',
        passed: false,
        actual: 0,
        threshold: '>= 1 fitted field',
        reason: 'ReAnchor kept baseline defaults (all candidate fields skipped)',
      },
      {
        name: 'holdout_score_improved',
        label: 'Holdout score improved over baseline',
        passed: false,
        actual: 0.9667,
        threshold: '> 0.9667',
        reason: 'Holdout score 0.9667 did not exceed baseline 0.9667',
      },
      {
        name: 'extra_skill_allowance',
        label: 'Extra skill activations within allowance',
        passed: true,
        actual: 0.1,
        threshold: '<= 15.0%',
        reason: 'At most five percentage points above the uncalibrated router.',
      },
      {
        name: 'explicit_skill_exclusions',
        label: 'No new explicit exclusion violations',
        passed: true,
        actual: 0,
        threshold: '0 new violations',
        reason: 'Compare forbidden activations on each held-out request.',
      },
    ],
    diagnostics_before: { required_skill_recall: 1, exact_set_accuracy: 0.9 },
    diagnostics_after: { required_skill_recall: 1, exact_set_accuracy: 0.9 },
  },
})

const REVISION_JOB = job({
  id: 'job-revision',
  target: 'skill_revision',
  dataset_source: 'builtin',
  dataset_name: 'route-skill-revision',
  dataset_id: null,
  baseline_score: null,
  optimized_score: null,
  train_size: null,
  holdout_size: null,
  report_json: {
    verdict: 'Passed',
    routing: { passed: true, selected: ['skill-creator'] },
    artifact: { passed: true, path: 'artifacts/chart-check/SKILL.md' },
    probes: {
      correct_chart: { passed: true },
      swapped_chart: { passed: true },
      label_only_control: { passed: true },
    },
  },
})

describe('MetricsGuide', () => {
  it('shows the set-F1 definition, the rejected holdout gate, and skill-revision checks without a percentage', () => {
    const html = renderToStaticMarkup(
      <MetricsGuide
        jobsByTarget={{ skills: SKILL_JOB, skill_revision: REVISION_JOB }}
        loading={false}
      />,
    )

    expect(html).toContain('DSPy 3.5 metrics')
    expect(html).toContain('https://dspy.ai/3.5.1/learn/evaluation/metrics/')
    expect(html).toContain('full-set F1')
    expect(html).not.toContain('Legacy primary-skill score')
    expect(html).toContain('96.7% → 96.7%')
    expect(html).toContain('Holdout score 0.9667 did not exceed baseline 0.9667')
    expect(html).toContain('Rejected')
    expect(html).toContain('Measured, not a promotion gate')
    expect(html).toContain('100.0% → 100.0%')
    expect(html).toContain('No completed run')

    const revision = html.slice(html.indexOf('data-testid="metrics-skill_revision"'))
    expect(revision).toContain('Automatic routing')
    expect(revision).toContain('SKILL.md validation')
    expect(revision).toContain('Matching chart')
    expect(revision).toContain('Swapped bars')
    expect(revision).toContain('Label-only control')
    expect(revision).toContain('Passed')
    expect(revision).not.toContain('%')
  })

  it('shows a completed search as a validation comparison', () => {
    const search = job({
      target: 'rlm',
      dataset_name: 'Fleet Challenge v1',
      baseline_score: 50,
      optimized_score: 60,
      train_size: 6,
      val_size: 6,
      holdout_size: 6,
      report_json: { eligible: false, evaluation_mode: 'search', comparison_passed: true },
    })
    const html = renderToStaticMarkup(<MetricsGuide jobsByTarget={{ rlm: search }} />)
    const rlm = html.match(/data-testid="metrics-rlm".*?<\/article>/)?.[0]
    expect(rlm).toContain('6 train · 6 validation')
    expect(rlm).toContain('Validation score')
    expect(rlm).toContain('Passed')
    expect(rlm).not.toContain('Rejected')
    expect(rlm).not.toContain('Promotion gates')
  })

  it('labels older Skill Selector scores and displays the gates used by the run', () => {
    const legacy = job({
      baseline_score: 0.7,
      optimized_score: 0.82,
      report_json: {
        eligible: true,
        gate_checks: [
          {
            name: 'fp_rate_non_regression',
            label: 'False-positive rate did not regress',
            passed: true,
            reason: 'FP rate 0.1000 <= baseline 0.2000',
          },
        ],
      },
    })
    const html = renderToStaticMarkup(<MetricsGuide jobsByTarget={{ skills: legacy }} />)

    expect(html).toContain('Legacy primary-skill score')
    expect(html).toContain('70.0% → 82.0%')
    expect(html).toContain('False-positive rate did not regress')
    expect(html).toContain('baseline 0.2000')
    expect(html).not.toContain('full-set F1')
    expect(html).not.toContain('No new explicit exclusion violations')
  })
})

describe('loadLatestMetricsJobs', () => {
  it('requests one completed job per target and keeps results when other lookups fail', async () => {
    const listOptimizationJobs = vi.fn<FleetApi['listOptimizationJobs']>().mockImplementation(
      async filters => {
        switch (filters?.target) {
          case 'skills': return [SKILL_JOB]
          case 'skill_revision': return [REVISION_JOB]
          case 'rlm': throw new Error('RLM history failed')
          default: return []
        }
      },
    )
    const getOptimizationJob = vi.fn<FleetApi['getOptimizationJob']>().mockImplementation(
      async id => {
        if (id === SKILL_JOB.id) return SKILL_JOB
        throw new Error('Revision details failed')
      },
    )
    const { signal } = new AbortController()
    const result = await loadLatestMetricsJobs({ listOptimizationJobs, getOptimizationJob }, signal)

    expect(listOptimizationJobs.mock.calls).toEqual(
      ['skills', 'memory', 'rlm', 'skill_revision'].map(target => [
        { target, status: 'completed', limit: 1 }, signal,
      ]),
    )
    expect(getOptimizationJob.mock.calls).toEqual([[SKILL_JOB.id, signal], [REVISION_JOB.id, signal]])
    expect(result).toEqual({ jobsByTarget: { skills: SKILL_JOB }, failedTargets: ['rlm', 'skill_revision'] })

    const html = renderToStaticMarkup(<MetricsGuide {...result} />)
    expect(html).toContain('96.7% → 96.7%')
    expect(html).toContain('Measured values could not be loaded')
    expect(html).toContain('No completed run')
  })
})
