import { ArrowUpRight, FileDiff, RotateCcw } from 'lucide-react'
import type { ReactNode } from 'react'
import { Alert, AlertDescription, AlertTitle } from '@/components/ui/alert'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import {
  CodeBlock,
  CodeBlockActions,
  CodeBlockContent,
  CodeBlockCopyButton,
  CodeBlockHeader,
  CodeBlockTitle,
} from '@/components/ui/code-block'
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/components/ui/table'
import { Tooltip, TooltipContent, TooltipTrigger } from '@/components/ui/tooltip'
import type { OptimizationJobDetail } from '@/lib/api'
import { formatTimestamp } from '@/lib/relative-time'
import { typeClass } from '@/lib/type-scale'
import { cn } from '@/lib/utils'
import { formatRate, formatScore } from './holdout-score'
import {
  asRecord,
  buildModelsProvenance,
  changedParameterCount,
  modifiedPredictorCount,
  runVerdict,
  targetTitle,
  type PromotionEligibility,
  type ReportSummary,
} from './optimization-report'
import { VerdictIcon } from './VerdictIcon'

interface SectionProps {
  job: OptimizationJobDetail
  summary: ReportSummary
}

const STATUS_VARIANT = {
  queued: 'outline',
  running: 'default',
  completed: 'secondary',
  failed: 'destructive',
  cancelled: 'outline',
} as const

const captionClass = `${typeClass('caption')} text-muted-foreground`

function SectionCard({ title, testId, children }: { title: string; testId?: string; children: ReactNode }) {
  return (
    <div className="flex flex-col gap-2 rounded-lg border p-3" data-testid={testId}>
      <h4 className={`${typeClass('body')} weight-semibold`}>{title}</h4>
      {children}
    </div>
  )
}

function Metric({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div>
      <dt className={captionClass}>{label}</dt>
      <dd className={`${typeClass('body')} tabular-nums text-foreground`}>{children}</dd>
    </div>
  )
}

function RunBadges({ job, summary: { phase }, eligibility }: SectionProps & { eligibility: PromotionEligibility }) {
  return (
    <>
      <Badge variant={STATUS_VARIANT[job.status]}>{job.status}</Badge>
      {eligibility.isFlexEvaluationOnly && <Badge variant="outline">dspy.Flex · eval only</Badge>}
      {phase === 'baseline' && <Badge variant="outline">Development baseline</Badge>}
      {phase === 'search' && (
        <Badge variant="outline">
          Development search · {job.config_json?.gepa_component_selector === 'action' ? 'Action only' : 'Default'}
        </Badge>
      )}
      {phase === 'compare' && <Badge variant="outline">Frozen holdout</Badge>}
      {eligibility.isCurrentlyPromoted && <Badge variant="default">Active in runtime</Badge>}
    </>
  )
}

export function RunHeader({ job, summary, eligibility, promoteAction, onRerun, onCompare }: SectionProps & {
  eligibility: PromotionEligibility
  promoteAction: ReactNode
  onRerun: (job: OptimizationJobDetail) => void
  onCompare?: (job: OptimizationJobDetail) => void
}) {
  const mlflowUrl = job.mlflow_run_url && /^https?:\/\//i.test(job.mlflow_run_url) ? job.mlflow_run_url : null
  const comparable = summary.phase === 'search' && job.status === 'completed' && job.artifact_object_key
  return (
    <div className="flex flex-wrap items-start justify-between gap-2 border-b border-border/60 pb-3">
      <div className="min-w-0">
        <div className="flex flex-wrap items-center gap-2">
          <h3 className={`${typeClass('subtitle')} weight-semibold`}>{targetTitle(job.target)}</h3>
          <RunBadges job={job} summary={summary} eligibility={eligibility} />
        </div>
        <p className={`${typeClass('caption')} mt-1 text-muted-foreground`}>
          {job.dataset_name ?? job.dataset_source} · Started{' '}
          {formatTimestamp(job.started_at ?? job.created_at)}
        </p>
      </div>
      <div className="flex flex-wrap items-center gap-2">
        {mlflowUrl && (
          <Button
            variant="outline"
            size="sm"
            nativeButton={false}
            render={<a href={mlflowUrl} target="_blank" rel="noreferrer" />}
          >
            <ArrowUpRight data-icon="inline-start" aria-hidden="true" />
            MLflow
          </Button>
        )}
        <Button size="sm" variant="outline" onClick={() => onRerun(job)}>
          <RotateCcw data-icon="inline-start" aria-hidden="true" />
          Re-run
        </Button>
        {comparable && onCompare && (
          <Button size="sm" variant="outline" onClick={() => onCompare(job)}>
            Compare on holdout
          </Button>
        )}
        {promoteAction}
      </div>
    </div>
  )
}

export function VerdictBanner({ job, summary }: SectionProps) {
  if (summary.phase === 'baseline') return null
  const { kind, title, subtitle } = runVerdict(job, summary)
  return (
    // Not a live region: the page announces run progress itself.
    <Alert
      role={undefined}
      className={cn(
        'flex items-start gap-2.5 p-3',
        kind === 'fail' ? 'border-destructive/30 bg-destructive/5' : 'border-border bg-muted/20',
      )}
      data-testid="run-verdict-banner"
    >
      <VerdictIcon kind={kind} className="mt-0.5 size-4" />
      <div className="min-w-0 flex-1">
        <AlertTitle className={cn(typeClass('body'), 'text-foreground weight-semibold')}>{title}</AlertTitle>
        {subtitle && <AlertDescription className={cn(typeClass('caption'), 'mt-0.5')}>{subtitle}</AlertDescription>}
      </div>
    </Alert>
  )
}

const SCORE_LABEL: Partial<Record<string, string>> = { baseline: 'Development score', search: 'Validation score' }

function verdictLabel(job: OptimizationJobDetail, { comparisonVerdict, passed }: ReportSummary): string {
  if (job.status !== 'completed') return job.stage
  if (comparisonVerdict) return passed ? 'Passed' : 'Failed'
  return passed ? 'Qualified' : 'Rejected'
}

function changeCount(job: OptimizationJobDetail): string {
  const report = asRecord(job.report_json)
  const [count, noun] = job.target === 'rlm'
    ? [modifiedPredictorCount(report), 'predictor']
    : [changedParameterCount(report), 'parameter']
  return `${count} ${noun}${count === 1 ? '' : 's'}`
}

function ChangeMetrics({ job, summary }: SectionProps) {
  return (
    <>
      <div className="rounded-lg border p-3">
        <dt className={captionClass}>{summary.comparisonVerdict ? 'Comparison verdict' : 'Gate verdict'}</dt>
        <dd className={`${typeClass('body')} flex items-center gap-1.5 text-foreground`}>
          <VerdictIcon kind={runVerdict(job, summary).kind} className="size-3.5" />
          <span>{verdictLabel(job, summary)}</span>
        </dd>
      </div>
      <div className="rounded-lg border p-3">
        <dt className={captionClass}>{job.target === 'rlm' ? 'Modified predictors' : 'Calibrated parameters'}</dt>
        <dd className={`${typeClass('body')} tabular-nums text-foreground`}>{changeCount(job)}</dd>
      </div>
    </>
  )
}

export function MetricCards({ job, summary }: SectionProps) {
  const { phase, deltaLabel } = summary
  return (
    <dl className="grid grid-cols-2 gap-3">
      <div className="rounded-lg border p-3">
        <dt className={captionClass}>{SCORE_LABEL[String(phase)] ?? 'Holdout score'}</dt>
        <dd className={`${typeClass('title')} tabular-nums text-foreground weight-semibold`}>
          {formatScore(job.baseline_score, job.target)}
          {phase !== 'baseline' && ` → ${formatScore(job.optimized_score, job.target)}`}
        </dd>
        {deltaLabel !== null && (
          <dd className={`${typeClass('caption')} tabular-nums text-muted-foreground`}>
            {deltaLabel} vs baseline
          </dd>
        )}
      </div>
      <div className="rounded-lg border p-3">
        <dt className={captionClass}>Dataset split</dt>
        <dd className={`${typeClass('body')} tabular-nums text-foreground`}>
          {job.train_size ?? '—'} train
          {job.val_size ? ` · ${job.val_size} val` : ''} · {job.holdout_size ?? '—'} holdout
        </dd>
      </div>
      {phase !== 'baseline' && <ChangeMetrics job={job} summary={summary} />}
    </dl>
  )
}

// Lines the table up with the cards around it, and keeps it inside a phone-width panel.
const FLUSH_ROW = '*:first:pl-0 *:last:pr-0'

function BaselineRow({ family, value }: { family: string; value: unknown }) {
  const row = asRecord(value)
  const measured = Number(row?.measured ?? 0)
  const passed = Math.round(Number(row?.pass_rate ?? 0) * measured)
  return (
    <TableRow className={FLUSH_ROW}>
      <TableHead scope="row">{family.replace('.', ' · ')}</TableHead>
      <TableCell className="tabular-nums weight-normal">
        {passed}/{measured} scored{measured !== row?.expected ? ` (${row?.expected} expected)` : ''}
      </TableCell>
      <TableCell className="tabular-nums weight-normal">{formatRate(row?.correctness)}</TableCell>
    </TableRow>
  )
}

export function BaselineResults({ job, summary }: SectionProps) {
  if (summary.phase !== 'baseline') return null
  const report = asRecord(job.report_json)
  const families = Object.entries(asRecord(report?.baseline_families) ?? {})
  return (
    <>
      {asRecord(report?.baseline_evidence)?.complete === false && (
        <Alert>
          <AlertDescription>
            Development evidence is incomplete. See the scored and expected counts for each group.
          </AlertDescription>
        </Alert>
      )}
      {families.length > 0 && (
        <div className="overflow-x-auto">
          <Table size="compact">
            <caption className="sr-only">Development results by split and family</caption>
            <TableHeader>
              <TableRow className={FLUSH_ROW}>
                <TableHead scope="col">Split and family</TableHead>
                <TableHead scope="col">Exact passes</TableHead>
                <TableHead scope="col">Mean correctness</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {families.map(([family, value]) => <BaselineRow key={family} family={family} value={value} />)}
            </TableBody>
          </Table>
        </div>
      )}
    </>
  )
}

export function FullDiffButton({ onClick }: { onClick: () => void }) {
  return (
    <Button
      type="button"
      variant="outline"
      size="sm"
      onClick={onClick}
      className="w-full justify-center"
      data-testid="open-full-diff-button"
    >
      <FileDiff data-icon="inline-start" aria-hidden="true" />
      Open Full Diff &amp; Diagnostics
    </Button>
  )
}

export function GateChecklist({ summary: { checks, comparisonVerdict } }: { summary: ReportSummary }) {
  if (checks.length === 0) return null
  return (
    <SectionCard
      title={comparisonVerdict ? 'Comparison checklist' : 'Promotion gate checklist'}
      testId="inspector-gate-checklist"
    >
      <ul className="flex flex-col gap-2">
        {checks.map((check) => (
          <li key={check.name} className="flex items-start gap-2">
            <VerdictIcon kind={check.passed ? 'pass' : 'fail'} className="mt-0.5 size-3.5" />
            <div className="min-w-0 flex-1">
              <p className={cn(typeClass('caption'), 'weight-semibold', check.passed ? 'text-foreground' : 'text-destructive')}>
                {check.label}
              </p>
              {check.reason && <p className={captionClass}>{check.reason}</p>}
            </div>
          </li>
        ))}
      </ul>
    </SectionCard>
  )
}

export function ModelProvenance({ job }: { job: OptimizationJobDetail }) {
  const models = buildModelsProvenance(job)
  if (models.length === 0) return null
  return (
    <SectionCard title="Models & provider provenance">
      <dl className="grid grid-cols-1 gap-1.5">
        {models.map((entry) => (
          <div key={entry.role} className={`${typeClass('caption')} flex items-baseline justify-between gap-2`}>
            <dt className="shrink-0 text-muted-foreground">{entry.role}</dt>
            <dd className="min-w-0 truncate font-mono text-foreground" title={entry.model}>
              {entry.providerName ? `${entry.providerName} · ${entry.model}` : entry.model}
            </dd>
          </div>
        ))}
      </dl>
    </SectionCard>
  )
}

function SkillRoutingCalibration({ before, after }: {
  before: Record<string, unknown> | null
  after: Record<string, unknown>
}) {
  const metrics = [
    ['required_skill_recall', 'Required skill recall'],
    ['extra_activation_rate', 'Turns with extra skills'],
    ['exclusion_violations', 'Explicit exclusion violations'],
  ] as const
  return (
    <section className="flex flex-col gap-2 rounded-lg border p-3">
      <h4 className={typeClass('body')}>Skill routing calibration</h4>
      <dl className="grid grid-cols-2 gap-2">
        {metrics.map(([key, label]) => {
          const show = (value: unknown) =>
            key === 'exclusion_violations' ? String(value ?? '—') : formatRate(value)
          return (
            <div key={key}>
              <dt className={captionClass}>{label}</dt>
              <dd className={`${typeClass('body')} tabular-nums`}>
                {show(before?.[key])} → {show(after[key])}
              </dd>
            </div>
          )
        })}
      </dl>
    </section>
  )
}

export function CalibrationSnapshot({ job }: { job: OptimizationJobDetail }) {
  const report = asRecord(job.report_json)
  const after = asRecord(report?.diagnostics_after)
  const hasRates = job.target !== 'rlm' && (report?.fp_rate_before != null || after?.fp_rate !== undefined)
  return (
    <>
      {hasRates && (
        <SectionCard title="Calibration snapshot">
          <dl className="grid grid-cols-2 gap-2">
            <Metric label="False-positive rate">
              {formatRate(report?.fp_rate_before)} → {formatRate(report?.fp_rate_after)}
            </Metric>
            {typeof after?.fn_rate === 'number' && (
              <Metric label="False-negative rate">{formatRate(after.fn_rate)}</Metric>
            )}
            {typeof after?.primary_accuracy === 'number' && (
              <Metric label="Primary skill accuracy">{formatRate(after.primary_accuracy)}</Metric>
            )}
            {typeof after?.action_accuracy === 'number' && (
              <Metric label="Action / scope accuracy">
                {formatRate(after.action_accuracy)} · {formatRate(after.scope_accuracy)}
              </Metric>
            )}
          </dl>
        </SectionCard>
      )}
      {after && 'required_skill_recall' in after && (
        <SkillRoutingCalibration before={asRecord(report?.diagnostics_before)} after={after} />
      )}
    </>
  )
}

export function RlmSnapshot({ job }: { job: OptimizationJobDetail }) {
  const metrics = asRecord(asRecord(job.report_json)?.metrics)
  if (job.target !== 'rlm' || !metrics) return null
  return (
    <SectionCard title="RLM holdout snapshot">
      <dl className="grid grid-cols-2 gap-2">
        <Metric label="Submit rate">
          {formatRate(metrics.baseline_submit_rate)} → {formatRate(metrics.optimized_submit_rate)}
        </Metric>
        <Metric label="Correctness">
          {formatRate(metrics.baseline_correctness)} → {formatRate(metrics.optimized_correctness)}
        </Metric>
      </dl>
    </SectionCard>
  )
}

function CopyableBlock({ title, copyLabel, value, heightClass }: {
  title: string
  copyLabel: string
  value: string
  heightClass: string
}) {
  return (
    <CodeBlock size="sm">
      <CodeBlockHeader>
        <CodeBlockTitle>{title}</CodeBlockTitle>
        <CodeBlockActions>
          <Tooltip>
            <TooltipTrigger render={<span className="inline-flex" />}>
              <CodeBlockCopyButton value={value} aria-label={copyLabel} />
            </TooltipTrigger>
            <TooltipContent side="top">{copyLabel}</TooltipContent>
          </Tooltip>
        </CodeBlockActions>
      </CodeBlockHeader>
      <CodeBlockContent
        wrap
        className={cn('overflow-y-auto overscroll-contain [scrollbar-gutter:stable]', heightClass)}
      >
        {value}
      </CodeBlockContent>
    </CodeBlock>
  )
}

export function RunArtifacts({ job }: { job: OptimizationJobDetail }) {
  const fitted = asRecord(asRecord(job.report_json)?.fitted_parameters)
  return (
    <>
      {fitted && Object.keys(fitted).length > 0 && (
        <CopyableBlock
          title="Fitted ReAnchor thresholds & weights"
          copyLabel="Copy fitted parameters"
          value={JSON.stringify(fitted, null, 2)}
          heightClass="max-h-40"
        />
      )}
      {job.artifact_sha256 && (
        <div
          className={`${typeClass('caption')} flex flex-wrap items-center justify-between gap-2 rounded-lg border px-3 py-2 text-muted-foreground`}
        >
          <span>Artifact SHA-256</span>
          <code className="font-mono text-foreground">{job.artifact_sha256.slice(0, 16)}…</code>
        </div>
      )}
      {job.log_tail && (
        <CopyableBlock
          title="Run output tail"
          copyLabel="Copy run logs"
          value={job.log_tail}
          heightClass="max-h-44"
        />
      )}
    </>
  )
}
