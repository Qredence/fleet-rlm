import type { FleetApi, OptimizationJobDetail, OptimizationJobTarget } from '@/lib/api'

/** DSPy 3.5 metric contract: https://dspy.ai/3.5.1/learn/evaluation/metrics/ */
export const DSPY_METRICS_URL = 'https://dspy.ai/3.5.1/learn/evaluation/metrics/'

export const FLEET_CHALLENGE_DATASET = 'builtin:rlm:challenge-v1'

export interface MetricEntry {
  id: string
  label: string
  summary: string
}

export interface DiagnosticEntry extends MetricEntry {
  kind: 'rate' | 'count'
}

export interface TargetMetricGuide {
  target: OptimizationJobTarget
  title: string
  metricName: string
  rowScore: string
  aggregate: string
  comparison: string
  gates: MetricEntry[]
  diagnostics: DiagnosticEntry[]
  checks: MetricEntry[]
}

export const LEGACY_SKILL_METRIC = {
  metricName: 'Legacy primary-skill score',
  rowScore:
    'Each example scores whether the router recognized the need for a skill and chose the expected primary skill. Missing a required skill earns partial credit.',
  aggregate: 'The mean of those primary-skill scores is shown as a percentage.',
  comparison:
    'The fitted program had to improve the mean primary-skill score and keep the false-positive rate from rising when a holdout rate was available.',
}

export const METRIC_GUIDES: readonly TargetMetricGuide[] = [
  {
    target: 'skills',
    title: 'Skill Selector',
    metricName: 'skill_metric',
    rowScore:
      'Each example scores full-set F1 between the required skills and the skills that were activated. Pins count as activated. Selecting any forbidden skill scores that example 0. When both sets are empty, the example scores 1.',
    aggregate: 'The holdout number is the mean of those scores, shown as a percentage.',
    comparison:
      'ReAnchor uses this same holdout while it fits. The fitted program must score strictly higher than the unfitted program on these rows. A tie does not replace the unfitted router.',
    gates: [
      {
        id: 'parameters_changed',
        label: 'Parameters changed from baseline',
        summary: 'At least one threshold changed from the unfitted router.',
      },
      {
        id: 'holdout_score_improved',
        label: 'Holdout score improved over baseline',
        summary: 'The mean holdout set-F1 is strictly higher.',
      },
      {
        id: 'extra_skill_allowance',
        label: 'Extra skill activations within allowance',
        summary: 'Turns that activate an extra skill rise by at most 5 percentage points.',
      },
      {
        id: 'explicit_skill_exclusions',
        label: 'No new explicit exclusion violations',
        summary: 'No held-out request newly activates a skill the label forbids.',
      },
    ],
    diagnostics: [
      {
        id: 'required_skill_recall',
        label: 'Required skill recall',
        summary: 'Share of required skills that were activated.',
        kind: 'rate',
      },
      {
        id: 'exact_set_accuracy',
        label: 'Exact skill-set accuracy',
        summary: 'Share of holdout examples whose activated set matches the required set.',
        kind: 'rate',
      },
    ],
    checks: [],
  },
  {
    target: 'memory',
    title: 'Memory Gate',
    metricName: 'memory_metric',
    rowScore:
      'An example that should be skipped scores 1 only when it is skipped, and 0 when it is saved. An example that should be saved scores 0 when it is skipped. Otherwise it scores 0.4, plus 0.3 when the action matches and 0.3 when the scope matches.',
    aggregate: 'The holdout number is the mean of those scores, shown as a percentage.',
    comparison:
      'ReAnchor uses this same holdout while it fits. The fitted program must score strictly higher than the unfitted program, and the false-positive rate on examples that should not be saved must not rise.',
    gates: [
      {
        id: 'parameters_changed',
        label: 'Parameters changed from baseline',
        summary: 'At least one threshold changed from the unfitted gate.',
      },
      {
        id: 'holdout_score_improved',
        label: 'Holdout score improved over baseline',
        summary: 'The mean holdout score is strictly higher.',
      },
      {
        id: 'fp_rate_non_regression',
        label: 'False-positive rate did not regress',
        summary: 'The false-positive rate on examples that should not be saved does not rise.',
      },
    ],
    diagnostics: [
      {
        id: 'fn_rate',
        label: 'False-negative rate',
        summary: 'Share of examples that should have been saved and were skipped.',
        kind: 'rate',
      },
      {
        id: 'action_accuracy',
        label: 'Action accuracy',
        summary: 'Share of examples that should be saved whose action matches.',
        kind: 'rate',
      },
      {
        id: 'scope_accuracy',
        label: 'Scope accuracy',
        summary: 'Share of examples that should be saved whose scope matches.',
        kind: 'rate',
      },
      {
        id: 'auto_approve_fp_count',
        label: 'Auto-approve false positives',
        summary: 'Examples that should not be saved, were saved, and cleared the auto-approve threshold.',
        kind: 'count',
      },
    ],
    checks: [],
  },
  {
    target: 'rlm',
    title: 'Root RLM',
    metricName: 'rlm_metric',
    rowScore:
      'Each example starts from its verifier: an exact answer, JSON, a fact checklist, or artifact checks. A failed answer scores 0. A passing answer then loses credit for hitting the iteration limit, Python errors, reopened web pages, and too many root actions.',
    aggregate: 'The holdout number is the mean of those scores. Root RLM reports that mean on a 0–100 scale.',
    comparison:
      'GEPA trains on one split and selects on a separate validation split. The number here is a further holdout, not that validation score. The candidate must score strictly higher, keep exact correctness from falling, pass every blocking case, and leave every case pass rate at least as high as the baseline.',
    gates: [
      {
        id: 'instructions_changed',
        label: 'Instructions changed from baseline',
        summary: 'The compiled instructions differ from the baseline program.',
      },
      {
        id: 'holdout_score_improved',
        label: 'Holdout score improved over baseline',
        summary: 'The mean holdout score is strictly higher.',
      },
      {
        id: 'correctness_non_regression',
        label: 'Correctness did not regress',
        summary: 'Exact correctness does not fall.',
      },
      {
        id: 'zero_blocking_failures',
        label: 'Zero blocking case failures',
        summary: 'Every blocking holdout case passes.',
      },
      {
        id: 'zero_paired_regressions',
        label: 'Zero paired case regressions',
        summary: 'No holdout case has a worse pass rate than the baseline.',
      },
    ],
    diagnostics: [],
    checks: [],
  },
  {
    target: 'skill_revision',
    title: 'Skill revision evaluation',
    metricName: 'behavior checks',
    rowScore:
      'This benchmark does not produce a percentage. A run passes only when every check below passes. If the chart checks pass and the label-only control fails, the verdict is Inconclusive.',
    aggregate: 'The result is Passed, Failed, or Inconclusive.',
    comparison: 'Nothing is promoted. The run records whether the generated skill behaved as specified.',
    gates: [],
    diagnostics: [],
    checks: [
      {
        id: 'routing',
        label: 'Automatic routing',
        summary: 'Automatic routing selects exactly skill-creator.',
      },
      {
        id: 'artifact',
        label: 'SKILL.md validation',
        summary: 'The turn submits a valid artifacts/chart-check/SKILL.md.',
      },
      {
        id: 'correct_chart',
        label: 'Matching chart',
        summary: 'The revised skill returns an exact JSON match for the chart whose bars match the CSV.',
      },
      {
        id: 'swapped_chart',
        label: 'Swapped bars',
        summary: 'The revised skill returns an exact JSON match for the chart whose EU and US bars are swapped.',
      },
      {
        id: 'label_only_control',
        label: 'Label-only control',
        summary: 'The original label-only skill still reports a match on that swapped chart.',
      },
    ],
  },
]

export async function loadLatestMetricsJobs(
  api: Pick<FleetApi, 'listOptimizationJobs' | 'getOptimizationJob'>,
  signal: AbortSignal,
) {
  const targets = METRIC_GUIDES.map(({ target }) => target)
  const results = await Promise.allSettled(
    targets.map(async target => {
      const [job] = await api.listOptimizationJobs({ target, status: 'completed', limit: 1 }, signal)
      return job && !signal.aborted ? api.getOptimizationJob(job.id, signal) : null
    }),
  )

  const jobsByTarget: Partial<Record<OptimizationJobTarget, OptimizationJobDetail>> = {}
  const failedTargets: OptimizationJobTarget[] = []
  for (const [index, result] of results.entries()) {
    const target = targets[index]
    if (result.status === 'rejected') failedTargets.push(target)
    else if (result.value) jobsByTarget[target] = result.value
  }
  return { jobsByTarget, failedTargets }
}
