import { useEffect, useState } from 'react'
import { useLocation, useNavigate } from 'react-router'
import type { ProjectFile, Session } from '@/lib/api'
import { recomputePrompt, toggleProjectChoice, withoutChoice, withoutProjectPath, withThread, type ProjectChoice, type ThreadChoice } from '@/lib/project-choice'

/** The next message: its text and chosen project files and threads. A Skill draft covers the text until sent or cancelled. */
export function useChatDraft({ launch, visible }: {
  launch?: { prompt: string; files: ProjectFile[]; threads?: Session[] }
  visible: boolean
}) {
  const [prompt, setPrompt] = useState(launch?.prompt ?? '')
  const [skillDraft, setSkillDraft] = useState<string | null>(null)
  const [receivedDraftKey, setReceivedDraftKey] = useState<string | null>(null)
  const [choice, setChoice] = useState<ProjectChoice>(
    () => new Map(launch?.files.map((file) => [file.id, file])),
  )
  const [threads, setThreads] = useState<ThreadChoice>(
    () => new Map(launch?.threads?.map((thread) => [thread.id, thread])),
  )
  const location = useLocation()
  const navigate = useNavigate()

  // Another page hands a Skill draft over in the navigation state, which is cleared so a reload does not repeat it.
  const incoming: unknown = location.state?.skillDraft
  if (visible && typeof incoming === 'string' && receivedDraftKey !== location.key) {
    setReceivedDraftKey(location.key)
    setSkillDraft(incoming)
  }
  useEffect(() => {
    if (!visible || typeof incoming !== 'string') return
    const { pathname, search, hash } = location
    void navigate({ pathname, search, hash }, { replace: true, state: null })
  }, [incoming, location, navigate, visible])

  /** Clears what the server accepted and keeps anything typed or chosen since. */
  function accepted(text: string, fileIds: string[], threadIds: string[]) {
    if (skillDraft === null) setPrompt((current) => current.trim() === text ? '' : current)
    else setSkillDraft((current) => current?.trim() === text ? null : current)
    setChoice((current) => new Map([...current].filter(([id]) => !fileIds.includes(id))))
    setThreads((current) => new Map([...current].filter(([id]) => !threadIds.includes(id))))
  }

  return {
    text: skillDraft ?? prompt,
    setText: skillDraft === null ? setPrompt : setSkillDraft,
    choice, threads, accepted,
    recompute(path: string) {
      setSkillDraft(null)
      setPrompt(recomputePrompt(path))
      setChoice((current) => withoutProjectPath(current, path))
    },
    fromSkill: skillDraft !== null,
    cancelSkillDraft: () => setSkillDraft(null),
    toggleFile: (file: ProjectFile) => setChoice((current) => toggleProjectChoice(current, file)),
    removeFile: (id: string) => setChoice((current) => withoutChoice(current, id)),
    addThread: (thread: Session) => setThreads((current) => withThread(current, thread)),
    removeThread: (id: string) => setThreads((current) => withoutChoice(current, id)),
  }
}

export type ChatDraft = ReturnType<typeof useChatDraft>
