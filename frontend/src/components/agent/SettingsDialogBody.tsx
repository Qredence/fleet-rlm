import { Tabs as TabsPrimitive } from '@base-ui/react/tabs'
import {
  Activity, Box, Cpu, Eye, EyeOff, KeyRound, Monitor, Moon, PlugZap, RefreshCw, RotateCcw, SlidersHorizontal, Sun,
} from 'lucide-react'
import { useCallback, useEffect, useId, useRef, useState } from 'react'
import { OwnModels, OwnSandbox, WebResearchKey } from '@/components/agent/AccountSettings'
import { ModelSelector } from '@/components/agent/ModelSelector'
import { ProvidersSection } from '@/components/agent/ProvidersSection'
import { SettingRow } from '@/components/agent/SettingRow'
import { Alert, AlertDescription } from '@/components/ui/alert'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { DialogClose } from '@/components/ui/dialog'
import { FieldGroup } from '@/components/ui/field'
import { Input } from '@/components/ui/input'
import { InputGroup, InputGroupAddon, InputGroupButton, InputGroupInput } from '@/components/ui/input-group'
import { Select, SelectContent, SelectGroup, SelectItem, SelectTrigger } from '@/components/ui/select'
import { Slider } from '@/components/ui/slider'
import { Separator } from '@/components/ui/separator'
import { Sidebar, SidebarGroup, SidebarGroupContent, SidebarGroupLabel, SidebarHeader, SidebarMenu, SidebarMenuButton, SidebarMenuItem } from '@/components/ui/sidebar'
import { Tabs, TabsContent } from '@/components/ui/tabs'
import type { Account } from '@/hooks/use-account'
import { useMediaQuery } from '@/hooks/use-media-query'
import type { ResolvedTheme, ThemePreference } from '@/hooks/use-theme'
import {
  ApiError,
  errorMessage,
  type AccountModels,
  type FleetApi,
  type LLMProviderView,
  type ModelCatalog,
  type Session,
  type SessionUpdate,
  type WorkspaceSettingsStatus,
  type WorkspaceSettingsView,
} from '@/lib/api'
import type { AuthMode, MeResponse } from '@/lib/auth'
import { addProviderRoleOptions, NEON_JEV_MODEL_RE } from '@/lib/provider-models'
import {
  buildSettingsPatch,
  hasDraftChanges,
  NUMERIC_FIELDS,
  parseNumericSetting,
  rebaseSettingsDraft,
  toDraft,
  type SettingsDraft,
} from '@/lib/settings-draft'

export type SettingsTab = 'general' | 'providers' | 'models' | 'limits' | 'sandbox'
type ModelRole = 'llm_model' | 'sub_llm_model' | 'decision_model'

const CUSTOM_ENVIRONMENT_MODEL = 'custom-environment-model:'
const SETTINGS_READ_TIMEOUT_MS = 15_000
// A write can outlive the dialog. A reopened dialog on the same API must read after it settles.
const pendingSettingsWrites = new WeakMap<FleetApi, Promise<void>>()

const settingsNavigation = [
  { value: 'general', label: 'General', description: 'Appearance, API access, and infrastructure status.', icon: Activity, adminOnly: false },
  { value: 'providers', label: 'Providers', description: 'Manage provider connections, credentials, and model discovery.', icon: PlugZap, adminOnly: true },
  { value: 'models', label: 'Models', description: 'Choose workspace defaults and the active session’s primary model.', icon: Cpu, adminOnly: false },
  { value: 'limits', label: 'RLM Limits', description: 'Set limits for recursive execution and conversation history.', icon: SlidersHorizontal, adminOnly: false },
  { value: 'sandbox', label: 'Sandbox & Tracing', description: 'Set the Python execution timeout and inspect Daytona and MLflow settings.', icon: Box, adminOnly: true },
] as const

const ownDescriptions: Partial<Record<SettingsTab, string>> = {
  providers: 'Add your model provider keys, and optional keys for extra tools.',
  models: 'Choose the models that your threads use.',
  sandbox: 'Connect the Daytona account that runs your threads’ Python code.',
}

const themeIcons = { system: Monitor, light: Sun, dark: Moon }

const modelRoleLabels: Record<ModelRole, string> = {
  llm_model: 'Primary LLM Model',
  sub_llm_model: 'Sub-LLM Model',
  decision_model: 'Decision Model (TypeSafe Jev)',
}

function SettingField({
  label,
  hint,
  overridden,
  ...inputProps
}: React.ComponentProps<typeof Input> & {
  label: string
  hint: string
  overridden?: boolean
}) {
  const id = useId()

  return (
    <SettingRow label={label} id={id} description={
      <>{hint}{overridden && <> <Badge variant="secondary">Overridden</Badge></>}</>
    }>
      <Input {...inputProps} id={id} aria-describedby={`${id}-description`} className="w-24" />
    </SettingRow>
  )
}

function StatusRow({ label, value, detail }: {
  label: string
  value: string
  detail?: string | null
}) {
  return (
    <div className="flex items-center justify-between gap-4 border-b border-border/60 py-4 last:border-b-0">
      <dt className="min-w-0">
        <span className="font-medium">{label}</span>
        {detail && <span className="block [overflow-wrap:anywhere] text-xs text-muted-foreground">{detail}</span>}
      </dt>
      <dd className="max-w-1/2 shrink-0 text-right [overflow-wrap:anywhere] text-muted-foreground">{value}</dd>
    </div>
  )
}

export interface SettingsDialogProps {
  open: boolean
  onOpenChange: (open: boolean) => void
  api: FleetApi
  principal: MeResponse
  authMode: AuthMode
  token: string
  onTokenChange: (token: string) => void
  theme: ThemePreference
  systemTheme: ResolvedTheme
  onThemeChange: (theme: ThemePreference) => void
  session?: Session
  onUpdateSession: (id: string, changes: SessionUpdate) => Promise<boolean>
  /** Missing for administrators and shared workspaces, which use the server's keys. */
  account?: Account
  initialTab?: SettingsTab
}

function llmCredentialDisplay(status: WorkspaceSettingsStatus): { value: string; detail?: string } {
  if (
    status.llm_credential_source === 'neon_ai_gateway'
    && status.neon_ai_gateway_configured !== false
  ) {
    return {
      value: 'Neon AI Gateway (branch env)',
      detail: status.neon_ai_gateway_host ?? 'NEON_AI_GATEWAY_BASE_URL',
    }
  }
  if (status.llm_credential_source === 'keyless_gateway') {
    return { value: 'Keyless gateway', detail: status.llm_base_url ?? undefined }
  }
  return { value: status.llm_api_key_configured ? 'Configured' : 'Missing' }
}

function buildRoleModelOptions(
  role: ModelRole,
  environmentDefault: string,
  savedModel: string,
  current: string,
  providers: LLMProviderView[],
  modelCatalog: ModelCatalog | null,
): Map<string, string> {
  const decision = role === 'decision_model'
  const options = new Map<string, string>()
  if (!decision || NEON_JEV_MODEL_RE.test(environmentDefault.trim())) {
    options.set(environmentDefault, `Environment default · ${environmentDefault}`)
  }
  if (decision && !options.has('typesafe:jev-latest')) {
    options.set('typesafe:jev-latest', 'TypeSafe · jev-latest')
  }
  if (!decision) {
    for (const item of modelCatalog?.models ?? []) {
      if (item.id.startsWith('provider/') || item.role === 'decision' || item.dialect === 'typesafe') {
        continue
      }
      if (!options.has(item.id)) {
        options.set(item.id, `${item.provider} · ${item.label}`)
      }
    }
  }
  for (const provider of providers) {
    addProviderRoleOptions(options, provider, decision)
  }
  if (savedModel && !options.has(savedModel)) {
    options.set(savedModel, `Current model · ${savedModel}`)
  }
  if (current.trim() && !options.has(current)) options.set(current, current)
  if (!decision) options.set(CUSTOM_ENVIRONMENT_MODEL, 'Enter environment model name…')
  return options
}

function buildReadOnlyModelOptions(current: string, catalog: ModelCatalog | null): Map<string, string> {
  const options = new Map<string, string>()
  for (const item of catalog?.models ?? []) {
    options.set(item.id, item.label || item.id)
  }
  if (current && !options.has(current)) {
    options.set(current, current)
  }
  return options
}

function UnclaimedProjectsBanner({ count }: { count: number }) {
  return (
    <Alert role="status">
      <AlertDescription>
        {count} unclaimed {count === 1 ? 'project belongs' : 'projects belong'} to{' '}
        <code className="font-mono">fleet:workspace</code>. Run{' '}
        <code className="font-mono">fleet-rlm auth transfer-projects</code> to assign ownership.
      </AlertDescription>
    </Alert>
  )
}

function BearerTokenRow({ label, rejected, token, tokenDraft, showToken, onDraftChange, onToggleShow, onApply }: {
  label: string
  rejected: boolean
  token: string
  tokenDraft: string
  showToken: boolean
  onDraftChange: (value: string) => void
  onToggleShow: () => void
  onApply: () => void
}) {
  const tokenId = useId()
  const tokenHintId = `${tokenId}-description`
  return (
    <SettingRow label={label} id={tokenId} description={rejected
      ? 'The server did not accept this token. Check it and apply it again.'
      : <>Stored in this browser tab’s <code>sessionStorage</code> only.</>
    }>
      <div className="flex max-w-full items-center gap-2">
        <InputGroup>
          <InputGroupInput
            id={tokenId}
            type={showToken ? 'text' : 'password'}
            autoComplete="off"
            placeholder="Optional bearer token"
            aria-describedby={tokenHintId}
            value={tokenDraft}
            onChange={(event) => onDraftChange(event.target.value)}
          />
          <InputGroupAddon><KeyRound aria-hidden="true" /></InputGroupAddon>
          <InputGroupAddon align="inline-end">
            <InputGroupButton
              size="icon-xs"
              aria-label={showToken ? 'Hide token' : 'Show token'}
              onClick={onToggleShow}
            >
              {showToken ? <EyeOff /> : <Eye />}
            </InputGroupButton>
          </InputGroupAddon>
        </InputGroup>
        <Button
          type="button"
          variant="outline"
          disabled={tokenDraft.trim() === token}
          onClick={onApply}
        >
          Apply
        </Button>
      </div>
    </SettingRow>
  )
}

function InfrastructureStatusSection({ status, loading, isMutating, readyStatus, readyError, onRefresh }: {
  status: WorkspaceSettingsStatus | null | undefined
  loading: boolean
  isMutating: boolean
  readyStatus: 'checking' | 'ready' | 'error'
  readyError: string
  onRefresh: () => void
}) {
  const badgeVariant = readyStatus === 'error' ? 'destructive' : readyStatus === 'ready' ? 'default' : 'secondary'
  const badgeLabel = readyStatus === 'ready' ? 'Ready (/readyz)' : readyStatus === 'checking' ? 'Checking…' : 'Unavailable'
  const llmDisplay = status ? llmCredentialDisplay(status) : null

  return (
    <>
      <Separator />
      <section className="grid gap-3">
        <div className="flex items-center justify-between gap-2">
          <div>
            <h3 className="text-sm font-medium">Infrastructure Status</h3>
            <p className="text-xs text-muted-foreground">
              Live readiness and read-only backend wiring from <code className="font-mono">/api/settings</code>.
            </p>
          </div>
          <div className="flex items-center gap-2">
            <Badge variant={badgeVariant}>{badgeLabel}</Badge>
            <Button
              type="button"
              size="icon-xs"
              variant="ghost"
              aria-label="Refresh status"
              disabled={loading || isMutating}
              onClick={onRefresh}
            >
              <RefreshCw className={loading ? 'animate-spin' : ''} />
            </Button>
          </div>
        </div>

        {readyError && (
          <Alert variant="destructive">
            <AlertDescription>Readiness check failed: {readyError}</AlertDescription>
          </Alert>
        )}

        {status && llmDisplay ? (
          <dl>
            <StatusRow label="Neon Postgres" value={status.database_configured ? 'Configured' : 'Not configured'} />
            <StatusRow
              label="Daytona Sandbox"
              value={status.daytona_configured ? 'Configured' : 'Not configured'}
              detail={status.daytona_region ?? 'Provider default region'}
            />
            <StatusRow label="LLM Credentials" value={llmDisplay.value} detail={llmDisplay.detail} />
            <StatusRow label="Bearer Auth" value={status.bearer_auth_enabled ? 'Enabled' : 'Disabled'} />
            <StatusRow
              label="MLflow Tracking URI"
              value={status.mlflow_tracking_uri ? 'Connected' : 'Not configured'}
              detail={status.mlflow_tracking_uri}
            />
            <StatusRow
              label="Registered Skills"
              value={`${status.skills_count} ${status.skills_count === 1 ? 'skill' : 'skills'}`}
            />
            <StatusRow
              label="Max Concurrent Turns / Worker (.env-managed)"
              value={`${status.max_concurrent_turns_per_worker} ${status.max_concurrent_turns_per_worker === 1 ? 'turn' : 'turns'}`}
              detail="Read-only · FLEET_MAX_CONCURRENT_TURNS_PER_WORKER"
            />
          </dl>
        ) : (
          <p className="text-xs text-muted-foreground">
            {loading ? 'Loading infrastructure status…' : 'Status unavailable.'}
          </p>
        )}
      </section>
    </>
  )
}

function LlmBaseUrlRow({ status }: { status: WorkspaceSettingsStatus }) {
  const usingNeonGatewayBase =
    status.llm_credential_source === 'neon_ai_gateway'
    && status.neon_ai_gateway_configured !== false
  return (
    <dl>
      <StatusRow
        label="LLM Base URL (.env-managed · read-only)"
        value={
          usingNeonGatewayBase
            ? (status.neon_ai_gateway_host ?? 'Provider default')
            : (status.llm_base_url ?? 'Provider default')
        }
        detail={
          usingNeonGatewayBase
            ? 'Configured via NEON_AI_GATEWAY_BASE_URL'
            : 'Configured via FLEET_LLM_BASE_URL in .env'
        }
      />
    </dl>
  )
}

function GlobalModelRow({
  role,
  isAdmin,
  isMutating,
  current,
  environmentDefault,
  savedModel,
  providers,
  modelCatalog,
  customModelRole,
  isWritePending,
  onCustomModelRole,
  onChange,
}: {
  role: ModelRole
  isAdmin: boolean
  isMutating: boolean
  current: string
  environmentDefault: string
  savedModel: string
  providers: LLMProviderView[]
  modelCatalog: ModelCatalog | null
  customModelRole: 'llm_model' | 'sub_llm_model' | null
  isWritePending: () => boolean
  onCustomModelRole: (role: 'llm_model' | 'sub_llm_model' | null) => void
  onChange: (value: string) => void
}) {
  const label = modelRoleLabels[role]
  const options = isAdmin
    ? buildRoleModelOptions(role, environmentDefault, savedModel, current, providers, modelCatalog)
    : buildReadOnlyModelOptions(current, modelCatalog)
  const enteringModel = isAdmin && customModelRole === role

  return (
    <SettingRow label={label} id={`workspace-${role}`}>
      <div className="grid w-56 max-w-full grid-cols-1 gap-2">
        <Select
          disabled={!isAdmin || isMutating}
          value={enteringModel ? CUSTOM_ENVIRONMENT_MODEL : current}
          onValueChange={value => {
            if (!isAdmin || isWritePending()) return
            if (role !== 'decision_model' && value === CUSTOM_ENVIRONMENT_MODEL) {
              onCustomModelRole(role)
              if (current.startsWith('provider/')) onChange(environmentDefault)
              return
            }
            if (enteringModel) onCustomModelRole(null)
            onChange(value)
          }}
        >
          <SelectTrigger id={`workspace-${role}`} aria-label={label} placeholder="Select a model" className="w-full" />
          <SelectContent>
            <SelectGroup>{[...options].map(([value, title], index) => (
              <SelectItem key={value} value={value} index={index}>{title}</SelectItem>
            ))}</SelectGroup>
          </SelectContent>
        </Select>
        {enteringModel && (
          <Input
            disabled={isMutating}
            aria-label={`${label} environment model name`}
            placeholder="e.g. openai/gpt-5-mini"
            value={current}
            onChange={event => onChange(event.target.value)}
          />
        )}
      </div>
    </SettingRow>
  )
}

function SessionModelRow({ api, session, model, disabled, saving, onChange }: {
  api: FleetApi
  session: Session
  model: string
  disabled: boolean
  saving: boolean
  onChange: (model: string | null) => void
}) {
  return (
    <SettingRow label="Active Session Model Override"
      description={`Overrides the primary LLM only for “${session.title}”.`}>
      <div className="flex flex-wrap items-center gap-2">
        <ModelSelector api={api} model={model || null} disabled={disabled} saving={saving} onChange={onChange} />
        {model.trim() && (
          <Button type="button" size="xs" variant="ghost" disabled={disabled} onClick={() => onChange(null)}>
            Clear override
          </Button>
        )}
      </div>
    </SettingRow>
  )
}

function ModelsTabContent({
  api,
  isAdmin,
  workspace,
  loading,
  isMutating,
  mutation,
  failure,
  providers,
  modelCatalog,
  subModelCatalog,
  customModelRole,
  session,
  sessionModelValue,
  isWritePending,
  onCustomModelRole,
  onUpdateField,
  onUpdateSessionModel,
}: {
  api: FleetApi
  isAdmin: boolean
  workspace: { view: WorkspaceSettingsView; draft: SettingsDraft } | null
  loading: boolean
  isMutating: boolean
  mutation: 'save' | 'reset' | null
  failure: string | null
  providers: LLMProviderView[]
  modelCatalog: ModelCatalog | null
  subModelCatalog: ModelCatalog | null
  customModelRole: 'llm_model' | 'sub_llm_model' | null
  session?: Session
  sessionModelValue: string
  isWritePending: () => boolean
  onCustomModelRole: (role: 'llm_model' | 'sub_llm_model' | null) => void
  onUpdateField: <K extends keyof SettingsDraft>(key: K, value: string) => void
  onUpdateSessionModel: (model: string | null) => void
}) {
  const status = workspace?.view.status
  return (
    <TabsContent value="models" className="grid grid-cols-1 gap-4">
      {isAdmin && failure && <Alert variant="destructive"><AlertDescription>{failure}</AlertDescription></Alert>}
      {workspace ? (
        <>
          <FieldGroup>
            <div>
              <h3 className="text-sm font-medium">Global Workspace Models</h3>
              <p className="text-xs text-muted-foreground">
                {isAdmin
                  ? 'Choose a provider and model for each role. Save changes to apply the defaults across the workspace.'
                  : 'Workspace defaults are managed by your administrator.'}
              </p>
            </div>
            <FieldGroup className="gap-0">
              {(['llm_model', 'sub_llm_model', 'decision_model'] as const).map(role => (
                <GlobalModelRow
                  key={role}
                  role={role}
                  isAdmin={isAdmin}
                  isMutating={isMutating}
                  current={workspace.draft[role]}
                  environmentDefault={workspace.view.defaults[role]}
                  savedModel={workspace.view.effective[role]}
                  providers={providers}
                  modelCatalog={role === 'sub_llm_model' && isAdmin ? subModelCatalog : modelCatalog}
                  customModelRole={customModelRole}
                  isWritePending={isWritePending}
                  onCustomModelRole={onCustomModelRole}
                  onChange={value => onUpdateField(role, value)}
                />
              ))}
            </FieldGroup>
            {status ? <LlmBaseUrlRow status={status} /> : null}
          </FieldGroup>

          {session && (
            <>
              <Separator />
              <SessionModelRow api={api} session={session} model={sessionModelValue}
                disabled={loading || isMutating} saving={mutation === 'save'} onChange={onUpdateSessionModel} />
            </>
          )}
        </>
      ) : (
        <p className="text-xs text-muted-foreground">
          {loading ? 'Loading model settings…' : 'Unable to load settings.'}
        </p>
      )}
    </TabsContent>
  )
}

function LimitsTabContent({ workspace, overrides, loading, isAdmin, isMutating, onUpdateField }: {
  workspace: { view: WorkspaceSettingsView; draft: SettingsDraft } | null
  overrides: Partial<WorkspaceSettingsView['effective']>
  loading: boolean
  isAdmin: boolean
  isMutating: boolean
  onUpdateField: <K extends keyof SettingsDraft>(key: K, value: string) => void
}) {
  const disabled = isMutating || !isAdmin
  return (
    <TabsContent value="limits" className="grid gap-4">
      {workspace ? (
        <FieldGroup className="gap-0">
          {NUMERIC_FIELDS.slice(0, 6).map(field => {
            const { key, label, min, max } = field
            const exactEntry = key === 'rlm_max_output_chars' || key === 'history_max_chars'
            const parsed = parseNumericSetting(workspace.draft[key], field)
            return (
              <SettingRow key={key} label={label} description={
                <>Default: {workspace.view.defaults[key]} · Range: {min}–{max}
                  {key in overrides && <> <Badge variant="secondary">Overridden</Badge></>}
                </>
              }>
                <div className="flex max-w-full items-center gap-3">
                  <Slider
                    disabled={disabled}
                    variant={key === 'rlm_max_depth' ? 'pips' : 'scrubber'}
                    aria-label={label}
                    className="w-48 min-w-0"
                    value={parsed ?? workspace.view.defaults[key]}
                    min={min}
                    max={max}
                    step={1}
                    onChange={value => onUpdateField(key, String(value))}
                  />
                  {exactEntry && (
                    <Input
                      disabled={disabled}
                      type="number"
                      aria-label={`${label} exact value`}
                      aria-invalid={parsed === undefined}
                      className="w-24"
                      min={min}
                      max={max}
                      step={1}
                      required
                      value={workspace.draft[key]}
                      onChange={event => onUpdateField(key, event.target.value)}
                    />
                  )}
                </div>
              </SettingRow>
            )
          })}
        </FieldGroup>
      ) : (
        <p className="text-xs text-muted-foreground">
          {loading ? 'Loading RLM limits…' : 'Unable to load settings.'}
        </p>
      )}
    </TabsContent>
  )
}

function SandboxTabContent({ workspace, overrides, loading, isMutating, onUpdateField }: {
  workspace: { view: WorkspaceSettingsView; draft: SettingsDraft } | null
  overrides: Partial<WorkspaceSettingsView['effective']>
  loading: boolean
  isMutating: boolean
  onUpdateField: <K extends keyof SettingsDraft>(key: K, value: string) => void
}) {
  const status = workspace?.view.status
  return (
    <TabsContent value="sandbox" className="grid gap-4">
      {workspace ? (
        <>
          <div>
            <p className="text-xs text-muted-foreground">
              Sandbox, storage, and tracing infrastructure are managed
              via <code className="font-mono">.env</code>.
            </p>
          </div>
          <FieldGroup className="gap-3.5">
            <FieldGroup className="gap-0">
              {NUMERIC_FIELDS.slice(6).map(({ key, label, min, max }) => (
                <SettingField
                  disabled={isMutating}
                  key={key}
                  label={label}
                  hint={`Default: ${workspace.view.defaults[key]} · Range: ${min}–${max}`}
                  overridden={key in overrides}
                  type="number"
                  min={min}
                  max={max}
                  step={1}
                  value={workspace.draft[key]}
                  onChange={(event) => onUpdateField(key, event.target.value)}
                />
              ))}
            </FieldGroup>
            {status ? (
              <dl>
                <StatusRow
                  label="Daytona Image"
                  value={status.daytona_image}
                  detail={`${status.daytona_region ?? 'Default region'} · ${status.daytona_idle_timeout_minutes} min idle · ${status.daytona_max_lifetime_minutes} min lifetime`}
                />
                <StatusRow label="Neon Object Storage" value={status.storage_bucket} />
                <StatusRow
                  label="MLflow Experiment (.env-managed · read-only)"
                  value={status.mlflow_experiment}
                  detail="Configured via FLEET_MLFLOW_EXPERIMENT in .env"
                />
              </dl>
            ) : null}
          </FieldGroup>
        </>
      ) : (
        <p className="text-xs text-muted-foreground">
          {loading ? 'Loading sandbox settings…' : 'Unable to load settings.'}
        </p>
      )}
    </TabsContent>
  )
}

function AccountStatus({ account }: { account: Account }) {
  if (!account.error) return <p className="text-xs text-muted-foreground">Loading your keys…</p>
  return (
    <Alert variant="destructive">
      <AlertDescription>Unable to load your keys. {account.error}</AlertDescription>
      <Button type="button" size="sm" variant="outline" onClick={account.refresh}>Retry</Button>
    </Alert>
  )
}

export function SettingsDialogBody({
  api,
  principal,
  authMode,
  token,
  onTokenChange,
  theme,
  onThemeChange,
  session,
  onUpdateSession,
  account,
  initialTab = 'general',
}: Omit<SettingsDialogProps, 'open' | 'onOpenChange'>) {
  const isAdmin = principal.is_admin
  const ownKeys = account !== undefined
  const managesProviders = isAdmin || ownKeys
  const visibleNavigation = settingsNavigation
    .filter(section => !section.adminOnly || managesProviders)
    .map(section => section.value === 'sandbox' && ownKeys ? { ...section, label: 'Sandbox' } : section)
  const verticalTabs = useMediaQuery('(min-width: 40rem)')
  const [tab, setTab] = useState<SettingsTab>(initialTab)
  const [result, setResult] = useState<Awaited<ReturnType<FleetApi['listProviders']>> | null>(null)
  const [modelCatalog, setModelCatalog] = useState<ModelCatalog | null>(null)
  const [subModelCatalog, setSubModelCatalog] = useState<ModelCatalog | null>(null)
  const [failure, setFailure] = useState<string | null>(null)
  const [version, refresh] = useState(0)

  const activeTab: SettingsTab = visibleNavigation.some(section => section.value === tab) ? tab : 'general'

  useEffect(() => {
    if (!managesProviders || (activeTab !== 'models' && activeTab !== 'providers')) return
    const request = new AbortController()
    void api.listProviders(request.signal).then(data => {
      if (!request.signal.aborted) { setResult(data); setFailure(null) }
    }).catch(reason => { if (!request.signal.aborted) setFailure(errorMessage(reason)) })
    return () => request.abort()
  }, [api, managesProviders, version, activeTab])

  const refreshAccount = account?.refresh
  useEffect(() => { refreshAccount?.() }, [refreshAccount])

  const [workspace, setWorkspace] = useState<{ view: WorkspaceSettingsView; draft: SettingsDraft } | null>(null)
  const catalogLlmModel = workspace?.view.effective.llm_model
  const catalogSubLlmModel = workspace?.view.effective.sub_llm_model

  useEffect(() => {
    if (ownKeys || activeTab !== 'models') return
    const request = new AbortController()
    const loadCatalog = async (role?: 'sub_llm_model') => {
      try {
        const catalog = await api.listModels(request.signal, role)
        if (!request.signal.aborted) {
          if (role) setSubModelCatalog(catalog)
          else setModelCatalog(catalog)
        }
      } catch {
        // Fall back to registered providers and raw model IDs when the catalog cannot load.
      }
    }
    void loadCatalog()
    if (isAdmin) void loadCatalog('sub_llm_model')
    return () => request.abort()
  }, [api, isAdmin, ownKeys, version, activeTab, catalogLlmModel, catalogSubLlmModel])
  const [customModelRole, setCustomModelRole] = useState<'llm_model' | 'sub_llm_model' | null>(null)
  const [ownModelDraft, setOwnModelDraft] = useState<Partial<AccountModels>>({})
  const [sessionModelDraft, setSessionModelDraft] = useState<string | null>(null)
  const [tokenDraft, setTokenDraft] = useState(token)
  const [showToken, setShowToken] = useState(false)
  const [readyStatus, setReadyStatus] = useState<'checking' | 'ready' | 'error'>('checking')
  const [readyError, setReadyError] = useState('')
  const [loading, setLoading] = useState(true)
  const [mutation, setMutation] = useState<'save' | 'reset' | null>(null)
  const [error, setError] = useState('')
  const [needsSettingsReset, setNeedsSettingsReset] = useState(false)
  const [notice, setNotice] = useState('')
  const settingsRequestRef = useRef<AbortController | null>(null)
  // Serialize reads and writes so a refresh cannot replace a saved snapshot.
  const settingsReadPending = useRef(true)
  const settingsWriteRef = useRef<Promise<void> | null>(null)
  const sessionModelValue = sessionModelDraft ?? (session?.model_override ?? '')
  const isMutating = mutation !== null

  const loadSettings = useCallback(() => {
    settingsReadPending.current = true
    settingsRequestRef.current?.abort()
    const request = new AbortController()
    settingsRequestRef.current = request
    const { signal } = request
    const readSettings = async () => {
      signal.throwIfAborted()
      setLoading(true)
      setError('')
      if (isAdmin) {
        setReadyStatus('checking')
        setReadyError('')
      }
      await Promise.all([settingsWriteRef.current, pendingSettingsWrites.get(api)])
      signal.throwIfAborted()
      const deadline = AbortSignal.timeout(SETTINGS_READ_TIMEOUT_MS)
      try {
        return await api.getSettings(AbortSignal.any([signal, deadline]))
      } catch (failure) {
        if (deadline.aborted) throw new Error('Loading workspace settings timed out. Try refreshing Settings.')
        throw failure
      }
    }
    void Promise.resolve().then(readSettings)
      .then((view) => {
        if (signal.aborted) return
        setError('')
        setNeedsSettingsReset(false)
        setWorkspace(current => ({
          view,
          draft: current
            ? rebaseSettingsDraft(current.view.effective, current.draft, view.effective)
            : toDraft(view.effective),
        }))
      })
      .catch((failure) => {
        if (signal.aborted) return
        setError(errorMessage(failure))
        if (failure instanceof ApiError && failure.status === 409) {
          setNeedsSettingsReset(true)
          setWorkspace(null)
        }
      })
      .finally(() => {
        if (!signal.aborted) {
          settingsReadPending.current = false
          setLoading(false)
        }
      })

    if (isAdmin) {
      void api.readiness(signal)
        .then(() => {
          if (!signal.aborted) {
            setReadyStatus('ready')
            setReadyError('')
          }
        })
        .catch((failure) => {
          if (!signal.aborted) {
            setReadyStatus('error')
            setReadyError(errorMessage(failure))
          }
        })
    }
  }, [api, isAdmin])

  function refreshSettings() {
    if (settingsReadPending.current || settingsWriteRef.current) return
    loadSettings()
  }

  useEffect(() => {
    loadSettings()
    return () => settingsRequestRef.current?.abort()
  }, [loadSettings])

  function isWritePending() {
    return settingsWriteRef.current !== null
  }

  function updateField<K extends keyof SettingsDraft>(key: K, value: string) {
    if (!isAdmin || isWritePending()) return
    setNotice('')
    setError('')
    setWorkspace(current => current && { ...current, draft: { ...current.draft, [key]: value } })
  }

  function updateOwnModels(changes: Partial<AccountModels>) {
    if (isWritePending()) return
    setNotice('')
    setError('')
    setOwnModelDraft(current => ({ ...current, ...changes }))
  }

  function updateSessionModel(model: string | null) {
    if (isWritePending()) return
    setNotice('')
    setSessionModelDraft(model ?? '')
  }

  const sessionOverrideChanged = Boolean(
    session && (sessionModelValue.trim() || null) !== (session.model_override ?? null),
  )

  const hasSettingsChanges = Boolean(
    isAdmin && workspace && hasDraftChanges(workspace.view.effective, workspace.draft),
  )

  const ownModels = account?.view && { ...account.view.models, ...ownModelDraft }
  const ownModelsChanged = Object.entries(ownModelDraft)
    .some(([role, model]) => model !== account?.view?.models[role as keyof AccountModels])

  const hasChanges = hasSettingsChanges || ownModelsChanged || sessionOverrideChanged
  const overrides = workspace?.view.overrides ?? {}
  const canResetSettings = needsSettingsReset || Object.keys(overrides).length > 0

  function applySavedSettings(view: WorkspaceSettingsView) {
    setNeedsSettingsReset(false)
    setWorkspace({ view, draft: toDraft(view.effective) })
    setCustomModelRole(null)
  }

  async function runSettingsWrite(kind: 'save' | 'reset', write: () => Promise<void>) {
    setMutation(kind)
    const pending = write().catch((failure) => setError(errorMessage(failure)))
    settingsWriteRef.current = pending
    pendingSettingsWrites.set(api, pending)
    try {
      await pending
    } finally {
      pendingSettingsWrites.delete(api)
      settingsWriteRef.current = null
      setMutation(null)
    }
  }

  async function saveSessionOverride(): Promise<boolean> {
    if (!session || !sessionOverrideChanged) return true
    const nextOverride = sessionModelValue.trim() || null
    const ok = await onUpdateSession(session.id, { model_override: nextOverride })
    if (!ok) {
      setError('Failed to update session model override.')
      return false
    }
    setSessionModelDraft(null)
    return true
  }

  async function handleSave(event: React.FormEvent) {
    event.preventDefault()
    if (settingsReadPending.current || isWritePending() || !hasChanges) return
    setError('')
    setNotice('')

    if (!isAdmin) {
      await runSettingsWrite('save', async () => {
        if (account && ownModelsChanged) {
          account.update(await api.chooseModels(ownModelDraft))
          setOwnModelDraft({})
        }
        if (await saveSessionOverride()) setNotice('Settings saved.')
      })
      return
    }

    const { patch, validationError } =
      workspace ? buildSettingsPatch(workspace.view.effective, workspace.draft) : { patch: {} }
    if (validationError) {
      setError(validationError)
      return
    }

    await runSettingsWrite('save', async () => {
      if (Object.keys(patch).length > 0) {
        applySavedSettings(await api.updateSettings(patch))
      }
      if (await saveSessionOverride()) setNotice('Settings saved.')
    })
  }

  async function handleResetDefaults() {
    if (!isAdmin || settingsReadPending.current || isWritePending() || !canResetSettings) return
    setError('')
    setNotice('')
    await runSettingsWrite('reset', async () => {
      applySavedSettings(await api.resetSettings())
      setNotice('Reset workspace settings to .env defaults.')
    })
  }

  // A local server asks for a token only when its operator set a separate administrator token.
  const showTokenField = authMode === 'bearer'
    || (authMode === 'local' && (!isAdmin || principal.auth_kind === 'provider_admin'))
  const rawSection = visibleNavigation.find(section => section.value === activeTab) ?? visibleNavigation[0]
  const ownDescription = ownKeys ? ownDescriptions[rawSection.value] : undefined
  const currentSection = ownDescription
    ? { ...rawSection, description: ownDescription }
    : !isAdmin && rawSection.value === 'general'
    ? { ...rawSection, description: showTokenField ? 'Appearance and API access.' : 'Appearance preferences.' }
    : !isAdmin && rawSection.value === 'limits'
      ? { ...rawSection, description: 'Workspace limits managed by your administrator.' }
      : rawSection
  const status = workspace?.view.status
  const unclaimedCount = isAdmin && authMode === 'neon_auth' ? (status?.unclaimed_workspace_projects ?? 0) : 0

  return (
    <form onSubmit={(event) => void handleSave(event)} className="flex min-h-0 flex-1 flex-col">
      <Tabs
        value={activeTab}
        onValueChange={(value) => setTab(value as SettingsTab)}
        orientation={verticalTabs ? 'vertical' : 'horizontal'}
        className="min-h-0 flex-1 gap-0"
      >
        <Sidebar collapsible="none" className="hidden shrink-0 border-r border-border/60 bg-[rgb(var(--overlay)/0.03)] text-foreground sm:flex sm:w-52">
          <SidebarHeader className="px-4 pt-5 pb-2">Settings</SidebarHeader>
          <SidebarGroup>
            <SidebarGroupLabel>Workspace</SidebarGroupLabel>
            <SidebarGroupContent>
              <TabsPrimitive.List
                aria-label="Settings sections"
                render={<SidebarMenu className="gap-1" />}
              >
                {visibleNavigation.map(({ value, label, icon: Icon }) => (
                  <SidebarMenuItem key={value} role="presentation" className="shrink-0">
                    <TabsPrimitive.Tab
                      value={value}
                      render={<SidebarMenuButton type="button" isActive={activeTab === value} />}
                    >
                      <Icon aria-hidden="true" />
                      <span>{label}</span>
                    </TabsPrimitive.Tab>
                  </SidebarMenuItem>
                ))}
              </TabsPrimitive.List>
            </SidebarGroupContent>
          </SidebarGroup>
        </Sidebar>

        <div className="flex min-h-0 min-w-0 flex-1 flex-col">
          <header className="shrink-0 px-5 pt-5 pb-3 sm:px-6">
            <div className="mb-3 grid gap-2 pr-8 sm:hidden">
              <p>Settings</p>
              <Select value={activeTab} onValueChange={value => setTab(value as SettingsTab)}>
                <SelectTrigger aria-label="Settings section" icon={currentSection.icon} />
                <SelectContent><SelectGroup>
                  {visibleNavigation.map(({ value, label, icon }, index) => (
                    <SelectItem key={value} value={value} index={index} icon={icon}>{label}</SelectItem>
                  ))}
                </SelectGroup></SelectContent>
              </Select>
            </div>
            <h2 className="pr-8 font-medium">{currentSection.label}</h2>
            <p className="mt-1 text-xs text-muted-foreground">{currentSection.description}</p>
          </header>

          <div key={activeTab} className="@container min-h-0 min-w-0 flex-1 overflow-y-auto px-5 pt-1 pb-5 sm:px-6">
            <TabsContent value="general" className="grid gap-5">
              {unclaimedCount > 0 && <UnclaimedProjectsBanner count={unclaimedCount} />}
              <FieldGroup className="gap-0">
                <SettingRow label="Theme" id="settings-theme" description="Follow your system preference or choose a theme.">
                  <Select value={theme} onValueChange={value => onThemeChange(value as ThemePreference)}>
                    <SelectTrigger id="settings-theme" aria-describedby="settings-theme-description" icon={themeIcons[theme]} placeholder="Theme" />
                    <SelectContent><SelectGroup>
                      <SelectItem index={0} value="system" icon={Monitor}>System</SelectItem>
                      <SelectItem index={1} value="light" icon={Sun}>Light</SelectItem>
                      <SelectItem index={2} value="dark" icon={Moon}>Dark</SelectItem>
                    </SelectGroup></SelectContent>
                  </Select>
                </SettingRow>

                {showTokenField && (
                  <BearerTokenRow
                    label={authMode === 'local' ? 'Administrator Token' : 'API Bearer Token'}
                    rejected={authMode === 'local' && !isAdmin && token !== ''}
                    token={token}
                    tokenDraft={tokenDraft}
                    showToken={showToken}
                    onDraftChange={setTokenDraft}
                    onToggleShow={() => setShowToken((current) => !current)}
                    onApply={() => {
                      const cleaned = tokenDraft.trim()
                      setTokenDraft(cleaned)
                      onTokenChange(cleaned)
                      setNotice('Token updated for this tab.')
                    }}
                  />
                )}
              </FieldGroup>

              {isAdmin && (
                <InfrastructureStatusSection
                  status={status}
                  loading={loading}
                  isMutating={isMutating}
                  readyStatus={readyStatus}
                  readyError={readyError}
                  onRefresh={refreshSettings}
                />
              )}
            </TabsContent>

            {managesProviders && (
              <TabsContent value="providers" className="grid gap-5">
                <ProvidersSection
                  personal={ownKeys}
                  dialects={result?.dialects ?? []}
                  api={api} providers={result?.providers ?? null}
                  encryptionConfigured={result?.encryption_configured ?? false}
                  allowPrivateEndpoints={result?.allow_private_endpoints ?? false}
                  neonAiGatewayConfigured={result?.neon_ai_gateway_configured ?? false}
                  neonAiGatewayHost={result?.neon_ai_gateway_host ?? null}
                  loading={!result && !failure} loadError={failure}
                  onRetry={() => refresh(value => value + 1)}
                  onChanged={() => { refresh(value => value + 1); account?.refresh() }}
                  onOpenModels={() => setTab('models')}
                />
                {account?.view && <><Separator /><WebResearchKey api={api} account={account} view={account.view} /></>}
              </TabsContent>
            )}

            {account ? (
              <TabsContent value="models" className="grid grid-cols-1 gap-4">
                {failure && <Alert variant="destructive"><AlertDescription>{failure}</AlertDescription></Alert>}
                {ownModels ? (
                  <OwnModels
                    models={ownModels} providers={result?.providers ?? null} disabled={isMutating}
                    onChange={updateOwnModels}
                    onOpenProviders={() => setTab('providers')}
                  />
                ) : <AccountStatus account={account} />}
                {session && (
                  <>
                    <Separator />
                    <SessionModelRow api={api} session={session} model={sessionModelValue}
                      disabled={loading || isMutating} saving={mutation === 'save'} onChange={updateSessionModel} />
                  </>
                )}
              </TabsContent>
            ) : (
              <ModelsTabContent
                api={api}
                isAdmin={isAdmin}
                workspace={workspace}
                loading={loading}
                isMutating={isMutating}
                mutation={mutation}
                failure={failure}
                providers={result?.providers ?? []}
                modelCatalog={modelCatalog}
                subModelCatalog={subModelCatalog}
                customModelRole={customModelRole}
                session={session}
                sessionModelValue={sessionModelValue}
                isWritePending={isWritePending}
                onCustomModelRole={setCustomModelRole}
                onUpdateField={updateField}
                onUpdateSessionModel={updateSessionModel}
              />
            )}

            <LimitsTabContent
              workspace={workspace}
              overrides={overrides}
              loading={loading}
              isAdmin={isAdmin}
              isMutating={isMutating}
              onUpdateField={updateField}
            />

            {account && (
              <TabsContent value="sandbox">
                {account.view
                  ? <OwnSandbox api={api} account={account} view={account.view} />
                  : <AccountStatus account={account} />}
              </TabsContent>
            )}
            {isAdmin && (
              <SandboxTabContent
                workspace={workspace}
                overrides={overrides}
                loading={loading}
                isMutating={isMutating}
                onUpdateField={updateField}
              />
            )}
          </div>

          <div data-slot="settings-footer" className="flex shrink-0 flex-wrap items-center justify-between gap-2 border-t px-5 py-3 sm:px-6">
            <div className="flex min-w-0 items-center gap-2">
              {isAdmin && (
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  disabled={loading || isMutating || !canResetSettings}
                  onClick={() => void handleResetDefaults()}
                >
                  <RotateCcw data-icon="inline-start" />
                  {mutation === 'reset' ? 'Resetting…' : 'Reset defaults'}
                </Button>
              )}
              {error && (
                <Alert variant="destructive"><AlertDescription>{error}</AlertDescription></Alert>
              )}
              {!error && notice && (
                <p role="status" className="truncate text-xs text-muted-foreground">
                  {notice}
                </p>
              )}
            </div>
            <div className="flex items-center gap-2">
              <DialogClose render={<Button type="button" variant="ghost" size="sm" />}>
                Close
              </DialogClose>
              <Button
                type="submit"
                size="sm"
                disabled={loading || isMutating || !hasChanges}
              >
                {mutation === 'save' ? 'Saving…' : 'Save changes'}
              </Button>
            </div>
          </div>
        </div>
      </Tabs>
    </form>
  )
}
