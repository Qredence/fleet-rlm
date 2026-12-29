import type { ReactNode, RefObject } from 'react'
import { ProjectChoiceChips, ThreadChoiceChips } from '@/components/ProjectChoiceChips'
import { Button } from '@/components/ui/button'
import type { ChatDraft } from '@/hooks/use-chat-draft'
import type { ChatModelSettings } from '@/hooks/use-chat-model'
import type { ProjectSharing } from '@/hooks/use-project-sharing'
import type { SessionChat } from '@/hooks/use-session-chat'
import type { WorkspaceFiles } from '@/hooks/use-workspace-files'
import type { FleetApi, ProjectFilePage, Session, Skill } from '@/lib/api'
import type { FleetMessage } from '@/lib/messages'
import { mentionableThreads } from '@/lib/project-choice'
import { ChatComposer } from './ChatComposer'
import { ChatError, RunStatus } from './ChatStatus'

/** Everything below the transcript: failures, run status and the composer. */
export function ComposerArea({ setup, api, session, chat, model, draft, files, sharing, projectPage, projectThreads, messages, loaded, skills, skillsError, attachments, inputRef, onUpload, onSubmit }: {
  /** What the user has to set up first. Nothing can be sent while it shows. */
  setup?: ReactNode
  api: FleetApi
  session: Session
  chat: SessionChat
  model: ChatModelSettings
  draft: ChatDraft
  files: WorkspaceFiles
  sharing: ProjectSharing
  /** The files of the thread's project. */
  projectPage?: ProjectFilePage | null
  /** The threads of the thread's project. */
  projectThreads: Session[]
  messages: FleetMessage[]
  /** Whether the transcript has loaded. */
  loaded: boolean
  skills: Skill[]
  skillsError: string
  attachments: ReactNode
  inputRef: RefObject<HTMLTextAreaElement | null>
  /** Missing while uploads are not accepted. */
  onUpload?: (files: File[]) => void
  onSubmit: (text: string) => Promise<void>
}) {
  const modelLocked = chat.active || model.saving
  const submitDisabled = Boolean(setup) || !loaded || model.resolving || model.saving || sharing.sharing || files.uploading || files.hasFailed
  const latestPrompt = messages.findLast((message) => message.role === 'user')
  return (
    <div className="chat-content-rail flex shrink-0 flex-col gap-2 pb-3 sm:pb-5">
      <ChatError
        chat={chat} modelError={model.error} skillsError={skillsError} projectError={sharing.error} retryDisabled={chat.active || submitDisabled}
        onRetry={latestPrompt && (() => {
          const text = latestPrompt.parts.flatMap((part) => part.type === 'text' ? [part.text] : []).join(' ')
          void onSubmit(text)
        })}
      />
      {setup}
      <RunStatus chat={chat} latestMessage={messages.at(-1)} />
      {draft.fromSkill && (
        <Button className="self-end" variant="ghost" size="sm" onClick={draft.cancelSkillDraft}>
          Cancel skill draft
        </Button>
      )}
      <ChatComposer
        skills={skills} value={draft.text} onValueChange={draft.setText}
        onSubmit={onSubmit} onStop={chat.stop} loading={chat.active}
        submitDisabled={submitDisabled}
        projectFiles={projectPage?.files.filter(({ id }) => !draft.choice.has(id))} onPickFile={draft.toggleFile}
        projectThreads={mentionableThreads(projectThreads, draft.threads, session.id)} onPickThread={draft.addThread}
        onUpload={onUpload}
        attachments={(
          <>
            <ProjectChoiceChips choice={draft.choice} label="Project files for the next message" onRemove={draft.removeFile} />
            <ThreadChoiceChips choice={draft.threads} label="Threads for the next message" onRemove={draft.removeThread} />
            {attachments}
          </>
        )}
        inputRef={inputRef}
        model={{ api, override: session.model_override, settings: model, disabled: modelLocked }}
      />
    </div>
  )
}
