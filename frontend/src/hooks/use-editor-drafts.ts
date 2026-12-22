import { useCallback, useEffect, useState } from 'react'
import type { EditorDraft } from '@/components/agent/editor/types'

export interface EditorDraftStore {
  drafts: ReadonlyMap<string, EditorDraft>
  editingKey: string | null
  savingKey: string | null
  hasDirty: boolean
  getDraft: (key: string) => EditorDraft | undefined
  getExpectedSha256: (key: string) => string | undefined
  isEditing: (key: string) => boolean
  isSaving: (key?: string | null) => boolean
  isDirty: (key: string | undefined | null) => boolean
  setDraft: (key: string, draft: EditorDraft | undefined) => void
  setEditing: (key: string, editing: boolean, expectedSha256?: string) => void
  setSaving: (key: string, saving: boolean) => void
  clearKey: (key: string) => void
}

/** Lifts rich-document editor drafts above panels that remount across dock<->drawer resizes. */
export function useEditorDrafts(): EditorDraftStore {
  const [drafts, setDrafts] = useState<ReadonlyMap<string, EditorDraft>>(() => new Map())
  const [editingKey, setEditingKey] = useState<string | null>(null)
  const [savingKey, setSavingKey] = useState<string | null>(null)
  const [pinnedShas, setPinnedShas] = useState<ReadonlyMap<string, string>>(() => new Map())

  let hasDirty = false
  for (const draft of drafts.values()) {
    if (draft.dirty) {
      hasDirty = true
      break
    }
  }

  useEffect(() => {
    if (!hasDirty) return
    const handleBeforeUnload = (event: BeforeUnloadEvent) => {
      event.preventDefault()
    }
    window.addEventListener('beforeunload', handleBeforeUnload)
    return () => window.removeEventListener('beforeunload', handleBeforeUnload)
  }, [hasDirty])

  const setDraft = useCallback((key: string, draft: EditorDraft | undefined) => {
    setDrafts((current) => {
      const next = new Map(current)
      if (draft) next.set(key, draft)
      else next.delete(key)
      return next
    })
  }, [])

  const setEditing = useCallback((key: string, editing: boolean, expectedSha256?: string) => {
    setEditingKey((current) => {
      if (editing) return key
      return current === key ? null : current
    })
    setPinnedShas((current) => {
      if (editing) {
        if (!expectedSha256 || current.has(key)) return current
        const next = new Map(current)
        next.set(key, expectedSha256)
        return next
      }
      if (!current.has(key)) return current
      const next = new Map(current)
      next.delete(key)
      return next
    })
  }, [])

  const setSaving = useCallback((key: string, saving: boolean) => {
    setSavingKey((current) => {
      if (saving) return key
      return current === key ? null : current
    })
  }, [])

  const clearKey = useCallback((key: string) => {
    setDrafts((current) => {
      if (!current.has(key)) return current
      const next = new Map(current)
      next.delete(key)
      return next
    })
    setPinnedShas((current) => {
      if (!current.has(key)) return current
      const next = new Map(current)
      next.delete(key)
      return next
    })
    setEditingKey((current) => (current === key ? null : current))
    setSavingKey((current) => (current === key ? null : current))
  }, [])

  const getDraft = useCallback((key: string) => drafts.get(key), [drafts])
  const getExpectedSha256 = useCallback(
    (key: string) => pinnedShas.get(key) ?? drafts.get(key)?.expectedSha256,
    [drafts, pinnedShas],
  )
  const isEditing = useCallback((key: string) => editingKey === key, [editingKey])
  const isSaving = useCallback(
    (key?: string | null) => (key ? savingKey === key : savingKey !== null),
    [savingKey],
  )
  const isDirty = useCallback(
    (key: string | undefined | null) => Boolean(key && drafts.get(key)?.dirty),
    [drafts],
  )

  return {
    drafts,
    editingKey,
    savingKey,
    hasDirty,
    getDraft,
    getExpectedSha256,
    isEditing,
    isSaving,
    isDirty,
    setDraft,
    setEditing,
    setSaving,
    clearKey,
  }
}
