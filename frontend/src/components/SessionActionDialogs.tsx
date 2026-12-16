import { useRef, useState } from 'react'
import type { Session } from '@/lib/api'
import { Alert, AlertDescription } from '@/components/ui/alert'
import {
  AlertDialog, AlertDialogCancel, AlertDialogContent, AlertDialogDescription, AlertDialogFooter,
  AlertDialogHeader, AlertDialogTitle,
} from '@/components/ui/alert-dialog'
import { Button } from '@/components/ui/button'
import {
  Dialog, DialogClose, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle,
} from '@/components/ui/dialog'
import { Field, FieldGroup, FieldLabel } from '@/components/ui/field'
import { Ellipsis, Pencil, Trash2 } from 'lucide-react'
import { DeferredDropdownMenu } from '@/components/ui/deferred-dropdown-menu'
import { errorMessage } from '@/lib/api'
import { Input } from '@/components/ui/input'

export function SessionActionDialogs({ action, finalFocus, closeAction, title, setTitle, changing, actionError, commitAction }: {
  action: { kind: 'rename' | 'delete'; session: Session } | null
  finalFocus: () => HTMLButtonElement | null
  closeAction: (open: boolean) => void
  title: string
  setTitle: (title: string) => void
  changing: boolean
  actionError: string
  commitAction: () => Promise<void>
}) {
  const cancelDelete = useRef<HTMLButtonElement>(null)
  return (
    <>
      <Dialog open={action?.kind === 'rename'} onOpenChange={closeAction}>
        <DialogContent finalFocus={finalFocus}>
          <DialogHeader>
            <DialogTitle>Rename thread</DialogTitle>
            <DialogDescription>Choose a title for this conversation.</DialogDescription>
          </DialogHeader>
          <form className="flex flex-col gap-4" onSubmit={(event) => {
            event.preventDefault()
            if (title.trim()) void commitAction()
          }}>
            <FieldGroup>
              <Field>
                <FieldLabel htmlFor="session-title">Thread title</FieldLabel>
                <Input id="session-title" autoFocus maxLength={200} value={title} onChange={(event) => setTitle(event.target.value)} />
              </Field>
            </FieldGroup>
            {actionError && <Alert variant="destructive"><AlertDescription>{actionError}</AlertDescription></Alert>}
            <DialogFooter>
              <DialogClose render={<Button type="button" variant="outline" disabled={changing} />}>Cancel</DialogClose>
              <Button type="submit" disabled={changing || !title.trim()}>Save</Button>
            </DialogFooter>
          </form>
        </DialogContent>
      </Dialog>
      <AlertDialog open={action?.kind === 'delete'} onOpenChange={closeAction}>
        <AlertDialogContent initialFocus={cancelDelete} finalFocus={finalFocus}>
          <AlertDialogHeader>
            <AlertDialogTitle>Delete “{action?.session.title}”?</AlertDialogTitle>
            <AlertDialogDescription>This permanently deletes the conversation and its workspace files. {action?.session.project_id && 'Shared files, approved memories and project Skills remain in Context.'}</AlertDialogDescription>
          </AlertDialogHeader>
          {actionError && <Alert variant="destructive"><AlertDescription>{actionError}</AlertDescription></Alert>}
          <AlertDialogFooter>
            <AlertDialogCancel ref={cancelDelete} disabled={changing}>Cancel</AlertDialogCancel>
            <Button variant="destructive" disabled={changing} onClick={() => void commitAction()}>Delete</Button>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </>
  )
}

export function ThreadMenu({ session, rename, remove, disabled }: {
  session: Session
  rename: (title: string) => Promise<Session>
  remove: () => Promise<void>
  disabled: boolean
}) {
  const trigger = useRef<HTMLButtonElement>(null)
  const [kind, setKind] = useState<'rename' | 'delete' | null>(null)
  const [title, setTitle] = useState(session.title)
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  async function commit() {
    setBusy(true)
    try {
      if (kind === 'rename') await rename(title.trim())
      else await remove()
      setKind(null)
    } catch (failure) {
      setError(errorMessage(failure))
    } finally { setBusy(false) }
  }
  return (
    <>
      <DeferredDropdownMenu
        modal={false}
        trigger={<Button ref={trigger} disabled={disabled || busy} size="icon-sm" variant="ghost" aria-label="Thread options"><Ellipsis /></Button>}
        items={[
          { label: 'Rename thread', icon: <Pencil />, onSelect: () => { setError(''); setTitle(session.title); setKind('rename') } },
          { label: 'Delete thread', variant: 'destructive', icon: <Trash2 />, onSelect: () => { setError(''); setKind('delete') } },
        ]}
      />
      <SessionActionDialogs action={kind && { kind, session }} title={title} setTitle={setTitle}
        changing={busy} actionError={error} commitAction={commit} finalFocus={() => trigger.current}
        closeAction={(open) => { if (!open && !busy) setKind(null) }} />
    </>
  )
}
