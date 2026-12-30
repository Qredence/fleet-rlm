import type { AuthFetch, MeResponse } from './auth'
import type { FleetMessage, WorkspaceFileEntry } from './messages'

export type ReasoningEffort = 'none' | 'minimal' | 'low' | 'medium' | 'high' | 'xhigh' | 'max'
export type ReasoningOverride = { model: string; effort: ReasoningEffort }

export interface Session {
  id: string
  project_id: string
  title: string
  model_override: string | null
  reasoning_override?: ReasoningOverride | null
  daytona_sandbox_id: string | null
  deleting: boolean
  created_at: string
  updated_at: string
  /** The latest turn's status, or null before the first turn. */
  last_run_status?: 'running' | 'completed' | 'failed' | 'cancelled' | null
}

export interface SessionUpdate {
  title?: string
  model_override?: string | null
  reasoning_override?: ReasoningOverride | null
}

export interface WorkspaceFile extends WorkspaceFileEntry {
  sha256: string
  id: string
  session_id: string
  /** The run that produced an artifact. */
  origin_run_id?: string | null
  created_at: string
}

export interface Project extends ProjectPolicy {
  id: string
  name: string
  revision: number
  archived_at: string | null
  created_at: string
  policy_version: number
}

/** Reviewed guidance for every turn in a project. A null allowlist allows every Skill, including later installs. */
export interface ProjectPolicy {
  instructions: string
  skill_allowlist: string[] | null
  default_pins: string[]
}

export type ProjectFolder = 'sources' | 'results' | 'notes'
export type Freshness = 'source' | 'current' | 'stale' | 'unknown'

export interface ProjectFile {
  id: string
  project_id: string
  path: string
  revision: number
  sha256: string
  size_bytes: number
  source_kind: 'input' | 'artifact' | 'answer' | 'edit'
  source_session_id: string | null
  source_file_id: string | null
  source_run_id: string | null
  dependency_ids: string[] | null
  created_at: string
  freshness: Freshness | null
}

export interface ProjectFilePage {
  revision: number
  files: ProjectFile[]
}

export type ProjectSaveSource =
  | { kind: 'file'; session_id: string; file_id: string; sha256: string }
  | { kind: 'answer'; session_id: string; run_id: string; sha256: string }

export interface ProjectSave {
  path: string
  expected_file_id: string | null
  source: ProjectSaveSource
}

export type MemoryScope = 'session' | 'project' | 'global'
export type MemoryKind = 'fact' | 'procedure'

export interface MemoryFilters {
  project_id?: string
  session_id?: string
  memory_id?: string
  approved?: boolean
  kind?: MemoryKind
  scope?: MemoryScope
  q?: string
  before_id?: string
  limit?: number
}

export interface Memory {
  id: string
  kind: MemoryKind
  /** Which threads can recall it. */
  scope: MemoryScope
  suggested_scope: MemoryScope | null
  /** The thread it came from, until that thread is deleted. */
  origin_session_id: string | null
  /** Its project, or the project of the thread it came from. */
  project_id: string | null
  skill_name: string | null
  content: string
  approved: boolean
  created_at: string
}

export type MemoryEdit = (
  | { content: string; approved?: boolean }
  | { approved: boolean }
  | { approved: true; scope: MemoryScope }
) & {
  expected_content?: string
  expected_scope?: MemoryScope
}

export interface Skill {
  name: string
  description: string
}

export interface SkillDetail extends Skill {
  body: string
}

export interface CatalogModel {
  id: string
  label: string
}

export interface ChatModel extends CatalogModel {
  efforts: ReasoningEffort[]
  effort: ReasoningEffort | null
}

export type LLMProviderModelRole = 'chat' | 'decision'

export interface ProviderCatalogModel extends CatalogModel {
  provider: string
  dialect: LLMProviderDialect | null
  role?: LLMProviderModelRole
}

/** Configured environment models and available registered provider models. */
export interface ModelCatalog {
  workspace_default: string
  models: ProviderCatalogModel[]
}

export interface WorkspaceSettingsFields {
  llm_model: string
  sub_llm_model: string
  decision_model: string
  rlm_max_iters: number
  rlm_max_llm_calls: number
  rlm_max_depth: number
  rlm_max_output_chars: number
  history_max_turns: number
  history_max_chars: number
  daytona_exec_timeout_seconds: number
}

export interface WorkspaceSettingsStatus {
  database_configured: boolean
  daytona_configured: boolean
  daytona_image: string
  daytona_region: string | null
  daytona_idle_timeout_minutes: number
  daytona_max_lifetime_minutes: number
  storage_bucket: string
  llm_api_key_configured: boolean
  llm_base_url: string | null
  llm_credential_source?: 'workspace_env' | 'neon_ai_gateway' | 'keyless_gateway'
  neon_ai_gateway_configured?: boolean
  neon_ai_gateway_host?: string | null
  bearer_auth_enabled: boolean
  unclaimed_workspace_projects?: number
  max_concurrent_turns_per_worker: number
  mlflow_tracking_uri: string | null
  mlflow_experiment: string
  skills_count: number
}

export interface WorkspaceSettingsView {
  effective: WorkspaceSettingsFields
  defaults: WorkspaceSettingsFields
  overrides: Partial<WorkspaceSettingsFields>
  status: WorkspaceSettingsStatus | null
}

export type Program = 'agent' | 'skills' | 'memory'

/** One evaluation or optimization. `scores` holds the average percent on the held-out cases. */
export interface OptimizationRun {
  id: string
  program: Program
  kind: 'evaluate' | 'optimize'
  dataset: string
  /** `version` is the run whose version this one started from, or null for Fleet's default. */
  settings: { model: string; version: string | null; budget?: string }
  status: 'running' | 'completed' | 'failed' | 'cancelled'
  progress: { stage?: string; total?: number | null; cases?: number }
  scores: { cases?: number; before?: number; after?: number }
  /** Chats use the version this run produced. */
  active: boolean
  error: string | null
  created_at: string
  finished_at: string | null
}

/** A score as the pages show it, such as 85.3. */
export const percent = (score: number | undefined) => score === undefined ? '—' : String(Math.round(score * 10) / 10)

export interface OptimizationCase {
  id: string
  task: string
  before: number
  after?: number
  feedback: string
}

export interface OptimizationReport extends OptimizationRun {
  cases: OptimizationCase[]
  changes: { name: string; before: string | number | null; after: string | number }[]
  mlflow_url: string | null
}

export interface OptimizationDataset {
  id: string
  program: Program
  name: string
}

export interface OptimizationOverview {
  /** The model chats run each program on. */
  models: Record<Program, string>
  /** Versions in use that chats do not apply. */
  ignored: Program[]
  ignored_reasons?: Partial<Record<Program, 'model_mismatch' | 'invalid_calibration' | 'model_unavailable'>>
  datasets: OptimizationDataset[]
  runs: OptimizationRun[]
}

export interface OptimizationStart {
  program: Program
  kind: OptimizationRun['kind']
  budget: string
  dataset_id: string | null
  model: string | null
}

export type LLMProviderDialect =
  | 'openai'
  | 'openai_compatible'
  | 'anthropic'
  | 'gemini'
  | 'openrouter'
  | 'xai'
  | 'groq'
  | 'deepseek'
  | 'ollama'
  | 'vllm'
  | 'typesafe'
  | 'neon_ai_gateway'

export type LLMProviderCredentialSource = 'explicit' | 'branch_env'
export type LLMProviderApiMode = 'auto' | 'chat' | 'responses'

export interface LLMProviderModelItem {
  id: string
  label?: string
  owned_by?: string
  endpoints?: string[]
  role?: LLMProviderModelRole
  expiration_date?: string | null
}

export interface LLMProviderView {
  id: string
  name: string
  dialect: LLMProviderDialect
  credential_source?: LLMProviderCredentialSource
  api_mode: LLMProviderApiMode
  base_url: string | null
  has_api_key: boolean
  api_key_hint: string | null
  default_model: string | null
  cached_models: LLMProviderModelItem[]
  last_tested_at: string | null
  created_at: string
  updated_at: string
}

export interface ProviderDialectView {
  dialect: LLMProviderDialect
  label: string
  default_api_mode: LLMProviderApiMode
  default_base_url: string | null
  requires_api_key: boolean
  requires_base_url: boolean
  supports_api_mode: boolean
}

export function providerFormMode(
  preset: Pick<ProviderDialectView, 'dialect' | 'default_api_mode'>,
  saved: Pick<LLMProviderView, 'dialect' | 'api_mode'> | null,
  selected?: LLMProviderApiMode,
) {
  const sameDialect = saved?.dialect === preset.dialect
  return {
    display: selected ?? (sameDialect ? saved.api_mode : preset.default_api_mode),
    update: selected ?? (saved && !sameDialect ? preset.default_api_mode : undefined),
  }
}

/** The keys and models of a user who brings their own. Keys are never returned, only their hints. */
export interface AccountView {
  /** False for administrators and shared workspaces, which use the server's keys. */
  uses_own_keys: boolean
  can_store_keys: boolean
  models: AccountModels
  tavily_key_hint: string | null
  daytona_key_hint: string | null
  sandbox_image: { status: 'outdated' | 'building' | 'ready' | 'failed'; error: string | null } | null
  /** What to add before Fleet can answer, in the order to do it. */
  missing: ('provider' | 'primary_model' | 'daytona_key' | 'sandbox_image')[]
}

export type AccountModels = Record<'llm_model' | 'sub_llm_model' | 'decision_model', string | null>

export interface LLMProviderListResponse {
  dialects: ProviderDialectView[]
  providers: LLMProviderView[]
  encryption_configured: boolean
  allow_private_endpoints: boolean
  neon_ai_gateway_configured?: boolean
  neon_ai_gateway_host?: string | null
}

export interface LLMProviderCreateRequest {
  name: string
  dialect: LLMProviderDialect
  credential_source?: LLMProviderCredentialSource
  api_mode?: LLMProviderApiMode
  base_url?: string | null
  api_key?: string | null
  default_model?: string | null
}

export interface LLMProviderUpdateRequest {
  name?: string
  dialect?: LLMProviderDialect
  credential_source?: LLMProviderCredentialSource
  api_mode?: LLMProviderApiMode
  base_url?: string | null
  api_key?: string | null
  default_model?: string | null
}

export interface LLMProviderProbeRequest {
  provider_id?: string | null
  dialect: LLMProviderDialect
  credential_source?: LLMProviderCredentialSource
  api_mode?: LLMProviderApiMode
  base_url?: string | null
  api_key?: string | null
}

export interface LLMProviderProbeResponse {
  ok: boolean
  models: LLMProviderModelItem[]
  count: number
  error?: string | null
  unavailable_reason?: string | null
  recovery_url?: string | null
}

export interface LLMProviderRefreshModelsResponse {
  provider: LLMProviderView
  models: LLMProviderModelItem[]
  count: number
}

export class ApiError extends Error {
  readonly status: number

  constructor(status: number, message: string) {
    super(message)
    this.name = 'ApiError'
    this.status = status
  }
}

export function bearerHeaders(token?: string) {
  return token ? { Authorization: `Bearer ${token}` } : undefined
}

export const sessionsPath = '/api/sessions'
export const settingsPath = '/api/settings'
const accountPath = '/api/account'
export const optimizePath = '/api/optimize'
export const sessionPath = (id: string) => `${sessionsPath}/${encodeURIComponent(id)}`
export const chatPath = (id: string) => `${sessionPath(id)}/chat`
export const projectsPath = '/api/projects'
export const projectPath = (id: string) => `${projectsPath}/${encodeURIComponent(id)}`

export async function responseError(response: Response): Promise<ApiError> {
  const body = await response.text()
  let message = response.statusText || `HTTP ${response.status}`
  if (response.headers.get('content-type')?.includes('application/json')) {
    try {
      const { detail } = JSON.parse(body) ?? {}
      if (typeof detail === 'string') message = detail
      else if (Array.isArray(detail)) {
        const errors = detail.flatMap((item) => typeof item?.msg === 'string' ? [item.msg] : [])
        if (errors.length) message = errors.join('. ')
      }
    } catch {
      // Fall back to the HTTP status if the response does not contain JSON.
    }
  }
  return new ApiError(response.status, message)
}

async function saveResponse(response: Response, path: string) {
  const url = URL.createObjectURL(await response.blob())
  const link = document.createElement('a')
  link.href = url
  link.download = path.split('/').at(-1) ?? 'download'
  link.click()
  window.setTimeout(() => URL.revokeObjectURL(url), 1000)
}

export function createBearerApi(token?: string) {
  const auth = bearerHeaders(token)
  const authFetch: AuthFetch = (input, init) => {
    if (!auth?.Authorization && !init?.headers) return fetch(input, init)
    const headers = new Headers(init?.headers)
    if (auth?.Authorization && !headers.has('Authorization')) {
      headers.set('Authorization', auth.Authorization)
    }
    return fetch(input, { ...init, headers: auth?.Authorization && !init?.headers ? auth : headers })
  }
  return createApi(authFetch)
}

export function createApi(authFetch: AuthFetch) {
  async function request(path: string, init?: RequestInit, authenticated = true) {
    const response = authenticated ? await authFetch(path, init) : await fetch(path, init)
    if (!response.ok) throw await responseError(response)
    return response
  }

  async function json<T>(path: string, init?: RequestInit, authenticated = true): Promise<T> {
    return (await request(path, init, authenticated)).json()
  }

  /** Reads a list to its end. `limit` must not exceed the endpoint's maximum, or a full page looks like the last one. */
  async function allPages<T>(path: string, limit: number, signal?: AbortSignal) {
    const rows: T[] = []
    for (;;) {
      const page = await json<T[]>(`${path}?limit=${limit}&offset=${rows.length}`, { signal })
      rows.push(...page)
      if (page.length < limit) return rows
    }
  }

  function writeJson(method: 'POST' | 'PATCH' | 'PUT', body: object): RequestInit {
    return { method, body: JSON.stringify(body), headers: { 'Content-Type': 'application/json' } }
  }

  async function getFile(id: string, path: string, signal?: AbortSignal) {
    const encoded = path.split('/').map(encodeURIComponent).join('/')
    const registered = `${sessionPath(id)}/files/${encoded}`
    if (path.startsWith('artifacts/')) return request(registered, { signal, cache: 'no-store' })
    if (path.startsWith('files/')) {
      try {
        return await request(registered, { signal, cache: 'no-store' })
      } catch (error) {
        if (!(error instanceof ApiError) || error.status !== 404) throw error
      }
    }
    return request(`${sessionPath(id)}/workspace/${encoded}`, { signal, cache: 'no-store' })
  }

  return {
    health: (signal?: AbortSignal) => json<{ status: 'ok' }>('/healthz', { signal }, false),
    readiness: (signal?: AbortSignal) => json<{ status: 'ok' }>('/readyz', { signal }, false),
    getMe: (signal?: AbortSignal) => json<MeResponse>('/api/auth/me', { signal }),
    listSessions: (signal?: AbortSignal) => allPages<Session>(sessionsPath, 500, signal),
    getSession: (id: string, signal?: AbortSignal) => json<Session>(sessionPath(id), { signal }),
    previewChatModel: (model: string | null, signal?: AbortSignal) =>
      json<ChatModel>(`${settingsPath}/chat-model${model ? `?model=${encodeURIComponent(model)}` : ''}`, { signal }),
    getChatModel: (id: string, signal?: AbortSignal) =>
      json<ChatModel>(`${sessionPath(id)}/chat-model`, { signal }),
    createSession: (projectId: string, title?: string) =>
      json<Session>(sessionsPath, writeJson('POST', title === undefined ? { project_id: projectId } : { project_id: projectId, title })),
    listProjects: (signal?: AbortSignal) => allPages<Project>(projectsPath, 100, signal),
    projectSkills: (id: string, signal?: AbortSignal) => json<string[]>(`${projectPath(id)}/skills`, { signal }),
    async removeProjectSkill(id: string, name: string) {
      await request(`${projectPath(id)}/skills/${encodeURIComponent(name)}`, { method: 'DELETE' })
    },
    searchProject: (id: string, q: string, signal?: AbortSignal) =>
      json<{ id: string; kind: string; title: string; snippet: string; link: string | null }[]>(`${projectPath(id)}/search?q=${encodeURIComponent(q)}`, { signal }),
    createProject: (name: string) => json<Project>(projectsPath, writeJson('POST', { name })),
    editProject: (id: string, changes: { expected_revision: number; name?: string; archive?: boolean }) =>
      json<Project>(projectPath(id), writeJson('PATCH', changes)),
    getProject: (id: string, signal?: AbortSignal) => json<Project>(projectPath(id), { signal }),
    editProjectPolicy: (id: string, expected_version: number, policy: ProjectPolicy) =>
      json<Project>(`${projectPath(id)}/policy`, writeJson('PUT', { expected_version, ...policy })),
    async listProjectFiles(id: string, options: { path?: string; offset?: number } = {}, signal?: AbortSignal) {
      const params = new URLSearchParams({ limit: '100', offset: String(options.offset ?? 0) })
      if (options.path) params.set('path', options.path)
      const read = () => json<ProjectFilePage>(`${projectPath(id)}/files?${params}`, { signal })
      const page = await read()
      params.set('revision', String(page.revision))
      while (options.offset === undefined && page.files.length && page.files.length % 100 === 0) {
        params.set('offset', String(page.files.length))
        const next = await read()
        if (!next.files.length) break
        page.files.push(...next.files)
      }
      return page
    },
    saveProjectFile: (id: string, save: ProjectSave) =>
      json<ProjectFile>(`${projectPath(id)}/files`, writeJson('POST', save)),
    saveProjectFileVersion(id: string, fileId: string, content: Blob, filename: string) {
      const body = new FormData()
      body.append('file', content, filename)
      return json<ProjectFile>(`${projectPath(id)}/files/${encodeURIComponent(fileId)}/versions`, { method: 'POST', body })
    },
    getProjectFile: (projectId: string, fileId: string, signal?: AbortSignal) =>
      request(`${projectPath(projectId)}/files/${encodeURIComponent(fileId)}`, { signal }),
    updateSession: (id: string, changes: SessionUpdate) =>
      json<Session>(sessionPath(id), writeJson('PATCH', changes)),
    async deleteSession(id: string) {
      await request(sessionPath(id), { method: 'DELETE' })
    },
    async getMessagePage(id: string, before: string | null, signal?: AbortSignal) {
      const params = new URLSearchParams({ limit: '25' })
      if (before) params.set('before', before)
      const response = await request(`${sessionPath(id)}/messages?${params}`, { signal })
      const previousQuery = response.headers.get('Link')?.match(/<[^>]*\?([^>]+)>;\s*rel="prev"/)?.[1]
      return {
        messages: await response.json() as FleetMessage[],
        before: new URLSearchParams(previousQuery).get('before'),
      }
    },
    listFiles: (id: string, signal?: AbortSignal) =>
      json<WorkspaceFile[]>(`${sessionPath(id)}/files`, { signal }),
    listWorkspace: (id: string, signal?: AbortSignal) =>
      json<Omit<WorkspaceFileEntry, 'kind' | 'sha256'>[]>(`${sessionPath(id)}/workspace`, { signal }),
    uploadFile(id: string, file: File, signal?: AbortSignal) {
      const body = new FormData()
      body.append('file', file)
      return json<WorkspaceFile>(`${sessionPath(id)}/files`, { method: 'POST', body, signal })
    },
    saveFile(id: string, path: string, content: Blob, expectedSha256: string, signal?: AbortSignal) {
      const encoded = path.split('/').map(encodeURIComponent).join('/')
      const filename = path.split('/').at(-1) ?? 'document'
      const body = new FormData()
      body.append('file', content, filename)
      body.append('expected_sha256', expectedSha256)
      return json<WorkspaceFile>(`${sessionPath(id)}/files/${encoded}`, { method: 'PUT', body, signal })
    },
    getFile,
    async downloadFile(id: string, path: string) {
      await saveResponse(await getFile(id, path), path)
    },
    async downloadProjectFile(projectId: string, file: Pick<ProjectFile, 'id' | 'path'>) {
      await saveResponse(await request(`${projectPath(projectId)}/files/${encodeURIComponent(file.id)}`), file.path)
    },
    listMemories(filters: MemoryFilters = {}, signal?: AbortSignal) {
      const params = new URLSearchParams()
      for (const [key, value] of Object.entries(filters)) {
        if (value !== undefined && value !== '') params.set(key, String(value))
      }
      return json<Memory[]>(`/api/memories${params.size ? `?${params}` : ''}`, { signal })
    },
    editMemory: (id: string, changes: MemoryEdit) =>
      json<Memory>(`/api/memories/${encodeURIComponent(id)}`, writeJson('PATCH', changes)),
    async deleteMemory(id: string) {
      await request(`/api/memories/${encodeURIComponent(id)}`, { method: 'DELETE' })
    },
    async refineTurn(sessionId: string, runId: string) {
      const result = await json<{ memory: Memory | null }>(
        '/api/memories', writeJson('POST', { session_id: sessionId, run_id: runId }),
      )
      return result.memory
    },
    listSkills: (signal?: AbortSignal, projectId?: string) => json<Skill[]>(projectId ? `/api/skills?project_id=${encodeURIComponent(projectId)}` : '/api/skills', { signal }),
    getSkill: (name: string, signal?: AbortSignal, projectId?: string) =>
      json<SkillDetail>(
        projectId
          ? `/api/skills/${encodeURIComponent(name)}?project_id=${encodeURIComponent(projectId)}`
          : `/api/skills/${encodeURIComponent(name)}`,
        { signal },
      ),
    installSkill: (id: string, path: string, sha256: string, scope: 'project' | 'global' = 'project') =>
      json<Skill>('/api/skills', writeJson('POST', { session_id: id, path, sha256, scope })),
    listModels: (signal?: AbortSignal, role?: 'sub_llm_model') =>
      json<ModelCatalog>(`${settingsPath}/models${role ? `?role=${role}` : ''}`, { signal }),
    getSettings: (signal?: AbortSignal) => json<WorkspaceSettingsView>(settingsPath, { signal }),
    updateSettings: (changes: Partial<WorkspaceSettingsFields>) =>
      json<WorkspaceSettingsView>(settingsPath, writeJson('PATCH', changes)),
    resetSettings: () => json<WorkspaceSettingsView>(settingsPath, { method: 'DELETE' }),
    getOptimizations: (signal?: AbortSignal) => json<OptimizationOverview>(optimizePath, { signal }),
    getOptimization: (id: string, signal?: AbortSignal) =>
      json<OptimizationReport>(`${optimizePath}/runs/${encodeURIComponent(id)}`, { signal }),
    startOptimization: (choice: OptimizationStart) => json<string>(`${optimizePath}/runs`, writeJson('POST', choice)),
    async cancelOptimization(id: string) {
      await request(`${optimizePath}/runs/${encodeURIComponent(id)}/cancel`, { method: 'POST' })
    },
    /** Without a run, chats go back to Fleet's default. */
    async chooseVersion(program: Program, runId: string | null) {
      await request(`${optimizePath}/versions/${program}`, writeJson('PUT', { run_id: runId }))
    },
    uploadDataset(program: Program, file: File) {
      const body = new FormData()
      body.append('program', program)
      body.append('name', file.name.replace(/\.jsonl$/, ''))
      body.append('file', file)
      return json<OptimizationDataset>(`${optimizePath}/datasets`, { method: 'POST', body })
    },
    async deleteDataset(id: string) {
      await request(`${optimizePath}/datasets/${encodeURIComponent(id)}`, { method: 'DELETE' })
    },
    getAccount: (signal?: AbortSignal) => json<AccountView>(accountPath, { signal }),
    chooseModels: (models: Partial<AccountModels>) =>
      json<AccountView>(`${accountPath}/models`, writeJson('PATCH', models)),
    saveAccountKey: (service: 'daytona' | 'tavily', key: string) =>
      json<AccountView>(`${accountPath}/${service}-key`, writeJson('PUT', { api_key: key })),
    deleteAccountKey: (service: 'daytona' | 'tavily') =>
      json<AccountView>(`${accountPath}/${service}-key`, { method: 'DELETE' }),
    buildSandboxImage: () => json<AccountView>(`${accountPath}/sandbox-image`, { method: 'POST' }),
    listProviders: (signal?: AbortSignal) =>
      json<LLMProviderListResponse>('/api/providers', { signal }),
    createProvider: (payload: LLMProviderCreateRequest) =>
      json<LLMProviderView>('/api/providers', writeJson('POST', payload)),
    updateProvider: (id: string, payload: LLMProviderUpdateRequest) =>
      json<LLMProviderView>(
        `/api/providers/${encodeURIComponent(id)}`,
        writeJson('PATCH', payload),
      ),
    async deleteProvider(id: string) {
      await request(`/api/providers/${encodeURIComponent(id)}`, { method: 'DELETE' })
    },
    probeProvider: (payload: LLMProviderProbeRequest) =>
      json<LLMProviderProbeResponse>('/api/providers/probe', writeJson('POST', payload)),
    refreshProviderModels: (id: string) =>
      json<LLMProviderRefreshModelsResponse>(
        `/api/providers/${encodeURIComponent(id)}/models`,
        { method: 'POST' },
      ),
  }
}

export type FleetApi = ReturnType<typeof createApi>

export function errorMessage(error: unknown) {
  return error instanceof Error ? error.message : 'Request failed'
}
