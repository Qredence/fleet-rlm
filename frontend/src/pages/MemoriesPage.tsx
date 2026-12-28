import { Brain, Check, ChevronDown, Pencil, RefreshCw, Trash2, Undo2 } from 'lucide-react'
import { useCallback, useEffect, useId, useRef, useState } from 'react'
import { Link, useSearchParams } from 'react-router'
import { PageHeader } from '@/components/PageHeader'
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
import { ApiError, errorMessage, type FleetApi, type Memory, type MemoryEdit, type MemoryFilters, type MemoryScope, type Session } from '@/lib/api'

const followUpDelays = [2500, 6000]
const memoryLimit = 100

const memoryKinds = { '': 'All kinds', fact: 'Facts', procedure: 'Procedures' }
const scopeLabels = { session: 'Session scope', project: 'Project scope', global: 'Global scope' }
const approveLabels = { session: 'Approve for this session', project: 'Approve for this project', global: 'Approve globally' }
const scopes = Object.keys(scopeLabels) as MemoryScope[]

function MemoryFilter({ label, value, options, onChange }: {
  label: string
  value: string
  options: Record<string, string>
  onChange: (value: string) => void
}) {
  return (
    <DropdownMenu>
      <DropdownMenuTrigger render={<Button variant="outline" size="sm" className="rounded-lg" aria-label={`${label}: ${options[value]}`} />}>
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

export function MemoriesPage({ api, sessions, completedAt, canManageGlobal }: {
  api: FleetApi
  sessions: Session[]
  completedAt: number
  canManageGlobal: boolean
}) {
  const [params, setParams] = useSearchParams()
  const source = params.get('session_id') ?? ''
  const q = (params.get('q') ?? '').trim().slice(0, 200)
  const kindParam = params.get('kind')
  const kind = kindParam === 'fact' || kindParam === 'procedure' ? kindParam : undefined
  const scope = scopes.find((item) => item === params.get('scope'))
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
              <DropdownMenuTrigger render={<Button variant="outline" size="sm" className="max-w-full rounded-lg" aria-label={`Source session: ${sourceLabel}`} />}>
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
            <MemoryFilter label="Recall scope" value={scope ?? ''} options={{ '': 'All scopes', ...scopeLabels }}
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
            sessions={sessions} completedAt={completedAt} canManageGlobal={canManageGlobal}
          />
        </section>
      </ScrollArea>
    </>
  )
}

function MemoryList({ api, source, scope, kind, q, approved, memoryId, onShowAll, sessions, completedAt, canManageGlobal }: {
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
  canManageGlobal: boolean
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
    const keep = changed && (approved === undefined || approved === changed.approved)
      && (!scope || scope === changed.scope)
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
              sessionTitle={sessions.find(({ id }) => id === memory.origin_session_id)?.title}
              canManageGlobal={canManageGlobal}
              onChange={(changed) => updateRow(memory.id, changed)}
              onConflict={() => retry((value) => value + 1)}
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

function MemoryRow({ memory, sessionTitle, api, canManageGlobal, onChange, onConflict }: {
  memory: Memory
  sessionTitle?: string
  api: FleetApi
  canManageGlobal: boolean
  onChange: (memory: Memory | null) => void
  onConflict: () => void
}) {
  const inputId = useId()
  const [draft, setDraft] = useState<string | null>(null)
  const [deleting, setDeleting] = useState(false)
  const [working, setWorking] = useState(false)
  const [error, setError] = useState('')
  const isProcedure = memory.kind === 'procedure'
  const canMutate = memory.scope !== 'global' || canManageGlobal

  async function save(changes: MemoryEdit | null) {
    if (working) return
    setWorking(true)
    setError('')
    try {
      if (changes) {
        onChange(await api.editMemory(memory.id, {
          ...changes,
          expected_content: memory.content,
          expected_scope: memory.scope,
        }))
      } else {
        await api.deleteMemory(memory.id)
        onChange(null)
      }
      setDraft(null)
      setDeleting(false)
    } catch (failure) {
      setError(errorMessage(failure))
      if (failure instanceof ApiError && failure.status === 409) onConflict()
    } finally {
      setWorking(false)
    }
  }

  return (
    <Item role="listitem" variant="outline" className="items-start p-4">
      <ItemContent className="min-w-0 gap-3">
        <div className="flex flex-wrap items-center gap-2">
          {memory.origin_session_id ? (
            <Link to={`/sessions/${memory.origin_session_id}`} className="min-w-0 truncate text-xs text-muted-foreground underline-offset-4 hover:underline">
              {sessionTitle ?? 'Source session'}
            </Link>
          ) : <span className="text-xs text-muted-foreground">{memory.scope === 'project' ? 'Project memory' : 'Global memory'}</span>}
          <Badge variant={memory.approved ? 'secondary' : 'outline'}>
            {memory.approved ? 'Approved' : 'Pending review'}
          </Badge>
          {isProcedure && (
            <Badge variant="outline">{memory.skill_name ? `Procedure · /${memory.skill_name}` : 'Procedure'}</Badge>
          )}
          <Badge variant="outline">{scopeLabels[memory.scope]}</Badge>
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
            {canMutate && (
              <div className="flex flex-wrap items-center gap-1">
                <MemoryApproval memory={memory} disabled={working} canManageGlobal={canManageGlobal} save={save} />
                {memory.approved && isProcedure && memory.origin_session_id && (
                  <Button variant="outline" size="sm" nativeButton={false} render={
                    <Link to={`/sessions/${memory.origin_session_id}`} state={{ skillDraft: skillDraftPrompt(memory) }} />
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
            )}
          </>
        )}
        {error && !deleting && <Alert variant="destructive"><AlertDescription>{error}</AlertDescription></Alert>}
      </ItemContent>
    </Item>
  )
}

function FactApproval({ memory, disabled, canManageGlobal, save }: {
  memory: Memory
  disabled: boolean
  canManageGlobal: boolean
  save: (edit: MemoryEdit) => Promise<void>
}) {
  const factOffers: MemoryScope[] = memory.scope === 'project'
    ? (canManageGlobal ? ['global'] : [])
    : memory.scope === 'global' && memory.project_id
      ? ['project']
      : []
  const revokedGlobal = memory.scope === 'global' && !memory.approved
  const notes = [
    factOffers.includes('project') && 'Project approval restricts this fact to relevant runs in its source project.',
    canManageGlobal && (factOffers.includes('global') || revokedGlobal) && 'Global approval makes this fact available to relevant runs in any project on this Fleet instance.',
  ].filter(Boolean).join(' ')
  const primaryLabel = memory.approved ? 'Revoke approval' : revokedGlobal ? 'Approve globally' : 'Approve'

  return (
    <>
      {notes && <p className="mb-1 basis-full text-sm text-muted-foreground">{notes}</p>}
      <Button variant="outline" size="sm" disabled={disabled} onClick={() => void save({ approved: !memory.approved })}>
        {memory.approved ? <Undo2 data-icon="inline-start" /> : <Check data-icon="inline-start" />}
        {primaryLabel}
      </Button>
      {factOffers.map((scope) => (
        <Button key={scope} variant="outline" size="sm" disabled={disabled} onClick={() => void save({ approved: true, scope })}>
          {approveLabels[scope]}
        </Button>
      ))}
    </>
  )
}

function MemoryApproval({ memory, disabled, canManageGlobal, save }: {
  memory: Memory
  disabled: boolean
  canManageGlobal: boolean
  save: (edit: MemoryEdit) => Promise<void>
}) {
  if (memory.kind === 'fact') return <FactApproval memory={memory} disabled={disabled} canManageGlobal={canManageGlobal} save={save} />

  const available = scopes.filter((scope) => (
    scope === 'global' ? canManageGlobal : Boolean(memory[scope === 'session' ? 'origin_session_id' : 'project_id'])
  ))
  const offered = memory.approved ? available.slice(available.indexOf(memory.scope) + 1) : available
  const offersGlobal = offered.includes('global')
  const showSuggested = !memory.approved && (canManageGlobal || memory.suggested_scope !== 'global')
  const showApprovalHelp = offered.length > 0 && (showSuggested || offered.includes('project') || offersGlobal)

  return (
    <>
      {showApprovalHelp && (
        <p className="mb-1 basis-full text-sm text-muted-foreground">
          {showSuggested && (
            <>Suggested scope is {memory.suggested_scope === 'global' ? 'Global' : 'Session'}. </>
          )}
          {offered.includes('project') && <>Project approval offers it to relevant runs in this project&apos;s other threads. </>}
          {offersGlobal && <>Global approval makes this procedure available to relevant runs in any project on this Fleet instance.</>}
        </p>
      )}
      {memory.approved && (
        <Button variant="outline" size="sm" disabled={disabled} onClick={() => void save({ approved: false })}>
          <Undo2 data-icon="inline-start" />
          Revoke approval
        </Button>
      )}
      {offered.map((scope) => (
        <Button key={scope} variant="outline" size="sm" disabled={disabled} onClick={() => void save({ approved: true, scope })}>
          {approveLabels[scope]}
        </Button>
      ))}
    </>
  )
}

function skillDraftPrompt(memory: Memory) {
  const dependency = memory.skill_name ? ` Document any dependency on the existing ${memory.skill_name} skill.` : ''
  return `/skill-creator Draft an installable Fleet skill from the approved procedure below. Make it reusable and include a verification step.${dependency} Write a SKILL.md artifact for review.\n\n${memory.content}`
}
