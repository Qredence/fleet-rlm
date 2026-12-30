import { Trash2, Upload } from 'lucide-react'
import { useEffect, useReducer, useRef, useState } from 'react'
import { Link, useSearchParams } from 'react-router'
import { IconButton } from '@/components/IconButton'
import { OptimizationReportView } from '@/components/OptimizationReport'
import { PageHeader } from '@/components/PageHeader'
import { PanelLoading } from '@/components/PanelStatus'
import { RemoveKnowledgeDialog, type Removal } from '@/components/RemoveKnowledgeDialog'
import { ModelSelector } from '@/components/agent/ModelSelector'
import { Alert, AlertDescription } from '@/components/ui/alert'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Tabs, TabsItem, TabsPanel } from '@/components/ui/fluid-tabs'
import { ScrollArea } from '@/components/ui/scroll-area'
import { Select, SelectContent, SelectGroup, SelectItem, SelectTrigger } from '@/components/ui/select'
import { Table, TableBody, TableCell, TableEmpty, TableHead, TableHeader, TableRow } from '@/components/ui/table'
import { ToggleGroup, ToggleGroupItem } from '@/components/ui/toggle-group'
import { errorMessage, percent, type FleetApi, type OptimizationOverview, type OptimizationRun, type Program } from '@/lib/api'
import { formatTimestamp } from '@/lib/relative-time'

const PROGRAMS: { id: Program; label: string; about: string }[] = [
  { id: 'agent', label: 'Agent', about: 'The instructions that guide every answer. GEPA rewrites them from the cases that went wrong.' },
  { id: 'skills', label: 'Skill selector', about: 'Picks the Skills for a message. ReAnchor tunes how sure it must be.' },
  { id: 'memory', label: 'Memory gate', about: 'Decides what to remember after a turn. ReAnchor tunes how sure it must be.' },
]
const BUILTIN = 'builtin'
const STATUS = { running: 'Running', completed: 'Done', failed: 'Failed', cancelled: 'Cancelled' }

/** Reads the page again every 3 seconds while a run is under way. */
function useOptimizations(api: FleetApi) {
  const [overview, setOverview] = useState<OptimizationOverview>()
  const [error, setError] = useState('')
  const [attempt, refresh] = useReducer((value: number) => value + 1, 0)
  useEffect(() => {
    const request = new AbortController()
    let timer: number | undefined
    let running = false
    async function load() {
      try {
        const next = await api.getOptimizations(request.signal)
        if (request.signal.aborted) return
        setOverview(next)
        setError('')
        running = next.runs.some(({ status }) => status === 'running')
      } catch (failure) {
        if (request.signal.aborted) return
        setError(errorMessage(failure))
      }
      if (running) timer = window.setTimeout(load, 3000)
    }
    void load()
    return () => {
      request.abort()
      window.clearTimeout(timer)
    }
  }, [api, attempt])
  return { overview, error, refresh }
}

/** The latest held-out score of the version chats use, measured on the model they use. */
function scoreInUse(runs: OptimizationRun[], inUse: OptimizationRun | undefined, model: string) {
  const run = runs.find(({ id, status, settings }) => status === 'completed' && settings.model === model
    && (id === inUse?.id || settings.version === (inUse?.id ?? null)))
  if (!run) return 'Not scored yet'
  const score = run.id === inUse?.id ? run.scores.after : run.scores.before
  return `Held-out score ${percent(score)} (${run.scores.cases} cases, ${run.dataset})`
}

function ignoredVersionMessage(reason?: string) {
  if (reason === 'model_unavailable') return 'Chats skip this version. Choose an available, fixed decision model in Settings.'
  if (reason === 'model_mismatch') return 'Chats skip this version because it was tuned for another decision model. Switch back to that model in Settings or run Optimize again.'
  return 'Chats skip this version because its calibration is outdated or invalid. Run Optimize and select the new version.'
}

function progressText({ progress: { stage, total, cases } }: OptimizationRun) {
  if (!stage) return 'Starting…'
  return total ? `${stage}: ${cases} of ${total} cases` : `${stage}: ${cases} cases scored`
}

export function OptimizationPage({ api }: { api: FleetApi }) {
  const [params, setParams] = useSearchParams()
  const { overview, error, refresh } = useOptimizations(api)
  const selected = Math.max(0, PROGRAMS.findIndex(({ id }) => id === params.get('program')))
  return (
    <>
      <PageHeader title="Optimization" />
      <ScrollArea className="min-h-0 flex-1">
        <section aria-label="Optimization" className="mx-auto flex w-full max-w-5xl flex-col gap-5 p-4 sm:p-7">
          <Tabs idPrefix="optimize" aria-label="Program" selectedIndex={selected}
            onSelect={(index) => setParams({ program: PROGRAMS[index].id })}>
            {PROGRAMS.map(({ id, label }, index) => <TabsItem key={id} index={index} label={label} />)}
          </Tabs>
          {error && (
            <Alert variant="destructive">
              <AlertDescription className="flex flex-wrap items-center justify-between gap-2">
                {error} <Button size="sm" variant="outline" onClick={refresh}>Retry</Button>
              </AlertDescription>
            </Alert>
          )}
          {PROGRAMS.map(({ id, about }, index) => (
            <TabsPanel key={id} index={index} selectedIndex={selected} idPrefix="optimize">
              <div className="flex flex-col gap-5">
                <p className="text-sm text-muted-foreground">{about}</p>
                {overview
                  ? <ProgramPanel api={api} program={id} overview={overview} openRun={params.get('run')} refresh={refresh} />
                  : !error && <PanelLoading label="Loading optimization" />}
              </div>
            </TabsPanel>
          ))}
        </section>
      </ScrollArea>
    </>
  )
}

function ProgramPanel({ api, program, overview, openRun, refresh }: {
  api: FleetApi
  program: Program
  overview: OptimizationOverview
  openRun: string | null
  refresh: () => void
}) {
  const [chosen, setChosen] = useState(BUILTIN)
  const [model, setModel] = useState<string | null>(null)
  const [budget, setBudget] = useState('light')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [removal, setRemoval] = useState<Removal | null>(null)
  const upload = useRef<HTMLInputElement>(null)
  const uploadButton = useRef<HTMLButtonElement>(null)

  const runs = overview.runs.filter((run) => run.program === program)
  const running = overview.runs.find(({ status }) => status === 'running')
  const inUse = runs.find(({ active }) => active)
  const opened = runs.find(({ id }) => id === openRun)
  const datasets = overview.datasets.filter((item) => item.program === program)
  const dataset = datasets.find(({ id }) => id === chosen)

  async function act(work: () => Promise<unknown>) {
    setBusy(true)
    setError('')
    try {
      await work()
      refresh()
    } catch (failure) {
      setError(errorMessage(failure))
    } finally {
      setBusy(false)
    }
  }
  const start = (kind: OptimizationRun['kind']) =>
    act(() => api.startOptimization({ program, kind, budget, dataset_id: dataset?.id ?? null, model }))

  return (
    <>
      <div className="flex flex-wrap items-center gap-x-6 gap-y-2 rounded-lg border p-4 text-sm">
        <p>In use: <strong className="weight-semibold">{inUse ? `version of ${formatTimestamp(inUse.created_at)}` : 'default'}</strong></p>
        <p className="text-muted-foreground">{scoreInUse(runs, inUse, overview.models[program])}</p>
        {inUse && (
          <Button size="sm" variant="outline" className="sm:ml-auto" disabled={busy}
            onClick={() => void act(() => api.chooseVersion(program, null))}>Back to default</Button>
        )}
      </div>
      {overview.ignored.includes(program) && (
        <Alert variant="destructive"><AlertDescription>
          {ignoredVersionMessage(overview.ignored_reasons?.[program])}
        </AlertDescription></Alert>
      )}

      <div className="flex flex-wrap items-end gap-4">
        <div className="flex min-w-0 flex-col gap-1.5">
          <span className="text-xs text-muted-foreground">Dataset</span>
          <div className="flex items-center gap-2">
            <Select value={dataset?.id ?? BUILTIN} onValueChange={setChosen}>
              <SelectTrigger aria-label="Dataset" className="w-52" />
              <SelectContent><SelectGroup>
                <SelectItem index={0} value={BUILTIN}>Built-in cases</SelectItem>
                {datasets.map(({ id, name }, index) => <SelectItem key={id} index={index + 1} value={id}>{name}</SelectItem>)}
              </SelectGroup></SelectContent>
            </Select>
            <input ref={upload} type="file" accept=".jsonl" hidden aria-label="Dataset file" onChange={(event) => {
              const file = event.target.files?.[0]
              event.target.value = ''
              if (file) void act(async () => setChosen((await api.uploadDataset(program, file)).id))
            }} />
            <Button ref={uploadButton} variant="outline" disabled={busy} onClick={() => upload.current?.click()}>
              <Upload data-icon="inline-start" /> Upload
            </Button>
            {dataset && (
              <IconButton label={`Delete ${dataset.name}`} size="icon" onClick={() => setRemoval({
                title: `Delete “${dataset.name}”?`,
                description: 'This permanently deletes the dataset. Runs that used it stay.',
                run: async () => {
                  await api.deleteDataset(dataset.id)
                  refresh()
                },
              })}><Trash2 /></IconButton>
            )}
          </div>
        </div>
        <div className="flex min-w-0 flex-col gap-1.5">
          <span className="text-xs text-muted-foreground">{program === 'agent' ? 'Model' : 'Decision model, set in Settings'}</span>
          {program === 'agent'
            ? <ModelSelector api={api} model={model} disabled={busy || !!running} saving={false} onChange={setModel} />
            : <span className="flex h-8 items-center text-sm wrap-anywhere">{modelName(overview.models[program])}</span>}
        </div>
        {program === 'agent' && (
          <div className="flex flex-col gap-1.5">
            <span className="text-xs text-muted-foreground">Budget for Optimize</span>
            <ToggleGroup aria-label="Budget" variant="outline" value={[budget]}
              onValueChange={([value]) => { if (value) setBudget(value) }}>
              <ToggleGroupItem value="quick">Quick</ToggleGroupItem>
              <ToggleGroupItem value="light">Light</ToggleGroupItem>
              <ToggleGroupItem value="medium">Medium</ToggleGroupItem>
              <ToggleGroupItem value="heavy">Heavy</ToggleGroupItem>
            </ToggleGroup>
          </div>
        )}
        <div className="flex gap-2">
          <Button variant="outline" disabled={busy || !!running} onClick={() => void start('evaluate')}>Evaluate</Button>
          <Button disabled={busy || !!running} onClick={() => void start('optimize')}>Optimize</Button>
        </div>
      </div>
      {error && <Alert variant="destructive"><AlertDescription>{error}</AlertDescription></Alert>}
      <div role="status">
        {running && (
          <div className="flex flex-wrap items-center gap-3 text-sm">
            <span className="shimmer motion-reduce:shimmer-none">
              {running.program !== program && `${PROGRAMS.find(({ id }) => id === running.program)?.label}: `}{progressText(running)}
            </span>
            <Button size="sm" variant="outline" disabled={busy} onClick={() => void act(() => api.cancelOptimization(running.id))}>Cancel run</Button>
          </div>
        )}
      </div>

      <Table aria-label="Runs">
        <TableHeader><TableRow>
          <TableHead>Run</TableHead><TableHead className="max-sm:hidden">Dataset</TableHead>
          <TableHead>Score</TableHead><TableHead>Status</TableHead><TableHead><span className="sr-only">Version</span></TableHead>
        </TableRow></TableHeader>
        <TableBody>
          {runs.map((run, index) => (
            <TableRow key={run.id} index={index}>
              <TableCell>
                <Link to={{ search: `?program=${program}&run=${run.id}` }} replace aria-current={run.id === openRun || undefined}
                  className="rounded-sm text-foreground underline-offset-4 outline-none hover:underline focus-visible:ring-2 focus-visible:ring-ring aria-[current]:underline">
                  {run.kind === 'optimize' ? 'Optimize' : 'Evaluate'}, {formatTimestamp(run.created_at)}
                </Link>
              </TableCell>
              <TableCell className="max-sm:hidden">{run.dataset}</TableCell>
              <TableCell className="tabular-nums">
                {percent(run.scores.before)}{run.scores.after !== undefined && ` → ${percent(run.scores.after)}`}
              </TableCell>
              <TableCell>{STATUS[run.status]}</TableCell>
              <TableCell className="text-right">
                {run.active ? <Badge variant="secondary">In use</Badge> : run.scores.after !== undefined && (
                  <Button size="sm" variant="outline" disabled={busy} onClick={() => void act(() => api.chooseVersion(program, run.id))}>Use this version</Button>
                )}
              </TableCell>
            </TableRow>
          ))}
          {!runs.length && <TableEmpty columns={5} title="No runs yet" description="Evaluate scores the version in use. Optimize looks for a better one." />}
        </TableBody>
      </Table>
      {opened && <OptimizationReportView key={`${opened.id} ${opened.status}`} api={api} run={opened} />}
      <RemoveKnowledgeDialog removal={removal} onClose={() => setRemoval(null)} finalFocus={() => uploadButton.current} />
    </>
  )
}

function modelName(model: string) {
  return model.replace(/^provider\/[^/]+\//, '')
}
