import type { OptimizationJobDetail } from '@/lib/api'
import { formatScore, holdoutPoints } from './holdout-score'

export interface GateCheckRow {
  name: string
  label: string
  passed: boolean
  actual: unknown
  threshold: unknown
  reason: string
}

interface ProvenanceModel {
  role: string
  model: string
  providerName: string | null
  dialect: string | null
}

export function asRecord(value: unknown): Record<string, unknown> | null {
  return value && typeof value === 'object' && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : null
}

export function asNumber(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) ? value : null
}

export function parseGateChecks(job: OptimizationJobDetail): GateCheckRow[] {
  const report = asRecord(job.report_json)
  const raw = report?.gate_checks
  if (Array.isArray(raw) && raw.length > 0) {
    return raw.flatMap((item): GateCheckRow[] => {
      const rec = asRecord(item)
      if (!rec) return []
      return [
        {
          name: typeof rec.name === 'string' ? rec.name : 'gate',
          label: typeof rec.label === 'string' ? rec.label : String(rec.name ?? 'Gate check'),
          passed: rec.passed === true,
          actual: rec.actual,
          threshold: rec.threshold,
          reason: typeof rec.reason === 'string' ? rec.reason : '',
        },
      ]
    })
  }

  // Fallback for legacy runs created before explicit gate_checks telemetry.
  if (job.status !== 'completed') return []
  const fallback: GateCheckRow[] = []
  if (job.baseline_score != null && job.optimized_score != null) {
    const improved = job.optimized_score > job.baseline_score
    fallback.push({
      name: 'holdout_score_improved',
      label: 'Holdout score improved over baseline',
      passed: improved,
      actual: job.optimized_score,
      threshold: `> ${job.baseline_score.toFixed(4)}`,
      reason: improved
        ? `Holdout improved from ${formatScore(job.baseline_score, job.target)} to ${formatScore(job.optimized_score, job.target)}`
        : `Holdout ${formatScore(job.optimized_score, job.target)} did not beat baseline ${formatScore(job.baseline_score, job.target)}`,
    })
  }
  if (job.target !== 'rlm') {
    const fpBefore = asNumber(report?.fp_rate_before)
    const fpAfter = asNumber(report?.fp_rate_after)
    if (fpBefore !== null && fpAfter !== null) {
      const ok = fpAfter <= fpBefore
      fallback.push({
        name: 'fp_rate_non_regression',
        label: 'False-positive rate did not regress',
        passed: ok,
        actual: fpAfter,
        threshold: `<= ${fpBefore.toFixed(4)}`,
        reason: ok
          ? `FP rate ${formatScore(fpAfter, 'skills')} <= baseline ${formatScore(fpBefore, 'skills')}`
          : `FP rate regressed from ${formatScore(fpBefore, 'skills')} to ${formatScore(fpAfter, 'skills')}`,
      })
    }
  } else {
    const blockingCount = Array.isArray(report?.blocking_failures)
      ? report.blocking_failures.length
      : null
    const regCount = Array.isArray(report?.paired_regressions)
      ? report.paired_regressions.length
      : null
    if (blockingCount !== null) {
      fallback.push({
        name: 'zero_blocking_failures',
        label: 'Zero blocking case failures',
        passed: blockingCount === 0,
        actual: blockingCount,
        threshold: 0,
        reason:
          blockingCount === 0
            ? 'All blocking holdout cases passed'
            : `${blockingCount} blocking holdout failure(s)`,
      })
    }
    if (regCount !== null) {
      fallback.push({
        name: 'zero_paired_regressions',
        label: 'Zero paired case regressions',
        passed: regCount === 0,
        actual: regCount,
        threshold: 0,
        reason:
          regCount === 0
            ? 'No holdout case pass rate regressed'
            : `${regCount} paired regression(s) detected`,
      })
    }
  }
  return fallback
}

export function buildModelsProvenance(
  job: OptimizationJobDetail,
): ProvenanceModel[] {
  const cfg = asRecord(job.config_json)
  const configured = asRecord(cfg?.models)
  const reported = asRecord(asRecord(job.report_json)?.models)
  const roles: Array<[string, string]> = [
    ['root_lm', 'Root LM'],
    ['sub_lm', 'Sub LM'],
    ['reflection_lm', 'Reflection LM'],
    ['judge_lm', 'Judge LM'],
    ['decision_lm', 'Decision LM'],
  ]
  const rows: ProvenanceModel[] = []
  if (reported || configured) {
    for (const [key, label] of roles) {
      const entry = asRecord(reported?.[key]) ?? asRecord(configured?.[key])
      if (!entry || typeof entry.model !== 'string' || !entry.model) continue
      rows.push({
        role: label,
        model: entry.model,
        providerName: typeof entry.provider_name === 'string' ? entry.provider_name : null,
        dialect: typeof entry.dialect === 'string' ? entry.dialect : null,
      })
    }
  }
  if (rows.length === 0) {
    // Fallback to config_json provenance or resolved_decision_model.
    for (const [key, label] of [
      ['root_lm', 'Root LM'],
      ['reflection_lm_config', 'Reflection LM'],
      ['decision_lm', 'Decision LM'],
    ] as const) {
      const entry = asRecord(cfg?.[key])
      const model = typeof entry?.model === 'string' ? entry.model : null
      const providerName = typeof entry?.provider_name === 'string' ? entry.provider_name : null
      if (model || providerName) {
        rows.push({
          role: label,
          model: model ?? 'Provider default',
          providerName,
          dialect: typeof entry?.dialect === 'string' ? entry.dialect : null,
        })
      }
    }
  }
  if (rows.length === 0 && job.resolved_decision_model) {
    rows.push({
      role: 'Decision LM',
      model: job.resolved_decision_model,
      providerName: null,
      dialect: null,
    })
  }
  return rows
}

export function reportSummary(job: OptimizationJobDetail) {
  const checks = parseGateChecks(job)
  const report = asRecord(job.report_json)
  const phase = report?.evaluation_mode ?? job.config_json?.rlm_experiment
  const evaluationLabel = phase === 'search' ? 'Validation' : 'Holdout'
  const comparison = phase === 'search' || phase === 'compare'
  const passed = comparison
    ? report?.comparison_passed === true
    : report?.eligible !== false && (checks.length ? checks.every(check => check.passed) : job.saved === true)
  const baseline = asNumber(job.baseline_score)
  const optimized = asNumber(job.optimized_score)
  const delta = baseline === null || optimized === null ? null : optimized - baseline
  return {
    checks,
    passed,
    phase,
    evaluationLabel,
    comparisonVerdict: comparison ? `${evaluationLabel} comparison ${passed ? 'passed' : 'failed'}` : null,
    deltaLabel: delta === null ? null : `${delta >= 0 ? '+' : ''}${holdoutPoints(delta, job.target)} pts`,
  }
}

export type ReportSummary = ReturnType<typeof reportSummary>

export function targetTitle(target: OptimizationJobDetail['target']): string {
  if (target === 'skills') return 'Skill Selector'
  return target === 'memory' ? 'Memory Gate' : 'Root RLM'
}

function isFlexEvaluation(job: OptimizationJobDetail): boolean {
  return job.target === 'rlm' && (job.program_kind ?? job.config_json?.program_kind) === 'flex'
}

export type VerdictKind = 'pass' | 'fail' | 'warn' | 'pending'

interface RunVerdict {
  kind: VerdictKind
  title: string
  subtitle: string | null
}

function unfinishedVerdict(job: OptimizationJobDetail): RunVerdict | null {
  switch (job.status) {
    case 'failed':
      return {
        kind: 'fail',
        title: 'Run failed',
        subtitle: job.error || 'The optimizer exited with an error before completing holdout eval.',
      }
    case 'cancelled':
      return {
        kind: 'warn',
        title: 'Run cancelled',
        subtitle: 'Stopped before promotion. No active runtime artifacts were changed.',
      }
    case 'queued':
    case 'running':
      return {
        kind: 'pending',
        title: job.status === 'queued' ? 'Run queued' : 'Optimization in progress',
        subtitle: job.progress_json?.label || job.stage,
      }
    default:
      return null
  }
}

export function runVerdict(job: OptimizationJobDetail, summary: ReportSummary): RunVerdict {
  const unfinished = unfinishedVerdict(job)
  if (unfinished) return unfinished
  const { comparisonVerdict, passed } = summary
  if (comparisonVerdict) {
    const forced = !passed && job.report_json?.force === true && job.saved === true
    return {
      kind: passed ? 'pass' : 'fail',
      title: comparisonVerdict,
      subtitle: forced ? 'Candidate saved via --force.' : null,
    }
  }
  if (passed) {
    return {
      kind: 'pass',
      title: 'Passed all promotion gates',
      subtitle: isFlexEvaluation(job)
        ? 'Passed holdout gates (dspy.Flex evaluation-only run).'
        : 'Quality checks passed for this run.',
    }
  }
  return {
    kind: 'fail',
    title: 'Gate rejected candidate',
    subtitle: job.saved === true
      ? 'Saved via --force even though one or more quality gates failed.'
      : 'Candidate did not satisfy all promotion gates; live traffic remains unchanged.',
  }
}

const FLOATING_MODEL_ALIASES = new Set(['jev-latest', 'jev-preview'])

/** True when a model reference resolves to a floating alias (bare, prefixed, or provider-scoped). */
export function isFloatingDecisionModel(model: string | null | undefined): boolean {
  const trimmed = model?.trim().toLowerCase() ?? ''
  if (!trimmed) return false
  const tail = trimmed.split(/[/:]/).at(-1) ?? ''
  return FLOATING_MODEL_ALIASES.has(tail)
}

/** Client-side mirror of backend ReAnchor pinning checks for promotion eligibility. */
export function reanchorPinningBlocker(job: OptimizationJobDetail): string | null {
  if (job.target !== 'skills' && job.target !== 'memory') return null
  if (!job.decision_provider_id) {
    return 'Promotion requires a registered decision provider. Re-run with a registered provider.'
  }
  const model = job.resolved_decision_model?.trim() ?? ''
  if (!model || isFloatingDecisionModel(model)) {
    return 'Promotion requires an exact decision model snapshot, not a floating alias.'
  }
  return null
}

export function promotionEligibility(
  job: OptimizationJobDetail,
  summary: ReportSummary,
  activePromotionJobId: string | null,
) {
  const isBenchmark = summary.phase === 'baseline' || summary.comparisonVerdict !== null
  const isCurrentlyPromoted = activePromotionJobId === job.id
  const promotable = !isBenchmark && !isCurrentlyPromoted
  const disabledReason = promotable ? (job.promotion_blocked_reason ?? reanchorPinningBlocker(job)) : null
  return {
    isBenchmark,
    isCurrentlyPromoted,
    isFlexEvaluationOnly: isFlexEvaluation(job),
    canPromote: promotable && disabledReason === null,
    disabledReason,
    // A missing eligibility verdict counts as non-qualifying, as it does on the server.
    requiresConfirmation: job.saved === false || job.report_json?.eligible !== true,
  }
}

export type PromotionEligibility = ReturnType<typeof promotionEligibility>

export function changedParameterCount(report: Record<string, unknown> | null): number {
  if (Array.isArray(report?.parameter_diffs)) {
    return report.parameter_diffs.filter((item) => {
      const delta = asRecord(item)?.delta
      return typeof delta === 'number' && Math.abs(delta) > 1e-6
    }).length
  }
  return Object.keys(asRecord(report?.fitted_parameters) ?? {}).length
}

export function modifiedPredictorCount(report: Record<string, unknown> | null): number {
  const diffs = asRecord(report?.instruction_diffs)
  if (diffs) {
    return Object.values(diffs).filter((diff) => typeof diff === 'string' && diff.trim().length > 0).length
  }
  const baseline = asRecord(report?.baseline_instructions)
  const optimized = asRecord(report?.optimized_instructions)
  if (!baseline || !optimized) return 0
  return Object.entries(optimized).filter(
    ([key, value]) => String(value ?? '') !== String(baseline[key] ?? ''),
  ).length
}
