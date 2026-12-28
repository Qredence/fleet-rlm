import { useCallback, useEffect, useRef, useState } from 'react'
import type { EditorDraftStore } from '@/hooks/use-editor-drafts'

export interface PendingNavigation {
  replaceDraft?: string
  leavingEdit: boolean
  editKey?: string | null
  proceed: () => void
}

/** Coordinates unsaved-edit and skill-draft navigation prompts without re-entrant double dialogs. */
export function useNavigationGuard(editorDrafts: EditorDraftStore, activeEditKey: string | null) {
  const [pending, setPending] = useState<PendingNavigation | null>(null)
  const confirmed = useRef(false)
  const settledRef = useRef<PendingNavigation | null>(null)

  const editSettled = Boolean(
    pending?.editKey
    && !editorDrafts.isDirty(pending.editKey)
    && !editorDrafts.isSaving(pending.editKey),
  )

  const nextPending = editSettled && pending
    ? (pending.replaceDraft ? { ...pending, leavingEdit: false, editKey: null } : null)
    : pending

  if (editSettled && pending && pending.replaceDraft) {
    setPending(nextPending)
  }

  useEffect(() => {
    if (!editSettled || !pending || pending.replaceDraft) return
    if (settledRef.current === pending) return
    settledRef.current = pending
    queueMicrotask(() => {
      setPending((current) => (current === pending ? null : current))
    })
    pending.proceed()
  }, [editSettled, pending])

  const saving = Boolean(nextPending?.editKey && editorDrafts.isSaving(nextPending.editKey))

  const close = useCallback(() => setPending(null), [])

  function guardNavigation(action: () => void, replaceDraft?: string) {
    if (confirmed.current) return action()
    const leavingEdit = Boolean(activeEditKey) && (
      editorDrafts.isDirty(activeEditKey) || editorDrafts.isSaving(activeEditKey)
    )
    if (!leavingEdit && !replaceDraft) {
      if (activeEditKey && editorDrafts.isEditing(activeEditKey)) editorDrafts.clearKey(activeEditKey)
      return action()
    }
    const editKey = leavingEdit ? activeEditKey : null
    setPending({
      replaceDraft,
      leavingEdit,
      editKey,
      proceed() {
        if (editKey || (activeEditKey && editorDrafts.isEditing(activeEditKey))) {
          editorDrafts.clearKey(editKey ?? activeEditKey!)
        }
        confirmed.current = true
        try {
          action()
        } finally {
          confirmed.current = false
        }
      },
    })
  }

  return { pending: nextPending, saving, close, guardNavigation }
}
