import { useEffect, useState } from 'react'
import { useLocation, useNavigate } from 'react-router'
import type { ProjectFile } from '@/lib/api'
import { toggleProjectChoice, withoutChoice, type ProjectChoice } from '@/lib/project-choice'

/** The next message: its text and chosen project files. A Skill draft covers the text until sent or cancelled. */
export function useChatDraft({ launch, visible }: {
  launch?: { prompt: string; files: ProjectFile[] }
  visible: boolean
}) {
  const [prompt, setPrompt] = useState(launch?.prompt ?? '')
  const [skillDraft, setSkillDraft] = useState<string | null>(null)
  const [receivedDraftKey, setReceivedDraftKey] = useState<string | null>(null)
  const [choice, setChoice] = useState<ProjectChoice>(
    () => new Map(launch?.files.map((file) => [file.id, file])),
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
  function accepted(text: string, fileIds: string[]) {
    if (skillDraft === null) setPrompt((current) => current.trim() === text ? '' : current)
    else setSkillDraft((current) => current?.trim() === text ? null : current)
    setChoice((current) => new Map([...current].filter(([id]) => !fileIds.includes(id))))
  }

  return {
    text: skillDraft ?? prompt,
    setText: skillDraft === null ? setPrompt : setSkillDraft,
    setPrompt, choice, accepted,
    fromSkill: skillDraft !== null,
    cancelSkillDraft: () => setSkillDraft(null),
    toggleFile: (file: ProjectFile) => setChoice((current) => toggleProjectChoice(current, file)),
    removeFile: (id: string) => setChoice((current) => withoutChoice(current, id)),
  }
}

export type ChatDraft = ReturnType<typeof useChatDraft>
