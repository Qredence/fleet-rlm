import { useRef, useState } from 'react'
import { saveToProject, type useProjectFiles } from '@/hooks/use-projects'
import type { WorkspaceFiles } from '@/hooks/use-workspace-files'
import { errorMessage, type FleetApi, type ProjectFile, type Session, type WorkspaceFile } from '@/lib/api'
import { fileDraft, isRegistered, type SaveDraft } from '@/lib/save-draft'

type UploadEntry = { id: number; record?: WorkspaceFile }

/** Saves thread items to the project: uploads directly, and everything else through a reviewed draft. */
export function useProjectSharing({ api, session, projectId, files, projectFiles, onPublished }: {
  api: FleetApi
  session: Session
  projectId?: string
  files: WorkspaceFiles
  projectFiles: ReturnType<typeof useProjectFiles>
  onPublished?: (id: string, revision: number) => void
}) {
  const [draft, setDraft] = useState<SaveDraft | null>(null)
  const [draftUpload, setDraftUpload] = useState<number | null>(null)
  const [sharing, setSharing] = useState(false)
  const [error, setError] = useState('')
  const trigger = useRef<HTMLElement | null>(null)

  function review(next: SaveDraft, from?: HTMLElement | null) {
    trigger.current = from ?? (document.activeElement instanceof HTMLElement ? document.activeElement : null)
    setDraft(next)
  }

  function reviewUpload({ id, record }: UploadEntry) {
    if (!isRegistered(record)) return
    setDraftUpload(id)
    review(fileDraft(api, session, record))
  }

  /** Resolves with whether every upload was shared. The first failure opens for review. */
  async function publishUploads(entries: UploadEntry[]) {
    if (!projectId) return false
    setSharing(true)
    let needsReview = false
    for (const entry of entries) {
      if (!isRegistered(entry.record)) continue
      const { name, source } = fileDraft(api, session, entry.record)
      try {
        const saved = await saveToProject(api, projectId, {
          request_id: crypto.randomUUID(), path: `sources/${name}`, expected_file_id: null, source,
        })
        if (saved.revision != null) onPublished?.(projectId, saved.revision)
        files.markSaved(entry.id, saved.path)
      } catch (failure) {
        if (!needsReview) reviewUpload(entry)
        needsReview = true
        setError(`Uploaded to this thread. Review before sharing. ${errorMessage(failure)}`)
      }
    }
    if (entries.length) projectFiles.refresh()
    setSharing(false)
    return !needsReview
  }

  function closeReview() {
    setDraft(null)
    setDraftUpload(null)
  }

  function onSaved(file: ProjectFile) {
    setError('')
    if (projectId && file.revision != null) onPublished?.(projectId, file.revision)
    if (draftUpload !== null) files.markSaved(draftUpload, file.path)
    projectFiles.refresh()
  }

  return {
    sharing, error, draft, review, reviewUpload, publishUploads, closeReview, onSaved,
    /** Where focus goes when the review closes. */
    reviewTrigger: () => trigger.current?.isConnected ? trigger.current : null,
  }
}

export type ProjectSharing = ReturnType<typeof useProjectSharing>
