import { lazy, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { Navigate, Route, Routes, useLocation, useMatch, useNavigate } from 'react-router'
import { AppSidebar } from '@/components/AppSidebar'
import { AuthScreen } from '@/components/auth/AuthScreen'
import { Deferred, DeferredOverlay } from '@/components/Deferred'
import { PageHeader } from '@/components/PageHeader'
import { AccountNotice } from '@/components/agent/AccountNotice'
import { ChatPlaceholder } from '@/components/agent/ChatPlaceholder'
import { Alert, AlertDescription } from '@/components/ui/alert'
import { Button } from '@/components/ui/button'
import { SidebarInset, SidebarProvider } from '@/components/ui/sidebar'
import { Skeleton } from '@/components/ui/skeleton'
import type { ThreadOptions } from '@/pages/ProjectPage'
import { useAccount, usesOwnKeys } from '@/hooks/use-account'
import { useLastProject } from '@/hooks/use-last-project'
import { SKILLS_CHANGED_EVENT } from '@/hooks/use-project-knowledge'
import { useProjects } from '@/hooks/use-projects'
import { useSessions } from '@/hooks/use-sessions'
import { useTheme } from '@/hooks/use-theme'
import { ApiError, createApi, errorMessage, type Project, type ProjectFile, type SessionUpdate, type Skill } from '@/lib/api'
import {
  clearAuthLandingParams,
  clearBrowserAuthStorage,
  createAuthSession,
  fetchAuthConfig,
  getNeonAuthClient,
  peekAuthLandingParams,
  readStoredBearerToken,
  writeStoredBearerToken,
  type AuthFetch,
  type AuthMode,
  type MeResponse,
  type RuntimeAuthConfig,
} from '@/lib/auth'
import type { Launch } from '@/components/agent/SessionWorkspace'
import type { SettingsTab } from '@/components/agent/SettingsDialogBody'

const loadChat = () => import('@/components/agent/SessionWorkspace')
const SessionWorkspace = lazy(() => loadChat().then(({ SessionWorkspace }) => ({ default: SessionWorkspace })))
const CapabilitiesPage = lazy(() => import('@/pages/CapabilitiesPage').then(({ CapabilitiesPage }) => ({ default: CapabilitiesPage })))
const MemoriesPage = lazy(() => import('@/pages/MemoriesPage').then(({ MemoriesPage }) => ({ default: MemoriesPage })))
const ProjectPage = lazy(() => import('@/pages/ProjectPage').then(({ ProjectPage }) => ({ default: ProjectPage })))
const OptimizationPage = lazy(() => import('@/pages/OptimizationPage').then(({ OptimizationPage }) => ({ default: OptimizationPage })))
const SettingsDialog = lazy(() => import('@/components/agent/SettingsDialog').then(({ SettingsDialog }) => ({ default: SettingsDialog })))

function PageLoading({ title, chat = false }: { title: string; chat?: boolean }) {
  return (
    <>
      <PageHeader title={title} />
      <div role="status" aria-label={`Loading ${title.toLowerCase()}`} className={chat
        ? 'chat-content-rail grid gap-3 pt-5 sm:pt-7'
        : 'mx-auto grid w-full max-w-4xl gap-3 p-4 sm:p-7'}>
        <Skeleton className="h-8 w-48 motion-reduce:animate-none" />
        <Skeleton className="h-24 w-full motion-reduce:animate-none" />
      </div>
    </>
  )
}

function BootStatus({ title, error, onRetry }: { title: string; error?: string; onRetry?: () => void }) {
  if (!error) {
    return (
      <div className="flex min-h-dvh items-center justify-center bg-background p-4">
        <div role="status" aria-label={title} className="grid w-full max-w-sm gap-3">
          <Skeleton className="h-8 w-40 motion-reduce:animate-none" />
          <Skeleton className="h-24 w-full motion-reduce:animate-none" />
        </div>
      </div>
    )
  }
  return (
    <main className="flex min-h-dvh items-center justify-center bg-background p-4">
      <section className="grid w-full max-w-sm gap-4 rounded-xl border bg-card p-6 text-card-foreground shadow-sm">
        <h1 className="text-lg font-semibold tracking-tight">{title}</h1>
        <Alert variant="destructive">
          <AlertDescription>{error}</AlertDescription>
        </Alert>
        {onRetry && <Button type="button" onClick={onRetry}>Retry</Button>}
      </section>
    </main>
  )
}

function Workspace({
  authFetch,
  principal,
  authMode,
  token,
  onTokenChange,
  onSignOut,
}: {
  authFetch: AuthFetch
  principal: MeResponse
  authMode: AuthMode
  token: string
  onTokenChange: (value: string) => void
  onSignOut: () => void
}) {
  const api = useMemo(() => createApi(authFetch), [authFetch])
  const ownKeys = usesOwnKeys(principal)
  const account = useAccount(api, ownKeys)
  const { theme, systemTheme, setTheme } = useTheme()
  const navigate = useNavigate()
  const { pathname } = useLocation()
  const chatRoute = useMatch('/sessions/:id')
  const projectRoute = useMatch('/projects/:id')
  const prepareChat = Boolean(chatRoute) || pathname === '/'
  const routeSessionId = chatRoute?.params.id?.toLowerCase()
  const sessions = useSessions(api, routeSessionId)
  const projects = useProjects(api, projectRoute?.params.id?.toLowerCase() ?? sessions.session?.project_id)
  const { session, refresh: refreshSessions } = sessions
  const [running, setRunning] = useState<string | null>(null)
  const [launch, setLaunch] = useState<Launch & { sessionId: string }>()
  const [completedAt, setCompletedAt] = useState(0)
  const [hasOpenedChat, setHasOpenedChat] = useState(false)
  const [skills, setSkills] = useState<Skill[] | null>(null)
  const [skillsError, setSkillsError] = useState('')
  const [actionError, setActionError] = useState('')
  const [deleteError, setDeleteError] = useState<{ id: string; message: string }>()
  const [settingsOpen, setSettingsOpen] = useState(false)
  const [settingsTab, setSettingsTab] = useState<SettingsTab>()
  const [createProjectOpen, setCreateProjectOpen] = useState(false)
  const [preferFilesDock, setPreferFilesDock] = useState(true)
  const [threadsTab, setThreadsTab] = useState(false)
  const [sidebarOpen, setSidebarOpen] = useState(() => !document.cookie.split('; ').includes('sidebar_state=false'))
  const createProjectTrigger = useRef<HTMLElement | null>(null)
  const skillsRequest = useRef<AbortController | null>(null)
  const recentStops = useRef(new Map<string, number>())
  const currentRouteSessionId = useRef(routeSessionId)
  useLayoutEffect(() => {
    currentRouteSessionId.current = routeSessionId
  }, [routeSessionId])

  const skillProject = projectRoute?.params.id ?? (chatRoute ? session?.project_id ?? undefined : undefined)
  const refreshSkills = useCallback(() => {
    skillsRequest.current?.abort()
    const request = new AbortController()
    skillsRequest.current = request
    void api.listSkills(request.signal, skillProject).then((items) => {
      if (request.signal.aborted) return
      setSkills(items)
      setSkillsError('')
    }).catch((failure) => {
      if (!request.signal.aborted) setSkillsError(errorMessage(failure))
    })
  }, [api, skillProject])

  useEffect(() => {
    refreshSkills()
    window.addEventListener(SKILLS_CHANGED_EVENT, refreshSkills)
    return () => {
      skillsRequest.current?.abort()
      window.removeEventListener(SKILLS_CHANGED_EVENT, refreshSkills)
    }
  }, [refreshSkills])

  useEffect(() => {
    // Start loading chat alongside the session request on chat entry points.
    if (prepareChat) void loadChat().catch(() => {})
  }, [prepareChat])

  if (chatRoute && session && !hasOpenedChat) setHasOpenedChat(true)

  const onTurnComplete = useCallback(() => {
    setCompletedAt(Date.now())
    refreshSessions()
  }, [refreshSessions])

  async function createSession(project: Project) {
    setActionError('')
    try {
      const created = await sessions.create(project.id)
      void navigate(`/sessions/${created.id}`)
    } catch (failure) {
      setActionError(errorMessage(failure))
    }
  }

  function openSettings(tab?: SettingsTab) {
    setActionError('')
    setSettingsTab(tab)
    setSettingsOpen(true)
  }

  function openCreateProject(trigger?: HTMLElement | null) {
    createProjectTrigger.current = trigger ?? (document.activeElement instanceof HTMLElement ? document.activeElement : null)
    setCreateProjectOpen(true)
  }

  async function createProject(name: string) {
    const project = await projects.create(name)
    void navigate(`/projects/${project.id}`)
  }

  async function startThread(project: Project, task: string, files: ProjectFile[], options: ThreadOptions) {
    const created = await sessions.create(project.id)
    if (Object.keys(options.settings).length) await sessions.update(created.id, options.settings)
    setLaunch({ sessionId: created.id, prompt: task, files, uploads: options.uploads, threads: options.threads })
    void navigate(`/sessions/${created.id}`)
  }

  async function deleteSession(id: string, redirectTo = '/') {
    await sessions.remove(id)
    recentStops.current.delete(id)
    if (currentRouteSessionId.current === id) void navigate(redirectTo, { replace: true })
  }

  async function retryDeletion(id: string) {
    setDeleteError(undefined)
    try {
      const redirectTo = sessionProject && !sessionProject.archived_at ? `/projects/${sessionProject.id}` : '/'
      await deleteSession(id, redirectTo)
    } catch (failure) {
      setDeleteError({ id, message: errorMessage(failure) })
    }
  }

  async function updateSessionSettings(id: string, changes: SessionUpdate) {
    try {
      await sessions.update(id, changes)
      return true
    } catch (failure) {
      setActionError(errorMessage(failure))
      return false
    }
  }

  function addInstalledSkill(skill: Skill) {
    setSkills((items) => [...(items ?? []).filter(({ name }) => name !== skill.name), skill]
      .sort((left, right) => left.name.localeCompare(right.name)))
    window.dispatchEvent(new Event(SKILLS_CHANGED_EVENT))
  }

  const routedProject = projects.projects.find(({ id }) => id === projectRoute?.params.id?.toLowerCase())
  const sessionProject = projects.projects.find(({ id }) => id === session?.project_id)
    ?? (projects.retained?.id === session?.project_id ? projects.retained : undefined)
  const activeRouteProject = projectRoute ? routedProject : chatRoute ? sessionProject : undefined
  const newThreadProject = useLastProject(projects.projects, activeRouteProject, {
    loaded: !projects.loading && !projects.error,
  })
  const missingProject = Boolean(session?.project_id && !sessionProject)
  const allowedSkills = sessionProject?.skill_allowlist
  // A project thread offers only the Skills its project allows.
  const sessionSkills = useMemo(
    () => allowedSkills ? (skills ?? []).filter(({ name }) => allowedSkills.includes(name)) : skills ?? [],
    [skills, allowedSkills],
  )
  const visibleSessions = session && !sessions.sessions.some(({ id }) => id === session.id)
    ? [session, ...sessions.sessions]
    : sessions.sessions
  const setup = account.view?.missing.length ? <AccountNotice account={account.view} onOpenSettings={openSettings} /> : undefined
  const rootError = projects.error || sessions.error || actionError
  const retryRoot = () => {
    setActionError('')
    projects.retry()
    sessions.retry()
  }

  return (
    <SidebarProvider
      className="h-dvh min-h-0 overflow-hidden"
      open={sidebarOpen}
      onOpenChange={(open) => {
        if (!open && document.activeElement?.closest('[data-sidebar="sidebar"]')) {
          document.getElementById('fleet-sidebar-trigger')?.focus()
        }
        setSidebarOpen(open)
      }}
    >
      <AppSidebar
        principal={principal}
        authMode={authMode}
        onSignOut={onSignOut}
        sessions={visibleSessions} changing={sessions.changing}
        error={actionError || sessions.listError} running={running} theme={theme} onThemeChange={setTheme}
        onSettings={() => openSettings()}
        onNewThread={(trigger) => {
          if (newThreadProject) void createSession(newThreadProject)
          else openCreateProject(trigger)
        }}
        projects={projects.projects}
        projectsLoading={projects.loading} projectsError={projects.error}
        createProjectOpen={createProjectOpen}
        onCreateProjectOpenChange={setCreateProjectOpen}
        createProjectTrigger={createProjectTrigger}
        onCreateProject={createProject}
        onRenameProject={async (project, name) => { await projects.rename(project, name) }}
        onArchiveProject={async (project) => { await projects.archive(project) }}
        onCreateInProject={(project) => void createSession(project)}
      />
      <SidebarInset className="min-h-0 min-w-0 overflow-hidden">
        {session && !session.deleting && sessionProject && (chatRoute || hasOpenedChat) && (
          <Deferred key={session.id} fallback={chatRoute ? <PageLoading title={session.title} chat /> : null}>
            <SessionWorkspace
              setup={setup}
              api={api} authFetch={authFetch} canInstallGlobal={principal.is_admin}
              session={session} skills={sessionSkills}
              project={sessionProject} onPublished={projects.published}
              onDeleteThread={() => deleteSession(session.id, sessionProject.archived_at ? '/' : `/projects/${sessionProject.id}`)}
              projectThreads={visibleSessions.filter(({ project_id }) => project_id === session.project_id)}
              onNewThread={!sessionProject.archived_at ? () => void createSession(sessionProject) : undefined} creatingThread={sessions.changing}
              threadsTab={threadsTab} onThreadsTabChange={setThreadsTab}
              running={running} launch={launch?.sessionId === session.id ? launch : undefined}
              onLaunched={() => setLaunch(undefined)}
              skillsError={skillsError ? `Skills: ${skillsError}` : ''}
              visible={Boolean(chatRoute)} recentStops={recentStops}
              preferFilesDock={preferFilesDock} setPreferFilesDock={setPreferFilesDock}
              onActivity={setRunning}
              onTurnAccepted={() => sessions.clearStoppedAndRefresh(session.id)}
              onTurnComplete={onTurnComplete}
              onTurnStopped={() => sessions.markStopped(session.id)}
              onTurnInactive={refreshSessions}
              onFilesUploaded={refreshSessions} onSkillInstalled={addInstalledSkill}
              settingsOpen={settingsOpen} onChatSettingsChange={(changes) => sessions.update(session.id, changes)}
            />
          </Deferred>
        )}

        <Routes>
          <Route path="/" element={session ? (
            <Navigate to={`/sessions/${session.id}`} replace />
          ) : !sessions.loading && projects.projects[0] ? (
            <Navigate to={`/projects/${projects.projects[0].id}`} replace />
          ) : (
            <ChatPlaceholder
              title="Workspace"
              loading={sessions.loading || projects.loading}
              error={rootError}
              actionLabel={rootError ? 'Retry' : 'New project'}
              onAction={rootError ? retryRoot : openCreateProject}
            />
          )} />
          <Route path="/sessions/:id" element={session?.deleting ? (
            <ChatPlaceholder
              title={session.title}
              error={deleteError?.id === session.id ? deleteError.message : 'Deletion is pending. Retry to finish clearing this workspace.'}
              actionLabel="Retry deletion" disabled={sessions.changing}
              onAction={() => void retryDeletion(session.id)}
            />
          ) : missingProject ? (
            <ChatPlaceholder
              loading={projects.loading || projects.detailLoading}
              error={projects.detailError || projects.error || 'This thread’s project is unavailable.'}
              actionLabel="Retry" onAction={projects.retryDetail}
            />
          ) : session ? null : (
            <ChatPlaceholder
              loading={sessions.loading} error={sessions.error}
              actionLabel={sessions.missing ? 'Back to workspace' : 'Retry'}
              onAction={sessions.missing ? () => void navigate('/', { replace: true }) : sessions.retry}
            />
          )} />
          <Route path="/projects/:id" element={routedProject ? (
            <Deferred key={routedProject.id} fallback={<PageLoading title={routedProject.name} />}>
              <ProjectPage
                setup={setup} defaultModel={account.view?.models.llm_model}
                api={api} project={routedProject} sessions={visibleSessions} running={running} changing={sessions.changing}
                skills={skills ?? []} onStart={(task, files, options) => startThread(routedProject, task, files, options)}
                onNewThread={() => { setThreadsTab(true); void createSession(routedProject) }}
                onOpenThread={() => setThreadsTab(true)}
                onRename={async (project, name) => { await projects.rename(project, name) }}
                onPublished={projects.published}
                onEditPolicy={async (project, policy) => { await projects.editPolicy(project, policy) }}
                onArchive={async (project) => {
                  await projects.archive(project)
                  void navigate('/', { replace: true })
                }}
              />
            </Deferred>
          ) : (
            <ChatPlaceholder
              title="Project" loading={projects.loading} error={projects.error || (projects.loading ? '' : 'This project could not be found.')}
              actionLabel="Back to workspace" onAction={() => void navigate('/', { replace: true })}
            />
          )} />
          <Route path="/memories" element={(
            <Deferred key="memories" fallback={<PageLoading title="Memories" />}>
              <MemoriesPage
                api={api}
                sessions={visibleSessions}
                completedAt={completedAt}
                canManageGlobal={principal.is_admin}
              />
            </Deferred>
          )} />
          <Route path="/capabilities/:name?" element={(
            <Deferred key="capabilities" fallback={<PageLoading title="Capabilities" />}>
              <CapabilitiesPage
                api={api} skills={skills ?? []} loading={!skills && !skillsError} error={skillsError}
                onRetry={() => { setSkillsError(''); refreshSkills() }}
              />
            </Deferred>
          )} />
          <Route path="/optimization" element={principal.is_admin ? (
            <Deferred key="optimization" fallback={<PageLoading title="Optimization" />}>
              <OptimizationPage api={api} />
            </Deferred>
          ) : (
            <Navigate to="/" replace />
          )} />
          <Route path="*" element={(
            <ChatPlaceholder error="This page could not be found." actionLabel="Back to workspace" onAction={() => void navigate('/', { replace: true })} />
          )} />
        </Routes>
      </SidebarInset>
      <DeferredOverlay open={settingsOpen}>
        <SettingsDialog
          open={settingsOpen} onOpenChange={setSettingsOpen} initialTab={settingsTab} account={ownKeys ? account : undefined}
          api={api} principal={principal} authMode={authMode}
          token={token} onTokenChange={onTokenChange}
          theme={theme} systemTheme={systemTheme} onThemeChange={setTheme}
          session={session?.deleting ? undefined : session} onUpdateSession={updateSessionSettings}
        />
      </DeferredOverlay>
    </SidebarProvider>
  )
}

// `leaveRoute` drops the previous user's page, such as a thread the next user cannot open.
type AuthState =
  | { kind: 'loading'; leaveRoute?: boolean }
  | { kind: 'signed-out'; error?: string; leaveRoute?: boolean }
  | { kind: 'signing-out'; error?: string }
  | { kind: 'disabled' }
  | { kind: 'error'; message: string }
  | { kind: 'authenticated'; principal: MeResponse }

function renderAuthGate({
  authConfig,
  neonClient,
  landing,
  authState,
  hasResetLanding,
  onResetLandingCleared,
  onClearLanding,
  onRetryAuth,
  onBearerSubmit,
  onSignOut,
  onAuthenticated,
}: {
  authConfig: RuntimeAuthConfig
  neonClient: ReturnType<typeof getNeonAuthClient> | undefined
  landing: ReturnType<typeof peekAuthLandingParams>
  authState: AuthState
  hasResetLanding: boolean
  onResetLandingCleared: () => void
  onClearLanding: () => void
  onRetryAuth: () => void
  onBearerSubmit: (candidate: string) => Promise<string | null>
  onSignOut: () => Promise<void>
  onAuthenticated: () => void
}) {
  if (hasResetLanding) {
    return (
      <AuthScreen
        key="reset-password"
        mode="reset-password"
        client={neonClient}
        requireEmailVerification={authConfig.require_email_verification}
        resetToken={landing?.resetToken ?? null}
        authError={landing?.authError ?? null}
        onClearLandingParams={onResetLandingCleared}
        onAuthenticated={onClearLanding}
      />
    )
  }
  if (authState.kind === 'loading') return <BootStatus title="Loading workspace" />
  if (authState.kind === 'error') {
    return <BootStatus title="Unable to verify session" error={authState.message} onRetry={onRetryAuth} />
  }
  if (authState.kind === 'signing-out') {
    return (
      <BootStatus
        title={authState.error ? 'Unable to sign out' : 'Signing out'}
        error={authState.error}
        onRetry={() => void onSignOut()}
      />
    )
  }
  if (authState.kind === 'disabled') {
    return <AuthScreen key="disabled" mode="disabled" onSignOut={onSignOut} />
  }
  if (authState.kind === 'signed-out') {
    if (authConfig.auth_mode === 'local') {
      return (
        <BootStatus
          title="Local access only"
          error="This server accepts direct connections from its own machine only. Open Fleet on that machine, or ask its operator to set up sign-in."
          onRetry={onRetryAuth}
        />
      )
    }
    if (authConfig.auth_mode === 'bearer') {
      return (
        <AuthScreen
          key="bearer"
          mode="bearer"
          initialError={authState.error}
          onBearerSubmit={onBearerSubmit}
        />
      )
    }
    return (
      <AuthScreen
        key={`sign-in:${authState.error ?? ''}`}
        mode="sign-in"
        client={neonClient}
        requireEmailVerification={authConfig.require_email_verification}
        initialError={authState.error}
        onAuthenticated={onAuthenticated}
      />
    )
  }
  return null
}

export default function App() {
  const navigate = useNavigate()
  const location = useLocation()
  const [authConfig, setAuthConfig] = useState<RuntimeAuthConfig | null>(null)
  const [configError, setConfigError] = useState('')
  const [configAttempt, setConfigAttempt] = useState(0)
  const [token, setToken] = useState(() => readStoredBearerToken())
  const [authState, setAuthState] = useState<AuthState>({ kind: 'loading' })
  const [bootstrap, setBootstrap] = useState({ attempt: 0, afterForm: false })
  const [landing, setLanding] = useState(() => peekAuthLandingParams())

  useEffect(() => {
    const controller = new AbortController()
    void fetchAuthConfig(controller.signal)
      .then((config) => {
        if (controller.signal.aborted) return
        if (config.auth_mode !== 'neon_auth') {
          clearAuthLandingParams()
          setLanding(null)
        } else {
          setLanding(peekAuthLandingParams())
        }
        setConfigError('')
        setAuthConfig(config)
      })
      .catch((failure) => {
        if (!controller.signal.aborted) setConfigError(errorMessage(failure))
      })
    return () => controller.abort()
  }, [configAttempt])

  const hasResetLanding = authConfig?.auth_mode === 'neon_auth' && Boolean(landing?.resetToken || landing?.authError)

  useEffect(() => {
    if (!authConfig || hasResetLanding) return
    if (location.pathname === '/auth/reset-password') {
      navigate('/', { replace: true })
    }
  }, [authConfig, hasResetLanding, location.pathname, navigate])

  const neonClient = useMemo(() => {
    if (!authConfig || authConfig.auth_mode !== 'neon_auth' || !authConfig.neon_auth_url) return undefined
    return getNeonAuthClient(authConfig.neon_auth_url)
  }, [authConfig])

  // The router returns a new navigate function on every route change. Navigating from an effect
  // keeps the auth session, its cached JWT and the API client alive across navigation.
  const leaveRoute = 'leaveRoute' in authState && Boolean(authState.leaveRoute)
  useEffect(() => {
    if (leaveRoute && location.pathname !== '/') void navigate('/', { replace: true })
  }, [leaveRoute, location.pathname, navigate])

  const transitionToSignedOut = useCallback((error?: string) => {
    clearBrowserAuthStorage()
    setToken('')
    setAuthState({ kind: 'signed-out', error, leaveRoute: true })
  }, [])

  const restartBootstrap = useCallback(({ afterForm = false, leaveRoute = false } = {}) => {
    setAuthState({ kind: 'loading', leaveRoute })
    setBootstrap(({ attempt }) => ({ attempt: attempt + 1, afterForm }))
  }, [])

  const authSession = useMemo(() => {
    if (!authConfig) return null
    return createAuthSession({
      mode: authConfig.auth_mode,
      client: neonClient,
      getBearerToken: readStoredBearerToken,
      onUnauthorized: () => {
        transitionToSignedOut(authConfig.auth_mode === 'bearer' ? 'Invalid bearer token' : undefined)
      },
      onAccountChange: () => restartBootstrap({ leaveRoute: true }),
    })
  }, [authConfig, neonClient, restartBootstrap, transitionToSignedOut])

  useEffect(() => {
    if (!authConfig || !authSession || hasResetLanding) return
    if (authConfig.auth_mode === 'bearer' && !readStoredBearerToken().trim()) {
      void Promise.resolve().then(() => setAuthState({ kind: 'signed-out' }))
      return
    }
    const controller = new AbortController()
    const api = createApi(authSession.authFetch)

    const loadPrincipal = async () => {
      if (authConfig.auth_mode === 'neon_auth') {
        const jwt = await authSession.getToken(false)
        if (controller.signal.aborted) return
        if (!jwt) {
          setAuthState({
            kind: 'signed-out',
            error: bootstrap.afterForm
              ? 'Your browser did not keep the sign-in session. Allow cookies for the sign-in service, then try again.'
              : undefined,
          })
          return
        }
      }
      const me = await api.getMe(controller.signal)
      if (!controller.signal.aborted) {
        setAuthState({ kind: 'authenticated', principal: me })
      }
    }

    void loadPrincipal().catch((failure) => {
      // An aborted load was replaced by a newer one, for example after an account change.
      if (controller.signal.aborted || (failure instanceof DOMException && failure.name === 'AbortError')) return
      if (failure instanceof ApiError && failure.status === 401) {
        transitionToSignedOut(authConfig.auth_mode === 'bearer'
          ? 'Invalid bearer token'
          : bootstrap.afterForm ? 'Fleet did not accept this sign-in. Contact your administrator.' : undefined)
        return
      }
      if (failure instanceof ApiError && failure.status === 403) {
        setAuthState({ kind: 'disabled' })
        return
      }
      setAuthState({ kind: 'error', message: errorMessage(failure) })
    })
    return () => controller.abort()
  }, [authConfig, authSession, hasResetLanding, bootstrap, transitionToSignedOut])

  const handleSignOut = useCallback(async () => {
    if (!authSession) return
    // Leave the workspace now, but show the sign-in screen only once the session has ended.
    setAuthState({ kind: 'signing-out' })
    try {
      await authSession.signOut()
      transitionToSignedOut()
    } catch {
      setAuthState({
        kind: 'signing-out',
        error: 'You are still signed in on this browser because the sign-in service did not respond. Try again before you leave this device.',
      })
    }
  }, [authSession, transitionToSignedOut])

  const handleBearerSubmit = useCallback(async (candidate: string): Promise<string | null> => {
    try {
      const response = await fetch('/api/auth/me', {
        headers: { Authorization: `Bearer ${candidate}` },
      })
      if (response.status === 401) return 'Invalid bearer token'
      if (!response.ok) return `Unable to sign in (HTTP ${response.status}).`
      const me = await response.json() as MeResponse
      writeStoredBearerToken(candidate)
      setToken(candidate)
      setAuthState({ kind: 'authenticated', principal: me })
      return null
    } catch (failure) {
      return errorMessage(failure)
    }
  }, [])

  const handleTokenChange = useCallback((value: string) => {
    const cleaned = value.trim()
    writeStoredBearerToken(cleaned)
    setToken(cleaned)
    if (authConfig?.auth_mode === 'bearer' && !cleaned) {
      authSession?.abortActiveRequests()
      transitionToSignedOut()
      return
    }
    restartBootstrap()
  }, [authConfig?.auth_mode, authSession, restartBootstrap, transitionToSignedOut])

  if (configError) {
    return (
      <BootStatus
        title="Unable to connect"
        error={configError}
        onRetry={() => {
          setConfigError('')
          setConfigAttempt((current) => current + 1)
        }}
      />
    )
  }

  if (!authConfig || !authSession) {
    return <BootStatus title="Loading authentication configuration" />
  }

  const gate = renderAuthGate({
    authConfig,
    neonClient,
    landing,
    authState,
    hasResetLanding,
    onResetLandingCleared: () => {
      clearAuthLandingParams()
      if (location.pathname === '/auth/reset-password') {
        navigate('/', { replace: true })
      }
    },
    onClearLanding: () => {
      clearAuthLandingParams()
      setLanding(null)
      if (location.pathname === '/auth/reset-password') {
        navigate('/', { replace: true })
      }
      restartBootstrap({ afterForm: true })
    },
    onRetryAuth: () => restartBootstrap(),
    onBearerSubmit: handleBearerSubmit,
    onSignOut: handleSignOut,
    onAuthenticated: () => {
      if (location.pathname === '/auth/reset-password') {
        navigate('/', { replace: true })
      }
      restartBootstrap({ afterForm: true })
    },
  })
  if (gate) return gate
  if (authState.kind !== 'authenticated') return null

  const { principal } = authState
  return (
    <Workspace
      key={`${principal.user_id}:${principal.auth_kind}`}
      authFetch={authSession.authFetch}
      principal={principal}
      authMode={authConfig.auth_mode}
      token={token}
      onTokenChange={handleTokenChange}
      onSignOut={() => void handleSignOut()}
    />
  )
}
