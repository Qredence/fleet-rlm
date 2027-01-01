import { lazy, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { Navigate, Route, Routes, useLocation, useMatch, useNavigate } from 'react-router'
import { AppSidebar } from '@/components/AppSidebar'
import { Deferred, DeferredOverlay } from '@/components/Deferred'
import { PageHeader } from '@/components/PageHeader'
import { ChatPlaceholder } from '@/components/agent/ChatPlaceholder'
import { SidebarInset, SidebarProvider } from '@/components/ui/sidebar'
import { Skeleton } from '@/components/ui/skeleton'
import type { ThreadOptions } from '@/pages/ProjectPage'
import { useLastProject } from '@/hooks/use-last-project'
import { SKILLS_CHANGED_EVENT } from '@/hooks/use-project-knowledge'
import { useProjects } from '@/hooks/use-projects'
import { useSessions } from '@/hooks/use-sessions'
import { useTheme } from '@/hooks/use-theme'
import { createApi, errorMessage, type Project, type ProjectFile, type SessionUpdate, type Skill } from '@/lib/api'
import type { Launch } from '@/components/agent/SessionWorkspace'

const tokenKey = 'fleet-rlm.bearer-token'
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

function Workspace({ token, onTokenChange }: { token: string; onTokenChange: (value: string) => void }) {
  const api = useMemo(() => createApi(token), [token])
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
        sessions={visibleSessions} changing={sessions.changing}
        error={actionError || sessions.listError} running={running} theme={theme} onThemeChange={setTheme}
        onSettings={() => { setActionError(''); setSettingsOpen(true) }}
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
              api={api} token={token} session={session} skills={sessionSkills}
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
              <MemoriesPage api={api} sessions={visibleSessions} completedAt={completedAt} />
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
          <Route path="/optimization" element={(
            <Deferred key="optimization" fallback={<PageLoading title="Optimization" />}>
              <OptimizationPage api={api} />
            </Deferred>
          )} />
          <Route path="*" element={(
            <ChatPlaceholder error="This page could not be found." actionLabel="Back to workspace" onAction={() => void navigate('/', { replace: true })} />
          )} />
        </Routes>
      </SidebarInset>
      <DeferredOverlay open={settingsOpen}>
        <SettingsDialog
          open={settingsOpen} onOpenChange={setSettingsOpen}
          api={api} token={token} onTokenChange={onTokenChange}
          theme={theme} systemTheme={systemTheme} onThemeChange={setTheme}
          session={session?.deleting ? undefined : session} onUpdateSession={updateSessionSettings}
        />
      </DeferredOverlay>
    </SidebarProvider>
  )
}

export default function App() {
  const [token, setToken] = useState(() => sessionStorage.getItem(tokenKey) ?? '')
  return (
    <Workspace
      key={token} token={token}
      onTokenChange={(value) => {
        if (value) sessionStorage.setItem(tokenKey, value)
        else sessionStorage.removeItem(tokenKey)
        setToken(value)
      }}
    />
  )
}
