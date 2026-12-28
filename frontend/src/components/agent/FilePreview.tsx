import { Download, FileText, PackagePlus, Pencil, Save, X } from 'lucide-react'
import { lazy, useEffect, useEffectEvent, useRef, useState, type ReactNode } from 'react'
import { Deferred } from '@/components/Deferred'
import { IconButton } from '@/components/IconButton'
import { Markdown } from '@/components/Markdown'
import { Alert, AlertDescription } from '@/components/ui/alert'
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
import { AspectRatio } from '@/components/ui/aspect-ratio'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Skeleton } from '@/components/ui/skeleton'
import { errorMessage, type FleetApi, type Skill } from '@/lib/api'
import { formatFileSize } from '@/lib/file-tree'
import { isInlineDocument } from '@/hooks/use-files-panel'
import { DocxPreview } from './DocxPreview'
import type { DocumentFormat, EditorDraft } from './editor/types'
import { InlineMessagePages } from './InlineMessagePreview'
import { PdfPreview } from './PdfPreview'
import { PptxPreview } from './PptxPreview'
import type { RichDocumentEditorHandle } from './RichDocumentEditor'
import { XlsxPreview } from './XlsxPreview'

const RichDocumentEditor = lazy(() => import('./RichDocumentEditor'))

const textLimit = 128 * 1024
const markdownEditLimit = 2 * 1024 * 1024
const mediaLimit = 20 * 1024 * 1024
const skillLimit = 64 * 1024
const pdfType = 'application/pdf'
const xlsxType = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
const docxType = 'application/vnd.openxmlformats-officedocument.wordprocessingml.document'
const pptxType = 'application/vnd.openxmlformats-officedocument.presentationml.presentation'
const mediaTypes = new Map([
  ['png', 'image/png'], ['jpg', 'image/jpeg'], ['jpeg', 'image/jpeg'], ['gif', 'image/gif'],
  ['webp', 'image/webp'], ['avif', 'image/avif'], ['bmp', 'image/bmp'], ['svg', 'image/svg+xml'],
  ['pdf', pdfType],
  ['xlsx', xlsxType],
  ['docx', docxType],
  ['pptx', pptxType],
])
const textExtensions = new Set([
  'txt', 'md', 'markdown', 'csv', 'tsv', 'json', 'jsonl', 'ndjson', 'log', 'xml', 'html',
  'yaml', 'yml', 'toml', 'ini', 'sql', 'py', 'js', 'ts', 'css', 'sh', 'ipynb',
])

type Preview =
  | { kind: 'text'; content: string; truncated: boolean; skillDigest?: string }
  | { kind: 'inline'; content: string }
  | { kind: 'image'; url: string }
  | { kind: 'pdf'; bytes: Uint8Array }
  | { kind: 'xlsx'; bytes: Uint8Array }
  | { kind: 'docx'; bytes: Uint8Array }
  | { kind: 'pptx'; bytes: Uint8Array }
  | { kind: 'unavailable'; message: string }
  | { kind: 'error'; message: string }

function mediaPreview(mediaType: string, bytes: Uint8Array<ArrayBuffer>): { preview: Preview; objectUrl?: string } {
  if (mediaType === pdfType) return { preview: { kind: 'pdf', bytes } }
  if (mediaType === xlsxType) return { preview: { kind: 'xlsx', bytes } }
  if (mediaType === docxType) return { preview: { kind: 'docx', bytes } }
  if (mediaType === pptxType) return { preview: { kind: 'pptx', bytes } }
  const objectUrl = URL.createObjectURL(new Blob([bytes], { type: mediaType }))
  return { preview: { kind: 'image', url: objectUrl }, objectUrl }
}

function editableFormatFor(extension: string, isSkillArtifact: boolean, path: string): DocumentFormat | null {
  if (isSkillArtifact || isInlineDocument(path)) return null
  if (extension === 'md' || extension === 'markdown') return 'md'
  if (extension === 'docx') return 'docx'
  return null
}

async function readPrefix(response: Response, limit: number) {
  const bytes = new Uint8Array(limit)
  const reader = response.body?.getReader()
  if (!reader) return { bytes: bytes.subarray(0, 0), truncated: false }
  let offset = 0
  try {
    for (;;) {
      const { done, value } = await reader.read()
      if (done) return { bytes: bytes.subarray(0, offset), truncated: false }
      const part = value.subarray(0, limit - offset)
      bytes.set(part, offset)
      offset += part.length
      if (part.length < value.length) {
        await reader.cancel()
        return { bytes, truncated: true }
      }
    }
  } finally {
    reader.releaseLock()
  }
}

async function fetchFullMarkdown(load: (signal: AbortSignal) => Promise<Response>, signal: AbortSignal) {
  const response = await load(signal)
  if (signal.aborted) return { aborted: true as const }
  const tooLarge = `Markdown files larger than ${formatFileSize(markdownEditLimit)} cannot be edited in the browser.`
  if (Number(response.headers.get('content-length')) > markdownEditLimit) {
    await response.body?.cancel()
    return signal.aborted ? { aborted: true as const } : { aborted: false as const, error: tooLarge }
  }
  const { bytes, truncated } = await readPrefix(response, markdownEditLimit)
  if (signal.aborted) return { aborted: true as const }
  if (truncated) return { aborted: false as const, error: tooLarge }
  return { aborted: false as const, text: new TextDecoder().decode(bytes) }
}

function isAbortFailure(failure: unknown, signal: AbortSignal): boolean {
  return signal.aborted || (failure instanceof DOMException && failure.name === 'AbortError')
}

interface ThreadFile {
  sessionId: string
  onSkillInstalled: (skill: Skill) => void
  load?: undefined
}

/** Bytes from another owner, such as a saved project version. Skills install from a thread's own artifact only. */
interface LoadedFile {
  sessionId?: undefined
  onSkillInstalled?: undefined
  load: (signal: AbortSignal) => Promise<Response>
}

export interface FilePreviewEditProps {
  canEdit?: boolean
  editDisabledReason?: string
  isProjectFile?: boolean
  expectedSha256?: string
  pinnedSha256?: string
  editing?: boolean
  onEditingChange?: (editing: boolean, expectedSha256?: string) => void
  onSavingChange?: (saving: boolean) => void
  draft?: EditorDraft
  onDraftChange?: (draft: EditorDraft | undefined) => void
  onSaveEdit?: (blob: Blob, expectedSha256?: string) => Promise<void>
}

export function FilePreview({
  api,
  path,
  onClose,
  onDownload,
  heading,
  actions,
  notice,
  canEdit = false,
  canInstallGlobal = false,
  editDisabledReason,
  isProjectFile = false,
  expectedSha256,
  pinnedSha256,
  editing: controlledEditing,
  onEditingChange,
  onSavingChange,
  draft,
  onDraftChange,
  onSaveEdit,
  ...source
}: (ThreadFile | LoadedFile) & FilePreviewEditProps & {
  api: FleetApi
  path: string
  onClose?: () => void
  onDownload: () => Promise<void>
  /** Replaces the file name where the surrounding panel already shows it. */
  heading?: string
  actions?: ReactNode
  notice?: ReactNode
  canInstallGlobal?: boolean
}) {
  const [preview, setPreview] = useState<Preview>()
  const [downloadError, setDownloadError] = useState('')
  const [downloading, setDownloading] = useState(false)
  const [installing, setInstalling] = useState<'project' | 'global' | null>(null)
  const [installed, setInstalled] = useState<{ skill: Skill; scope: 'project' | 'global' }>()
  const [installError, setInstallError] = useState('')
  const [localEditing, setLocalEditing] = useState(false)
  const [localPinnedSha, setLocalPinnedSha] = useState<string>()
  const [localDraft, setLocalDraft] = useState<EditorDraft>()
  const [fullMarkdown, setFullMarkdown] = useState<string>()
  const [preparingEdit, setPreparingEdit] = useState(false)
  const [saving, setSaving] = useState(false)
  const [saveError, setSaveError] = useState('')
  const [reloadVersion, setReloadVersion] = useState(0)
  const [confirmDiscard, setConfirmDiscard] = useState<'cancel' | 'close' | null>(null)
  const editorRef = useRef<RichDocumentEditorHandle>(null)
  const editRequestRef = useRef<AbortController | null>(null)

  const name = path.split('/').at(-1) ?? path
  const dot = name.lastIndexOf('.')
  const extension = dot < 0 ? '' : name.slice(dot + 1).toLowerCase()
  const { sessionId } = source
  const isSkillArtifact = sessionId !== undefined && path.startsWith('artifacts/') && name === 'SKILL.md'
  // Review the exact instructions and YAML that will be installed.
  const isMarkdown = !isSkillArtifact && (extension === 'md' || extension === 'markdown')
  const editableFormat = editableFormatFor(extension, isSkillArtifact, path)
  const supportsEdit = Boolean(editableFormat && onSaveEdit)
  const editing = controlledEditing ?? localEditing
  const activeDraft = draft ?? localDraft
  const activePinnedSha = pinnedSha256 ?? activeDraft?.expectedSha256 ?? localPinnedSha
  const isStaleOnServer = Boolean(editing && activePinnedSha && expectedSha256 && activePinnedSha !== expectedSha256)
  const dirty = Boolean(activeDraft?.dirty)

  function setEditing(next: boolean, sha?: string) {
    if (onEditingChange) {
      onEditingChange(next, sha)
    } else {
      setLocalEditing(next)
      setLocalPinnedSha(next ? sha : undefined)
    }
  }

  function updateSaving(next: boolean) {
    setSaving(next)
    onSavingChange?.(next)
  }

  function updateDraft(next: EditorDraft | undefined) {
    const withPin = next && activePinnedSha && !next.expectedSha256
      ? { ...next, expectedSha256: activePinnedSha }
      : next
    if (onDraftChange) onDraftChange(withPin)
    else setLocalDraft(withPin)
  }

  // Callers often pass an inline loader. Reading it as an event keeps a re-render from refetching.
  const read = useEffectEvent((signal: AbortSignal) =>
    source.load ? source.load(signal) : api.getFile(source.sessionId, path, signal))

  useEffect(() => {
    const request = new AbortController()
    const mediaType = mediaTypes.get(extension)
    const isText = textExtensions.has(extension)
    let objectUrl: string | undefined

    async function load() {
      if (!mediaType && !isText) {
        setPreview({ kind: 'unavailable', message: 'Download this file to open it.' })
        return
      }
      const response = await read(request.signal)
      if (isInlineDocument(path)) {
        const content = await response.text()
        if (!request.signal.aborted) setPreview({ kind: 'inline', content })
        return
      }
      const limit = isText ? textLimit : mediaLimit
      if (mediaType && Number(response.headers.get('content-length')) > limit) {
        await response.body?.cancel()
        if (!request.signal.aborted) {
          setPreview({ kind: 'unavailable', message: `Files larger than ${formatFileSize(limit)} are available to download.` })
        }
        return
      }
      const { bytes, truncated } = await readPrefix(response, limit)
      if (request.signal.aborted) return
      if (isText) {
        const content = new TextDecoder().decode(bytes, { stream: truncated })
        let skillDigest: string | undefined
        if (isSkillArtifact && !truncated && bytes.length <= skillLimit && globalThis.crypto?.subtle) {
          const digest = await globalThis.crypto.subtle.digest('SHA-256', bytes)
          skillDigest = Array.from(new Uint8Array(digest), (byte) => byte.toString(16).padStart(2, '0')).join('')
        }
        if (!request.signal.aborted) setPreview({ kind: 'text', content, truncated, skillDigest })
      } else if (truncated) {
        setPreview({ kind: 'unavailable', message: `Files larger than ${formatFileSize(limit)} are available to download.` })
      } else if (mediaType) {
        const result = mediaPreview(mediaType, bytes)
        objectUrl = result.objectUrl
        setPreview(result.preview)
      }
    }

    void load().catch((failure) => {
      if (!request.signal.aborted) setPreview({ kind: 'error', message: errorMessage(failure) })
    })
    return () => {
      request.abort()
      if (objectUrl) URL.revokeObjectURL(objectUrl)
    }
  }, [api, extension, isSkillArtifact, path, reloadVersion, sessionId])

  useEffect(() => () => {
    editRequestRef.current?.abort()
    editRequestRef.current = null
  }, [path, sessionId])

  useEffect(() => {
    // Controlled editors lift beforeunload to useEditorDrafts so it survives FilePreview unmounts.
    if (onDraftChange || !editing || !dirty) return
    const handleBeforeUnload = (event: BeforeUnloadEvent) => {
      event.preventDefault()
    }
    window.addEventListener('beforeunload', handleBeforeUnload)
    return () => window.removeEventListener('beforeunload', handleBeforeUnload)
  }, [dirty, editing, onDraftChange])

  async function download() {
    setDownloadError('')
    setDownloading(true)
    try {
      await onDownload()
    } catch (failure) {
      setDownloadError(errorMessage(failure))
    } finally {
      setDownloading(false)
    }
  }

  async function install(sha256: string, scope: 'project' | 'global') {
    if (source.load || installing !== null) return
    setInstallError('')
    setInstalling(scope)
    try {
      const skill = await api.installSkill(source.sessionId, path, sha256, scope)
      source.onSkillInstalled(skill)
      setInstalled({ skill, scope })
    } catch (failure) {
      setInstallError(errorMessage(failure))
    } finally {
      setInstalling(null)
    }
  }

  async function enterEdit() {
    if (!editableFormat || !canEdit || !onSaveEdit) return
    const initialSha = expectedSha256
    setSaveError('')
    if (editableFormat === 'md' && preview?.kind === 'text' && preview.truncated && !activeDraft?.source && !activeDraft?.doc) {
      editRequestRef.current?.abort()
      const controller = new AbortController()
      editRequestRef.current = controller
      setPreparingEdit(true)
      try {
        const loader = (signal: AbortSignal) => (source.load ? source.load(signal) : api.getFile(source.sessionId, path, signal))
        const result = await fetchFullMarkdown(loader, controller.signal)
        if (result.aborted) return
        if (result.error) {
          setSaveError(result.error)
          return
        }
        setFullMarkdown(result.text)
      } catch (failure) {
        if (isAbortFailure(failure, controller.signal)) return
        setSaveError(errorMessage(failure))
        return
      } finally {
        if (editRequestRef.current === controller) {
          editRequestRef.current = null
          setPreparingEdit(false)
        }
      }
      if (controller.signal.aborted) return
    }
    setEditing(true, initialSha)
  }

  async function saveEdit() {
    if (!onSaveEdit || !editorRef.current || saving) return
    const saveSha = activePinnedSha ?? expectedSha256
    setSaveError('')
    updateSaving(true)
    try {
      const { blob, draft: nextDraft } = await editorRef.current.buildBlob()
      updateDraft(saveSha ? { ...nextDraft, expectedSha256: saveSha } : nextDraft)
      await onSaveEdit(blob, saveSha)
      updateDraft(undefined)
      setFullMarkdown(undefined)
      setLocalPinnedSha(undefined)
      setReloadVersion((value) => value + 1)
      setEditing(false)
    } catch (failure) {
      setSaveError(errorMessage(failure))
    } finally {
      updateSaving(false)
    }
  }

  function finishDiscard(target: 'cancel' | 'close') {
    if (saving) return
    setConfirmDiscard(null)
    updateDraft(undefined)
    setFullMarkdown(undefined)
    setLocalPinnedSha(undefined)
    setSaveError('')
    setEditing(false)
    if (target === 'close') onClose?.()
  }

  function requestCancel() {
    if (dirty) setConfirmDiscard('cancel')
    else finishDiscard('cancel')
  }

  function requestClose() {
    if (editing && dirty) setConfirmDiscard('close')
    else onClose?.()
  }

  const skillDigest = preview?.kind === 'text' ? preview.skillDigest : undefined
  const canEnterEdit = supportsEdit && (
    (editableFormat === 'md' && preview?.kind === 'text')
    || (editableFormat === 'docx' && preview?.kind === 'docx')
  )
  const editSeedMarkdown = fullMarkdown ?? (preview?.kind === 'text' ? preview.content : undefined)
  const editSeedDocx = preview?.kind === 'docx' ? preview.bytes : undefined

  return (
    <section aria-label="File preview" className="flex min-h-0 min-w-0 flex-1 flex-col">
      <header className="flex shrink-0 flex-wrap items-center gap-x-2 gap-y-1.5 border-b px-3 py-2">
        <div className="flex min-w-28 flex-1 items-center gap-2">
          <FileText className="size-4 shrink-0 text-muted-foreground" aria-hidden="true" />
          <h3 className="min-w-0 flex-1 truncate text-sm font-medium" title={path}>{heading ?? name}</h3>
          {editing && dirty && <Badge variant="secondary" className="shrink-0">Unsaved</Badge>}
        </div>
        <div className="ml-auto flex shrink-0 flex-wrap items-center justify-end gap-1">
          {skillDigest && !installed && (
            <>
              <Button size="xs" disabled={installing !== null} onClick={() => void install(skillDigest, 'project')}>
                <PackagePlus data-icon="inline-start" /> {installing === 'project' ? 'Installing…' : 'Install in project'}
              </Button>
              {canInstallGlobal && (
                <Button size="xs" variant="outline" disabled={installing !== null} onClick={() => void install(skillDigest, 'global')}>
                  {installing === 'global' ? 'Installing…' : 'Install globally'}
                </Button>
              )}
            </>
          )}
          {editing ? (
            <>
              <Button size="xs" variant="ghost" disabled={saving} onClick={requestCancel}>
                Cancel
              </Button>
              <Button size="xs" disabled={saving} onClick={() => void saveEdit()}>
                <Save data-icon="inline-start" /> {saving ? 'Saving…' : 'Save'}
              </Button>
            </>
          ) : (
            canEnterEdit && (
              <Button
                size="xs"
                variant="outline"
                disabled={!canEdit || preparingEdit}
                title={!canEdit ? editDisabledReason : undefined}
                onClick={() => void enterEdit()}
              >
                <Pencil data-icon="inline-start" /> {preparingEdit ? 'Loading…' : 'Edit'}
              </Button>
            )
          )}
          {!editing && actions}
          <IconButton label="Download file" disabled={downloading || saving} onClick={() => void download()}>
            <Download />
          </IconButton>
          {onClose && (
            <IconButton label="Close file preview" disabled={saving} onClick={requestClose}>
              <X />
            </IconButton>
          )}
        </div>
      </header>
      {notice}
      {isStaleOnServer && (
        <Alert role="status">
          <AlertDescription>
            This file changed since you started editing. Saving will check for conflicts instead of overwriting newer changes.
          </AlertDescription>
        </Alert>
      )}
      {saveError && <Alert variant="destructive"><AlertDescription>{saveError}</AlertDescription></Alert>}
      {downloadError && <Alert variant="destructive"><AlertDescription>{downloadError}</AlertDescription></Alert>}
      {installError && <Alert variant="destructive"><AlertDescription>{installError}</AlertDescription></Alert>}
      {installed && (
        <p role="status" className="shrink-0 border-b px-3 py-2 text-sm">
          Installed /{installed.skill.name}. {installed.scope === 'global' ? 'Available to threads in every project.' : 'Available to threads in this project.'}
        </p>
      )}
      {editing && editableFormat ? (
        <Deferred fallback={<Skeleton role="status" aria-label="Loading editor" className="m-3 h-48 motion-reduce:animate-none" />}>
          <RichDocumentEditor
            ref={editorRef}
            format={editableFormat}
            initialMarkdown={editableFormat === 'md' ? editSeedMarkdown : undefined}
            initialDocxBytes={editableFormat === 'docx' ? editSeedDocx : undefined}
            draft={activeDraft}
            isProjectFile={isProjectFile}
            onDraftChange={updateDraft}
            onSaveShortcut={() => void saveEdit()}
          />
        </Deferred>
      ) : preview?.kind === 'inline' ? <InlineMessagePages text={preview.content} /> : (
        <div className="min-h-0 min-w-0 flex-1 overflow-auto overscroll-contain bg-background">
          <div className="min-h-32 min-w-0">
            {!preview && <Skeleton role="status" aria-label="Loading preview" className="h-32 motion-reduce:animate-none" />}
            {preview?.kind === 'unavailable' && <p className="p-4 text-muted-foreground">{preview.message}</p>}
            {preview?.kind === 'error' && <Alert variant="destructive"><AlertDescription>{preview.message}</AlertDescription></Alert>}
            {preview?.kind === 'text' && (
              <>
                {preview.truncated && <p className="border-b px-4 py-2 text-xs text-muted-foreground">Showing the first 128 KiB.</p>}
                {isMarkdown && preview.content ? (
                  <div aria-label="File contents" tabIndex={0} className="min-w-0 wrap-anywhere p-4">
                    <Markdown mode="static" disallowedElements={['a', 'img']}>{preview.content}</Markdown>
                  </div>
                ) : (
                  <pre aria-label="File contents" tabIndex={0} className="whitespace-pre-wrap wrap-anywhere p-4 font-mono text-xs leading-relaxed">
                    {preview.content || 'This file is empty.'}
                  </pre>
                )}
              </>
            )}
            {preview?.kind === 'image' && (
              <div className="mx-auto max-w-[min(100%,112dvh)]">
                <AspectRatio ratio={16 / 9}>
                  <img
                    src={preview.url}
                    alt={name}
                    className="size-full object-contain"
                    onError={() => setPreview({ kind: 'error', message: 'The browser could not display this image.' })}
                  />
                </AspectRatio>
              </div>
            )}
            {preview?.kind === 'pdf' && <PdfPreview bytes={preview.bytes} />}
            {preview?.kind === 'xlsx' && <XlsxPreview bytes={preview.bytes} />}
            {preview?.kind === 'docx' && <DocxPreview bytes={preview.bytes} />}
            {preview?.kind === 'pptx' && <PptxPreview bytes={preview.bytes} />}
          </div>
        </div>
      )}
      <AlertDialog open={confirmDiscard !== null} onOpenChange={(open) => { if (!open && !saving) setConfirmDiscard(null) }}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>Discard unsaved changes?</AlertDialogTitle>
            <AlertDialogDescription>
              Your edits to {name} have not been saved yet.
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>Keep editing</AlertDialogCancel>
            <AlertDialogAction variant="destructive" disabled={saving} onClick={() => confirmDiscard && finishDiscard(confirmDiscard)}>
              Discard
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </section>
  )
}
