import { lazy } from 'react'
import { Deferred } from '@/components/Deferred'
import { PageHeader } from '@/components/PageHeader'
import type { FilesPanel } from '@/hooks/use-files-panel'
import type { Project, Session } from '@/lib/api'
import { FilesPanelToggle } from './FilesPanelToggle'

const ThreadMenu = lazy(() => import('@/components/SessionActionDialogs').then(({ ThreadMenu }) => ({ default: ThreadMenu })))

export function ChatHeader({ session, project, panel, busy, onRename, onDelete }: {
  session: Session
  project: Project
  panel: FilesPanel
  /** Whether a run, an upload or a save to the project is under way. */
  busy: boolean
  onRename: (title: string) => Promise<Session>
  onDelete: () => Promise<void>
}) {
  const parent = !project.archived_at ? { label: project.name, to: `/projects/${project.id}` } : undefined
  return (
    <PageHeader title={session.title} parent={parent}>
      <Deferred fallback={null}><ThreadMenu session={session} disabled={busy} rename={onRename} remove={onDelete} /></Deferred>
      {!panel.docked && <FilesPanelToggle panel={panel} />}
    </PageHeader>
  )
}
