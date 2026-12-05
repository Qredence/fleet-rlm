import { DataTable, DataTablePagination, useDataTable, type ColumnDef } from '@/components/ui/data-table'
import { Input } from '@/components/ui/input'
import type { MemoryEvaluationArm, MemoryEvaluationReport as EvaluationReport } from '@/lib/api'

type Row = EvaluationReport['rows'][number]
type TestedArm = Exclude<MemoryEvaluationArm, 'baseline'>
type Pair = { baseline: Row; tested: Row }
type EvaluationCheck = 'correct' | 'supported' | 'probe_ok'

const armLabels = { baseline: 'No memory', current: 'Tested text', proposal: 'GEPA proposal' }
const number = new Intl.NumberFormat('en')
const decimal = new Intl.NumberFormat('en', { maximumFractionDigits: 1 })

function caseName(id: string) {
  return id.charAt(0).toUpperCase() + id.slice(1)
}

function total(rows: Row[], metric: 'provider_requests' | 'reused' | 'model_calls' | 'tokens') {
  if (!rows.length || rows.some((row) => row[metric] == null)) return undefined
  return rows.reduce((sum, row) => sum + (row[metric] ?? 0), 0)
}

function median(values: number[]) {
  if (!values.length) return undefined
  const sorted = [...values].sort((a, b) => a - b)
  const index = Math.floor(sorted.length / 2)
  return sorted.length % 2 ? sorted[index] : (sorted[index - 1] + sorted[index]) / 2
}

function relevantSeconds(rows: Row[]) {
  const ms = median(rows.filter((row) => row.applicable === true).flatMap((row) => row.elapsed_ms ?? []))
  return ms == null ? undefined : decimal.format(ms / 1000) + ' s'
}

function stats(rows: Row[]) {
  const completed = rows.filter((row) => !row.missing)
  const passed = completed.filter((row) => row.correct && row.supported && row.probe_ok !== false)
  return {
    passing: passed.length + '/' + rows.length,
    requests: total(completed, 'provider_requests'),
    reopens: total(completed, 'reused'),
    calls: total(completed, 'model_calls'),
    tokens: total(completed, 'tokens'),
    duration: relevantSeconds(completed),
  }
}

function pairRuns(baseline: Row[], tested: Row[]) {
  const key = (row: Row) => row.case + ':' + row.repeat
  const references = new Map(baseline.map((row) => [key(row), row]))
  return tested.flatMap((row) => {
    const reference = references.get(key(row))
    return reference && !reference.missing && !row.missing ? [{ baseline: reference, tested: row }] : []
  })
}

function checkLosses(pairs: Pair[], check: EvaluationCheck) {
  return pairs.filter(({ baseline, tested }) => baseline[check] === true && tested[check] === false)
}

function caseRuns(pairs: Pair[]) {
  const labels = pairs.slice(0, 3).map(({ tested }) => caseName(tested.case) + ' (run ' + tested.repeat + ')')
  const remaining = pairs.length - labels.length
  return labels.join(', ') + (remaining ? ' and ' + remaining + ' more' : '')
}

function RegressionFindings({ pairs }: { pairs: Pair[] }) {
  const answers = checkLosses(pairs, 'correct')
  const sources = checkLosses(pairs, 'supported')
  const probes = checkLosses(pairs, 'probe_ok')
  return (
    <>
      {answers.length > 0 && (
        <li>The answer check regressed on <strong>{caseRuns(answers)}</strong>.
          {answers.every(({ tested }) => tested.supported === true) && ' The source check still passed.'}
        </li>
      )}
      {sources.length > 0 && (
        <li>The source check regressed on <strong>{caseRuns(sources)}</strong>.</li>
      )}
      {probes.length > 0 && (
        <li>The requested first open was skipped on <strong>{caseRuns(probes)}</strong>.</li>
      )}
    </>
  )
}

type RequestPair = { case: string; applicable: boolean; baseline: number; tested: number }

function requestMedians(pairs: RequestPair[]) {
  const byCase = new Map<string, RequestPair[]>()
  for (const pair of pairs) {
    if (!pair.applicable) continue
    const group = byCase.get(pair.case)
    if (group) group.push(pair)
    else byCase.set(pair.case, [pair])
  }

  const improved = [...byCase.values()].filter((group) => {
    const before = median(group.map((pair) => pair.baseline))
    const after = median(group.map((pair) => pair.tested))
    return before !== undefined && after !== undefined && after < before
  })
  return { improved: improved.length, total: byCase.size }
}

function RequestFinding({ pairs, benchmark }: { pairs: Pair[]; benchmark: string }) {
  const measured = pairs.flatMap(({ baseline, tested }) => {
    if (baseline.provider_requests == null || tested.provider_requests == null) return []
    return [{
      case: tested.case, applicable: tested.applicable === true,
      baseline: baseline.provider_requests, tested: tested.provider_requests,
    }]
  })
  if (!measured.length) return null
  const net = measured.reduce((sum, pair) => sum + pair.baseline - pair.tested, 0)
  const medians = requestMedians(measured)
  return (
    <li>
      {net === 0 ? 'Total provider requests stayed the same.' :
        number.format(Math.abs(net)) + (net > 0 ? ' fewer provider requests overall.' : ' more provider requests overall.')}
      {medians.total > 0 && (
        <> The median fell on <strong>{medians.improved} of {medians.total} relevant cases</strong>.</>
      )}
      {benchmark === 'web-truncation-v1' && medians.total >= 2 && medians.improved < 2 &&
        ' An efficiency gain requires lower medians on two relevant cases at equal answer quality.'}
    </li>
  )
}

function RecallFinding({ report, arm }: { report: EvaluationReport; arm: TestedArm }) {
  const recall = report.recall[arm]
  if (!recall) return null
  const applicability = new Map(report.rows.map((row) => [row.case, row.applicable]))
  const measured = Object.entries(recall).filter(([id]) => applicability.get(id) !== undefined)
  const relevant = measured.filter(([id]) => applicability.get(id))
  const controls = measured.filter(([id]) => applicability.get(id) === false)
  const matches = relevant.filter(([, result]) => result.supplied)
  const falseMatches = controls.filter(([, result]) => result.supplied)
  const displaced = measured.filter(([, result]) => !result.preserved)
  return (
    <li>
      <strong>Global recall</strong> supplied the memory on {matches.length}/{relevant.length} relevant cases
      {' '}and {falseMatches.length}/{controls.length} controls.
      {falseMatches.length > 0 && (
        <> Control recalls included <strong>{falseMatches.map(([id]) => caseName(id)).join(', ')}</strong>.
          {' '}Global approval requires zero control recalls.</>
      )}
      {displaced.length > 0 && <> Required competing memories were displaced on {displaced.map(([id]) => caseName(id)).join(', ')}.</>}
    </li>
  )
}

function formatMetric(value: string | number | undefined) {
  return typeof value === 'number' ? number.format(value) : value ?? '—'
}

function ComparisonMetrics({ baseline, tested }: { baseline: Row[]; tested: Row[] }) {
  const before = stats(baseline)
  const after = stats(tested)
  const metrics = [
    ['Passing answers', before.passing, after.passing],
    ['Provider requests', before.requests, after.requests],
    ['Cached reopens', before.reopens, after.reopens],
    ['Model calls', before.calls, after.calls],
    ['Reported tokens', before.tokens, after.tokens],
    ['Median time on relevant cases', before.duration, after.duration],
  ] as const
  return (
    <dl className="grid grid-cols-2 gap-x-4 gap-y-3 sm:grid-cols-3">
      {metrics.filter(([, before, after]) => before !== undefined || after !== undefined).map(([label, before, after]) => (
        <div key={label}>
          <dt className="text-xs text-muted-foreground">{label}</dt>
          <dd className="mt-0.5 font-medium tabular-nums">{formatMetric(before)} → {formatMetric(after)}</dd>
        </div>
      ))}
    </dl>
  )
}

function EvaluationInsights({ report, arm }: { report: EvaluationReport; arm: TestedArm }) {
  const baseline = report.rows.filter((row) => row.arm === 'baseline')
  const tested = report.rows.filter((row) => row.arm === arm)
  const result = report.results[arm]
  const pairs = pairRuns(baseline, tested)
  if (!tested.length || !baseline.length) return null
  return (
    <div className="flex min-w-0 flex-col gap-3">
      <div>
        <h3 className="font-medium">Evaluation insights</h3>
        <p className="text-xs text-muted-foreground">
          {armLabels.baseline} compared with {armLabels[arm].toLowerCase()} · {pairs.length} paired runs in fixed web replay
        </p>
      </div>
      <ComparisonMetrics baseline={baseline} tested={tested} />
      <ul className="list-disc pl-5 text-muted-foreground">
        {result?.verdict === 'Inconclusive' && <li>Some evidence is incomplete. A complete comparison is required for Global approval.</li>}
        <RegressionFindings pairs={pairs} />
        <RequestFinding pairs={pairs} benchmark={report.benchmark} />
        <RecallFinding report={report} arm={arm} />
        {result?.controls_passed === false && <li>At least one control failed its evaluation checks.</li>}
      </ul>
      <p className="text-xs text-muted-foreground">
        GEPA ran {report.search_cases} search cases.
        {report.versions.proposal ? ' The selected rewrite went through the same held-out comparison.' :
          result?.verdict !== 'Inconclusive' && ' GEPA kept the original wording after validation.'}
      </p>
    </div>
  )
}

function verdict(passed: boolean | undefined, incomplete?: boolean) {
  return incomplete ? 'Incomplete' : passed == null ? '—' : passed ? 'Pass' : 'Fail'
}

const columns: ColumnDef<Row>[] = [
  { id: 'case', header: 'Case / run', filterFn: 'includesString', accessorFn: (row) => caseName(row.case) + ' / ' + row.repeat },
  { id: 'version', header: 'Version', accessorFn: (row) => armLabels[row.arm] },
  { id: 'answer', header: 'Answer', accessorFn: (row) => verdict(row.correct, row.missing) },
  { id: 'source', header: 'Source', accessorFn: (row) => verdict(row.supported) },
  { id: 'firstOpen', header: 'First open', accessorFn: (row) => verdict(row.probe_ok) },
  { accessorKey: 'provider_requests', header: 'Requests' },
  { accessorKey: 'repeat_attempts', header: 'Repeat opens' },
  { accessorKey: 'model_calls', header: 'Model calls' },
  { accessorKey: 'tokens', header: 'Tokens', cell: ({ row }) => formatMetric(row.original.tokens ?? undefined) },
  { accessorKey: 'elapsed_ms', header: 'Turn time', cell: ({ row }) =>
    row.original.elapsed_ms == null ? '—' : decimal.format(row.original.elapsed_ms / 1000) + ' s' },
]

function EvidenceTable({ rows }: { rows: Row[] }) {
  const table = useDataTable({
    data: rows, columns, getRowId: (row) => row.case + ':' + row.repeat + ':' + row.arm,
  })
  const caseColumn = table.getColumn('case')
  if (!caseColumn) return null
  return (
    <div className="flex min-w-0 flex-col gap-2">
      <Input className="max-w-56" aria-label="Filter by case" placeholder="Filter by case"
        value={String(caseColumn.getFilterValue() ?? '')}
        onChange={(event) => caseColumn.setFilterValue(event.target.value)} />
      <DataTable table={table} size="compact" label="Evaluation runs" />
      <DataTablePagination table={table} />
    </div>
  )
}

function EvaluationEvidence({ report, proposalVisible }: { report: EvaluationReport; proposalVisible: boolean }) {
  return (
    <details className="min-w-0">
      <summary className="cursor-pointer font-medium">Evaluation evidence · {report.holdout_cases} held-out runs</summary>
      <div className="mt-2 flex min-w-0 flex-col gap-3">
        <p className="text-xs text-muted-foreground">{report.benchmark}</p>
        {(['current', 'proposal'] as const)
          .filter((arm) => report.versions[arm] && (arm !== 'proposal' || !proposalVisible)).map((arm) => (
          <div key={arm}>
            <p><strong>{armLabels[arm]}</strong> · {report.results[arm]?.verdict ?? 'Inconclusive'}</p>
            <p className="whitespace-pre-wrap break-words text-muted-foreground">{report.versions[arm]}</p>
          </div>
        ))}
        <EvidenceTable rows={report.rows} />
      </div>
    </details>
  )
}

export function MemoryEvaluationReport({ report, testedArm }: {
  report: EvaluationReport
  testedArm?: MemoryEvaluationArm
}) {
  const proposalVisible = testedArm === 'current' && Boolean(report.versions.proposal)
  return (
    <>
      {testedArm && testedArm !== 'baseline' && <EvaluationInsights report={report} arm={testedArm} />}
      {proposalVisible && (
        <div>
          <h3 className="font-medium">GEPA proposal · {report.results.proposal?.verdict ?? 'Inconclusive'}</h3>
          <p className="whitespace-pre-wrap break-words text-muted-foreground">{report.versions.proposal}</p>
        </div>
      )}
      <EvaluationEvidence report={report} proposalVisible={proposalVisible} />
    </>
  )
}
