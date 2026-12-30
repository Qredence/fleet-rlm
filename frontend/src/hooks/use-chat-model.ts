import { useEffect, useRef, useState } from 'react'
import { errorMessage, type ChatModel, type FleetApi, type ReasoningOverride, type Session, type SessionUpdate } from '@/lib/api'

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
      } else if ('reasoning_override' in changes) {
        const nextEffort = changes.reasoning_override?.effort ?? null
        setInfo((current) => current ? { ...current, effort: nextEffort } : current)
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

/** The same choice for a thread that does not exist yet: kept here, and handed over as `settings` when it starts.
 *  A new `setupKey` reads the model again. */
export function useNewThreadModel(api: FleetApi, setupKey = '') {
  const [override, setOverride] = useState<string | null>(null)
  const [reasoning, setReasoning] = useState<ReasoningOverride | null>(null)
  const [resolved, setResolved] = useState<ChatModel>()
  const [error, setError] = useState('')

  useEffect(() => {
    const request = new AbortController()
    void api.previewChatModel(override, request.signal).then((model) => {
      if (request.signal.aborted) return
      setResolved(model)
      setError('')
    }).catch((failure) => {
      if (!request.signal.aborted) setError(errorMessage(failure))
    })
    return () => request.abort()
  }, [api, override, setupKey])

  async function save({ model_override, reasoning_override }: SessionUpdate) {
    if (model_override !== undefined && model_override !== override) {
      setOverride(model_override)
      setReasoning(null)
      setResolved(undefined)
      setError('')
    }
    if (reasoning_override !== undefined) setReasoning(reasoning_override)
  }

  const settings: SessionUpdate = {
    ...(override && { model_override: override }),
    ...(reasoning && { reasoning_override: reasoning }),
  }
  return {
    override, settings, error, save, saving: false, unavailable: Boolean(error),
    info: resolved && { ...resolved, effort: reasoning?.effort ?? null },
  }
}
