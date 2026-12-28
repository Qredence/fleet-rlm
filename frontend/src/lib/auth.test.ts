// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import {
  AuthUnavailableError,
  BEARER_TOKEN_KEY,
  clearAuthLandingParams,
  consumeAuthLandingParams,
  createAuthSession,
  decodeJwtExpiryMs,
  fetchAuthConfig,
  LEGACY_SESSION_KEY,
  peekAuthLandingParams,
  type TokenProvider,
} from './auth'

function makeJwt(expSeconds: number, sub = 'usr_1'): string {
  const encode = (value: object) =>
    btoa(JSON.stringify(value)).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '')
  return `${encode({ alg: 'EdDSA' })}.${encode({ sub, exp: expSeconds })}.sig`
}

beforeEach(() => {
  clearAuthLandingParams()
  localStorage.clear()
  sessionStorage.clear()
  window.history.replaceState(null, '', '/')
})

afterEach(() => {
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

describe('fetchAuthConfig', () => {
  it('fetches /auth-config with no-store and parses valid response', async () => {
    const baseFetch = vi.fn<typeof fetch>(async () =>
      Response.json({
        auth_mode: 'neon_auth',
        neon_auth_url: 'https://auth.example.com',
        require_email_verification: true,
      }),
    )

    const config = await fetchAuthConfig(undefined, baseFetch)
    expect(config).toEqual({
      auth_mode: 'neon_auth',
      neon_auth_url: 'https://auth.example.com',
      require_email_verification: true,
    })
    expect(baseFetch).toHaveBeenCalledWith('/auth-config', { signal: undefined, cache: 'no-store' })
  })

  it('throws on non-ok or invalid auth_mode', async () => {
    await expect(
      fetchAuthConfig(undefined, vi.fn<typeof fetch>(async () => new Response('fail', { status: 503 }))),
    ).rejects.toThrow('HTTP 503')

    await expect(
      fetchAuthConfig(undefined, vi.fn<typeof fetch>(async () => Response.json({ auth_mode: 'unknown' }))),
    ).rejects.toThrow('invalid authentication mode')

    await expect(
      fetchAuthConfig(
        undefined,
        vi.fn<typeof fetch>(async () => Response.json({ auth_mode: 'neon_auth', neon_auth_url: null })),
      ),
    ).rejects.toThrow('neon_auth_url')
  })
})

describe('HashRouter landing parameter bridge', () => {
  it('captures ?token= into memory and strips it from the URL via replaceState', () => {
    window.history.replaceState(null, '', '/?token=reset-secret-123')
    const replaceSpy = vi.spyOn(window.history, 'replaceState')

    const params = consumeAuthLandingParams()
    expect(params).toEqual({ resetToken: 'reset-secret-123', authError: null })
    expect(peekAuthLandingParams()).toEqual({ resetToken: 'reset-secret-123', authError: null })
    expect(replaceSpy).toHaveBeenCalledOnce()
    expect(replaceSpy).toHaveBeenCalledWith(null, '', '/#/auth/reset-password')
    expect(window.location.search).toBe('')
    expect(window.location.hash).toBe('#/auth/reset-password')
    expect(window.location.href).not.toContain('reset-secret-123')

    clearAuthLandingParams()
    expect(peekAuthLandingParams()).toBeNull()
  })

  it('captures ?error= into memory and calls replaceState', () => {
    window.history.replaceState(null, '', '/?error=INVALID_TOKEN')
    const replaceSpy = vi.spyOn(window.history, 'replaceState')

    expect(consumeAuthLandingParams()).toEqual({ resetToken: null, authError: 'INVALID_TOKEN' })
    expect(replaceSpy).toHaveBeenCalledOnce()
    expect(replaceSpy).toHaveBeenCalledWith(null, '', '/#/auth/reset-password')
  })

  it('maps empty ?token= to INVALID_TOKEN so the reset screen displays an error instead of 404', () => {
    window.history.replaceState(null, '', '/?token=')
    expect(consumeAuthLandingParams()).toEqual({ resetToken: null, authError: 'INVALID_TOKEN' })
    expect(window.location.hash).toBe('#/auth/reset-password')
  })

  it('does not call replaceState when no auth params are present', () => {
    const replaceSpy = vi.spyOn(window.history, 'replaceState')
    expect(consumeAuthLandingParams()).toBeNull()
    expect(replaceSpy).not.toHaveBeenCalled()
  })
})

describe('decodeJwtExpiryMs', () => {
  it('decodes base64url exp claims and returns null for invalid tokens', () => {
    const jwt = makeJwt(1_800_000_000)
    expect(decodeJwtExpiryMs(jwt)).toBe(1_800_000_000_000)
    expect(decodeJwtExpiryMs('not-a-jwt')).toBeNull()
    expect(decodeJwtExpiryMs('a.b.c')).toBeNull()
  })
})

describe('createAuthSession', () => {
  it('caches JWTs and refreshes proactively within 60 seconds using single-flight deduplication', async () => {
    let nowMs = 1_000_000_000_000
    const jwt1 = makeJwt(Math.floor(nowMs / 1000) + 120)
    const jwt2 = makeJwt(Math.floor(nowMs / 1000) + 900)
    const tokens = [jwt1, jwt2]
    let resolveToken!: (value: { data: { token: string }; error: null }) => void
    const tokenFn = vi.fn(() => new Promise<{ data: { token: string }; error: null }>((resolve) => {
      resolveToken = resolve
    }))
    const client: TokenProvider = { token: tokenFn }
    const baseFetch = vi.fn<typeof fetch>(async () => Response.json({ ok: true }))
    const session = createAuthSession({
      mode: 'neon_auth',
      client,
      baseFetch,
      now: () => nowMs,
    })

    // Two concurrent requests share one token() fetch.
    const r1 = session.authFetch('/api/one')
    const r2 = session.authFetch('/api/two')
    expect(tokenFn).toHaveBeenCalledTimes(1)
    resolveToken({ data: { token: tokens.shift()! }, error: null })
    await Promise.all([r1, r2])

    expect(new Headers(baseFetch.mock.calls[0]?.[1]?.headers).get('Authorization')).toBe(`Bearer ${jwt1}`)
    expect(new Headers(baseFetch.mock.calls[1]?.[1]?.headers).get('Authorization')).toBe(`Bearer ${jwt1}`)

    // Still > 60s remaining: reuses cached token.
    nowMs += 30_000
    await session.authFetch('/api/three')
    expect(tokenFn).toHaveBeenCalledTimes(1)
    expect(new Headers(baseFetch.mock.calls[2]?.[1]?.headers).get('Authorization')).toBe(`Bearer ${jwt1}`)

    // Within 60s of expiry: proactively refreshes with single-flight deduplication.
    nowMs += 35_000
    const r4 = session.authFetch('/api/four')
    const r5 = session.authFetch('/api/five')
    expect(tokenFn).toHaveBeenCalledTimes(2)
    resolveToken({ data: { token: tokens.shift()! }, error: null })
    await Promise.all([r4, r5])

    expect(new Headers(baseFetch.mock.calls[3]?.[1]?.headers).get('Authorization')).toBe(`Bearer ${jwt2}`)
    expect(new Headers(baseFetch.mock.calls[4]?.[1]?.headers).get('Authorization')).toBe(`Bearer ${jwt2}`)
  })

  it('deduplicates concurrent 401 refreshes and retries replayable POST and FormData once', async () => {
    const nowSec = Math.floor(Date.now() / 1000)
    const jwt1 = makeJwt(nowSec + 600)
    const jwt2 = makeJwt(nowSec + 1200)
    let resolveRefresh!: (value: { data: { token: string }; error: null }) => void
    const refreshDeferred = new Promise<{ data: { token: string }; error: null }>((resolve) => {
      resolveRefresh = resolve
    })
    const tokenFn = vi.fn()
      .mockResolvedValueOnce({ data: { token: jwt1 }, error: null })
      .mockImplementationOnce(() => refreshDeferred)
    const onUnauthorized = vi.fn()
    const baseFetch = vi.fn<typeof fetch>(async (_input, init) => {
      const auth = new Headers(init?.headers).get('Authorization')
      if (auth === `Bearer ${jwt1}`) return new Response('expired', { status: 401 })
      return Response.json({ ok: true })
    })
    const session = createAuthSession({
      mode: 'neon_auth',
      client: { token: tokenFn },
      baseFetch,
      onUnauthorized,
    })

    // Seed cache with jwt1.
    await session.getToken()
    expect(tokenFn).toHaveBeenCalledTimes(1)

    const form = new FormData()
    form.append('file', new Blob(['hello']), 'hello.txt')
    const p1 = session.authFetch('/api/sessions/s1/chat', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ messages: [] }),
    })
    const p2 = session.authFetch('/api/sessions/s1/files', { method: 'POST', body: form })
    await vi.waitFor(() => expect(tokenFn).toHaveBeenCalledTimes(2))
    resolveRefresh({ data: { token: jwt2 }, error: null })
    const [jsonRes, formRes] = await Promise.all([p1, p2])

    expect(jsonRes.ok).toBe(true)
    expect(formRes.ok).toBe(true)
    expect(tokenFn).toHaveBeenCalledTimes(2)
    expect(baseFetch).toHaveBeenCalledTimes(4)
    expect(onUnauthorized).not.toHaveBeenCalled()
  })

  it('clears cache and calls onUnauthorized when 401 retry still fails or initial token is null', async () => {
    const nowSec = Math.floor(Date.now() / 1000)
    const jwt1 = makeJwt(nowSec + 600)
    const jwt2 = makeJwt(nowSec + 1200)
    const jwt3 = makeJwt(nowSec + 1800)
    const tokenFn = vi.fn()
      .mockResolvedValueOnce({ data: { token: jwt1 }, error: null })
      .mockResolvedValueOnce({ data: { token: jwt2 }, error: null })
      .mockResolvedValueOnce({ data: { token: jwt3 }, error: null })
    const onUnauthorized = vi.fn()
    const baseFetch = vi.fn<typeof fetch>(async () => new Response('nope', { status: 401 }))
    const session = createAuthSession({
      mode: 'neon_auth',
      client: { token: tokenFn },
      baseFetch,
      onUnauthorized,
    })

    const res = await session.authFetch('/api/auth/me')
    expect(res.status).toBe(401)
    expect(baseFetch).toHaveBeenCalledTimes(2)
    expect(onUnauthorized).toHaveBeenCalledOnce()
    // Rejected jwt2 was cleared from cache, so next getToken fetches jwt3.
    expect(await session.getToken(false)).toBe(jwt3)
    expect(tokenFn).toHaveBeenCalledTimes(3)

    // When initial token() returns null, authFetch does not call token() a second time on 401.
    const nullTokenFn = vi.fn(async () => ({ data: null, error: null }))
    const nullUnauthorized = vi.fn()
    const nullSession = createAuthSession({
      mode: 'neon_auth',
      client: { token: nullTokenFn },
      baseFetch: vi.fn<typeof fetch>(async () => new Response('nope', { status: 401 })),
      onUnauthorized: nullUnauthorized,
    })
    await nullSession.authFetch('/api/auth/me')
    expect(nullTokenFn).toHaveBeenCalledTimes(1)
    expect(nullUnauthorized).toHaveBeenCalledOnce()
  })

  it('never retries ReadableStream request bodies on 401, clears cache, and preserves Request.signal', async () => {
    const nowSec = Math.floor(Date.now() / 1000)
    const jwt1 = makeJwt(nowSec + 600)
    const jwt2 = makeJwt(nowSec + 1200)
    const tokenFn = vi.fn()
      .mockResolvedValueOnce({ data: { token: jwt1 }, error: null })
      .mockResolvedValueOnce({ data: { token: jwt2 }, error: null })
    const onUnauthorized = vi.fn()
    const baseFetch = vi.fn<typeof fetch>(async () => new Response('expired', { status: 401 }))
    const session = createAuthSession({
      mode: 'neon_auth',
      client: { token: tokenFn },
      baseFetch,
      onUnauthorized,
    })

    const stream = new ReadableStream<Uint8Array>({
      start(controller) {
        controller.enqueue(new Uint8Array([1, 2, 3]))
        controller.close()
      },
    })
    const res = await session.authFetch('/api/upload', { method: 'POST', body: stream })
    expect(res.status).toBe(401)
    expect(baseFetch).toHaveBeenCalledTimes(1)
    expect(tokenFn).toHaveBeenCalledTimes(1)
    expect(onUnauthorized).toHaveBeenCalledOnce()
    // Cache was cleared on non-replayable 401 too.
    expect(await session.getToken(false)).toBe(jwt2)

    // Preserves input.signal when input is a Request and init.signal is omitted.
    const reqController = new AbortController()
    let seenSignal: AbortSignal | undefined
    const reqSession = createAuthSession({
      mode: 'local',
      baseFetch: vi.fn<typeof fetch>(async (_input, init) => {
        seenSignal = init?.signal ?? undefined
        return Response.json({ ok: true })
      }),
    })
    await reqSession.authFetch(new Request('http://localhost/api/ping', { signal: reqController.signal }))
    expect(seenSignal?.aborted).toBe(false)
    reqController.abort()
    expect(seenSignal?.aborted).toBe(true)
  })

  it.each(['first token', 'refresh after 401'])('stops waiting for the %s on abort without cancelling other callers', async (wait) => {
    const nowSec = Math.floor(Date.now() / 1000)
    const oldJwt = makeJwt(nowSec + 600)
    const newJwt = makeJwt(nowSec + 1200)
    let resolveToken!: (value: { data: { token: string }; error: null }) => void
    const tokenFn = vi.fn()
    if (wait === 'refresh after 401') tokenFn.mockResolvedValueOnce({ data: { token: oldJwt }, error: null })
    tokenFn.mockImplementationOnce(() => new Promise((resolve) => { resolveToken = resolve }))
    const onUnauthorized = vi.fn()
    const baseFetch = vi.fn<typeof fetch>(async (_input, init) =>
      new Headers(init?.headers).get('Authorization') === `Bearer ${newJwt}`
        ? Response.json({ ok: true })
        : new Response('expired', { status: 401 }),
    )
    const session = createAuthSession({ mode: 'neon_auth', client: { token: tokenFn }, baseFetch, onUnauthorized })
    const waits = wait === 'first token' ? 1 : 2

    const controller = new AbortController()
    const stopped = session.authFetch('/api/chat', { method: 'POST', body: '{}', signal: controller.signal })
    const other = session.authFetch('/api/projects')
    await vi.waitFor(() => expect(tokenFn).toHaveBeenCalledTimes(waits))
    controller.abort()
    await expect(stopped).rejects.toMatchObject({ name: 'AbortError' })

    resolveToken({ data: { token: newJwt }, error: null })
    expect((await other).ok).toBe(true)
    expect(tokenFn).toHaveBeenCalledTimes(waits)
    expect(onUnauthorized).not.toHaveBeenCalled()
  })

  it('drops stale in-flight token refresh when clearCache runs mid-flight (sessionEpoch guard)', async () => {
    const nowSec = Math.floor(Date.now() / 1000)
    const staleJwt = makeJwt(nowSec + 600)
    const freshJwt = makeJwt(nowSec + 1200)
    let resolveStale!: (value: { data: { token: string }; error: null }) => void
    const tokenFn = vi.fn()
      .mockImplementationOnce(() => new Promise((resolve) => { resolveStale = resolve }))
      .mockResolvedValueOnce({ data: { token: freshJwt }, error: null })
    const session = createAuthSession({ mode: 'neon_auth', client: { token: tokenFn } })

    const inflight = session.getToken(false)
    session.clearCache()
    resolveStale({ data: { token: staleJwt }, error: null })
    expect(await inflight).toBeNull()
    expect(await session.getToken(false)).toBe(freshJwt)
  })

  it('clears cache, storage keys, calls client.signOut, and aborts active requests on signOut', async () => {
    localStorage.setItem(LEGACY_SESSION_KEY, 'old-session')
    sessionStorage.setItem(BEARER_TOKEN_KEY, 'old-bearer')
    const nowSec = Math.floor(Date.now() / 1000)
    const tokenFn = vi.fn()
      .mockResolvedValueOnce({ data: { token: makeJwt(nowSec + 600) }, error: null })
      .mockResolvedValueOnce({ data: { token: makeJwt(nowSec + 1200) }, error: null })
    const signOutFn = vi.fn(async () => {})
    let capturedSignal: AbortSignal | undefined
    const baseFetch = vi.fn<typeof fetch>(async (_input, init) => {
      capturedSignal = init?.signal ?? undefined
      return new Promise<Response>(() => {})
    })
    const session = createAuthSession({
      mode: 'neon_auth',
      client: { token: tokenFn, signOut: signOutFn },
      baseFetch,
    })

    await session.getToken()
    void session.authFetch('/api/slow')
    await vi.waitFor(() => expect(capturedSignal).toBeDefined())
    expect(capturedSignal?.aborted).toBe(false)

    await session.signOut()

    expect(localStorage.getItem(LEGACY_SESSION_KEY)).toBeNull()
    expect(sessionStorage.getItem(BEARER_TOKEN_KEY)).toBeNull()
    expect(signOutFn).toHaveBeenCalledOnce()
    expect(capturedSignal?.aborted).toBe(true)

    // Subsequent getToken fetches fresh token rather than reusing cleared cache.
    await session.getToken()
    expect(tokenFn).toHaveBeenCalledTimes(2)
  })

  it('keeps an unexpired JWT through an auth outage and only a 401 or empty token ends the session', async () => {
    let nowMs = 1_000_000_000_000
    const jwt = makeJwt(nowMs / 1000 + 100)
    const tokenFn = vi.fn()
      .mockResolvedValueOnce({ data: { token: jwt }, error: null })
      .mockRejectedValue(Object.assign(new Error('Bad gateway'), { status: 502 }))
    const onUnauthorized = vi.fn()
    const baseFetch = vi.fn<typeof fetch>(async () => Response.json({ ok: true }))
    const session = createAuthSession({
      mode: 'neon_auth', client: { token: tokenFn }, baseFetch, onUnauthorized, now: () => nowMs,
    })
    await session.getToken()

    // 50 seconds left: the proactive refresh fails, but the JWT still works.
    nowMs += 50_000
    await session.authFetch('/api/one')
    expect(tokenFn).toHaveBeenCalledTimes(2)
    expect(new Headers(baseFetch.mock.calls[0]?.[1]?.headers).get('Authorization')).toBe(`Bearer ${jwt}`)

    // Expired: report the outage instead of sending an unauthenticated request.
    nowMs += 60_000
    await expect(session.authFetch('/api/two')).rejects.toBeInstanceOf(AuthUnavailableError)
    expect(baseFetch).toHaveBeenCalledTimes(1)
    expect(onUnauthorized).not.toHaveBeenCalled()

    // The client reports the server's own status in the nested error.
    tokenFn.mockRejectedValueOnce(Object.assign(new Error('No session'), { status: 500, error: { status: 401 } }))
    expect(await session.getToken()).toBeNull()
  })

  it('does not sign out when the backend rejects a JWT during an auth outage', async () => {
    const tokenFn = vi.fn()
      .mockResolvedValueOnce({ data: { token: makeJwt(Date.now() / 1000 + 600) }, error: null })
      .mockRejectedValueOnce(new TypeError('Failed to fetch'))
    const onUnauthorized = vi.fn()
    const session = createAuthSession({
      mode: 'neon_auth',
      client: { token: tokenFn },
      baseFetch: vi.fn<typeof fetch>(async () => new Response('expired', { status: 401 })),
      onUnauthorized,
    })
    await expect(session.authFetch('/api/one')).rejects.toBeInstanceOf(AuthUnavailableError)
    expect(onUnauthorized).not.toHaveBeenCalled()
  })

  it('never sends a request with the JWT of an account switched in another tab', async () => {
    let nowMs = 1_000_000_000_000
    const bobJwt = makeJwt(nowMs / 1000 + 900, 'bob')
    const tokenFn = vi.fn()
      .mockResolvedValueOnce({ data: { token: makeJwt(nowMs / 1000 + 100, 'alice') }, error: null })
      .mockResolvedValueOnce({ data: { token: bobJwt }, error: null })
    const onAccountChange = vi.fn()
    const baseFetch = vi.fn<typeof fetch>(async () => Response.json({ ok: true }))
    const session = createAuthSession({
      mode: 'neon_auth', client: { token: tokenFn }, baseFetch, onAccountChange, now: () => nowMs,
    })
    await session.getToken()

    nowMs += 50_000
    await expect(session.authFetch('/api/projects', { method: 'POST' })).rejects.toMatchObject({ name: 'AbortError' })
    expect(baseFetch).not.toHaveBeenCalled()
    expect(onAccountChange).toHaveBeenCalledOnce()
    expect(await session.getToken()).toBe(bobJwt)
  })

  it('rejects signOut until the auth server confirms it', async () => {
    const signOut = vi.fn()
      .mockRejectedValueOnce(new TypeError('Failed to fetch'))
      .mockResolvedValueOnce({ data: null, error: { status: 503 } })
      .mockResolvedValueOnce({ data: { success: true }, error: null })
    const session = createAuthSession({ mode: 'neon_auth', client: { token: vi.fn(), signOut } })
    await expect(session.signOut()).rejects.toBeInstanceOf(AuthUnavailableError)
    await expect(session.signOut()).rejects.toBeInstanceOf(AuthUnavailableError)
    await expect(session.signOut()).resolves.toBeUndefined()
  })

  it('sends a stored administrator token in local mode', async () => {
    const baseFetch = vi.fn<typeof fetch>(async () => Response.json({ ok: true }))
    const session = createAuthSession({ mode: 'local', getBearerToken: () => 'admin-token', baseFetch })
    await session.authFetch('/api/providers')
    expect(new Headers(baseFetch.mock.calls[0]?.[1]?.headers).get('Authorization')).toBe('Bearer admin-token')
  })
})
