import type { FleetApi, ProjectFolder, ProjectSaveSource, Session, WorkspaceFile } from './api'

/** One committed session item under review, before it is saved to a project. */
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

/** Plain workspace entries have no version, so only registered files can be saved to a project. */
export function isRegistered(file: unknown): file is WorkspaceFile {
  return typeof file === 'object' && file !== null && 'version' in file && 'id' in file
}

/** `turn` is the answer that produced an artifact, counted from 1, or 0 when unknown. */
export function fileDraft(api: FleetApi, session: Session, file: WorkspaceFile, turn = 0): SaveDraft {
  const name = file.path.split('/').at(-1) ?? file.path
  const artifact = file.kind === 'artifact'
  return {
    label: file.path, sizeBytes: file.size_bytes, name,
    origin: artifact ? (turn > 0 ? `Artifact from turn ${turn}` : 'Artifact from this thread') : 'Uploaded to this thread',
    folder: artifact ? 'results' : 'sources',
    source: { kind: 'file', session_id: session.id, file_id: file.id, sha256: file.sha256, version: file.version },
    download: () => api.downloadFile(session.id, file.path),
  }
}

export function answerText(message: { parts: { type: string; text?: string }[] }) {
  return message.parts.findLast((part) => part.type === 'text')?.text
}

/** The number of a run's answer among the loaded messages, counted from 1, or 0 when it is not there. */
export function answerTurn(messages: { id: string; role: string }[], runId?: string | null) {
  return runId ? messages.filter(({ role }) => role === 'assistant').findIndex(({ id }) => id === runId) + 1 : 0
}

export async function answerDraft(session: Session, runId: string, turn: number, text: string): Promise<SaveDraft> {
  const name = `answer-turn-${turn}.md`
  return {
    label: `Answer from turn ${turn}`,
    sizeBytes: new TextEncoder().encode(text).length,
    origin: 'Final answer only. No prompt, trace or reasoning is saved.',
    folder: 'notes', name,
    source: { kind: 'answer', session_id: session.id, run_id: runId, sha256: await sha256(text) },
    download: async () => saveBlob(text, name),
  }
}

async function sha256(text: string) {
  const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(text))
  return Array.from(new Uint8Array(digest), (byte) => byte.toString(16).padStart(2, '0')).join('')
}

function saveBlob(text: string, name: string) {
  const url = URL.createObjectURL(new Blob([text], { type: 'text/plain' }))
  const link = Object.assign(document.createElement('a'), { href: url, download: name })
  link.click()
  URL.revokeObjectURL(url)
}
