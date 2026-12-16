import { useEffect, useRef, useState, type RefObject } from 'react'
import { Alert, AlertDescription, AlertTitle } from '@/components/ui/alert'
import {
  AlertDialog, AlertDialogCancel, AlertDialogContent, AlertDialogDescription, AlertDialogFooter,
  AlertDialogHeader, AlertDialogTitle,
} from '@/components/ui/alert-dialog'
import { Button } from '@/components/ui/button'
import {
  Dialog, DialogClose, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle,
} from '@/components/ui/dialog'
import { Field, FieldDescription, FieldGroup, FieldLabel } from '@/components/ui/field'
import { Input } from '@/components/ui/input'
import { Select, SelectContent, SelectItem, SelectTrigger } from '@/components/ui/select'
import { isSaveConflict, saveToProject } from '@/hooks/use-projects'
import { formatFileSize } from '@/lib/file-tree'
import {
  errorMessage, type FleetApi, type Project, type ProjectFile, type ProjectFolder, type ProjectSaveSource,
} from '@/lib/api'

export type ProjectAction =
  | { kind: 'create' }
  | { kind: 'rename' | 'archive'; project: Project }

export function ProjectActionDialogs({ action, onClose, finalFocus, onCreate, onRename, onArchive }: {
  action: ProjectAction | null
  onClose: () => void
  finalFocus: () => HTMLElement | null
  onCreate: (name: string) => Promise<void>
  onRename: (project: Project, name: string) => Promise<void>
  onArchive: (project: Project) => Promise<void>
}) {
  const [name, setName] = useState('')
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const [opened, setOpened] = useState<ProjectAction | null>(null)
  const cancelArchive = useRef<HTMLButtonElement>(null)
  if (action !== opened) {
    setOpened(action)
    setName(action && action.kind !== 'create' ? action.project.name : '')
    setError('')
  }
  const editing = action?.kind === 'create' || action?.kind === 'rename'

  async function run(task: () => Promise<void>) {
    setBusy(true)
    setError('')
    try {
      await task()
      onClose()
    } catch (failure) {
      setError(errorMessage(failure))
    } finally {
      setBusy(false)
    }
  }

  const close = (open: boolean) => { if (!open && !busy) onClose() }
  return (
    <>
      <Dialog open={editing} onOpenChange={close}>
        <DialogContent finalFocus={finalFocus}>
          <DialogHeader>
            <DialogTitle>{action?.kind === 'rename' ? 'Rename project' : 'New project'}</DialogTitle>
            <DialogDescription>
              {action?.kind === 'rename'
                ? 'Sessions and saved files keep their place in the project.'
                : 'A project keeps saved sources, results and notes for every session in it. Existing chats stay standalone.'}
            </DialogDescription>
          </DialogHeader>
          <form className="flex flex-col gap-4" onSubmit={(event) => {
            event.preventDefault()
            const trimmed = name.trim()
            if (!trimmed || !action) return
            void run(() => action.kind === 'rename' ? onRename(action.project, trimmed) : onCreate(trimmed))
          }}>
            <FieldGroup>
              <Field>
                <FieldLabel htmlFor="project-name">Project name</FieldLabel>
                <Input id="project-name" autoFocus maxLength={200} value={name} onChange={(event) => setName(event.target.value)} />
              </Field>
            </FieldGroup>
            {error && <Alert variant="destructive"><AlertDescription>{error}</AlertDescription></Alert>}
            <DialogFooter>
              <DialogClose render={<Button type="button" variant="outline" disabled={busy} />}>Cancel</DialogClose>
              <Button type="submit" disabled={busy || !name.trim()}>{action?.kind === 'rename' ? 'Save' : 'Create project'}</Button>
            </DialogFooter>
          </form>
        </DialogContent>
      </Dialog>
      <AlertDialog open={action?.kind === 'archive'} onOpenChange={close}>
        <AlertDialogContent initialFocus={cancelArchive} finalFocus={finalFocus}>
          <AlertDialogHeader>
            <AlertDialogTitle>Archive “{action?.kind === 'archive' ? action.project.name : ''}”?</AlertDialogTitle>
            <AlertDialogDescription>
              Archived projects accept no new chats or saves. Saved files and existing sessions are kept.
            </AlertDialogDescription>
          </AlertDialogHeader>
          {error && <Alert variant="destructive"><AlertDescription>{error}</AlertDescription></Alert>}
          <AlertDialogFooter>
            <AlertDialogCancel ref={cancelArchive} disabled={busy}>Cancel</AlertDialogCancel>
            <Button variant="destructive" disabled={busy} onClick={() => {
              if (action?.kind === 'archive') void run(() => onArchive(action.project))
            }}>Archive</Button>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </>
  )
}

export interface SaveDraft {
  /** Display name of the session item under review. */
  label: string
  sizeBytes: number
  origin: string
  folder: ProjectFolder
  name: string
  source: ProjectSaveSource
  download?: () => Promise<void>
}

const folderLabels: Record<ProjectFolder, string> = { sources: 'Sources', results: 'Results', notes: 'Notes' }

function folderChoices(draft: SaveDraft): ProjectFolder[] {
  return draft.source.kind === 'answer' ? ['notes'] : ['sources', 'results']
}

/** Reviewed save of one committed session item. A conflict keeps the draft and the dialog open. */
export function SaveToProjectDialog({ api, projectId, draft, heads, onClose, onSaved, onRefresh, finalFocus }: {
  api: FleetApi
  projectId: string
  draft: SaveDraft | null
  heads: ProjectFile[]
  onClose: () => void
  onSaved: (file: ProjectFile) => void
  onRefresh: () => Promise<ProjectFile[]>
  finalFocus?: () => HTMLElement | null
}) {
  const [opened, setOpened] = useState<SaveDraft | null>(null)
  const [folder, setFolder] = useState<ProjectFolder>('sources')
  const [name, setName] = useState('')
  const [requestId, setRequestId] = useState('')
  const [base, setBase] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [conflict, setConflict] = useState<ProjectFile | null>(null)
  const alertRef = useRef<HTMLDivElement>(null)
  const [rejections, setRejections] = useState(0)
  // Move focus to the rejected save once its explanation is on screen.
  useEffect(() => {
    if (rejections) alertRef.current?.focus()
  }, [rejections])
  if (draft !== opened) {
    setOpened(draft)
    if (draft) {
      setFolder(draft.folder)
      setName(draft.name)
      setRequestId(crypto.randomUUID())
      setError('')
      setConflict(null)
      const head = heads.find(({ path }) => path === `${draft.folder}/${draft.name}`)
      setBase(head?.id ?? null)
    }
  }
  const path = `${folder}/${name.trim()}`
  const head = heads.find((file) => file.path === path)

  function retarget(nextFolder: ProjectFolder, nextName: string) {
    setFolder(nextFolder)
    setName(nextName)
    // A different target is a different save and needs its own receipt.
    setRequestId(crypto.randomUUID())
    setBase(heads.find((file) => file.path === `${nextFolder}/${nextName.trim()}`)?.id ?? null)
    setConflict(null)
    setError('')
  }

  async function save() {
    if (!draft || !name.trim()) return
    setBusy(true)
    setError('')
    try {
      const file = await saveToProject(api, projectId, {
        request_id: requestId, path, expected_file_id: base, source: draft.source,
      })
      onSaved(file)
      onClose()
    } catch (failure) {
      setError(errorMessage(failure))
      if (isSaveConflict(failure)) {
        const latest = (await onRefresh().catch(() => heads)).find((file) => file.path === path) ?? null
        setConflict(latest)
        if (!latest) setBase(null)
        setRequestId(crypto.randomUUID())
      }
      setRejections((count) => count + 1)
    } finally {
      setBusy(false)
    }
  }

  const replacing = conflict ?? head
  return (
    <Dialog open={Boolean(draft)} onOpenChange={(open) => { if (!open && !busy) onClose() }}>
      <DialogContent finalFocus={finalFocus} className="sm:max-w-md">
        <DialogHeader>
          <DialogTitle>Save to project</DialogTitle>
          <DialogDescription>
            Review what other sessions in this project will be able to open. Nothing is shared until you save.
          </DialogDescription>
        </DialogHeader>
        {draft && (
          <dl className="grid grid-cols-[auto_minmax(0,1fr)] gap-x-3 gap-y-1 text-xs">
            <dt className="text-muted-foreground">Item</dt><dd className="truncate">{draft.label}</dd>
            <dt className="text-muted-foreground">Size</dt><dd>{formatFileSize(draft.sizeBytes)}</dd>
            <dt className="text-muted-foreground">From</dt><dd>{draft.origin}</dd>
          </dl>
        )}
        <form className="flex flex-col gap-4" onSubmit={(event) => {
          event.preventDefault()
          void save()
        }}>
          <FieldGroup>
            <div className="grid grid-cols-[10rem_minmax(0,1fr)] gap-2">
              <Field>
                <FieldLabel htmlFor="project-save-folder">Folder</FieldLabel>
                <Select value={folder} disabled={busy || !draft || folderChoices(draft).length < 2} onValueChange={(value) => {
                  const next = draft && folderChoices(draft).find((choice) => choice === value)
                  if (next) retarget(next, name)
                }}>
                  <SelectTrigger id="project-save-folder" className="w-full" aria-label={`Folder: ${folderLabels[folder]}`} />
                  <SelectContent>
                    {draft && folderChoices(draft).map((choice, index) => (
                      <SelectItem key={choice} index={index} value={choice}>{folderLabels[choice]}</SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              </Field>
              <Field>
                <FieldLabel htmlFor="project-save-name">Name</FieldLabel>
                <Input id="project-save-name" autoFocus value={name} disabled={busy} maxLength={200}
                  onChange={(event) => retarget(folder, event.target.value)} />
              </Field>
            </div>
            <FieldDescription>
              {replacing
                ? `Creates a new version of ${replacing.path}. Revision ${replacing.revision} (${formatFileSize(replacing.size_bytes)}) stays in its history.`
                : `Creates ${path}.`}
            </FieldDescription>
          </FieldGroup>
          {error && <SaveError alertRef={alertRef} error={error} conflict={conflict} />}
          <DialogFooter className="flex-wrap">
            {draft?.download && error && (
              <Button type="button" variant="ghost" disabled={busy} onClick={() => {
                void draft.download?.().catch((failure) => setError(errorMessage(failure)))
              }}>Download draft</Button>
            )}
            <DialogClose render={<Button type="button" variant="outline" disabled={busy} />}>Cancel</DialogClose>
            {conflict ? (
              <Button type="button" disabled={busy} onClick={(event) => {
                event.preventDefault()
                setBase(conflict.id)
                setConflict(null)
                setError('')
              }}>Review replacement</Button>
            ) : (
              <Button type="submit" disabled={busy || !name.trim()}>{busy ? 'Saving…' : replacing ? 'Save new version' : 'Save to project'}</Button>
            )}
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  )
}

function SaveError({ alertRef, error, conflict }: {
  alertRef: RefObject<HTMLDivElement | null>
  error: string
  conflict: ProjectFile | null
}) {
  return (
    <Alert ref={alertRef} tabIndex={-1} variant="destructive">
      {(conflict || error.startsWith('Target changed')) && <AlertTitle>Not saved. Your draft is unchanged.</AlertTitle>}
      <AlertDescription>
        {conflict
          ? `Another session saved revision ${conflict.revision} of ${conflict.path}. Replace it with this draft, choose another name, or download the draft.`
          : error}
      </AlertDescription>
    </Alert>
  )
}
