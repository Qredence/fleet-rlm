import { useCallback, useEffect, useRef, useState } from 'react'
import { errorMessage, type FleetApi, type WorkspaceFile } from '@/lib/api'
import type { WorkspaceFileEntry } from '@/lib/messages'

type Upload = {
  id: number
  file: File
  state: 'idle' | 'uploading' | 'done' | 'error'
  error?: string
  /** The person chose "Add to project". Sharing stays a separate, reviewed save. */
  share?: boolean
  record?: WorkspaceFile
  saved?: string
}

export function useWorkspaceFiles(api: FleetApi, sessionId: string, onFilesUploaded: () => void) {
  const [files, setFiles] = useState<WorkspaceFileEntry[] | null>(null)
  const [error, setError] = useState('')
  const [attachments, setAttachments] = useState<Upload[]>([])
  const listRequest = useRef<AbortController | null>(null)
  const uploadRequest = useRef<AbortController | null>(null)
  const nextId = useRef(0)

  const replace = useCallback((record: WorkspaceFile) => {
    listRequest.current?.abort()
    setFiles((current) => [...(current ?? []).filter(({ path }) => path !== record.path), record])
  }, [])

  const refresh = useCallback(() => {
    listRequest.current?.abort()
    const request = new AbortController()
    listRequest.current = request
    void Promise.allSettled([
      api.listFiles(sessionId, request.signal),
      api.listWorkspace(sessionId, request.signal),
    ]).then(([registered, workspace]) => {
      if (request.signal.aborted) return
      setFiles((current) => {
        const known = registered.status === 'fulfilled'
          ? registered.value : (current ?? []).filter(({ kind }) => kind !== 'workspace')
        const entries: WorkspaceFileEntry[] = workspace.status === 'fulfilled'
          ? workspace.value.map((entry) => ({ ...entry, kind: 'workspace' }))
          : (current ?? []).filter(({ kind }) => kind === 'workspace')
        const merged = new Map(known.map((entry) => [entry.path, entry]))
        for (const entry of entries) {
          if (!merged.has(entry.path)) merged.set(entry.path, entry)
        }
        return [...merged.values()]
      })
      const failure = registered.status === 'rejected' ? registered : workspace
      setError(failure.status === 'rejected' ? errorMessage(failure.reason) : '')
    })
  }, [api, sessionId])

  useEffect(() => {
    refresh()
    return () => {
      listRequest.current?.abort()
      uploadRequest.current?.abort()
    }
  }, [refresh])

  async function upload(batch: Upload[]): Promise<Upload[]> {
    const shared: Upload[] = []
    if (uploadRequest.current || !batch.length) return shared
    const request = new AbortController()
    uploadRequest.current = request
    const batchIds = new Set(batch.map(({ id }) => id))
    setAttachments((current) => [
      ...current.filter(({ id }) => !batchIds.has(id)),
      ...batch,
    ])
    let uploaded = false
    try {
      for (const entry of batch) {
        if (request.signal.aborted) break
        const update = (changes: Partial<Upload>) => setAttachments((current) => current.map(
          (item) => item.id === entry.id ? { ...item, ...changes } : item,
        ))
        update({ state: 'uploading' })
        try {
          const record = await api.uploadFile(sessionId, entry.file, request.signal)
          if (request.signal.aborted) break
          uploaded = true
          replace(record)
          update({ state: 'done', record })
          if (entry.share) shared.push({ ...entry, state: 'done', record })
        } catch (failure) {
          if (!request.signal.aborted) update({ state: 'error', error: errorMessage(failure) })
        }
      }
      if (uploaded && !request.signal.aborted) {
        refresh()
        onFilesUploaded()
      }
    } finally {
      uploadRequest.current = null
    }
    return shared
  }

  /** Resolves with the uploads that still await a reviewed project save. */
  function add(batch: File[], share = false) {
    return upload(batch.map((file) => ({ file, id: nextId.current++, state: 'idle', share })))
  }

  function retry(id: number) {
    const entry = attachments.find((item) => item.id === id && item.state === 'error')
    return entry ? upload([{ id, file: entry.file, state: 'idle', share: entry.share }]) : Promise.resolve([])
  }

  function markSaved(id: number, saved: string) {
    setAttachments((current) => current.map((item) => item.id === id ? { ...item, saved } : item))
  }

  function dismiss(id: number) {
    setAttachments((current) => current.filter((item) => item.id !== id))
  }

  function download(path: string) {
    setError('')
    void api.downloadFile(sessionId, path).catch((failure) => setError(errorMessage(failure)))
  }

  return {
    files, error, attachments, add, retry, dismiss, download, refresh, replace, markSaved,
    uploading: attachments.some(({ state }) => state === 'uploading' || state === 'idle'),
    hasFailed: attachments.some(({ state }) => state === 'error'),
    isUploading: () => uploadRequest.current !== null,
    // An upload waiting for its project review stays visible until saved or dismissed.
    clearCompleted: () => setAttachments((current) => current.filter(
      ({ state, share, saved }) => state !== 'done' || (share && !saved),
    )),
  }
}

export type WorkspaceFiles = ReturnType<typeof useWorkspaceFiles>
