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
export const LAST_PROJECT_STORAGE_KEY = 'fleet-rlm.last-project'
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
    localStorage.removeItem(LAST_PROJECT_STORAGE_KEY)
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

function decodeJwtClaims(token: string): { exp?: unknown; sub?: unknown } {
  const parts = token.split('.')
  if (parts.length !== 3) return {}
  try {
    const normalized = parts[1].replace(/-/g, '+').replace(/_/g, '/')
    const padded = normalized.padEnd(normalized.length + ((4 - (normalized.length % 4)) % 4), '=')
    return JSON.parse(atob(padded)) as { exp?: unknown; sub?: unknown }
  } catch {
    return {}
  }
}

export function decodeJwtExpiryMs(token: string): number | null {
  const { exp } = decodeJwtClaims(token)
  return typeof exp === 'number' && Number.isFinite(exp) ? exp * 1000 : null
}

function decodeJwtSubject(token: string): string | null {
  const { sub } = decodeJwtClaims(token)
  return typeof sub === 'string' && sub ? sub : null
}

export interface ParsedAuthError {
  code?: string
  status?: number
  message?: string
}

// The Neon Auth client renames codes and statuses on the error itself and keeps
// the server's own values in the nested `error`, so read the nested record first.
export function readAuthError(value: unknown): ParsedAuthError {
  if (!value || typeof value !== 'object') return {}
  const outer = value as Record<string, unknown>
  const nested = outer.error && typeof outer.error === 'object' ? outer.error as Record<string, unknown> : {}
  const code = [nested.code, outer.code].find((item) => typeof item === 'string') as string | undefined
  const status = [nested.status, outer.status].find((item) => typeof item === 'number') as number | undefined
  const message = [nested.message, outer.message]
    .find((item) => typeof item === 'string' && item.trim()) as string | undefined
  return { code: code?.toUpperCase(), status, message: message?.trim() }
}

export class AuthUnavailableError extends Error {
  constructor() {
    super('Unable to reach the sign-in service. Check your connection and try again.')
    this.name = 'AuthUnavailableError'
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

// Stops one caller waiting without cancelling the work that other callers share.
function untilAborted<T>(work: Promise<T>, signal: AbortSignal): Promise<T> {
  return new Promise<T>((resolve, reject) => {
    const abort = () => reject(signal.reason)
    if (signal.aborted) abort()
    else signal.addEventListener('abort', abort, { once: true })
    void work.then(resolve, reject).finally(() => signal.removeEventListener('abort', abort))
  })
}

export interface AuthSessionOptions {
  mode: AuthMode
  client?: TokenProvider
  getBearerToken?: () => string
  onUnauthorized?: () => void
  /** Another tab changed the account behind the shared session cookie. */
  onAccountChange?: () => void
  baseFetch?: typeof fetch
  now?: () => number
}

export interface AuthSession {
  authFetch: AuthFetch
  getToken: (force?: boolean) => Promise<string | null>
  clearCache: () => void
  abortActiveRequests: (reason?: string) => void
  /** Rejects when the auth server has not confirmed that the session ended. */
  signOut: () => Promise<void>
}

export function createAuthSession(options: AuthSessionOptions): AuthSession {
  const {
    mode,
    client,
    getBearerToken = () => '',
    onUnauthorized,
    onAccountChange,
    baseFetch = fetch,
    now = () => Date.now(),
  } = options

  let cachedToken: string | null = null
  let cachedExpMs: number | null = null
  let subject: string | null = null
  let inflightRefresh: Promise<string | null> | null = null
  let sessionEpoch = 0
  let workspaceAbort = new AbortController()

  function clearCache() {
    sessionEpoch += 1
    cachedToken = null
    cachedExpMs = null
    subject = null
    inflightRefresh = null
  }

  function abortActiveRequests(reason = 'Signed out') {
    const previous = workspaceAbort
    workspaceAbort = new AbortController()
    previous.abort(new DOMException(reason, 'AbortError'))
  }

  // Resolves to null only when the auth server says there is no session.
  async function runRefresh(epoch: number): Promise<string | null> {
    if (!client) return null
    let nextToken: string | null = null
    try {
      const result = await client.token()
      if (result?.error) throw result.error
      nextToken = result?.data?.token || null
    } catch (failure) {
      if (epoch !== sessionEpoch) return null
      if (readAuthError(failure).status !== 401) throw new AuthUnavailableError()
    }
    if (epoch !== sessionEpoch) return null
    const nextSubject = nextToken ? decodeJwtSubject(nextToken) : null
    const accountChanged = subject !== null && nextSubject !== null && nextSubject !== subject
    cachedToken = nextToken
    cachedExpMs = nextToken ? decodeJwtExpiryMs(nextToken) : null
    subject = nextSubject ?? subject
    if (accountChanged) {
      // Requests waiting on this refresh belong to the previous account.
      abortActiveRequests('Account changed')
      onAccountChange?.()
      throw new DOMException('Account changed', 'AbortError')
    }
    return nextToken
  }

  function refreshJwt(): Promise<string | null> {
    if (inflightRefresh) return inflightRefresh
    if (!client) return Promise.resolve(null)
    const request = runRefresh(sessionEpoch)
    inflightRefresh = request
    const settle = () => {
      if (inflightRefresh === request) inflightRefresh = null
    }
    void request.then(settle, settle)
    return request
  }

  async function getToken(force = false): Promise<string | null> {
    if (mode !== 'neon_auth') {
      const stored = getBearerToken().trim()
      return stored || null
    }
    if (!force && cachedToken && isTokenFresh(cachedExpMs, now())) {
      return cachedToken
    }
    try {
      return await refreshJwt()
    } catch (failure) {
      // The refresh runs ahead of expiry, so an outage need not end the session yet.
      if (failure instanceof AuthUnavailableError && cachedToken && cachedExpMs !== null && cachedExpMs > now()) {
        return cachedToken
      }
      throw failure
    }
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

  function handleUnauthorized(signal: AbortSignal) {
    // An aborted request belongs to a session that has already ended or changed.
    if (signal.aborted) return
    clearCache()
    abortActiveRequests()
    onUnauthorized?.()
  }

  async function authFetch(input: RequestInfo | URL, init?: RequestInit): Promise<Response> {
    const signal = combineSignal(input, init)
    const token = await untilAborted(getToken(false), signal)
    const response = await baseFetch(input, {
      ...init,
      headers: buildAuthorizedHeaders(input, init, token),
      signal,
    })
    if (response.status !== 401) return response
    if (mode !== 'neon_auth') {
      if (mode === 'bearer') handleUnauthorized(signal)
      return response
    }
    if (signal.aborted) return response
    if (!token || !isReplayableRequest(input, init)) {
      handleUnauthorized(signal)
      return response
    }
    const refreshed = await untilAborted(refreshAfterUnauthorized(token), signal)
    if (!refreshed) {
      handleUnauthorized(signal)
      return response
    }
    await response.body?.cancel().catch(() => {})
    const retryResponse = await baseFetch(input, {
      ...init,
      headers: buildAuthorizedHeaders(input, init, refreshed),
      signal,
    })
    if (retryResponse.status === 401) {
      handleUnauthorized(signal)
    }
    return retryResponse
  }

  async function signOut(): Promise<void> {
    clearCache()
    clearBrowserAuthStorage()
    abortActiveRequests()
    if (mode !== 'neon_auth' || !client?.signOut) return
    try {
      const result = await client.signOut() as { error?: unknown } | null | undefined
      if (result?.error) throw result.error
    } catch (failure) {
      if (readAuthError(failure).status !== 401) throw new AuthUnavailableError()
    }
  }

  return { authFetch, getToken, clearCache, abortActiveRequests, signOut }
}
