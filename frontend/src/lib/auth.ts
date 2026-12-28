import { createAuthClient, type VanillaBetterAuthClient } from '@neon/auth'

export type AuthMode = 'local' | 'bearer' | 'neon_auth'
export type AuthKind = 'local' | 'workspace_bearer' | 'provider_admin' | 'neon_jwt'

export interface RuntimeAuthConfig {
  auth_mode: AuthMode
  neon_auth_url: string | null
  require_email_verification: boolean
}

export interface MeResponse {
  user_id: string
  auth_mode: AuthMode
  auth_kind: AuthKind
  is_admin: boolean
  email: string | null
  name: string | null
}

export type AuthFetch = (input: RequestInfo | URL, init?: RequestInit) => Promise<Response>

export interface AuthLandingParams {
  resetToken: string | null
  authError: string | null
}

export interface TokenProvider {
  token: () => Promise<{ data: { token?: string | null } | null; error: unknown }>
  signOut?: () => Promise<unknown>
}

export interface AuthResult<T = unknown> {
  data: T | null
  error: { message?: string | null; status?: number } | null
}

export type NeonAuthClient = VanillaBetterAuthClient & {
  token: () => Promise<AuthResult<{ token?: string | null }>>
  emailOtp: {
    verifyEmail: (input: { email: string; otp: string }) => Promise<AuthResult>
    sendVerificationOtp: (input: {
      email: string
      type: 'email-verification' | 'sign-in' | 'forget-password' | 'change-email'
    }) => Promise<AuthResult>
  }
}

export const BEARER_TOKEN_KEY = 'fleet-rlm.bearer-token'
export const LEGACY_SESSION_KEY = 'fleet-rlm.session'
export const PROACTIVE_REFRESH_MARGIN_MS = 60_000

const AUTH_MODES = new Set<string>(['local', 'bearer', 'neon_auth'])

let landingParams: AuthLandingParams | null = null
let memoryBearerToken = ''
const neonClients = new Map<string, NeonAuthClient>()

export function consumeAuthLandingParams(): AuthLandingParams | null {
  if (typeof window === 'undefined') return null
  const params = new URLSearchParams(window.location.search)
  const hasToken = params.has('token')
  const hasError = params.has('error')
  if (!hasToken && !hasError) return landingParams
  const resetToken = params.get('token')?.trim() || null
  const rawError = params.get('error')?.trim() || null
  const authError = rawError || (!resetToken && hasToken ? 'INVALID_TOKEN' : null)
  if (!resetToken && !authError) return landingParams
  landingParams = { resetToken, authError }
  window.history.replaceState(null, '', '/#/auth/reset-password')
  return landingParams
}

export function peekAuthLandingParams(): AuthLandingParams | null {
  return landingParams
}

export function clearAuthLandingParams(): void {
  landingParams = null
}

export function getNeonAuthClient(url: string): NeonAuthClient {
  const existing = neonClients.get(url)
  if (existing) return existing
  const client = createAuthClient(url) as NeonAuthClient
  neonClients.set(url, client)
  return client
}

export function readStoredBearerToken(): string {
  try {
    return sessionStorage.getItem(BEARER_TOKEN_KEY) ?? memoryBearerToken
  } catch {
    return memoryBearerToken
  }
}

export function writeStoredBearerToken(value: string): void {
  const cleaned = value.trim()
  memoryBearerToken = cleaned
  try {
    if (cleaned) sessionStorage.setItem(BEARER_TOKEN_KEY, cleaned)
    else sessionStorage.removeItem(BEARER_TOKEN_KEY)
  } catch {
    // Ignore storage failures in restricted browser contexts.
  }
}

export function clearBrowserAuthStorage(): void {
  memoryBearerToken = ''
  try {
    localStorage.removeItem(LEGACY_SESSION_KEY)
  } catch {
    // Ignore storage failures.
  }
  try {
    sessionStorage.removeItem(BEARER_TOKEN_KEY)
  } catch {
    // Ignore storage failures.
  }
}

export async function fetchAuthConfig(
  signal?: AbortSignal,
  baseFetch: typeof fetch = fetch,
): Promise<RuntimeAuthConfig> {
  const response = await baseFetch('/auth-config', { signal, cache: 'no-store' })
  if (!response.ok) {
    throw new Error(`Unable to load authentication config (HTTP ${response.status}).`)
  }
  const data = await response.json() as Partial<RuntimeAuthConfig>
  if (typeof data.auth_mode !== 'string' || !AUTH_MODES.has(data.auth_mode)) {
    throw new Error('Server returned an invalid authentication mode.')
  }
  const authMode = data.auth_mode as AuthMode
  const neonAuthUrl = typeof data.neon_auth_url === 'string' && data.neon_auth_url.trim()
    ? data.neon_auth_url.trim()
    : null
  if (authMode === 'neon_auth' && !neonAuthUrl) {
    throw new Error('Server enabled Neon Auth without a neon_auth_url.')
  }
  return {
    auth_mode: authMode,
    neon_auth_url: neonAuthUrl,
    require_email_verification: authMode === 'neon_auth' ? Boolean(data.require_email_verification) : false,
  }
}

export function decodeJwtExpiryMs(token: string): number | null {
  const parts = token.split('.')
  if (parts.length !== 3) return null
  try {
    const normalized = parts[1].replace(/-/g, '+').replace(/_/g, '/')
    const padded = normalized.padEnd(normalized.length + ((4 - (normalized.length % 4)) % 4), '=')
    const payload = JSON.parse(atob(padded)) as { exp?: unknown }
    return typeof payload.exp === 'number' && Number.isFinite(payload.exp) ? payload.exp * 1000 : null
  } catch {
    return null
  }
}

function isTokenFresh(expMs: number | null, nowMs: number): boolean {
  if (expMs === null) return true
  return expMs - nowMs > PROACTIVE_REFRESH_MARGIN_MS
}

function isReplayableBody(body: BodyInit | null | undefined): boolean {
  if (body == null) return true
  if (typeof ReadableStream !== 'undefined' && body instanceof ReadableStream) return false
  return true
}

function isReplayableRequest(input: RequestInfo | URL, init?: RequestInit): boolean {
  if (!isReplayableBody(init?.body)) return false
  if (typeof Request !== 'undefined' && input instanceof Request) {
    if (init?.body === undefined && input.body !== null) return false
  }
  return true
}

function buildAuthorizedHeaders(
  input: RequestInfo | URL,
  init: RequestInit | undefined,
  token: string | null,
): Headers {
  const baseHeaders = typeof Request !== 'undefined' && input instanceof Request ? input.headers : undefined
  const headers = new Headers(baseHeaders)
  if (init?.headers) {
    new Headers(init.headers).forEach((value, key) => headers.set(key, value))
  }
  if (token) headers.set('Authorization', `Bearer ${token}`)
  else headers.delete('Authorization')
  return headers
}

export interface AuthSessionOptions {
  mode: AuthMode
  client?: TokenProvider
  getBearerToken?: () => string
  onUnauthorized?: () => void
  baseFetch?: typeof fetch
  now?: () => number
}

export interface AuthSession {
  authFetch: AuthFetch
  getToken: (force?: boolean) => Promise<string | null>
  clearCache: () => void
  abortActiveRequests: () => void
  signOut: () => Promise<void>
}

export function createAuthSession(options: AuthSessionOptions): AuthSession {
  const {
    mode,
    client,
    getBearerToken = () => '',
    onUnauthorized,
    baseFetch = fetch,
    now = () => Date.now(),
  } = options

  let cachedToken: string | null = null
  let cachedExpMs: number | null = null
  let inflightRefresh: Promise<string | null> | null = null
  let sessionEpoch = 0
  let workspaceAbort = new AbortController()

  function clearCache() {
    sessionEpoch += 1
    cachedToken = null
    cachedExpMs = null
    inflightRefresh = null
  }

  function abortActiveRequests() {
    const previous = workspaceAbort
    workspaceAbort = new AbortController()
    previous.abort(new DOMException('Signed out', 'AbortError'))
  }

  async function runRefresh(epoch: number): Promise<string | null> {
    if (!client) return null
    try {
      const result = await client.token()
      const nextToken = result?.data?.token
      if (epoch !== sessionEpoch) return null
      if (typeof nextToken === 'string' && nextToken.length > 0 && !result.error) {
        cachedToken = nextToken
        cachedExpMs = decodeJwtExpiryMs(nextToken)
        return nextToken
      }
      cachedToken = null
      cachedExpMs = null
      return null
    } catch {
      if (epoch === sessionEpoch) {
        cachedToken = null
        cachedExpMs = null
      }
      return null
    }
  }

  function refreshJwt(): Promise<string | null> {
    if (inflightRefresh) return inflightRefresh
    if (!client) return Promise.resolve(null)
    const request = runRefresh(sessionEpoch)
    inflightRefresh = request
    void request.finally(() => {
      if (inflightRefresh === request) inflightRefresh = null
    })
    return request
  }

  async function getToken(force = false): Promise<string | null> {
    if (mode === 'local') return null
    if (mode === 'bearer') {
      const stored = getBearerToken().trim()
      return stored || null
    }
    if (!force && cachedToken && isTokenFresh(cachedExpMs, now())) {
      return cachedToken
    }
    return refreshJwt()
  }

  async function refreshAfterUnauthorized(failedToken: string | null): Promise<string | null> {
    if (cachedToken && cachedToken !== failedToken && isTokenFresh(cachedExpMs, now())) {
      return cachedToken
    }
    return refreshJwt()
  }

  function combineSignal(input: RequestInfo | URL, init?: RequestInit): AbortSignal {
    const requestSignal = init?.signal ?? (typeof Request !== 'undefined' && input instanceof Request ? input.signal : undefined)
    if (!requestSignal) return workspaceAbort.signal
    if (typeof AbortSignal.any === 'function') {
      return AbortSignal.any([requestSignal, workspaceAbort.signal])
    }
    return requestSignal
  }

  function handleUnauthorized() {
    clearCache()
    abortActiveRequests()
    onUnauthorized?.()
  }

  async function authFetch(input: RequestInfo | URL, init?: RequestInit): Promise<Response> {
    const signal = combineSignal(input, init)
    const token = await getToken(false)
    const response = await baseFetch(input, {
      ...init,
      headers: buildAuthorizedHeaders(input, init, token),
      signal,
    })
    if (response.status !== 401) return response
    if (mode !== 'neon_auth') {
      if (mode === 'bearer') handleUnauthorized()
      return response
    }
    if (signal.aborted) return response
    if (!token || !isReplayableRequest(input, init)) {
      handleUnauthorized()
      return response
    }
    const refreshed = await refreshAfterUnauthorized(token)
    if (!refreshed) {
      handleUnauthorized()
      return response
    }
    await response.body?.cancel().catch(() => {})
    const retryResponse = await baseFetch(input, {
      ...init,
      headers: buildAuthorizedHeaders(input, init, refreshed),
      signal,
    })
    if (retryResponse.status === 401) {
      handleUnauthorized()
    }
    return retryResponse
  }

  async function signOut(): Promise<void> {
    clearCache()
    clearBrowserAuthStorage()
    abortActiveRequests()
    if (mode === 'neon_auth' && client?.signOut) {
      try {
        await client.signOut()
      } catch {
        // Local cleanup always succeeds even if the auth server is unreachable.
      }
    }
  }

  return { authFetch, getToken, clearCache, abortActiveRequests, signOut }
}
