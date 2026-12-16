import { Brain, Check, ChevronDown, Pencil, RefreshCw, Trash2, Undo2 } from 'lucide-react'
import { useCallback, useEffect, useId, useRef, useState } from 'react'
import { Link, useSearchParams } from 'react-router'
import { PageHeader } from '@/components/PageHeader'
import { MemoryEvaluationReport } from '@/components/memories/MemoryEvaluationReport'
import { Alert, AlertDescription } from '@/components/ui/alert'
import {
  AlertDialog, AlertDialogCancel, AlertDialogContent, AlertDialogDescription, AlertDialogFooter,
  AlertDialogHeader, AlertDialogTitle, AlertDialogTrigger,
} from '@/components/ui/alert-dialog'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import {
  DropdownMenu, DropdownMenuContent, DropdownMenuRadioGroup, DropdownMenuRadioItem, DropdownMenuTrigger,
} from '@/components/ui/dropdown-menu'
import { Empty, EmptyDescription, EmptyHeader, EmptyMedia, EmptyTitle } from '@/components/ui/empty'
import { Field, FieldGroup, FieldLabel } from '@/components/ui/field'
import { Input } from '@/components/ui/input'
import { Item, ItemContent, ItemGroup } from '@/components/ui/item'
import { ScrollArea } from '@/components/ui/scroll-area'
import { Skeleton } from '@/components/ui/skeleton'
import { Textarea } from '@/components/ui/textarea'
import { ToggleGroup, ToggleGroupItem } from '@/components/ui/toggle-group'
import { Tooltip, TooltipContent, TooltipTrigger } from '@/components/ui/tooltip'
import { errorMessage, type FleetApi, type Memory, type MemoryEdit, type MemoryEvaluationArm, type MemoryEvaluationJob, type MemoryFilters, type Session } from '@/lib/api'

const followUpDelays = [2500, 6000]
const memoryLimit = 100

const memoryKinds = { '': 'All kinds', fact: 'Facts', procedure: 'Procedures' }
const memoryScopes = { '': 'All scopes', global: 'Global scope', session: 'Session or project scope' }
const scopeLabels = { global: 'Global scope', project: 'Project scope', session: 'Session scope' } as const

function MemoryFilter({ label, value, options, onChange }: {
  label: string
  value: string
  options: Record<string, string>
  onChange: (value: string) => void
}) {
  return (
    <DropdownMenu>
      <DropdownMenuTrigger render={<Button variant="outline" size="sm" aria-label={`${label}: ${options[value]}`} />}>
        {options[value]}<ChevronDown data-icon="inline-end" />
      </DropdownMenuTrigger>
      <DropdownMenuContent>
        <DropdownMenuRadioGroup value={value} onValueChange={onChange}>
          {Object.entries(options).map(([key, title]) => (
            <DropdownMenuRadioItem closeOnClick key={key} value={key}>{title}</DropdownMenuRadioItem>
          ))}
        </DropdownMenuRadioGroup>
      </DropdownMenuContent>
    </DropdownMenu>
  )
}

export function MemoriesPage({ api, sessions, completedAt }: {
  api: FleetApi
  sessions: Session[]
  completedAt: number
}) {
  const [params, setParams] = useSearchParams()
  const source = params.get('session_id') ?? ''
  const q = (params.get('q') ?? '').trim().slice(0, 200)
  const kindParam = params.get('kind')
  const kind = kindParam === 'fact' || kindParam === 'procedure' ? kindParam : undefined
  const scopeParam = params.get('scope')
  const scope = scopeParam === 'global' || scopeParam === 'session' ? scopeParam : undefined
  const memoryId = params.get('memory_id') ?? ''
  const approval = params.get('approved')
  const approved = approval === 'true' ? true : approval === 'false' ? false : undefined
  const sourceSession = sessions.find(({ id }) => id === source)
  const sourceLabel = sourceSession?.title ?? (source ? 'Linked session' : 'Any source session')
  const searchId = useId()

  function changeFilter(key: string, value: string) {
    const next = new URLSearchParams(params)
    next.delete('memory_id')
    if (value) next.set(key, value)
    else next.delete(key)
    setParams(next)
  }

  return (
    <>
      <PageHeader title="Memories" />
      <ScrollArea className="min-h-0 flex-1">
        <section className="mx-auto flex w-full max-w-4xl flex-col gap-5 p-4 sm:p-7" aria-label="Memory review">
          <form className="flex flex-wrap items-end gap-2" key={q} onSubmit={(event) => {
            event.preventDefault()
            changeFilter('q', String(new FormData(event.currentTarget).get('q') ?? '').trim())
          }}>
            <Field className="w-full sm:max-w-sm">
              <FieldLabel htmlFor={searchId}>Search memories</FieldLabel>
              <Input id={searchId} name="q" type="search" defaultValue={q} maxLength={200} />
            </Field>
            <Button type="submit" variant="outline">Search</Button>
            {q && <Button type="button" variant="ghost" onClick={() => changeFilter('q', '')}>Clear search</Button>}
          </form>
          <div className="flex flex-wrap items-center gap-2">
            <DropdownMenu>
              <DropdownMenuTrigger render={<Button variant="outline" size="sm" className="max-w-full" aria-label={`Source session: ${sourceLabel}`} />}>
                <span className="truncate">{sourceLabel}</span><ChevronDown data-icon="inline-end" />
              </DropdownMenuTrigger>
              <DropdownMenuContent className="max-w-[min(20rem,calc(100vw-2rem))]">
                <DropdownMenuRadioGroup value={source} onValueChange={(value) => changeFilter('session_id', value)}>
                  <DropdownMenuRadioItem closeOnClick value="">Any source session</DropdownMenuRadioItem>
                  {source && !sourceSession && <DropdownMenuRadioItem closeOnClick value={source}>Linked session</DropdownMenuRadioItem>}
                  {sessions.map(({ id, title }) => <DropdownMenuRadioItem closeOnClick key={id} value={id}><span className="truncate">{title}</span></DropdownMenuRadioItem>)}
                </DropdownMenuRadioGroup>
              </DropdownMenuContent>
            </DropdownMenu>
            <MemoryFilter label="Recall scope" value={scope ?? ''} options={memoryScopes}
              onChange={(value) => changeFilter('scope', value)} />
            <MemoryFilter label="Memory kind" value={kind ?? ''} options={memoryKinds}
              onChange={(value) => changeFilter('kind', value)} />
            <ToggleGroup
              aria-label="Filter by approval" variant="outline" size="sm"
              value={[approval === 'true' || approval === 'false' ? approval : 'all']}
              onValueChange={([value]) => { if (value) changeFilter('approved', value === 'all' ? '' : value) }}
            >
              <ToggleGroupItem value="all">All statuses</ToggleGroupItem>
              <ToggleGroupItem value="false">Pending</ToggleGroupItem>
              <ToggleGroupItem value="true">Approved</ToggleGroupItem>
            </ToggleGroup>
          </div>
          <MemoryList
            key={JSON.stringify([source, scope, kind, approved, memoryId, q])} api={api}
            source={source} scope={scope} kind={kind} q={q} approved={approved}
            memoryId={memoryId} onShowAll={() => changeFilter('memory_id', '')}
            sessions={sessions} completedAt={completedAt}
          />
        </section>
      </ScrollArea>
    </>
  )
}

function MemoryList({ api, source, scope, kind, q, approved, memoryId, onShowAll, sessions, completedAt }: {
  api: FleetApi
  source: string
  scope: MemoryFilters['scope']
  kind: MemoryFilters['kind']
  q: string
  approved?: boolean
  memoryId: string
  onShowAll: () => void
  sessions: Session[]
  completedAt: number
}) {
  const [rows, setRows] = useState<Memory[] | null>(null)
  const [next, setNext] = useState<string>()
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')
  const [attempt, retry] = useState(0)
  const request = useRef<AbortController | null>(null)
  const followUp = useRef(true)

  const load = useCallback(async (before_id?: string) => {
    request.current?.abort()
    const controller = new AbortController()
    request.current = controller
    try {
      const filters = {
        session_id: source || undefined, scope, kind, q, memory_id: memoryId || undefined,
        approved, before_id, limit: q || memoryId ? memoryLimit : memoryLimit + 1,
      }
      const items = await api.listMemories(filters, controller.signal)
      if (controller.signal.aborted) return
      setError('')
      const page = items.slice(0, memoryLimit)
      setRows((current) => before_id ? [...(current ?? []), ...page] : page)
      setNext(items.length > memoryLimit ? page.at(-1)?.id : undefined)
    } catch (failure) {
      if (!controller.signal.aborted) setError(errorMessage(failure))
    } finally {
      if (!controller.signal.aborted) setLoading(false)
    }
  }, [api, source, scope, kind, q, memoryId, approved])

  useEffect(() => {
    followUp.current = true
    const elapsed = Date.now() - completedAt
    const timers = [0, ...followUpDelays.filter((delay) => delay > elapsed).map((delay) => delay - elapsed)]
      .map((delay) => window.setTimeout(() => { if (followUp.current) void load() }, delay))
    return () => {
      request.current?.abort()
      timers.forEach((timer) => window.clearTimeout(timer))
    }
  }, [load, attempt, completedAt])

  function updateRow(id: string, changed: Memory | null) {
    // Re-run ranked search after edits; the content may no longer match or may change rank.
    if (q) {
      followUp.current = false
      if (!changed) setRows((current) => current?.filter((row) => row.id !== id) ?? null)
      void load()
      return
    }
    const global = changed && (changed.source_run_id
      ? changed.approved && changed.procedure_scope === 'global' : !changed.session_id && !changed.project_id)
    const keep = changed && (approved === undefined || approved === changed.approved)
      && (!scope || global === (scope === 'global'))
    request.current?.abort()
    setLoading(false)
    setRows((current) => current?.flatMap((row) => row.id !== id ? [row] : keep ? [changed] : []) ?? null)
  }

  return (
    <>
      <div className="flex items-center justify-between gap-2">
        {memoryId ? (
          <Button variant="outline" size="sm" onClick={onShowAll}>Show all in this scope</Button>
        ) : <p className="text-xs text-muted-foreground">
          {q ? `Showing up to ${memoryLimit} matches by relevance.` : 'Newest memories first.'}
        </p>}
        <Tooltip>
          <TooltipTrigger render={<Button variant="ghost" size="icon-sm" aria-label="Refresh memories" onClick={() => retry((value) => value + 1)} />}>
            <RefreshCw />
          </TooltipTrigger>
          <TooltipContent>Refresh memories</TooltipContent>
        </Tooltip>
      </div>
      {error && <Alert variant="destructive"><AlertDescription>{error}</AlertDescription></Alert>}
      {rows === null ? (
        !error && (
          <div role="status" aria-label="Loading memories" className="grid gap-3">
            <Skeleton className="h-28 w-full motion-reduce:animate-none" />
            <Skeleton className="h-28 w-full motion-reduce:animate-none" />
          </div>
        )
      ) : !rows.length ? (
        <Empty className="border">
          <EmptyHeader>
            <EmptyMedia variant="icon"><Brain /></EmptyMedia>
            <EmptyTitle>{memoryId ? 'Memory unavailable' : 'No memories found'}</EmptyTitle>
            {!memoryId && <EmptyDescription>{source || scope || kind || q || approved !== undefined ? 'Change the filters to see more memories.' : 'Memory candidates appear here after conversations.'}</EmptyDescription>}
          </EmptyHeader>
        </Empty>
      ) : (
        <ItemGroup aria-label="Memories">
          {rows.map((memory) => (
            <MemoryRow
              key={memory.id} memory={memory} api={api}
              sessionTitle={sessions.find(({ id }) => id === memory.session_id)?.title}
              onChange={(changed) => updateRow(memory.id, changed)}
            />
          ))}
        </ItemGroup>
      )}
      {next && (
        <Button className="self-center" variant="outline" disabled={loading} onClick={() => {
          followUp.current = false
          setLoading(true)
          void load(next)
        }}>
          {loading ? 'Loading memories…' : 'Load more'}
        </Button>
      )}
    </>
  )
}

function MemoryRow({ memory, sessionTitle, api, onChange }: {
  memory: Memory
  sessionTitle?: string
  api: FleetApi
  onChange: (memory: Memory | null) => void
}) {
  const inputId = useId()
  const [draft, setDraft] = useState<string | null>(null)
  const [deleting, setDeleting] = useState(false)
  const [working, setWorking] = useState(false)
  const [error, setError] = useState('')
  const isProcedure = Boolean(memory.source_run_id || memory.origin_run_id)
  const evaluation = useMemoryEvaluation(api, memory.evaluation_job_id)
  const { testedArm, qualified } = evaluatedText(evaluation.job, memory.content)

  async function save(changes: MemoryEdit | null) {
    if (working) return
    setWorking(true)
    setError('')
    try {
      if (changes) onChange(await api.editMemory(memory.id, changes))
      else {
        await api.deleteMemory(memory.id)
        onChange(null)
      }
      setDraft(null)
      setDeleting(false)
    } catch (failure) {
      setError(errorMessage(failure))
    } finally {
      setWorking(false)
    }
  }

  return (
    <Item role="listitem" variant="outline" className="items-start p-4">
      <ItemContent className="min-w-0 gap-3">
        <div className="flex flex-wrap items-center gap-2">
          {memory.session_id ? (
            <Link to={`/sessions/${memory.session_id}`} className="min-w-0 truncate text-xs text-muted-foreground underline-offset-4 hover:underline">
              {sessionTitle ?? 'Session memory'}
            </Link>
          ) : <span className="text-xs text-muted-foreground">{memory.project_id ? 'Project memory' : 'Global memory'}</span>}
          <Badge variant={memory.approved ? 'secondary' : 'outline'}>
            {memory.approved ? 'Approved' : 'Pending review'}
          </Badge>
          {isProcedure && (
            <>
              <Badge variant="outline">{memory.skill_name ? `Procedure · @${memory.skill_name}` : 'Procedure'}</Badge>
              <Badge variant="outline">{scopeLabels[memory.procedure_scope ?? 'session']}</Badge>
            </>
          )}
        </div>
        {draft !== null ? (
          <form className="flex flex-col gap-2" onSubmit={(event) => {
            event.preventDefault()
            if (draft.trim()) void save({ content: draft.trim() })
          }}>
            <FieldGroup>
              <Field>
                <FieldLabel htmlFor={inputId}>Memory content</FieldLabel>
                <Textarea id={inputId} autoFocus value={draft} onChange={(event) => setDraft(event.target.value)} />
              </Field>
            </FieldGroup>
            <div className="flex gap-2">
              <Button type="submit" size="sm" disabled={working || !draft.trim()}>Save</Button>
              <Button type="button" size="sm" variant="ghost" disabled={working} onClick={() => setDraft(null)}>Cancel</Button>
            </div>
          </form>
        ) : (
          <>
            <p className="whitespace-pre-wrap wrap-anywhere leading-relaxed">{memory.content}</p>
            <MemoryEvaluation memory={memory} evaluation={evaluation} testedArm={testedArm}
              disabled={working} save={save} api={api} />
            <div className="flex flex-wrap items-center gap-1">
              <MemoryApproval memory={memory} disabled={working} qualified={qualified} save={save} />
              {memory.approved && memory.source_run_id && memory.session_id && (
                <Button variant="outline" size="sm" render={
                  <Link to={`/sessions/${memory.session_id}`} state={{ skillDraft: skillDraftPrompt(memory) }} />
                }>
                  Draft a skill
                </Button>
              )}
              <Button variant="ghost" size="sm" disabled={working} onClick={() => setDraft(memory.content)}>
                <Pencil data-icon="inline-start" /> Edit
              </Button>
              <AlertDialog open={deleting} onOpenChange={(open) => { if (!working) setDeleting(open) }}>
                <AlertDialogTrigger render={<Button variant="ghost" size="sm" disabled={working} />}>
                  <Trash2 data-icon="inline-start" /> Delete
                </AlertDialogTrigger>
                <AlertDialogContent>
                  <AlertDialogHeader>
                    <AlertDialogTitle>Delete memory?</AlertDialogTitle>
                    <AlertDialogDescription>This permanently removes it from memory review and future recall.</AlertDialogDescription>
                  </AlertDialogHeader>
                  {error && <Alert variant="destructive"><AlertDescription>{error}</AlertDescription></Alert>}
                  <AlertDialogFooter>
                    <AlertDialogCancel disabled={working}>Cancel</AlertDialogCancel>
                    <Button variant="destructive" disabled={working} onClick={() => void save(null)}>Delete</Button>
                  </AlertDialogFooter>
                </AlertDialogContent>
              </AlertDialog>
            </div>
          </>
        )}
        {error && !deleting && <Alert variant="destructive"><AlertDescription>{error}</AlertDescription></Alert>}
      </ItemContent>
    </Item>
  )
}

function MemoryApproval({ memory, disabled, qualified, save }: {
  memory: Memory
  disabled: boolean
  qualified: boolean
  save: (edit: MemoryEdit) => Promise<void>
}) {
  const scope = memory.source_run_id ? 'session' : memory.origin_run_id ? 'project' : undefined
  const canApproveGlobally = Boolean(memory.source_run_id) && memory.procedure_scope !== 'global'
  // Only a procedure from a project thread can be shared with the project's other threads.
  const canShareWithProject = canApproveGlobally && Boolean(memory.project_id) && memory.procedure_scope !== 'project'
  const edit: MemoryEdit = scope && !memory.approved
    ? { approved: true, procedure_scope: scope }
    : { approved: !memory.approved }

  return (
    <>
      {canApproveGlobally && (
        <p className="mb-1 basis-full text-sm text-muted-foreground">
          {!memory.approved && <>Suggested scope is {memory.suggested_scope === 'global' ? 'Global' : 'Session'}. </>}
          {canShareWithProject && <>Project approval offers it to relevant runs in this project&apos;s other threads. </>}
          Global approval makes this procedure available to relevant runs in any session on this Fleet instance.
        </p>
      )}
      <Button variant="outline" size="sm" disabled={disabled} onClick={() => void save(edit)}>
        {memory.approved ? <Undo2 data-icon="inline-start" /> : <Check data-icon="inline-start" />}
        {memory.approved ? 'Revoke approval' : scope ? `Approve for this ${scope}` : 'Approve'}
      </Button>
      {canShareWithProject && (
        <Button variant="outline" size="sm" disabled={disabled} onClick={() => void save({ approved: true, procedure_scope: 'project' })}>
          Approve for this project
        </Button>
      )}
      {canApproveGlobally && (
        <Button variant="outline" size="sm" disabled={disabled || (memory.evaluation_available != null && !qualified)} onClick={() => void save({ approved: true, procedure_scope: 'global' })}>
          Approve globally
        </Button>
      )}
    </>
  )
}

function useMemoryEvaluation(api: FleetApi, savedId: string | null | undefined) {
  const [request, setRequest] = useState<{ jobId: string; savedId: typeof savedId }>()
  const [job, setJob] = useState<MemoryEvaluationJob>()
  const [error, setError] = useState('')
  const [attempt, retry] = useState(0)
  const id = request && request.savedId === savedId ? request.jobId : savedId
  useEffect(() => {
    if (!id) return
    const controller = new AbortController()
    let timer: number | undefined
    async function load(jobId: string) {
      try {
        const next = await api.getMemoryEvaluation(jobId, controller.signal)
        if (controller.signal.aborted) return
        setJob(next)
        setError('')
        if (next.status === 'queued' || next.status === 'running') {
          timer = window.setTimeout(() => void load(jobId), 1500)
        }
      } catch (failure) {
        if (!controller.signal.aborted) {
          setError(errorMessage(failure))
          timer = window.setTimeout(() => void load(jobId), 3500)
        }
      }
    }
    void load(id)
    return () => {
      controller.abort()
      window.clearTimeout(timer)
    }
  }, [api, attempt, id])
  return {
    job: job?.id === id ? job : undefined,
    error,
    refresh(jobId: string) {
      setRequest({ jobId, savedId })
      retry((value) => value + 1)
    },
  }
}

function evaluatedText(job: MemoryEvaluationJob | undefined, content: string) {
  const report = job?.report_json
  const testedArm = report?.versions.current === content ? 'current'
    : report?.versions.proposal === content ? 'proposal' : undefined
  return {
    testedArm,
    qualified: job?.status === 'completed' && testedArm !== undefined
      && report?.results[testedArm]?.qualified === true,
  } as const
}

function MemoryEvaluation({ memory, evaluation, testedArm, disabled, save, api }: {
  memory: Memory
  evaluation: ReturnType<typeof useMemoryEvaluation>
  testedArm?: MemoryEvaluationArm
  disabled: boolean
  save: (edit: MemoryEdit) => Promise<void>
  api: FleetApi
}) {
  if (memory.evaluation_available == null) return null
  if (!memory.evaluation_available) return <p className="text-sm text-muted-foreground">Benchmark unavailable</p>
  const { job, error } = evaluation
  const report = job?.report_json
  return (
    <div className="grid gap-2 rounded-md border p-3 text-sm">
      <EvaluationActions memory={memory} evaluation={evaluation} disabled={disabled} api={api} />
      <EvaluationStatus job={job} testedArm={testedArm} />
      {error && <p role="alert" className="text-destructive">{error}</p>}
      {report && <MemoryEvaluationReport report={report}
        testedArm={job?.status === 'completed' ? testedArm : undefined} />}
      {!memory.approved && job?.status === 'completed' && testedArm === 'current' && report?.offer_proposal && (
        <Button className="w-fit" size="sm" variant="outline" disabled={disabled}
          onClick={() => void save({ use_proposal_from: job.id })}>Use proposed text</Button>
      )}
    </div>
  )
}

function EvaluationStatus({ job, testedArm }: { job?: MemoryEvaluationJob; testedArm?: MemoryEvaluationArm }) {
  switch (job?.status) {
    case 'completed':
      if (!job.report_json) return <strong>Inconclusive</strong>
      return <strong>{testedArm ? job.report_json.results[testedArm]?.verdict ?? 'Inconclusive' : 'Evaluation is stale for this text'}</strong>
    case 'cancelled':
      return <span>Evaluation cancelled</span>
    case 'failed':
      return <span>Inconclusive · {job.error}</span>
    default:
      return null
  }
}

function EvaluationActions({ memory, evaluation, disabled, api }: {
  memory: Memory
  evaluation: ReturnType<typeof useMemoryEvaluation>
  disabled: boolean
  api: FleetApi
}) {
  const [working, setWorking] = useState(false)
  const [error, setError] = useState('')
  const { job } = evaluation
  async function change(action: () => Promise<string>) {
    setWorking(true)
    setError('')
    try {
      evaluation.refresh(await action())
    } catch (failure) {
      setError(errorMessage(failure))
    } finally {
      setWorking(false)
    }
  }
  const active = job?.status === 'queued' || job?.status === 'running'
  return (
    <div className="flex flex-wrap items-center gap-2">
      {active ? (
        <>
          <p role="status">{formatEvaluationProgress(job.progress_json)}</p>
          <Button size="sm" variant="ghost" disabled={working || job.cancel_requested}
            onClick={() => void change(async () => (await api.cancelOptimizationJob(job.id)).id)}>
            {job.cancel_requested ? 'Cancelling…' : 'Cancel evaluation'}
          </Button>
        </>
      ) : !memory.approved && (
        <Button size="sm" variant="outline" disabled={disabled || working}
          onClick={() => void change(async () => (await api.evaluateMemory(memory.id)).job_id)}>
          Evaluate memory
        </Button>
      )}
      {error && <p role="alert" className="text-destructive">{error}</p>}
    </div>
  )
}

function formatEvaluationProgress(stage: MemoryEvaluationJob['progress_json']) {
  const label = stage.label ?? 'Evaluation queued'
  return stage.completed == null || stage.total == null ? label : label + ' · ' + stage.completed + ' of ' + stage.total
}

function skillDraftPrompt(memory: Memory) {
  const dependency = memory.skill_name ? ` Document any dependency on the existing ${memory.skill_name} skill.` : ''
  return `@skill-creator Draft an installable Fleet skill from the approved procedure below. Make it reusable and include a verification step.${dependency} Write a SKILL.md artifact for review.\n\n${memory.content}`
}
