import { useCallback, useEffect, useRef, useState } from 'react'
import { errorMessage, type FleetApi } from '@/lib/api'
import type { FleetMessage } from '@/lib/messages'

/** The saved messages of a thread: the latest page, then older pages on request. */
export function useTranscript(api: FleetApi, sessionId: string) {
  const [initialMessages, setInitialMessages] = useState<FleetMessage[] | null>(null)
  const [error, setError] = useState('')
  const [olderMessages, setOlderMessages] = useState<FleetMessage[]>([])
  const [olderBefore, setOlderBefore] = useState<string | null>(null)
  const [loadingOlder, setLoadingOlder] = useState(false)
  const [olderError, setOlderError] = useState('')
  const olderRequest = useRef<AbortController | null>(null)
  const [attempt, setAttempt] = useState(0)

  useEffect(() => {
    const request = new AbortController()
    void api.getMessagePage(sessionId, null, request.signal).then((page) => {
      if (request.signal.aborted) return
      setInitialMessages(page.messages)
      setOlderMessages([])
      setOlderBefore(page.before)
      setLoadingOlder(false)
      setOlderError('')
    }).catch((failure) => {
      if (!request.signal.aborted) setError(errorMessage(failure))
    })
    return () => {
      request.abort()
      olderRequest.current?.abort()
      olderRequest.current = null
    }
  }, [api, sessionId, attempt])

  const loadOlder = useCallback(async () => {
    if (!olderBefore || olderRequest.current) return
    const request = new AbortController()
    olderRequest.current = request
    setLoadingOlder(true)
    setOlderError('')
    try {
      const page = await api.getMessagePage(sessionId, olderBefore, request.signal)
      if (request.signal.aborted) return
      setOlderMessages((messages) => [...page.messages, ...messages])
      setOlderBefore(page.before)
    } catch (failure) {
      if (!request.signal.aborted) setOlderError(errorMessage(failure))
    } finally {
      if (olderRequest.current === request) {
        olderRequest.current = null
        setLoadingOlder(false)
      }
    }
  }, [api, olderBefore, sessionId])

  function retry() {
    setError('')
    setAttempt((current) => current + 1)
  }

  return {
    initialMessages, error, retry,
    hasOlder: Boolean(olderBefore), loadingOlder, olderError, loadOlder,
    /** Puts the older pages above the chat's current messages. */
    withOlder: (current: FleetMessage[]) => olderMessages.length ? [...olderMessages, ...current] : current,
  }
}

export type Transcript = ReturnType<typeof useTranscript>

/** Scrolls to the run named in the link and focuses it, loading older pages until it appears. */
export function useRunTarget({ runId, messages, visible, transcript }: {
  runId: string | null
  messages: FleetMessage[]
  visible: boolean
  transcript: Transcript
}) {
  const { initialMessages, hasOlder, olderError, loadingOlder, loadOlder } = transcript
  const loaded = messages.some((message) => message.id === runId)

  useEffect(() => {
    if (!runId || !visible || !initialMessages || olderError || loadingOlder) return
    const timer = setTimeout(() => {
      if (!loaded && hasOlder) {
        void loadOlder()
        return
      }
      const target = document.getElementById(`exchange-${runId}`)
      target?.scrollIntoView({ block: 'center' })
      target?.focus({ preventScroll: true })
    }, loaded ? 200 : 0)
    return () => clearTimeout(timer)
  }, [runId, loaded, visible, initialMessages, hasOlder, olderError, loadingOlder, loadOlder])
}
