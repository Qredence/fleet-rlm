import { Alert, AlertDescription } from '@/components/ui/alert'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Empty, EmptyDescription, EmptyHeader, EmptyTitle } from '@/components/ui/empty'
import { Skeleton } from '@/components/ui/skeleton'
import type { OptimizationJobDetail, OptimizationJobSummary, TargetStatusSummary } from '@/lib/api'
import { typeClass } from '@/lib/type-scale'
import { asRecord, promotionEligibility, reportSummary } from './optimization-report'
import { PromoteRunDialog } from './PromoteRunDialog'
import {
  BaselineResults,
  CalibrationSnapshot,
  FullDiffButton,
  GateChecklist,
  MetricCards,
  ModelProvenance,
  RlmSnapshot,
  RunArtifacts,
  RunHeader,
  VerdictBanner,
} from './RunInspectorSections'

const REVISION_PROBES = [
  ['correct_chart', 'Matching chart'],
  ['swapped_chart', 'Swapped bars'],
  ['label_only_control', 'Label-only control'],
] as const

function RevisionArtifact({ artifact }: { artifact: Record<string, unknown> }) {
  return (
    <div className="space-y-2 text-sm">
      <p><strong>SKILL.md validation</strong> {artifact.passed === true ? 'Passed' : 'Failed'}</p>
      {typeof artifact.error === 'string' && <p>{artifact.error}</p>}
      {typeof artifact.markdown === 'string' && (
        <details className="space-y-2">
          <summary className="cursor-pointer break-all">{String(artifact.path)} · {String(artifact.size_bytes)} bytes</summary>
          <p className="break-all font-mono text-xs">SHA-256 {String(artifact.sha256)}</p>
          <pre className="max-h-96 overflow-auto whitespace-pre-wrap rounded-md bg-muted p-3">{artifact.markdown}</pre>
        </details>
      )}
    </div>
  )
}

function SkillRevisionReport({
  job,
  onRerun,
}: {
  job: OptimizationJobDetail
  onRerun: (job: OptimizationJobSummary) => void
}) {
  const report = job.report_json ?? {}
  const routing = asRecord(report.routing)
  const artifact = asRecord(report.artifact)
  const probes = asRecord(report.probes)
  const models = asRecord(report.models)
  const active = job.status === 'running' || job.status === 'queued'
  const verdict = job.status === 'completed' ? report.verdict : null

  return (
    <section className="flex min-w-0 flex-col gap-4 rounded-xl border bg-card p-4" data-testid="run-inspector">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h3 className={typeClass('subtitle')}>Skill revision evaluation</h3>
        {!active && <Button variant="outline" size="sm" onClick={() => onRerun(job)}>Run again</Button>}
      </div>
      {(active || !verdict) && (
        <p role="status">{job.error || job.progress_json.label || job.status}</p>
      )}
      {typeof verdict === 'string' && <p role="status"><Badge variant={verdict === 'Failed' ? 'destructive' : 'outline'}>{verdict}</Badge></p>}
      {models && (
        <dl className="grid gap-1 text-sm">
          <div><dt className="inline font-medium">Root model </dt><dd className="inline">{[report.root_provider, models.root].filter(value => typeof value === 'string').join(' · ')}</dd></div>
          <div><dt className="inline font-medium">Delegated model </dt><dd className="inline">{String(models.sub ?? '—')}</dd></div>
          <div><dt className="inline font-medium">Decision model </dt><dd className="inline">{String(models.decision ?? '—')}</dd></div>
        </dl>
      )}
      {routing && (
        <p className="text-sm">
          <strong>Automatic routing</strong> {routing.passed === true ? 'Passed' : 'Failed'}
          {Array.isArray(routing.selected) && <> · {routing.selected.join(', ') || 'No skill selected'}</>}
        </p>
      )}
      {artifact ? <RevisionArtifact artifact={artifact} /> : typeof verdict === 'string' && (
        <p className="text-sm"><strong>SKILL.md validation</strong> Unrun</p>
      )}
      {REVISION_PROBES.map(([key, label]) => {
        const probe = asRecord(probes?.[key])
        if (!probe) return verdict ? <p key={key} className="text-sm">{label} · Unrun</p> : null
        return (
          <section key={key} className="space-y-1 border-t pt-3 text-sm">
            <h4 className="font-medium">{label} · {probe.passed === true ? 'Passed' : 'Failed'}</h4>
            <p className="break-all">Expected <code>{JSON.stringify(probe.expected)}</code></p>
            <p className="break-all">Observed <code>{probe.observed == null ? String(probe.answer ?? 'No valid JSON') : JSON.stringify(probe.observed)}</code></p>
          </section>
        )
      })}
    </section>
  )
}

interface RunInspectorPanelProps {
  job: OptimizationJobDetail | null
  loading: boolean
  activePromotionJobId: string | null
  activeTargetSummary?: TargetStatusSummary | null
  onPromote: (
    jobId: string,
    opts: { confirm_non_qualifying: boolean; pin_decision_model: boolean },
  ) => Promise<void>
  onRerun: (job: OptimizationJobSummary) => void
  onCompare?: (job: OptimizationJobDetail) => void
  onOpenFullDiff?: (job: OptimizationJobDetail) => void
}

function RunReport({
  job,
  activePromotionJobId,
  activeTargetSummary = null,
  onPromote,
  onRerun,
  onCompare,
  onOpenFullDiff,
}: Omit<RunInspectorPanelProps, 'job' | 'loading'> & { job: OptimizationJobDetail }) {
  const summary = reportSummary(job)
  const eligibility = promotionEligibility(job, summary, activePromotionJobId)
  return (
    <div
      className="flex min-w-0 flex-col gap-4 rounded-xl border bg-card p-4"
      data-testid="run-inspector"
    >
      <RunHeader
        job={job}
        summary={summary}
        eligibility={eligibility}
        onRerun={onRerun}
        onCompare={onCompare}
        promoteAction={!eligibility.isBenchmark && (
          <PromoteRunDialog
            job={job}
            eligibility={eligibility}
            activeTargetSummary={activeTargetSummary}
            onPromote={onPromote}
          />
        )}
      />
      <VerdictBanner job={job} summary={summary} />
      {eligibility.disabledReason && (
        <p className={`${typeClass('caption')} text-muted-foreground`} data-testid="promote-disabled-reason">
          {eligibility.disabledReason}
        </p>
      )}
      <MetricCards job={job} summary={summary} />
      <BaselineResults job={job} summary={summary} />
      {summary.phase !== 'baseline' && onOpenFullDiff && (
        <FullDiffButton onClick={() => onOpenFullDiff(job)} />
      )}
      <GateChecklist summary={summary} />
      <ModelProvenance job={job} />
      {job.error && (
        <Alert variant="destructive">
          <AlertDescription>{job.error}</AlertDescription>
        </Alert>
      )}
      <CalibrationSnapshot job={job} />
      <RlmSnapshot job={job} />
      <RunArtifacts job={job} />
    </div>
  )
}

export function RunInspectorPanel({ job, loading, ...actions }: RunInspectorPanelProps) {
  if (!job && loading) {
    return (
      <div
        className="flex flex-col gap-4 rounded-xl border bg-card p-4"
        role="status"
        aria-label="Loading run details"
      >
        <Skeleton className="h-6 w-48 bg-hover motion-reduce:animate-none" />
        <div className="grid grid-cols-2 gap-3">
          <Skeleton className="h-16 w-full bg-hover motion-reduce:animate-none" />
          <Skeleton className="h-16 w-full bg-hover motion-reduce:animate-none" />
        </div>
        <Skeleton className="h-32 w-full bg-hover motion-reduce:animate-none" />
      </div>
    )
  }

  if (!job) {
    return (
      <Empty className="border border-solid bg-card">
        <EmptyHeader>
          <EmptyTitle role="heading" aria-level={3}>Run Inspector</EmptyTitle>
          <EmptyDescription>
            Select an optimization run from the table to inspect gate verdicts, holdout deltas,
            parameter or prompt diffs, logs, and promotion controls.
          </EmptyDescription>
        </EmptyHeader>
      </Empty>
    )
  }

  if (job.target === 'skill_revision') return <SkillRevisionReport job={job} onRerun={actions.onRerun} />
  // Keyed by run, so a confirmation or an icon transition never carries over to another run.
  return <RunReport key={job.id} job={job} {...actions} />
}
