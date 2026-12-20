import { describe, expect, it } from 'vitest'
import type { OptimizationJobDetail } from '@/lib/api'
import { optimizationJob } from '@/test/optimization-job'
import {
  changedParameterCount,
  modifiedPredictorCount,
  promotionEligibility,
  reportSummary,
  runVerdict,
} from './optimization-report'

type Changes = Partial<OptimizationJobDetail>

const verdict = (changes: Changes) => {
  const job = optimizationJob(changes)
  return runVerdict(job, reportSummary(job))
}
const eligibility = (changes: Changes, activeJobId: string | null = null) => {
  const job = optimizationJob(changes)
  return promotionEligibility(job, reportSummary(job), activeJobId)
}
const comparison = (mode: string, passed: boolean, changes: Changes = {}): Changes => ({
  target: 'rlm', ...changes,
  report_json: { evaluation_mode: mode, comparison_passed: passed, ...changes.report_json },
})

describe('runVerdict', () => {
  it.each<[string, Changes, ReturnType<typeof runVerdict>]>([
    ['a failed run with its error', { status: 'failed', error: 'Out of memory' },
      { kind: 'fail', title: 'Run failed', subtitle: 'Out of memory' }],
    ['a failed run without an error', { status: 'failed' },
      { kind: 'fail', title: 'Run failed', subtitle: 'The optimizer exited with an error before completing holdout eval.' }],
    ['a cancelled run', { status: 'cancelled' },
      { kind: 'warn', title: 'Run cancelled', subtitle: 'Stopped before promotion. No active runtime artifacts were changed.' }],
    ['a queued run', { status: 'queued', stage: 'queued' },
      { kind: 'pending', title: 'Run queued', subtitle: 'queued' }],
    ['a running job with a progress label', { status: 'running', progress_json: { label: 'Fitting' } },
      { kind: 'pending', title: 'Optimization in progress', subtitle: 'Fitting' }],
    ['a running comparison', comparison('compare', true, { status: 'running', stage: 'holdout_eval' }),
      { kind: 'pending', title: 'Optimization in progress', subtitle: 'holdout_eval' }],
    ['a passed search', comparison('search', true),
      { kind: 'pass', title: 'Validation comparison passed', subtitle: null }],
    ['a failed comparison', comparison('compare', false),
      { kind: 'fail', title: 'Holdout comparison failed', subtitle: null }],
    ['a failed comparison saved with --force', comparison('compare', false, { report_json: { force: true } }),
      { kind: 'fail', title: 'Holdout comparison failed', subtitle: 'Candidate saved via --force.' }],
    ['a qualifying run', {},
      { kind: 'pass', title: 'Passed all promotion gates', subtitle: 'Quality checks passed for this run.' }],
    ['a qualifying Flex run', { target: 'rlm', config_json: { program_kind: 'flex' } },
      { kind: 'pass', title: 'Passed all promotion gates', subtitle: 'Passed holdout gates (dspy.Flex evaluation-only run).' }],
    ['a rejected run', { saved: false, report_json: { eligible: false } },
      { kind: 'fail', title: 'Gate rejected candidate', subtitle: 'Candidate did not satisfy all promotion gates; live traffic remains unchanged.' }],
    ['a rejected run saved with --force', { report_json: { eligible: false } },
      { kind: 'fail', title: 'Gate rejected candidate', subtitle: 'Saved via --force even though one or more quality gates failed.' }],
  ])('describes %s', (_, changes, expected) => {
    expect(verdict(changes)).toEqual(expected)
  })
})

describe('promotionEligibility', () => {
  it.each(['memory', 'skills', 'rlm'] as const)('allows a qualifying %s run', (target) => {
    expect(eligibility({ target })).toMatchObject({
      canPromote: true, disabledReason: null, requiresConfirmation: false,
    })
  })

  it.each<[string, Changes]>([
    ['baseline', { target: 'rlm', report_json: { evaluation_mode: 'baseline', eligible: true } }],
    ['search', comparison('search', true, { report_json: { eligible: true } })],
    ['holdout comparison', comparison('compare', true, { report_json: { eligible: true } })],
    ['configured but unreported baseline', { target: 'rlm', config_json: { rlm_experiment: 'baseline' }, report_json: null }],
  ])('never promotes a %s run and offers no reason', (_, changes) => {
    expect(eligibility(changes)).toMatchObject({ isBenchmark: true, canPromote: false, disabledReason: null })
  })

  it.each<[string, Changes, RegExp]>([
    ['Flex', { target: 'rlm', program_kind: 'flex' }, /evaluation-only/],
    ['unfinished Flex', { target: 'rlm', program_kind: 'flex', status: 'running' }, /evaluation-only/],
    ['queued', { status: 'queued' }, /^Wait for the run/],
    ['running', { status: 'running' }, /^Wait for the run/],
    ['failed', { status: 'failed' }, /^Re-run this evaluation/],
    ['cancelled', { status: 'cancelled' }, /^Re-run this evaluation/],
    ['keyless', { artifact_object_key: null }, /^No artifact was saved/],
    ['digestless', { artifact_sha256: null }, /^No artifact was saved/],
  ])('explains why a %s run cannot be promoted', (_, changes, reason) => {
    const result = eligibility(changes)
    expect(result.canPromote).toBe(false)
    expect(result.disabledReason).toMatch(reason)
  })

  it('does not promote the active run again', () => {
    expect(eligibility({}, 'job-1')).toMatchObject({
      isCurrentlyPromoted: true, canPromote: false, disabledReason: null,
    })
    expect(eligibility({}, 'job-0').canPromote).toBe(true)
  })

  it.each<[string, Changes]>([
    ['rejected', { report_json: { eligible: false } }],
    ['unsaved', { saved: false }],
    ['reportless', { report_json: null }],
  ])('allows a %s candidate only with confirmation', (_, changes) => {
    expect(eligibility(changes)).toMatchObject({ canPromote: true, requiresConfirmation: true })
  })

  it('asks for confirmation on a legacy run that shows as passed', () => {
    expect(verdict({ report_json: {} }).kind).toBe('pass')
    expect(eligibility({ report_json: {} }).requiresConfirmation).toBe(true)
  })
})

describe('change counts', () => {
  it('counts parameters that moved, falling back to the fitted fields', () => {
    const parameter_diffs = [{ delta: 0.12 }, { delta: -0.3 }, { delta: 1e-9 }, { delta: null }, 'bad']
    expect(changedParameterCount({ parameter_diffs, fitted_parameters: { a: 1 } })).toBe(2)
    expect(changedParameterCount({ parameter_diffs: [], fitted_parameters: { a: 1 } })).toBe(0)
    expect(changedParameterCount({ fitted_parameters: { a: 1, b: 2 } })).toBe(2)
    expect(changedParameterCount(null)).toBe(0)
  })

  it('counts predictors with a diff, falling back to comparing instructions', () => {
    const instructions = { baseline_instructions: { a: 'x', b: 'y' }, optimized_instructions: { a: 'x', b: 'z', c: 'new' } }
    expect(modifiedPredictorCount({ instruction_diffs: { a: '+x', b: ' ', c: null }, ...instructions })).toBe(1)
    expect(modifiedPredictorCount(instructions)).toBe(2)
    expect(modifiedPredictorCount({ optimized_instructions: { a: 'x' } })).toBe(0)
    expect(modifiedPredictorCount(null)).toBe(0)
  })
})
