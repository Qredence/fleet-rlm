import { useEffect, useState } from 'react'
import { Badge } from '@/components/ui/badge'
import type { FleetApi, OptimizationJobDetail, OptimizationJobTarget } from '@/lib/api'
import { fontWeights } from '@/lib/font-weight'
import { typeClass } from '@/lib/type-scale'
import { formatScore } from './holdout-score'
import {
  DSPY_METRICS_URL,
  LEGACY_SKILL_METRIC,
  loadLatestMetricsJobs,
  METRIC_GUIDES,
  type DiagnosticEntry,
  type MetricEntry,
  type TargetMetricGuide,
} from './metrics-catalog'
import { asRecord, parseGateChecks } from './optimization-report'

const EMPTY = '—'

function formatMeasured(value: unknown, kind: DiagnosticEntry['kind']): string {
  if (typeof value !== 'number' || !Number.isFinite(value)) return EMPTY
  switch (kind) {
    case 'rate':
      return `${(value * 100).toFixed(1)}%`
    case 'count':
      return Number.isInteger(value) ? String(value) : String(Math.round(value))
    default: {
      const exhaustive: never = kind
      return exhaustive
    }
  }
}

function diagnosticValue(report: Record<string, unknown> | null, entry: DiagnosticEntry): string {
  const before = asRecord(report?.diagnostics_before)?.[entry.id]
  const after = asRecord(report?.diagnostics_after)?.[entry.id]
  if (before == null && after == null) return EMPTY
  return `${formatMeasured(before, entry.kind)} → ${formatMeasured(after, entry.kind)}`
}

function revisionPassed(report: Record<string, unknown> | null, id: string): boolean | null {
  if (!report) return null
  const source = id === 'routing' || id === 'artifact'
    ? asRecord(report[id])
    : asRecord(asRecord(report.probes)?.[id])
  return source && typeof source.passed === 'boolean' ? source.passed : null
}

function resultLabel(job: OptimizationJobDetail): string | null {
  const report = asRecord(job.report_json)
  if (job.target === 'skill_revision') {
    return typeof report?.verdict === 'string' ? report.verdict : null
  }
  if (report?.eligible === true) return 'Accepted'
  if (report?.eligible === false) return 'Rejected'
  return null
}

function scoreLine(job: OptimizationJobDetail): string | null {
  if (job.target === 'skill_revision') return null
  if (job.baseline_score == null && job.optimized_score == null) return null
  return `${formatScore(job.baseline_score, job.target)} → ${formatScore(job.optimized_score, job.target)}`
}

function resultVariant(label: string): 'outline' | 'destructive' | 'secondary' {
  if (label === 'Passed' || label === 'Accepted') return 'outline'
  if (label === 'Failed' || label === 'Rejected') return 'destructive'
  return 'secondary'
}

function ResultBadge({ value }: { value: boolean | null }) {
  if (value === null) return <span className="tabular-nums text-muted-foreground">{EMPTY}</span>
  return <Badge variant={value ? 'outline' : 'destructive'}>{value ? 'Passed' : 'Failed'}</Badge>
}

function MeasuredList({
  entries,
  renderValue,
}: {
  entries: readonly MetricEntry[]
  renderValue: (entry: MetricEntry) => boolean | null
}) {
  return (
    <ul className="flex flex-col gap-3">
      {entries.map(entry => (
        <li key={entry.id} className="flex flex-col gap-1">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <span
              className={`${typeClass('body')} text-foreground`}
              style={{ fontVariationSettings: fontWeights.semibold }}
            >
              {entry.label}
            </span>
            <ResultBadge value={renderValue(entry)} />
          </div>
          <p className={`${typeClass('caption')} text-muted-foreground`}>{entry.summary}</p>
        </li>
      ))}
    </ul>
  )
}

function TargetMetrics({
  guide,
  job,
  loading,
  unavailable,
}: {
  guide: TargetMetricGuide
  job: OptimizationJobDetail | null
  loading: boolean
  unavailable: boolean
}) {
  const report = asRecord(job?.report_json)
  const gates = job ? parseGateChecks(job) : []
  const usesLegacySkillScore =
    job?.target === 'skills' && !gates.some(check => check.name === 'explicit_skill_exclusions')
  const metric = usesLegacySkillScore
    ? {
        ...guide,
        ...LEGACY_SKILL_METRIC,
        gates: gates.map(check => ({ id: check.name, label: check.label, summary: '' })),
        diagnostics: [],
      }
    : guide
  const score = job ? scoreLine(job) : null
  const verdict = job ? resultLabel(job) : null
  const status = loading
    ? 'Loading the latest completed run'
    : unavailable
      ? 'Measured values could not be loaded'
      : 'No completed run'

  return (
    <article
      className="flex flex-col gap-4 rounded-xl border bg-card p-4"
      data-testid={`metrics-${guide.target}`}
    >
      <header className="flex flex-wrap items-start justify-between gap-2">
        <div className="flex min-w-0 flex-col gap-1">
          <h3
            className={`${typeClass('subtitle')} text-foreground`}
            style={{ fontVariationSettings: fontWeights.semibold }}
          >
            {guide.title}
          </h3>
          <p className={`${typeClass('caption')} text-muted-foreground`}>
            {job ? (
              <>
                Latest completed run
                {job.dataset_name ? ` · ${job.dataset_name}` : ''}
                {job.train_size != null && job.holdout_size != null
                  ? ` · ${job.train_size} train · ${job.holdout_size} holdout`
                  : ''}
              </>
            ) : status}
          </p>
        </div>
        {verdict && <Badge variant={resultVariant(verdict)}>{verdict}</Badge>}
      </header>

      <dl className="grid gap-3">
        <div className="flex flex-col gap-1">
          <dt
            className={`${typeClass('caption')} text-foreground`}
            style={{ fontVariationSettings: fontWeights.semibold }}
          >
            One example · {metric.metricName}
          </dt>
          <dd className={`${typeClass('body')} text-muted-foreground`}>{metric.rowScore}</dd>
        </div>
        <div className="flex flex-col gap-1">
          <dt
            className={`${typeClass('caption')} text-foreground`}
            style={{ fontVariationSettings: fontWeights.semibold }}
          >
            Holdout number
          </dt>
          <dd className={`${typeClass('body')} text-muted-foreground`}>
            {metric.aggregate}
            {score && <span className="mt-1 block tabular-nums text-foreground">{score}</span>}
          </dd>
        </div>
        <div className="flex flex-col gap-1">
          <dt
            className={`${typeClass('caption')} text-foreground`}
            style={{ fontVariationSettings: fontWeights.semibold }}
          >
            What counts as an improvement
          </dt>
          <dd className={`${typeClass('body')} text-muted-foreground`}>{metric.comparison}</dd>
        </div>
      </dl>

      {metric.gates.length > 0 && (
        <div className="flex flex-col gap-2">
          <h4
            className={`${typeClass('body')} text-foreground`}
            style={{ fontVariationSettings: fontWeights.semibold }}
          >
            Promotion gates
          </h4>
          <ul className="flex flex-col gap-3">
            {metric.gates.map(({ id, label, summary }) => {
              const check = gates.find(item => item.name === id)
              return (
                <li key={id} className="flex flex-col gap-1">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <span
                      className={`${typeClass('body')} text-foreground`}
                      style={{ fontVariationSettings: fontWeights.semibold }}
                    >
                      {label}
                    </span>
                    <ResultBadge value={check?.passed ?? null} />
                  </div>
                  {summary && (
                    <p className={`${typeClass('caption')} text-muted-foreground`}>{summary}</p>
                  )}
                  {check?.reason && (
                    <p className={`${typeClass('caption')} text-foreground`}>{check.reason}</p>
                  )}
                </li>
              )
            })}
          </ul>
        </div>
      )}

      {guide.checks.length > 0 && (
        <div className="flex flex-col gap-2">
          <h4
            className={`${typeClass('body')} text-foreground`}
            style={{ fontVariationSettings: fontWeights.semibold }}
          >
            Checks
          </h4>
          <MeasuredList
            entries={guide.checks}
            renderValue={entry => revisionPassed(report, entry.id)}
          />
        </div>
      )}

      {metric.diagnostics.length > 0 && (
        <div className="flex flex-col gap-2">
          <h4
            className={`${typeClass('body')} text-foreground`}
            style={{ fontVariationSettings: fontWeights.semibold }}
          >
            Measured, not a promotion gate
          </h4>
          <ul className="flex flex-col gap-3">
            {metric.diagnostics.map(entry => (
              <li key={entry.id} className="flex flex-col gap-1">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <span
                    className={`${typeClass('body')} text-foreground`}
                    style={{ fontVariationSettings: fontWeights.semibold }}
                  >
                    {entry.label}
                  </span>
                  <span className={`${typeClass('body')} tabular-nums text-foreground`}>
                    {diagnosticValue(report, entry)}
                  </span>
                </div>
                <p className={`${typeClass('caption')} text-muted-foreground`}>{entry.summary}</p>
              </li>
            ))}
          </ul>
        </div>
      )}
    </article>
  )
}

export function MetricsGuide({
  jobsByTarget,
  loading = false,
  failedTargets = [],
}: {
  jobsByTarget: Partial<Record<OptimizationJobTarget, OptimizationJobDetail>>
  loading?: boolean
  failedTargets?: readonly OptimizationJobTarget[]
}) {
  return (
    <div className="flex flex-col gap-4" data-testid="metrics-guide">
      <section className="flex flex-col gap-2 rounded-xl border bg-card p-4">
        <h2
          className={`${typeClass('subtitle')} text-foreground`}
          style={{ fontVariationSettings: fontWeights.semibold }}
        >
          How a metric is scored
        </h2>
        <p className={`${typeClass('body')} text-muted-foreground`}>
          A DSPy metric is a function of an example, a prediction, and an optional trace. It returns
          a score. Evaluation runs that function on each example, and the reported number is the
          mean of those scores. Fleet’s holdout is that set.{' '}
          <a
            href={DSPY_METRICS_URL}
            target="_blank"
            rel="noreferrer"
            className="text-foreground underline underline-offset-2"
          >
            DSPy 3.5 metrics
          </a>
        </p>
      </section>

      {METRIC_GUIDES.map(guide => (
        <TargetMetrics
          key={guide.target}
          guide={guide}
          job={jobsByTarget[guide.target] ?? null}
          loading={loading}
          unavailable={failedTargets.includes(guide.target)}
        />
      ))}
    </div>
  )
}

export function MetricsSection({ api }: { api: FleetApi }) {
  const [loaded, setLoaded] = useState<{
    api: FleetApi
    result: Awaited<ReturnType<typeof loadLatestMetricsJobs>>
  } | null>(null)
  const result = loaded?.api === api ? loaded.result : null

  useEffect(() => {
    const controller = new AbortController()
    void loadLatestMetricsJobs(api, controller.signal).then(result => {
      if (!controller.signal.aborted) setLoaded({ api, result })
    })
    return () => controller.abort()
  }, [api])

  return (
    <MetricsGuide
      jobsByTarget={result?.jobsByTarget ?? {}}
      loading={result === null}
      failedTargets={result?.failedTargets}
    />
  )
}
