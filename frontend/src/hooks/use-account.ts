import { useCallback, useEffect, useRef, useState } from 'react'
import { errorMessage, type AccountView, type FleetApi } from '@/lib/api'
import type { MeResponse } from '@/lib/auth'

const BUILD_CHECK_MS = 10_000

/** Users who sign in with Neon Auth bring their own keys, except administrators. */
export const usesOwnKeys = ({ auth_kind, is_admin }: MeResponse) => auth_kind === 'neon_jwt' && !is_admin

/** What a user who brings their own keys has set up. `view` stays undefined for everyone else. */
export function useAccount(api: FleetApi, ownKeys: boolean) {
  const [view, setView] = useState<AccountView>()
  const [error, setError] = useState('')
  const request = useRef<AbortController | null>(null)
  const building = view?.sandbox_image?.status === 'building'

  const refresh = useCallback(() => {
    if (!ownKeys) return
    request.current?.abort()
    const next = new AbortController()
    request.current = next
    void api.getAccount(next.signal).then((account) => {
      if (next.signal.aborted) return
      setView(account)
      setError('')
    }).catch((failure) => {
      if (!next.signal.aborted) setError(errorMessage(failure))
    }).finally(() => {
      if (request.current === next) request.current = null
    })
  }, [api, ownKeys])

  /** Shows what a change returned. An older read must not replace it. */
  const update = useCallback((account: AccountView) => {
    request.current?.abort()
    request.current = null
    setView(account)
    setError('')
  }, [])

  useEffect(() => {
    refresh()
    window.addEventListener('focus', refresh)
    return () => {
      window.removeEventListener('focus', refresh)
      request.current?.abort()
    }
  }, [refresh])

  useEffect(() => {
    if (!building) return
    // A slow read is left to finish. Starting another would cancel it.
    const timer = window.setInterval(() => { if (!request.current) refresh() }, BUILD_CHECK_MS)
    return () => window.clearInterval(timer)
  }, [building, refresh])

  return { view, error, refresh, update }
}

export type Account = ReturnType<typeof useAccount>
