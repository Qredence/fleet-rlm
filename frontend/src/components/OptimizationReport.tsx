import { ExternalLink } from 'lucide-react'
import { useEffect, useState } from 'react'
import { PanelLoading } from '@/components/PanelStatus'
import { Alert, AlertDescription } from '@/components/ui/alert'
import { buttonVariants } from '@/components/ui/button'
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/components/ui/table'
import { errorMessage, percent, type FleetApi, type OptimizationCase, type OptimizationReport, type OptimizationRun } from '@/lib/api'
import { formatTimestamp } from '@/lib/relative-time'

const gain = ({ before, after = before }: OptimizationCase) => after - before

/** Cases that changed come first, then the ones that still fail. */
function byInterest(a: OptimizationCase, b: OptimizationCase) {
  return Number(gain(b) !== 0) - Number(gain(a) !== 0) || (a.after ?? a.before) - (b.after ?? b.before)
}

function summary(run: OptimizationRun, cases: OptimizationCase[]) {
  if (run.scores.after === undefined) {
    if (run.kind === 'optimize') return 'DSPy found no better version.'
    return `${cases.filter(({ before }) => before >= 100).length} of ${cases.length} held-out cases are right.`
  }
  const better = cases.filter((item) => gain(item) > 0).length
  const worse = cases.filter((item) => gain(item) < 0).length
  return `${better} better, ${worse} worse, ${cases.length - better - worse} same.`
}

export function OptimizationReportView({ api, run }: { api: FleetApi; run: OptimizationRun }) {
  const [report, setReport] = useState<OptimizationReport>()
  const [error, setError] = useState('')
  useEffect(() => {
    if (run.status === 'running') return
    const request = new AbortController()
    void api.getOptimization(run.id, request.signal).then((result) => {
      if (!request.signal.aborted) setReport(result)
    }).catch((failure) => {
      if (!request.signal.aborted) setError(errorMessage(failure))
    })
    return () => request.abort()
  }, [api, run.id, run.status])

  const compared = run.scores.after !== undefined
  return (
    <section aria-label="Run report" className="flex flex-col gap-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h2 className="text-base font-medium">{run.kind === 'optimize' ? 'Optimize' : 'Evaluate'}, {formatTimestamp(run.created_at)}</h2>
        {report?.mlflow_url && (
          <a href={report.mlflow_url} target="_blank" rel="noreferrer" className={buttonVariants({ variant: 'outline', size: 'sm' })}>
            Open in MLflow <ExternalLink data-icon="inline-end" />
          </a>
        )}
      </div>
      {(error || run.error) && <Alert variant="destructive"><AlertDescription className="wrap-anywhere">{error || run.error}</AlertDescription></Alert>}
      {run.status === 'running' && <p className="text-sm text-muted-foreground">The report appears when this run ends.</p>}
      {run.status !== 'running' && !report && !error && <PanelLoading label="Loading report" />}
      {report?.status === 'completed' && (
        <>
          <p className="text-sm">{summary(report, report.cases)}</p>
          <Table aria-label="Held-out cases">
            <TableHeader><TableRow>
              <TableHead>Case</TableHead><TableHead>{compared ? 'Before' : 'Score'}</TableHead>
              {compared && <TableHead>After</TableHead>}
              <TableHead className="max-sm:hidden">Feedback</TableHead>
            </TableRow></TableHeader>
            <TableBody>
              {report.cases.toSorted(byInterest).map((item, index) => (
                <TableRow key={item.id} index={index}>
                  <TableCell className="align-top wrap-anywhere">
                    <span className="line-clamp-3">{item.task}</span>
                    <span className="mt-1 block text-xs sm:hidden">{item.feedback}</span>
                  </TableCell>
                  <TableCell className="align-top tabular-nums">{percent(item.before)}</TableCell>
                  {compared && <TableCell className="align-top tabular-nums">{percent(item.after)}</TableCell>}
                  <TableCell className="align-top wrap-anywhere max-sm:hidden">{item.feedback}</TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
          {report.changes.length > 0 && (
            <>
              <h3 className="text-sm font-medium">What changed</h3>
              <dl className="flex flex-col gap-4 text-sm">
                {report.changes.map(({ name, before, after }) => (
                  <div key={name} className="flex flex-col gap-2">
                    <dt className="font-medium">{name}</dt>
                    <dd className="grid gap-2 sm:grid-cols-2">
                      {[['Before', before], ['After', after]].map(([label, value]) => (
                        <div key={label} className="min-w-0 rounded-lg border p-3">
                          <span className="text-xs text-muted-foreground">{label}</span>
                          <p className="max-h-80 overflow-y-auto whitespace-pre-wrap wrap-anywhere">{value ?? 'Not set'}</p>
                        </div>
                      ))}
                    </dd>
                  </div>
                ))}
              </dl>
            </>
          )}
        </>
      )}
    </section>
  )
}
