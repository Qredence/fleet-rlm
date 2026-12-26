import { useEffect, useRef } from 'react'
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
import type { PendingNavigation } from '@/hooks/use-navigation-guard'

export type { PendingNavigation }

export function ConfirmNavigationDialog({ pending, saving, onClose }: {
  pending: PendingNavigation | null
  saving: boolean
  onClose: () => void
}) {
  const cancel = useRef<HTMLButtonElement>(null)
  const confirmedPending = useRef<PendingNavigation | null>(null)
  useEffect(() => {
    if (!pending) confirmedPending.current = null
  }, [pending])
  const path = pending?.replaceDraft
  const [title, cancelLabel, confirmLabel] = path
    ? ['Replace skill draft?', 'Keep draft', 'Replace draft']
    : ['Discard unsaved changes?', 'Keep editing', 'Discard']
  const description = [
    path && `Recomputing ${path} will discard your skill draft.`,
    pending?.leavingEdit && 'Leaving this file will discard your unsaved edits.',
  ].filter(Boolean).join(' ')
  return (
    <AlertDialog open={pending !== null} onOpenChange={(open) => { if (!open) onClose() }}>
      <AlertDialogContent initialFocus={cancel}>
        <AlertDialogHeader>
          <AlertDialogTitle>{title}</AlertDialogTitle>
          <AlertDialogDescription>{description}</AlertDialogDescription>
        </AlertDialogHeader>
        <AlertDialogFooter>
          <AlertDialogCancel ref={cancel}>{cancelLabel}</AlertDialogCancel>
          <AlertDialogAction
            variant="destructive"
            disabled={saving}
            onClick={() => {
              if (saving || !pending || confirmedPending.current === pending) return
              confirmedPending.current = pending
              onClose()
              pending.proceed()
            }}
          >
            {confirmLabel}
          </AlertDialogAction>
        </AlertDialogFooter>
      </AlertDialogContent>
    </AlertDialog>
  )
}
