import { useCallback, useEffect, useRef, useState } from 'react'
import { ApiError, errorMessage, type FleetApi, type Session, type SessionUpdate } from '@/lib/api'
import { LEGACY_SESSION_KEY } from '@/lib/auth'
import { STOP_RETRY_WINDOW_MS } from '@/lib/chat-fetch'

const sessionKey = LEGACY_SESSION_KEY
const STOP_RECONCILE_DELAYS_MS = [350, 750, 1500, 2500, 5000] as const

type SessionLookup = {
  id: string
  session?: Session
  error?: string
  missing?: boolean
}

function pruneStopped(stoppedUntil: Map<string, number>, now: number) {
  for (const [id, deadline] of stoppedUntil) {
    if (now >= deadline) stoppedUntil.delete(id)
  }
}

function maskStoppedSession(item: Session, stoppedUntil: Map<string, number>, now: number): Session {
  const deadline = stoppedUntil.get(item.id)
  if (deadline === undefined) return item
  if (item.last_run_status !== 'running' || now >= deadline) {
    stoppedUntil.delete(item.id)
    return item
  }
  return { ...item, last_run_status: 'cancelled' }
}

function clearRunningStatus(item: Session, id: string): Session {
  return item.id === id && item.last_run_status === 'running'
    ? { ...item, last_run_status: 'cancelled' }
    : item
}

export function useSessions(api: FleetApi, routeId: string | undefined) {
  const [sessions, setSessions] = useState<Session[] | null>(null)
  const [listError, setListError] = useState('')
  const [remembered, setRemembered] = useState(() => localStorage.getItem(sessionKey) ?? '')
  const [lookup, setLookup] = useState<SessionLookup>()
  const [lookupAttempt, retryLookup] = useState(0)
  const [changing, setChanging] = useState(false)
  const listRequest = useRef<AbortController | null>(null)
  const stoppedUntil = useRef(new Map<string, number>())
  const reconcileTimer = useRef<ReturnType<typeof setTimeout> | null>(null)
  const reconcileStep = useRef<number | null>(null)
  const changingRef = useRef(false)
  const requestedId = routeId ?? remembered
  const listed = sessions?.find(({ id }) => id === requestedId)
  const lookedUp = lookup?.id === requestedId ? lookup : undefined
  const needsLookup = Boolean(requestedId && !listed && (routeId || sessions))
  const session = listed ?? lookedUp?.session
    ?? (!routeId && (!requestedId || lookedUp?.missing) ? sessions?.[0] : undefined)

  const clearReconcileTimer = useCallback(() => {
    if (reconcileTimer.current !== null) {
      clearTimeout(reconcileTimer.current)
      reconcileTimer.current = null
    }
  }, [])

  const armReconcile = useCallback((step: number, runPoll: () => void) => {
    clearReconcileTimer()
    const delay = STOP_RECONCILE_DELAYS_MS[step]
    if (delay === undefined || stoppedUntil.current.size === 0) {
      reconcileStep.current = null
      return
    }
    reconcileStep.current = step
    reconcileTimer.current = setTimeout(() => {
      reconcileTimer.current = null
      runPoll()
    }, delay)
  }, [clearReconcileTimer])

  const fetchSessions = useCallback(() => {
    const run = () => {
      listRequest.current?.abort()
      const request = new AbortController()
      listRequest.current = request
      const advanceReconcile = () => {
        pruneStopped(stoppedUntil.current, Date.now())
        if (stoppedUntil.current.size === 0) {
          reconcileStep.current = null
          clearReconcileTimer()
        } else if (reconcileStep.current !== null && reconcileTimer.current === null) {
          armReconcile(reconcileStep.current + 1, run)
        }
      }
      void api.listSessions(request.signal).then((items) => {
        if (request.signal.aborted) return
        const now = Date.now()
        pruneStopped(stoppedUntil.current, now)
        setSessions(items.map((item) => maskStoppedSession(item, stoppedUntil.current, now)))
        setListError('')
        advanceReconcile()
      }).catch((failure) => {
        if (request.signal.aborted) return
        setListError(errorMessage(failure))
        const now = Date.now()
        for (const [id, deadline] of stoppedUntil.current) {
          if (now < deadline) continue
          const restore = (item: Session): Session => item.id === id && item.last_run_status === 'cancelled'
            ? { ...item, last_run_status: 'running' }
            : item
          setSessions((items) => items?.map(restore) ?? null)
          setLookup((current) => current?.session ? { ...current, session: restore(current.session) } : current)
        }
        advanceReconcile()
      })
    }
    run()
  }, [api, armReconcile, clearReconcileTimer])

  const refresh = useCallback(() => {
    fetchSessions()
  }, [fetchSessions])

  const markStopped = useCallback((id: string) => {
    stoppedUntil.current.set(id, Date.now() + STOP_RETRY_WINDOW_MS)
    setSessions((items) => items?.map((item) => clearRunningStatus(item, id)) ?? null)
    setLookup((current) => current?.id === id && current.session
      ? { ...current, session: clearRunningStatus(current.session, id) }
      : current)
    armReconcile(0, fetchSessions)
  }, [armReconcile, fetchSessions])

  const clearStoppedAndRefresh = useCallback((id: string) => {
    stoppedUntil.current.delete(id)
    if (stoppedUntil.current.size === 0) {
      reconcileStep.current = null
      clearReconcileTimer()
    }
    refresh()
  }, [clearReconcileTimer, refresh])

  useEffect(() => {
    refresh()
    return () => {
      clearReconcileTimer()
      listRequest.current?.abort()
    }
  }, [clearReconcileTimer, refresh])

  useEffect(() => {
    if (!needsLookup) return
    const request = new AbortController()
    void api.getSession(requestedId, request.signal).then((result) => {
      if (!request.signal.aborted) {
        setLookup({ id: requestedId, session: maskStoppedSession(result, stoppedUntil.current, Date.now()) })
      }
    }).catch((failure) => {
      if (request.signal.aborted) return
      const missing = failure instanceof ApiError && (failure.status === 404 || failure.status === 422)
      if (missing && !routeId) {
        setRemembered('')
        setLookup(undefined)
        return
      }
      setLookup({ id: requestedId, missing, error: missing ? 'This thread could not be found.' : errorMessage(failure) })
    })
    return () => request.abort()
  }, [api, lookupAttempt, needsLookup, requestedId, routeId])

  const selectedId = session?.id
  if (selectedId && selectedId !== remembered) setRemembered(selectedId)
  useEffect(() => {
    if (remembered) localStorage.setItem(sessionKey, remembered)
    else localStorage.removeItem(sessionKey)
  }, [remembered])

  async function mutate<T>(request: () => Promise<T>) {
    if (changingRef.current) throw new Error('A thread change is already in progress.')
    changingRef.current = true
    setChanging(true)
    try {
      const result = await request()
      listRequest.current?.abort()
      return result
    } finally {
      changingRef.current = false
      setChanging(false)
    }
  }

  async function create(projectId: string) {
    const created = await mutate(() => api.createSession(projectId))
    setSessions((items) => [created, ...(items ?? []).filter(({ id }) => id !== created.id)])
    setListError('')
    refresh()
    return created
  }

  async function update(id: string, changes: SessionUpdate) {
    const updated = maskStoppedSession(
      await mutate(() => api.updateSession(id, changes)),
      stoppedUntil.current,
      Date.now(),
    )
    setSessions((items) => items?.map((item) => item.id === id ? updated : item) ?? null)
    setLookup((current) => current?.id === id ? { id, session: updated } : current)
    refresh()
    return updated
  }

  async function remove(id: string) {
    try {
      await mutate(async () => {
        try {
          await api.deleteSession(id)
        } catch (failure) {
          try {
            const updated = maskStoppedSession(
              await api.getSession(id),
              stoppedUntil.current,
              Date.now(),
            )
            listRequest.current?.abort()
            setSessions((items) => items?.map((item) => item.id === id ? updated : item) ?? null)
            setLookup((current) => current?.id === id ? { id, session: updated } : current)
          } catch {
            // The list refresh can still recover the server state.
          }
          throw failure
        }
      })
      stoppedUntil.current.delete(id)
      if (stoppedUntil.current.size === 0) {
        reconcileStep.current = null
        clearReconcileTimer()
      }
      setSessions((items) => items?.filter((item) => item.id !== id) ?? null)
      setLookup((current) => current?.id === id ? undefined : current)
      setRemembered((current) => current === id ? '' : current)
    } finally {
      refresh()
    }
  }

  return {
    sessions: sessions ?? [], session, changing, listError,
    loading: !session && (needsLookup ? !lookedUp : sessions === null && !listError),
    error: !session ? lookedUp?.error ?? listError : '',
    missing: lookedUp?.missing ?? false,
    create, update, remove, refresh, markStopped, clearStoppedAndRefresh,
    retry: () => {
      setLookup(undefined)
      setListError('')
      retryLookup((value) => value + 1)
      refresh()
    },
  }
}
