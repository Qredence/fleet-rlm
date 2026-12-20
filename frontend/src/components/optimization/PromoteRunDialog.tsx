import { Play, Sparkles } from 'lucide-react'
import { useState } from 'react'
import { Alert, AlertDescription } from '@/components/ui/alert'
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from '@/components/ui/alert-dialog'
import { Button } from '@/components/ui/button'
import { Switch } from '@/components/ui/switch'
import { errorMessage, type OptimizationJobDetail, type TargetStatusSummary } from '@/lib/api'
import { typeClass } from '@/lib/type-scale'
import { formatRate, formatScore } from './holdout-score'
import { asRecord, buildModelsProvenance, targetTitle, type PromotionEligibility } from './optimization-report'

const SOURCE_LABEL = {
  promoted: 'Promoted artifact',
  env: 'Env artifact',
  default: 'Default baseline',
} as const

interface ComparisonRow {
  label: string
  active: string
  candidate: string
  valueClass?: string
}

function reanchorRows(job: OptimizationJobDetail, active: TargetStatusSummary | null): ComparisonRow[] {
  const rows: ComparisonRow[] = []
  const report = asRecord(job.report_json)
  if (report?.fp_rate_before !== undefined || report?.fp_rate_after !== undefined) {
    rows.push({
      label: 'FP rate',
      active: formatRate(report.fp_rate_before),
      candidate: formatRate(report.fp_rate_after),
      valueClass: 'font-mono tabular-nums',
    })
  }
  const promotion = active?.active_promotion
  const evaluated = buildModelsProvenance(job).find((item) => item.role === 'Decision LM')
  rows.push({
    label: 'Pinned model',
    active: promotion?.decision_provider_name
      ? `${promotion.decision_provider_name} · ${promotion.resolved_decision_model ?? 'default'}`
      : (promotion?.resolved_decision_model ?? 'Workspace default'),
    candidate: evaluated?.providerName
      ? `${evaluated.providerName} · ${job.resolved_decision_model ?? evaluated.model}`
      : (job.resolved_decision_model ?? 'Workspace default'),
    valueClass: 'font-mono',
  })
  return rows
}

function comparisonRows(job: OptimizationJobDetail, active: TargetStatusSummary | null): ComparisonRow[] {
  const promotion = active?.active_promotion
  return [
    { label: 'Source', active: SOURCE_LABEL[active?.source ?? 'default'], candidate: `Run ${job.id.slice(0, 8)}` },
    {
      label: 'Artifact SHA',
      active: promotion?.artifact_sha256.slice(0, 12) || active?.env_path || 'Built-in',
      candidate: job.artifact_sha256?.slice(0, 12) || '—',
      valueClass: 'font-mono',
    },
    {
      label: 'Holdout score',
      active: formatScore(promotion?.optimized_score ?? job.baseline_score, job.target),
      candidate: formatScore(job.optimized_score, job.target),
      valueClass: 'font-mono tabular-nums',
    },
    ...(job.target === 'rlm' ? [] : reanchorRows(job, active)),
  ]
}

function PromotionComparisonTable({ rows }: { rows: ComparisonRow[] }) {
  const cell = `${typeClass('caption')} px-2.5 py-1.5`
  return (
    <div className="overflow-x-auto rounded-lg border" data-testid="promote-comparison-table">
      <table className="w-full border-collapse text-left">
        <thead>
          <tr className="border-b bg-muted/40">
            <th className={`${cell} font-medium text-muted-foreground`}>Attribute</th>
            <th className={`${cell} font-medium text-muted-foreground`}>Currently active</th>
            <th className={`${cell} font-medium text-foreground`}>Candidate</th>
          </tr>
        </thead>
        <tbody className="divide-y">
          {rows.map(({ label, active, candidate, valueClass }) => (
            <tr key={label}>
              <td className={`${cell} text-muted-foreground`}>{label}</td>
              <td className={`${cell} ${valueClass ?? ''} text-muted-foreground`}>{active}</td>
              <td className={`${cell} ${valueClass ?? 'font-medium'} text-foreground`}>{candidate}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  )
}

/** The Promote button and the dialog that confirms it. The dialog stays open until the request succeeds. */
export function PromoteRunDialog({
  job,
  eligibility: { canPromote, isCurrentlyPromoted, requiresConfirmation },
  activeTargetSummary,
  onPromote,
}: {
  job: OptimizationJobDetail
  eligibility: PromotionEligibility
  activeTargetSummary: TargetStatusSummary | null
  onPromote: (
    jobId: string,
    opts: { confirm_non_qualifying: boolean; pin_decision_model: boolean },
  ) => Promise<void>
}) {
  const [open, setOpen] = useState(false)
  const [confirmNonQualifying, setConfirmNonQualifying] = useState(false)
  const [pinDecisionModel, setPinDecisionModel] = useState(true)
  const [promoting, setPromoting] = useState(false)
  const [promoteError, setPromoteError] = useState('')
  const title = targetTitle(job.target)

  function start() {
    setConfirmNonQualifying(false)
    setPinDecisionModel(true)
    setPromoteError('')
    setOpen(true)
  }

  async function promote() {
    setPromoteError('')
    setPromoting(true)
    try {
      await onPromote(job.id, {
        confirm_non_qualifying: requiresConfirmation && confirmNonQualifying,
        pin_decision_model: job.target === 'skills' || pinDecisionModel,
      })
      setOpen(false)
    } catch (failure) {
      setPromoteError(errorMessage(failure))
    } finally {
      setPromoting(false)
    }
  }

  return (
    <>
      <Button size="sm" disabled={!canPromote} onClick={start} data-testid="promote-run-button">
        <Sparkles className="size-3.5" aria-hidden="true" />
        {isCurrentlyPromoted ? 'Promoted' : 'Promote'}
      </Button>
      <AlertDialog
        open={open}
        onOpenChange={(next) => {
          if (!next && !promoting) {
            setOpen(false)
            setPromoteError('')
          }
        }}
      >
        <AlertDialogContent className="sm:max-w-lg">
          <AlertDialogHeader>
            <AlertDialogTitle>Promote {title} candidate to live traffic?</AlertDialogTitle>
            <AlertDialogDescription>
              Activates this verified SHA-256 artifact across all API workers immediately without
              restarting the server.
            </AlertDialogDescription>
          </AlertDialogHeader>

          <div className="flex flex-col gap-3">
            <PromotionComparisonTable rows={comparisonRows(job, activeTargetSummary)} />

            {requiresConfirmation && (
              <Alert variant="destructive">
                <AlertDescription className="flex flex-col gap-2">
                  <span>
                    This candidate did not pass every automatic holdout promotion gate. Only
                    promote if you explicitly intend to override the quality gate.
                  </span>
                  <Switch
                    label="I understand and confirm promoting a non-qualifying candidate"
                    checked={confirmNonQualifying}
                    onToggle={() => setConfirmNonQualifying((prev) => !prev)}
                  />
                </AlertDescription>
              </Alert>
            )}

            {job.target === 'skills' && job.resolved_decision_model && (
              <p className={`${typeClass('body')} rounded-lg border p-3`}>
                Skill Selector requires its evaluated decision model · {job.resolved_decision_model}
              </p>
            )}

            {job.target === 'memory' && job.resolved_decision_model && (
              <div className="rounded-lg border p-3">
                <Switch
                  label={`Pin decision model to ${job.resolved_decision_model}`}
                  checked={pinDecisionModel}
                  onToggle={() => setPinDecisionModel((prev) => !prev)}
                />
                <p className={`${typeClass('caption')} mt-1 text-muted-foreground`}>
                  Applies <strong>only to {title}</strong> — it does not change global
                  workspace settings or overwrite the other ReAnchor target&apos;s pinned model.
                </p>
              </div>
            )}

            {promoteError && (
              <Alert variant="destructive">
                <AlertDescription>{promoteError}</AlertDescription>
              </Alert>
            )}
          </div>

          <AlertDialogFooter>
            <AlertDialogCancel disabled={promoting}>Cancel</AlertDialogCancel>
            <AlertDialogAction
              disabled={promoting || (requiresConfirmation && !confirmNonQualifying)}
              onClick={promote}
            >
              <Play className="size-3.5" aria-hidden="true" />
              {promoting ? 'Promoting…' : 'Promote live'}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </>
  )
}
