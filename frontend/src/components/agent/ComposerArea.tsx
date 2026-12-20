import type { ReactNode, RefObject } from 'react'
import { ProjectChoiceChips } from '@/components/ProjectChoiceChips'
import { Button } from '@/components/ui/button'
import type { ChatDraft } from '@/hooks/use-chat-draft'
import type { ChatModelSettings } from '@/hooks/use-chat-model'
import type { ProjectSharing } from '@/hooks/use-project-sharing'
import type { SessionChat } from '@/hooks/use-session-chat'
import type { WorkspaceFiles } from '@/hooks/use-workspace-files'
import type { FleetApi, Session, Skill } from '@/lib/api'
import type { FleetMessage } from '@/lib/messages'
import { ChatComposer } from './ChatComposer'
import { ChatError, RunStatus } from './ChatStatus'
import { ModelControls } from './ModelControls'

/** Everything below the transcript: failures, run status and the composer. */
export function ComposerArea({ api, session, inProject, chat, model, draft, files, sharing, messages, loaded, skills, skillsError, attachments, inputRef, onUpload, onSubmit }: {
  api: FleetApi
  session: Session
  inProject: boolean
  chat: SessionChat
  model: ChatModelSettings
  draft: ChatDraft
  files: WorkspaceFiles
  sharing: ProjectSharing
  messages: FleetMessage[]
  /** Whether the transcript has loaded. */
  loaded: boolean
  skills: Skill[]
  skillsError: string
  attachments: ReactNode
  inputRef: RefObject<HTMLTextAreaElement | null>
  /** Missing while uploads are not accepted. */
  onUpload?: (files: File[]) => void
  onSubmit: (text: string, pins?: string[]) => Promise<void>
}) {
  const modelLocked = chat.active || model.saving
  const submitDisabled = !loaded || model.resolving || model.saving || sharing.sharing || files.uploading || files.hasFailed
  const latestPrompt = messages.findLast((message) => message.role === 'user')
  return (
    <div className="chat-content-rail flex shrink-0 flex-col gap-2 pb-3 sm:pb-5">
      <ChatError
        chat={chat} modelError={model.error} skillsError={skillsError} projectError={sharing.error} retryDisabled={chat.active || submitDisabled}
        onRetry={latestPrompt && (() => {
          const text = latestPrompt.parts.flatMap((part) => part.type === 'text' ? [part.text] : []).join(' ')
          void onSubmit(text, draft.lastPins())
        })}
      />
      <RunStatus chat={chat} latestMessage={messages.at(-1)} />
      {draft.fromSkill && (
        <Button className="self-end" variant="ghost" size="sm" onClick={draft.cancelSkillDraft}>
          Cancel skill draft
        </Button>
      )}
      <ChatComposer
        skills={skills} pinned={draft.pinned} setPinned={draft.setPinned} value={draft.text}
        onValueChange={draft.setText}
        onSubmit={onSubmit} onStop={chat.stop} loading={chat.active}
        submitDisabled={submitDisabled}
        attachments={attachments} onUpload={onUpload}
        projectUpload={inProject}
        context={inProject && draft.choice.size > 0 ? (
          <ProjectChoiceChips choice={draft.choice} label="Project files for the next message" onRemove={draft.removeFile} />
        ) : undefined}
        inputRef={inputRef}
        modelSelector={<ModelControls api={api} override={session.model_override} model={model} disabled={modelLocked} />}
      />
    </div>
  )
}
