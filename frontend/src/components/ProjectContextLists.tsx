import {
  Brain, ChevronRight, Download, Ellipsis, FileText, Folder, FolderOpen, FolderPen, History, MessagesSquare, Package,
  RefreshCw,
} from 'lucide-react'
import { useId, useState, type ReactNode } from 'react'
import { PanelList, PanelRow, PanelSort, rowActionClass, type PanelRowProps } from '@/components/PanelList'
import { PanelError, PanelHint, PanelLoading } from '@/components/PanelStatus'
import { ChooseFile, type FileChoice } from '@/components/ProjectFileView'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { DeferredDropdownMenu } from '@/components/ui/deferred-dropdown-menu'
import type { Conversations, Knowledge, ProjectHit, ProjectSearch } from '@/hooks/use-project-knowledge'
import type { Freshness, Project, ProjectFile } from '@/lib/api'
import { fileName, placeKey, projectFolder, sortEntries, workspaceEntries, type ContextPlace, type ContextSort } from '@/lib/context-place'
import { formatFileSize } from '@/lib/file-tree'
import type { WorkspaceFileEntry } from '@/lib/messages'
import { allowedSkills, needsReview } from '@/lib/project-knowledge'
import { typeClass } from '@/lib/type-scale'
import { cn } from '@/lib/utils'

type Entry = Omit<PanelRowProps, 'index' | 'register' | 'focusKey'> & { key: string; rank: number }

/** Opens a place below the current one. */
type Open = (place: ContextPlace) => void

const freshnessNotes: Partial<Record<Freshness, string>> = { current: 'Inputs current', unknown: 'Inputs unknown' }

const plural = (count: number, one: string, many = `${one}s`) => `${count} ${count === 1 ? one : many}`

const latest = (items: { created_at: string }[]) => items.map(({ created_at }) => created_at).sort().at(-1)

const kindOf = (path: string) => {
  const name = fileName(path)
  const dot = name.lastIndexOf('.')
  return dot > 0 ? name.slice(dot + 1).toUpperCase() : 'File'
}

// As wide as a file row's actions, less the row's gap, so every age shares one column.
const chevron = (
  <span aria-hidden="true" className="flex shrink-0 justify-end text-muted-foreground @sm:-ml-3 @sm:w-16 pointer-coarse:ml-0 pointer-coarse:w-auto"><ChevronRight className="size-4" /></span>
)

/** A list with Name and Edited headings. Newest first until the person sorts it. */
function Entries({ label, entries }: { label: string; entries: Entry[] }) {
  const [sort, setSort] = useState<ContextSort>({ by: 'edited', descending: true })
  return (
    <div className="flex flex-col gap-1">
      <PanelSort sort={sort} onSort={setSort} />
      <PanelList label={label}>
        {(register) => sortEntries(entries, sort).map(({ key, rank: _rank, ...entry }, index) => (
          <PanelRow key={key} focusKey={key} index={index} register={register} {...entry} />
        ))}
      </PanelList>
    </div>
  )
}

const folderEntry = (place: ContextPlace, open: Open, entry: Omit<Entry, 'key' | 'onOpen' | 'trailing'>): Entry =>
  ({ key: placeKey(place), onOpen: () => open(place), trailing: chevron, ...entry })

const missing = (failed: boolean) => failed ? 'Unavailable' : 'Loading…'

function threadRoots(files: WorkspaceFileEntry[] | null, failed: boolean, open: Open): Entry[] {
  const count = (items?: WorkspaceFileEntry[]) => items ? plural(items.length, 'file') : missing(failed)
  return [
    folderEntry({ kind: 'thread', path: '' }, open, {
      rank: 0, icon: <FolderOpen />, title: 'Workspace', note: 'This thread', meta: count(files ?? undefined),
    }),
    folderEntry({ kind: 'thread', path: 'artifacts' }, open, {
      rank: 0, icon: <FolderPen />, title: 'Draft artifacts', note: 'This thread',
      meta: count(files?.filter(({ path }) => path.startsWith('artifacts/'))),
    }),
  ]
}

function projectRoots(heads: ProjectFile[], now: number, open: Open): Entry[] {
  return [...new Set(heads.map(({ path }) => path.split('/')[0]))].map((folder) => {
    const members = heads.filter(({ path }) => path.startsWith(`${folder}/`))
    const stale = members.filter(({ freshness }) => freshness === 'stale').length
    return folderEntry({ kind: 'folder', folder }, open, {
      rank: 1, icon: <Folder />, title: folder, edited: latest(members), now,
      meta: `${plural(members.length, 'file')}${stale ? ` · ${stale} with a changed source` : ''}`,
    })
  })
}

function knowledgeRoots(knowledge: Knowledge | null, failed: boolean, project: Project, now: number, open: Open): Entry[] {
  const review = knowledge?.memories.filter(needsReview).length
  const memories = knowledge && `${plural(knowledge.memories.length, 'memory', 'memories')}${review ? ` · ${review} to review` : ''}`
  return [
    folderEntry({ kind: 'memories' }, open, {
      rank: 2, icon: <Brain />, title: 'Memories', meta: memories ?? missing(failed), edited: latest(knowledge?.memories ?? []), now,
    }),
    folderEntry({ kind: 'skills' }, open, {
      rank: 2, icon: <Package />, title: 'Skills', meta: knowledge ? `${allowedSkills(knowledge.skills, project).length} available` : missing(failed),
    }),
    folderEntry({ kind: 'conversations' }, open, {
      rank: 2, icon: <MessagesSquare />, title: 'Recent conversations', meta: 'Past answers from this project',
    }),
  ]
}

/** The project's guidance, first in Context. It opens the editor, or the full text beside a thread. */
function InstructionsCard({ project, label, onOpen }: { project: Project; label?: string; onOpen: (trigger: HTMLElement) => void }) {
  const detailId = useId()
  const allowed = project.skill_allowlist
  const skills = allowed === null ? 'Every Skill' : allowed.length ? plural(allowed.length, 'Skill') : 'No Skills'
  const always = project.default_pins.map((name) => `/${name}`).join(', ')
  return (
    <button
      type="button" aria-label={label} aria-describedby={label ? detailId : undefined} data-files-focus="instructions"
      onClick={(event) => onOpen(event.currentTarget)}
      className="flex w-full cursor-pointer flex-col gap-1 rounded-xl border bg-muted/40 p-3 text-left outline-none transition-colors duration-80 hover:bg-hover focus-visible:ring-2 focus-visible:ring-ring active:bg-active"
    >
      <span className={cn(typeClass('subtitle'), 'text-foreground')}>Instructions</span>
      <span id={detailId} className="flex flex-col gap-1 text-muted-foreground">
        <span className={cn(typeClass('body'), 'line-clamp-2 whitespace-pre-wrap wrap-anywhere')}>
          {project.instructions || 'Tell Fleet how to work in this project.'}
        </span>
        <span className={typeClass('caption')}>{skills}{always && ` · Always ${always}`}</span>
      </span>
    </button>
  )
}

export function ContextRoot({ project, heads, knowledge, knowledgeFailed, threadFiles, threadFailed = false, now, onOpen, onEditInstructions }: {
  project: Project
  /** Missing when the project's files could not load, which is not an empty project. */
  heads?: ProjectFile[]
  knowledge: Knowledge | null
  knowledgeFailed: boolean
  /** The open thread's workspace, or undefined away from a thread. */
  threadFiles?: WorkspaceFileEntry[] | null
  threadFailed?: boolean
  now: number
  onOpen: Open
  onEditInstructions?: (trigger: HTMLElement) => void
}) {
  return (
    <>
      <InstructionsCard
        project={project} label={onEditInstructions && 'Edit instructions and Skills'}
        onOpen={(trigger) => onEditInstructions ? onEditInstructions(trigger) : onOpen({ kind: 'instructions' })}
      />
      <Entries label="Project context" entries={[
        ...threadFiles === undefined ? [] : threadRoots(threadFiles, threadFailed, onOpen),
        ...projectRoots(heads ?? [], now, onOpen),
        ...knowledgeRoots(knowledge, knowledgeFailed, project, now, onOpen),
      ]} />
      {heads?.length === 0 && <PanelHint>Nothing saved yet. Save a file or an answer from a thread to share it with every thread in this project.</PanelHint>}
    </>
  )
}

export function ProjectFolder({ files, now, threadTitles, onOpen, onDownload, onRecompute, ...choice }: FileChoice & {
  files: ProjectFile[]
  now: number
  threadTitles?: ReadonlyMap<string, string>
  onOpen: (file: ProjectFile, versions?: boolean) => void
  onDownload: (file: ProjectFile) => void
  onRecompute: (file: ProjectFile) => void
}) {
  if (!files.length) return <PanelHint>This folder is empty.</PanelHint>
  return (
    <Entries label="Saved project files" entries={files.map((file): Entry => ({
      key: `file:${file.path}`, rank: 1, icon: <FileText />, title: fileName(file.path), label: `Preview ${file.path}`,
      note: file.freshness === 'stale' && <Badge variant="destructive">Source changed</Badge>,
      meta: [
        kindOf(file.path),
        formatFileSize(file.size_bytes),
        `Revision ${file.revision}`,
        file.freshness && freshnessNotes[file.freshness],
        file.source_session_id && (threadTitles?.get(file.source_session_id) ?? `Thread ${file.source_session_id.slice(-8)}`),
      ].filter(Boolean).join(' · '),
      edited: file.created_at, now, onOpen: () => onOpen(file),
      actions: (
        <>
          <ChooseFile file={file} className={rowActionClass} {...choice} />
          <DeferredDropdownMenu
            modal={false} align="end" className="w-auto min-w-40"
            trigger={(
              <Button variant="ghost" size="icon-sm" aria-label={`More options for ${file.path}`} title="More options" className={cn(rowActionClass, 'pointer-coarse:size-11')}>
                <Ellipsis />
              </Button>
            )}
            items={[
              ...file.freshness === 'stale' ? [{ label: 'Recompute', icon: <RefreshCw />, movesFocus: true, onSelect: () => onRecompute(file) }] : [],
              { label: 'Show versions', icon: <History />, movesFocus: true, onSelect: () => onOpen(file, true) },
              { label: 'Download', icon: <Download />, onSelect: () => onDownload(file) },
            ]}
          />
        </>
      ),
    }))} />
  )
}

export function ThreadFolder({ files, path, now, onOpen, onOpenFile, onDownload }: {
  files: WorkspaceFileEntry[]
  path: string
  now: number
  onOpen: Open
  onOpenFile: (path: string) => void
  onDownload: (path: string) => void
}) {
  const nodes = workspaceEntries(files, path)
  if (!nodes.length) return <PanelHint>{path === 'artifacts' ? 'No artifacts yet.' : 'No workspace files yet.'}</PanelHint>
  const created = new Map(files.map((file) => [file.path, 'created_at' in file && typeof file.created_at === 'string' ? file.created_at : undefined]))
  return (
    <Entries label="Workspace files" entries={nodes.map((node): Entry => node.type === 'folder'
      ? folderEntry({ kind: 'thread', path: path ? `${path}/${node.name}` : node.name }, onOpen, {
        rank: 0, icon: <Folder />, title: node.name, meta: plural(node.children.size, 'item'),
      })
      : {
        key: `thread:${node.path}`, rank: 1, icon: <FileText />, title: node.name, label: `Preview ${node.path}`,
        meta: `${kindOf(node.path)} · ${formatFileSize(node.sizeBytes)}`, edited: created.get(node.path), now,
        onOpen: () => onOpenFile(node.path),
        actions: (
          <Button
            variant="ghost" size="icon-sm" aria-label={`Download ${node.path}`} title="Download"
            className={cn(rowActionClass, 'pointer-coarse:size-11')} onClick={() => onDownload(node.path)}
          >
            <Download />
          </Button>
        ),
      })} />
  )
}

const hitIcons: Record<string, ReactNode> = { file: <FileText />, memory: <Brain /> }

/** Project search hits. Files and memories open in the panel, and past exchanges open their thread. */
export function ContextHits({ label, hits, heads, onOpen, onOpenFile }: {
  label: string
  hits: ProjectHit[]
  heads: ProjectFile[]
  onOpen: Open
  onOpenFile: (file: ProjectFile) => void
}) {
  function open(hit: ProjectHit) {
    if (hit.kind !== 'file') return onOpen({ kind: 'memories' })
    const head = heads.find(({ id }) => id === hit.id)
    if (head) onOpenFile(head)
    else onOpen(projectFolder(hit.title))
  }
  return (
    <PanelList label={label}>
      {(register) => hits.map((hit, index) => (
        <PanelRow
          key={hit.id} index={index} register={register} icon={hitIcons[hit.kind] ?? <MessagesSquare />}
          title={hit.kind === 'memory' ? 'Memory' : hit.title} meta={hit.snippet}
          to={hit.link?.replace(/^#/, '')} onOpen={hit.link ? undefined : () => open(hit)}
        />
      ))}
    </PanelList>
  )
}

/** Past exchanges. The list covers the project's latest items only, so an empty one is not proof of none. */
export function ContextConversations({ conversations: { hits, error }, ...actions }: {
  conversations: Conversations
  heads: ProjectFile[]
  onOpen: Open
  onOpenFile: (file: ProjectFile) => void
}) {
  if (!hits) return error ? <PanelError>{error}</PanelError> : <PanelLoading label="Loading conversations" />
  return (
    <>
      {error && <PanelError>{error}</PanelError>}
      {hits.length
        ? <ContextHits label="Recent conversations" hits={hits} {...actions} />
        : <PanelHint>No conversations among the project’s latest items. Search to find older ones.</PanelHint>}
    </>
  )
}

/** Files whose path contains the query come first, because project search matches whole words only. */
function withPathMatches(query: string, heads: ProjectFile[], hits: ProjectHit[]): ProjectHit[] {
  const wanted = query.toLowerCase()
  const named = heads.filter(({ path }) => path.toLowerCase().includes(wanted)).map((head) => hits.find(({ id }) => id === head.id)
    ?? { id: head.id, kind: 'file', title: head.path, snippet: `${formatFileSize(head.size_bytes)} · Revision ${head.revision}`, link: null })
  const ids = new Set(named.map(({ id }) => id))
  return [...named, ...hits.filter(({ id }) => !ids.has(id))]
}

export function ContextResults({ query, results, heads, onOpen, onOpenFile }: {
  query: string
  results?: ProjectSearch
  heads: ProjectFile[]
  onOpen: Open
  onOpenFile: (file: ProjectFile) => void
}) {
  if (!results) return <PanelLoading label="Searching" />
  const hits = withPathMatches(query, heads, results.hits)
  const found = hits.length
  return (
    <>
      {results.error && <PanelError>{results.error}</PanelError>}
      {(found > 0 || !results.error) && (
        <p role="status" className={found ? 'sr-only' : 'p-3 text-center text-sm text-muted-foreground'}>
          {found ? plural(found, 'result') : `No matches for “${query}”`}
        </p>
      )}
      <ContextHits label="Search results" hits={hits} heads={heads} onOpen={onOpen} onOpenFile={onOpenFile} />
    </>
  )
}
