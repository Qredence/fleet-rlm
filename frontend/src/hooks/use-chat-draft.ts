import { useEffect, useRef, useState } from 'react'
import { useLocation, useNavigate } from 'react-router'
import type { ProjectFile } from '@/lib/api'
import { toggleProjectChoice, withoutChoice, type ProjectChoice } from '@/lib/project-choice'

/** The next message: its text, pinned Skills and chosen project files. A Skill draft covers the text until sent or cancelled. */
export function useChatDraft({ launch, visible }: {
  launch?: { prompt: string; pins?: string[]; files: ProjectFile[] }
  visible: boolean
}) {
  const [prompt, setPrompt] = useState(launch?.prompt ?? '')
  const [skillDraft, setSkillDraft] = useState<string | null>(null)
  const [receivedDraftKey, setReceivedDraftKey] = useState<string | null>(null)
  const [pinned, setPinned] = useState<string[]>(launch?.pins ?? [])
  const [choice, setChoice] = useState<ProjectChoice>(
    () => new Map(launch?.files.map((file) => [file.id, file])),
  )
  const lastPins = useRef<string[]>([])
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
  function accepted(text: string, pins: string[], fileIds: string[]) {
    lastPins.current = pins
    if (skillDraft === null) setPrompt((current) => current.trim() === text ? '' : current)
    else setSkillDraft((current) => current?.trim() === text ? null : current)
    setPinned((current) => current.filter((skill) => !pins.includes(skill)))
    setChoice((current) => new Map([...current].filter(([id]) => !fileIds.includes(id))))
  }

  return {
    text: skillDraft ?? prompt,
    setText: skillDraft === null ? setPrompt : setSkillDraft,
    setPrompt, pinned, setPinned, choice, accepted,
    fromSkill: skillDraft !== null,
    cancelSkillDraft: () => setSkillDraft(null),
    toggleFile: (file: ProjectFile) => setChoice((current) => toggleProjectChoice(current, file)),
    removeFile: (id: string) => setChoice((current) => withoutChoice(current, id)),
    /** The Skills pinned to the last accepted message, for a retry. */
    lastPins: () => lastPins.current,
  }
}

export type ChatDraft = ReturnType<typeof useChatDraft>
