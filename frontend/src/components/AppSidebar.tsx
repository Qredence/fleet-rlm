import { Brain, ChevronsUpDown, Gauge, LogOut, MessageSquarePlus, Monitor, Moon, Package, Settings, Sun } from 'lucide-react'
import { lazy, useEffect, useRef, useState, type RefObject } from 'react'
import { NavLink, useLocation } from 'react-router'
import { DeferredOverlay } from '@/components/Deferred'
import { FluidMenu, FluidRow } from '@/components/SidebarRows'
import { ProjectsSection } from '@/components/SidebarProjects'
import { Alert, AlertDescription } from '@/components/ui/alert'
import { DeferredDropdownMenu } from '@/components/ui/deferred-dropdown-menu'
import type { MenuItem } from '@/components/ui/dropdown-menu-popup'
import {
  Sidebar, SidebarContent, SidebarFooter, SidebarGroup, SidebarGroupContent,
  SidebarHeader, SidebarMenu, SidebarMenuButton, SidebarMenuItem, SidebarSeparator, SidebarTrigger, useSidebar,
} from '@/components/ui/sidebar'
import type { ThemePreference } from '@/hooks/use-theme'
import type { Project, Session } from '@/lib/api'
import type { AuthMode, MeResponse } from '@/lib/auth'
import type { ProjectAction } from './ProjectDialogs'

const ProjectActionDialogs = lazy(() => import('./ProjectDialogs').then((module) => ({ default: module.ProjectActionDialogs })))
const createProjectAction: ProjectAction = { kind: 'create' }

const navigation = [
  { to: '/memories', label: 'Memories', icon: Brain, adminOnly: false },
  { to: '/capabilities', label: 'Capabilities', icon: Package, adminOnly: false },
  { to: '/optimization', label: 'Optimization', icon: Gauge, adminOnly: true },
]
const themeChoices = [
  { value: 'system', label: 'System', icon: Monitor },
  { value: 'light', label: 'Light', icon: Sun },
  { value: 'dark', label: 'Dark', icon: Moon },
] as const

interface FooterAccountMenuProps {
  principal: MeResponse
  authMode: AuthMode
  theme: ThemePreference
  onThemeChange: (theme: ThemePreference) => void
  onSettings: () => void
  onSignOut: () => void
}

function FooterAccountMenu({
  principal, authMode, theme, onThemeChange, onSettings, onSignOut,
}: FooterAccountMenuProps) {
  const activeTheme = themeChoices.find(({ value }) => value === theme) ?? themeChoices[0]
  const isNeonAuth = authMode === 'neon_auth'
  const displayName = principal.name?.trim() || principal.email || principal.user_id
  const secondaryEmail = principal.name?.trim() && principal.email ? principal.email : null
  const items: MenuItem[] = [
    { label: 'Settings', icon: <Settings />, movesFocus: true, onSelect: onSettings },
    {
      kind: 'submenu',
      label: 'Theme',
      icon: <activeTheme.icon />,
      detail: activeTheme.label,
      choices: {
        value: theme,
        options: themeChoices.map(({ value, label, icon: Icon }) => ({
          value, label, icon: <Icon />, onSelect: () => onThemeChange(value),
        })),
      },
    },
    ...(isNeonAuth ? [{ label: 'Log out', icon: <LogOut />, separatorBefore: true, onSelect: onSignOut }] : []),
  ]

  return (
    <SidebarMenu>
      <SidebarMenuItem>
        <DeferredDropdownMenu
          modal={false}
          side="top"
          align="start"
          trigger={(
            <SidebarMenuButton size={isNeonAuth && secondaryEmail ? 'lg' : 'default'}>
              {isNeonAuth ? (
                <span className="grid min-w-0 flex-1 text-left leading-tight">
                  <span className="truncate font-medium text-foreground">{displayName}</span>
                  {secondaryEmail && <span className="truncate text-xs text-muted-foreground">{secondaryEmail}</span>}
                </span>
              ) : (
                <>
                  <Settings aria-hidden="true" />
                  <span className="truncate">Preferences</span>
                </>
              )}
              <ChevronsUpDown aria-hidden="true" className="ml-auto shrink-0 text-muted-foreground" />
            </SidebarMenuButton>
          )}
          items={items}
        />
      </SidebarMenuItem>
    </SidebarMenu>
  )
}

interface AppSidebarProps {
  principal: MeResponse
  authMode: AuthMode
  onSignOut: () => void
  sessions: Session[]
  changing: boolean
  error: string
  running: string | null
  theme: ThemePreference
  onThemeChange: (theme: ThemePreference) => void
  onSettings: () => void
  onNewThread: (trigger?: HTMLElement | null) => void
  projects: Project[]
  projectsLoading?: boolean
  projectsError?: string
  createProjectOpen?: boolean
  onCreateProjectOpenChange?: (open: boolean) => void
  createProjectTrigger?: RefObject<HTMLElement | null>
  onCreateProject: (name: string) => Promise<void>
  onRenameProject: (project: Project, name: string) => Promise<void>
  onArchiveProject: (project: Project) => Promise<void>
  onCreateInProject: (project: Project) => void
}

export function AppSidebar({
  principal, authMode, onSignOut,
  sessions, changing, error, running, theme, onThemeChange, onSettings, onNewThread,
  projects, projectsLoading, projectsError, createProjectOpen = false, onCreateProjectOpenChange, createProjectTrigger,
  onCreateProject, onRenameProject, onArchiveProject, onCreateInProject,
}: AppSidebarProps) {
  const { state, isMobile, setOpenMobile } = useSidebar()
  const { pathname, key: locationKey } = useLocation()
  const [projectAction, setProjectAction] = useState<ProjectAction | null>(null)
  const dialogTrigger = useRef<HTMLElement | null>(null)
  const createButton = useRef<HTMLButtonElement>(null)
  const activeProjectAction: ProjectAction | null = createProjectOpen ? createProjectAction : projectAction
  const collapsed = !isMobile && state === 'collapsed'
  const visibleNavigation = navigation.filter((item) => !item.adminOnly || principal.is_admin)

  useEffect(() => setOpenMobile(false), [isMobile, locationKey, setOpenMobile])
  useEffect(() => {
    if (createProjectOpen) dialogTrigger.current = createProjectTrigger?.current ?? null
  }, [createProjectOpen, createProjectTrigger])

  return (
    <>
      <Sidebar
        variant="inset" collapsible="offcanvas"
        mobileFinalFocus={() => document.getElementById('fleet-sidebar-trigger')}
      >
        <div data-sidebar-density="comfortable" className="flex size-full min-h-0 flex-col" inert={collapsed} aria-hidden={collapsed || undefined}>
          <SidebarHeader className="shrink-0 px-2 pt-0 pb-2">
            <div className="flex h-(--pane-header-height) items-center gap-2 px-2 pb-px">
              <span className="flex-1 truncate text-sm font-semibold">Qredence Fleet</span>
              <SidebarTrigger aria-label="Close navigation sidebar" title="Close navigation sidebar" className="size-(--sidebar-control-height) md:hidden" />
            </div>
            <nav aria-label="Main navigation">
              <SidebarGroup className="p-0">
                <SidebarGroupContent>
                  <FluidMenu label="Workspace">
                    {(register) => (
                      <>
                        <FluidRow index={0} register={register}>
                          <SidebarMenuButton
                            type="button"
                            disabled={changing || projectsLoading || Boolean(projectsError)}
                            onClick={(event) => {
                              setOpenMobile(false)
                              onNewThread(event.currentTarget)
                            }}
                          >
                            <MessageSquarePlus aria-hidden="true" /><span>New thread</span>
                          </SidebarMenuButton>
                        </FluidRow>
                        {visibleNavigation.map(({ to, label, icon: Icon }, index) => (
                          <FluidRow key={to} index={index + 1} register={register}>
                            <SidebarMenuButton render={<NavLink to={to} />} isActive={pathname === to || pathname.startsWith(to + '/')}>
                              <Icon aria-hidden="true" /><span>{label}</span>
                            </SidebarMenuButton>
                          </FluidRow>
                        ))}
                      </>
                    )}
                  </FluidMenu>
                </SidebarGroupContent>
              </SidebarGroup>
            </nav>
          </SidebarHeader>

          <SidebarContent>
            <SidebarSeparator className="mx-3" />
            <ProjectsSection
              projects={projects} sessions={sessions} onCreateIn={onCreateInProject}
              loading={projectsLoading} error={projectsError} createButtonRef={createButton}
              rows={{ pathname, running, changing }}
              onProjectAction={(next, trigger) => {
                dialogTrigger.current = trigger ?? document.activeElement as HTMLElement | null
                setProjectAction(next)
              }}
            />
          </SidebarContent>

          <SidebarFooter>
            {error && <Alert variant="destructive"><AlertDescription>{error}</AlertDescription></Alert>}
            <SidebarSeparator className="mx-0" />
            <FooterAccountMenu
              principal={principal}
              authMode={authMode}
              theme={theme}
              onThemeChange={onThemeChange}
              onSettings={() => {
                setOpenMobile(false)
                onSettings()
              }}
              onSignOut={() => {
                setOpenMobile(false)
                onSignOut()
              }}
            />
          </SidebarFooter>
        </div>
      </Sidebar>
      <DeferredOverlay open={Boolean(activeProjectAction)}>
        <ProjectActionDialogs
          action={activeProjectAction}
          onClose={() => {
            setProjectAction(null)
            onCreateProjectOpenChange?.(false)
          }}
          finalFocus={() => {
            const trigger = dialogTrigger.current
            if (trigger?.isConnected && !trigger.closest('[inert]')) return trigger
            const fallback = createButton.current
            if (fallback?.isConnected && !fallback.closest('[inert]')) return fallback
            return document.getElementById('fleet-sidebar-trigger')
          }}
          onCreate={onCreateProject} onRename={onRenameProject} onArchive={onArchiveProject}
        />
      </DeferredOverlay>
    </>
  )
}
