import { useEffect, useRef, useState } from 'react'
import { errorMessage, type ChatModel, type FleetApi, type Session, type SessionUpdate } from '@/lib/api'

/** The model and thinking effort a thread runs with. The server resolves them, so they reload on focus. */
export function useChatModel({ api, session, visible, settingsOpen, isBusy, onChange }: {
  api: FleetApi
  session: Session
  visible: boolean
  settingsOpen: boolean
  /** Whether a send is under way, which would race a change of model. */
  isBusy: () => boolean
  onChange: (changes: SessionUpdate) => Promise<Session>
}) {
  const [info, setInfo] = useState<ChatModel>()
  const [unavailable, setUnavailable] = useState(false)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState('')
  const [reload, setReload] = useState(0)
  const savePending = useRef(false)

  // Settings can change the workspace default, so the model is unknown until it closes.
  if (settingsOpen && (info || unavailable)) {
    setInfo(undefined)
    setUnavailable(false)
  }

  useEffect(() => {
    if (!visible || settingsOpen) return
    let request: AbortController
    function refresh() {
      request?.abort()
      const next = new AbortController()
      request = next
      void api.getChatModel(session.id, next.signal).then((model) => {
        if (next.signal.aborted) return
        setInfo(model)
        setUnavailable(false)
      }).catch(() => {
        if (next.signal.aborted) return
        setInfo(undefined)
        setUnavailable(true)
      })
    }
    refresh()
    window.addEventListener('focus', refresh)
    return () => {
      window.removeEventListener('focus', refresh)
      request?.abort()
    }
  }, [api, session.id, session.model_override, session.reasoning_override?.effort, visible, settingsOpen, reload])

  async function save(changes: SessionUpdate) {
    if (savePending.current || isBusy()) return
    savePending.current = true
    setSaving(true)
    setError('')
    try {
      await onChange(changes)
      if ('model_override' in changes) {
        setInfo(undefined)
        setUnavailable(false)
      }
    } catch (failure) {
      setError(errorMessage(failure))
    } finally {
      setReload((previous) => previous + 1)
      savePending.current = false
      setSaving(false)
    }
  }

  return {
    info, unavailable, resolving: !info && !unavailable, saving, error, save,
    isSaving: () => savePending.current,
  }
}

export type ChatModelSettings = ReturnType<typeof useChatModel>
