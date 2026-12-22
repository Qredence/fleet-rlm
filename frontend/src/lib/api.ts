import type { FleetMessage, RecordedSpan, WorkspaceFileEntry } from './messages'

export type ReasoningEffort = 'none' | 'minimal' | 'low' | 'medium' | 'high' | 'xhigh' | 'max'
type ReasoningOverride = { model: string; effort: ReasoningEffort }

export interface Session {
  id: string
  project_id?: string | null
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
  version: string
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

export interface ThreadResult {
  id: string
  run_id: string
  path: string
  published_id: string | null
}

export interface ProjectFile {
  id: string
  project_id: string
  request_id: string
  state: 'staging' | 'committed' | 'abandoned'
  path: string
  revision: number | null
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
  | { kind: 'file'; session_id: string; file_id: string; sha256: string; version: string }
  | { kind: 'answer'; session_id: string; run_id: string; sha256: string }

export interface ProjectSave {
  request_id: string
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
  scope?: Exclude<MemoryScope, 'project'>
  q?: string
  before_id?: string
  limit?: number
}

export interface Memory {
  origin_session_id?: string | null
  origin_run_id?: string | null
  id: string
  session_id: string | null
  source_run_id: string | null
  skill_name: string | null
  procedure_scope: MemoryScope | null
  suggested_scope: MemoryScope | null
  content: string
  approved: boolean
  created_at: string
  evaluation_available?: boolean | null
  evaluation_job_id?: string | null
  /** The source session's project. Only its procedures can be shared with that project. */
  project_id?: string | null
}

export type MemoryEdit =
  | { content: string; approved?: boolean }
  | { approved: boolean }
  | { approved: true; procedure_scope: MemoryScope }
  | { use_proposal_from: string }

export type MemoryEvaluationArm = 'baseline' | 'current' | 'proposal'

export interface MemoryEvaluationReport {
  benchmark: string
  versions: Partial<Record<MemoryEvaluationArm, string>>
  results: Partial<Record<MemoryEvaluationArm, {
    verdict: 'Improved' | 'No clear change' | 'Worse' | 'Inconclusive'
    qualified: boolean
    recall_passed?: boolean
    controls_passed?: boolean
  }>>
  recall: Partial<Record<MemoryEvaluationArm, Record<string, { supplied: boolean; preserved: boolean }>>>
  search_cases: number
  holdout_cases: number
  offer_proposal: boolean
  rows: {
    case: string
    arm: MemoryEvaluationArm
    repeat: number
    applicable?: boolean
    missing?: boolean
    correct?: boolean
    supported?: boolean
    probe_ok?: boolean
    provider_requests?: number
    repeat_attempts?: number
    reused?: number
    model_calls?: number
    tokens?: number | null
    elapsed_ms?: number
  }[]
}

export interface MemoryEvaluationJob {
  id: string
  status: OptimizationJobStatus
  progress_json: OptimizationJobProgress
  report_json: MemoryEvaluationReport | null
  error: string | null
  cancel_requested: boolean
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

export interface ModelCatalog {
  workspace_default: string
  catalog_status: 'ready' | 'unavailable' | 'unconfigured'
  models: CatalogModel[]
}

export type ChatGPTPlanDefaults = Partial<Record<'primary' | 'sub', string | null>>

export interface ChatGPTPlanStatus {
  enabled: true
  active: string | null
  profiles: { id: string; label: string; status: 'connected' | 'signed_out' | 'reconnect' | 'consent_required' }[]
  models: CatalogModel[]
  defaults: ChatGPTPlanDefaults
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

export type GateCalibrationState = 'none' | 'verified' | 'floating' | 'mismatch' | 'unknown'

export interface GateCalibration {
  state: GateCalibrationState
  source: 'promoted' | 'local' | null
  calibrated_model: string | null
  calibrated_provider: string | null
  active_model: string | null
  active_provider: string | null
  detail: string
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
  bearer_auth_enabled: boolean
  max_concurrent_turns_per_worker: number
  mlflow_tracking_uri: string | null
  mlflow_experiment: string
  optimized_program_path: string | null
  skill_selector_path: string | null
  memory_gate_path: string | null
  skill_selector_calibration: GateCalibration
  memory_gate_calibration: GateCalibration
  skills_count: number
}

export interface WorkspaceSettingsView {
  effective: WorkspaceSettingsFields
  defaults: WorkspaceSettingsFields
  overrides: Partial<WorkspaceSettingsFields>
  status: WorkspaceSettingsStatus
}

export type OptimizationTarget = 'skills' | 'memory' | 'rlm'
export type OptimizationJobTarget = OptimizationTarget | 'skill_revision'
export type OptimizationBranchMode = 'auto_neon' | 'configured_branch' | 'custom_branch' | 'direct_readonly'
export type OptimizationJobStatus = 'queued' | 'running' | 'completed' | 'failed' | 'cancelled'
export type OptimizationStorageBackend = 'builtin' | 'neon' | 'daytona_volume'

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

export type LLMProviderApiMode = 'auto' | 'chat' | 'responses'

export interface LLMProviderModelItem {
  id: string
  label?: string
  owned_by?: string
}

export interface LLMProviderView {
  id: string
  name: string
  dialect: LLMProviderDialect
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

export interface LLMProviderListResponse {
  dialects: ProviderDialectView[]
  providers: LLMProviderView[]
  encryption_configured: boolean
  allow_private_endpoints: boolean
}

export interface LLMProviderCreateRequest {
  name: string
  dialect: LLMProviderDialect
  api_mode?: LLMProviderApiMode
  base_url?: string | null
  api_key?: string | null
  default_model?: string | null
}

export interface LLMProviderUpdateRequest {
  name?: string
  dialect?: LLMProviderDialect
  api_mode?: LLMProviderApiMode
  base_url?: string | null
  api_key?: string | null
  default_model?: string | null
}

export interface LLMProviderProbeRequest {
  provider_id?: string | null
  dialect: LLMProviderDialect
  api_mode?: LLMProviderApiMode
  base_url?: string | null
  api_key?: string | null
}

export interface LLMProviderProbeResponse {
  ok: boolean
  models: LLMProviderModelItem[]
  count: number
  error?: string | null
}

export interface LLMProviderRefreshModelsResponse {
  provider: LLMProviderView
  models: LLMProviderModelItem[]
  count: number
}

export interface LMRoleSelection {
  reasoning_effort?: 'low' | 'medium' | 'high' | 'xhigh'
  provider_id?: string | null
  model?: string | null
}

export interface OptimizationPromotionView {
  id: string
  target: OptimizationTarget
  job_id: string
  artifact_object_key: string
  artifact_sha256: string
  artifact_size_bytes: number
  resolved_decision_model: string | null
  decision_provider_id?: string | null
  decision_provider_name?: string | null
  program_kind?: string | null
  optimized_score?: number | null
  baseline_score?: number | null
  active: boolean
  promoted_at: string
  rolled_back_at: string | null
}

export interface OptimizationStageTimelineEntry {
  stage: string
  label?: string
  status?: string
  started_at?: string | null
  finished_at?: string | null
  duration_seconds?: number | null
}

export interface OptimizationJobProgress {
  stage?: string
  label?: string
  status?: string
  completed?: number | null
  total?: number | null
  baseline_score?: number | null
  best_score?: number | null
  message?: string | null
  last_active_stage?: string | null
  stage_timeline?: OptimizationStageTimelineEntry[]
  ts?: string
}

export interface OptimizationJobSummary {
  id: string
  target: OptimizationJobTarget
  program_kind: string | null
  status: OptimizationJobStatus
  stage: string
  dataset_source: 'builtin' | 'custom' | 'db'
  dataset_name: string | null
  dataset_id: string | null
  config_json: Record<string, unknown>
  progress_json: OptimizationJobProgress
  saved: boolean | null
  baseline_score: number | null
  optimized_score: number | null
  train_size: number | null
  val_size: number | null
  holdout_size: number | null
  artifact_object_key: string | null
  artifact_sha256: string | null
  artifact_size_bytes: number | null
  resolved_decision_model: string | null
  decision_provider_id?: string | null
  mlflow_run_id: string | null
  mlflow_experiment: string | null
  mlflow_run_url: string | null
  cancel_requested: boolean
  error: string | null
  created_at: string
  started_at: string | null
  finished_at: string | null
}

export interface OptimizationJobDetail extends OptimizationJobSummary {
  report_json: Record<string, unknown> | null
  log_tail: string
  /** Why the server would reject promotion, even with confirmation. */
  promotion_blocked_reason: string | null
}

export interface TargetStatusSummary {
  target: OptimizationTarget
  source: 'promoted' | 'env' | 'default'
  env_path: string | null
  active_promotion: OptimizationPromotionView | null
  previous_promotion?: OptimizationPromotionView | null
  can_rollback_previous: boolean
  can_rollback_env: boolean
  latest_scored_job?: OptimizationJobSummary | null
  latest_job: OptimizationJobSummary | null
  active_job: OptimizationJobSummary | null
}

export interface OptimizationCapabilities {
  auto_neon_enabled: boolean
  configured_branch_enabled: boolean
  configured_branch_label: string | null
  mlflow_tracking_uri: string | null
  mlflow_experiment: string
  daytona_configured: boolean
  neon_storage_enabled?: boolean
  daytona_volume_enabled?: boolean
  daytona_dataset_volume?: string
  credentials_encryption_enabled?: boolean
  allow_private_llm_endpoints?: boolean
  allow_local_interpreter?: boolean
  decision_model: string
  llm_model: string
  sub_llm_model: string
}

export interface OptimizationOverview {
  targets: TargetStatusSummary[]
  capabilities: OptimizationCapabilities
}

export interface OptimizationDatasetSummary {
  id: string
  name: string
  target: OptimizationTarget
  source: 'builtin' | 'custom'
  storage_backend?: OptimizationStorageBackend
  storage_volume?: string | null
  row_count: number
  size_bytes: number
  sha256: string | null
  summary_json: {
    deletion_pending?: boolean
    row_count?: number
    splits?: Record<string, number>
    lineage_count?: number
    positive_count?: number
    negative_count?: number
    blocking_count?: number
  }
  created_at: string | null
}

export interface OptimizationDatasetPreview {
  dataset: OptimizationDatasetSummary
  rows: Record<string, unknown>[]
}

export interface OptimizationJobCreate {
  target: OptimizationJobTarget
  dataset_id?: string | null
  program_kind?: 'rlm' | 'flex'
  rlm_experiment?: 'qualify' | 'baseline' | 'search' | 'compare'
  gepa_component_selector?: 'default' | 'action'
  comparison_job_id?: string
  branch_mode?: OptimizationBranchMode | null
  custom_database_url?: string | null
  allow_direct_opt_in?: boolean
  train_ratio?: number | null
  val_ratio?: number | null
  seed?: number
  auto?: 'light' | 'medium' | 'heavy' | null
  max_metric_calls?: number | null
  holdout_repeats?: number
  disable_cache?: boolean
  local_interpreter?: boolean
  num_threads?: number | null
  limit?: number
  force?: boolean
  reflection_lm?: string | null
  judge_lm?: string | null
  root_lm?: LMRoleSelection | null
  sub_lm?: LMRoleSelection | null
  reflection_lm_config?: LMRoleSelection | null
  judge_lm_config?: LMRoleSelection | null
  decision_lm?: LMRoleSelection | null
}

export interface PromoteJobRequest {
  confirm_non_qualifying?: boolean
  pin_decision_model?: boolean
}

export interface RollbackTargetRequest {
  mode?: 'previous' | 'env'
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
export const optimizationsPath = '/api/optimizations'
export const sessionPath = (id: string) => `${sessionsPath}/${encodeURIComponent(id)}`
export const chatPath = (id: string) => `${sessionPath(id)}/chat`
export const projectsPath = '/api/projects'
export const projectPath = (id: string) => `${projectsPath}/${encodeURIComponent(id)}`
export const optimizationJobEventsUrl = (id: string) => `${optimizationsPath}/jobs/${encodeURIComponent(id)}/events`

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

export function createApi(token?: string) {
  const auth = bearerHeaders(token)

  async function request(path: string, init?: RequestInit, authenticated = true) {
    const response = await fetch(path, {
      ...init,
      headers: { ...(authenticated ? auth : undefined), ...init?.headers },
    })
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
    resolveTraceLink: (id: string, signal: AbortSignal) =>
      json<{ url: string | null }>(`/api/traces/${encodeURIComponent(id)}/link`, { signal }),
    async getRunTrace(id: string, runId: string, signal: AbortSignal) {
      const url = `${sessionPath(id)}/runs/${encodeURIComponent(runId)}/trace`
      const spans: RecordedSpan[] = []
      let offset = 0
      for (let page = 0; page < 10; page++) {
        const result = await json<{ spans: RecordedSpan[]; next_offset?: number }>(offset ? `${url}?offset=${offset}` : url, { signal })
        const more = result.next_offset
        if (!more || more <= offset || page === 9) {
          spans.push(...result.spans)
          break
        }
        spans.push(...result.spans.filter((span) => span.id !== 'omitted'))
        offset = more
      }
      return { spans }
    },
    listSessions: (signal?: AbortSignal) => allPages<Session>(sessionsPath, 500, signal),
    getSession: (id: string, signal?: AbortSignal) => json<Session>(sessionPath(id), { signal }),
    previewChatModel: (model: string | null, signal?: AbortSignal) =>
      json<ChatModel>(model ? `/api/chat-model?model=${encodeURIComponent(model)}` : '/api/chat-model', { signal }),
    getChatModel: (id: string, signal?: AbortSignal) =>
      json<ChatModel>(`${sessionPath(id)}/chat-model`, { signal }),
    createSession: (title?: string, projectId?: string) =>
      json<Session>(sessionsPath, writeJson('POST', { title, project_id: projectId })),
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
    threadResults: (id: string, session: string, signal?: AbortSignal) =>
      json<ThreadResult[]>(`${projectPath(id)}/threads/${encodeURIComponent(session)}/results`, { signal }),
    async retryResult(id: string, session: string, item: string, signal?: AbortSignal) {
      const response = await request(
        `${projectPath(id)}/threads/${encodeURIComponent(session)}/results/${encodeURIComponent(item)}/retry`,
        { method: 'POST', signal },
      )
      return { file: await response.json() as ProjectFile, pending: response.status === 202 }
    },
    async saveProjectFile(id: string, save: ProjectSave) {
      const response = await request(`${projectPath(id)}/files`, writeJson('POST', save))
      return { file: await response.json() as ProjectFile, pending: response.status === 202 }
    },
    async saveProjectFileVersion(id: string, fileId: string, content: Blob, filename: string, requestId: string) {
      const body = new FormData()
      body.append('file', content, filename)
      body.append('request_id', requestId)
      const response = await request(`${projectPath(id)}/files/${encodeURIComponent(fileId)}/versions`, {
        method: 'POST',
        body,
      })
      return { file: await response.json() as ProjectFile, pending: response.status === 202 }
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
    evaluateMemory: (id: string) =>
      json<{ job_id: string }>(`/api/memories/${encodeURIComponent(id)}/evaluate`, { method: 'POST' }),
    getMemoryEvaluation: (id: string, signal?: AbortSignal) =>
      json<MemoryEvaluationJob>(`${optimizationsPath}/jobs/${encodeURIComponent(id)}`, { signal }),
    async deleteMemory(id: string) {
      await request(`/api/memories/${encodeURIComponent(id)}`, { method: 'DELETE' })
    },
    async refineTurn(sessionId: string, runId: string) {
      const result = await json<{ memory: Memory | null }>(
        `${sessionPath(sessionId)}/runs/${encodeURIComponent(runId)}/refine`, { method: 'POST' },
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
    installSkill: (id: string, path: string, sha256: string) =>
      json<Skill>(`${sessionPath(id)}/skills`, writeJson('POST', { path, sha256 })),
    listModels: (signal?: AbortSignal) => json<ModelCatalog>('/api/models', { signal }),
    chatGPTPlan: (signal?: AbortSignal) =>
      json<ChatGPTPlanStatus | { enabled: false }>('/api/chatgpt', { signal }),
    startChatGPT: (profileId?: string) =>
      json<{ url: string }>('/api/chatgpt/authorize', writeJson('POST', { profile_id: profileId })),
    selectChatGPT: (id: string) => request(`/api/chatgpt/profiles/${encodeURIComponent(id)}/select`, { method: 'POST' }),
    refreshChatGPTModels: (id: string) =>
      request(`/api/chatgpt/profiles/${encodeURIComponent(id)}/models`, { method: 'POST' }),
    signOutChatGPT: (id: string) =>
      json<{ revocation_confirmed: boolean }>(`/api/chatgpt/profiles/${encodeURIComponent(id)}/sign-out`, { method: 'POST' }),
    updateChatGPTDefaults: (defaults: ChatGPTPlanDefaults) =>
      request('/api/chatgpt/defaults', writeJson('PATCH', defaults)),
    getSettings: (signal?: AbortSignal) => json<WorkspaceSettingsView>(settingsPath, { signal }),
    updateSettings: (changes: Partial<WorkspaceSettingsFields>) =>
      json<WorkspaceSettingsView>(settingsPath, writeJson('PATCH', changes)),
    resetSettings: () => json<WorkspaceSettingsView>(settingsPath, { method: 'DELETE' }),
    getOptimizationOverview: (signal?: AbortSignal) =>
      json<OptimizationOverview>(`${optimizationsPath}/overview`, { signal }),
    listOptimizationDatasets: (signal?: AbortSignal) =>
      json<OptimizationDatasetSummary[]>(`${optimizationsPath}/datasets`, { signal }),
    previewOptimizationDataset: (id: string, limit = 25, signal?: AbortSignal) =>
      json<OptimizationDatasetPreview>(
        `${optimizationsPath}/datasets/${encodeURIComponent(id)}/preview?limit=${limit}`,
        { signal },
      ),
    uploadOptimizationDataset: (body: FormData, signal?: AbortSignal) =>
      json<OptimizationDatasetSummary>(`${optimizationsPath}/datasets`, { method: 'POST', body, signal }),
    async deleteOptimizationDataset(id: string) {
      await request(`${optimizationsPath}/datasets/${encodeURIComponent(id)}`, { method: 'DELETE' })
    },
    listOptimizationJobs(filters: { target?: OptimizationJobTarget; status?: OptimizationJobStatus; limit?: number } = {}, signal?: AbortSignal) {
      const params = new URLSearchParams()
      if (filters.target) params.set('target', filters.target)
      if (filters.status) params.set('status', filters.status)
      if (filters.limit !== undefined) params.set('limit', String(filters.limit))
      return json<OptimizationJobSummary[]>(
        `${optimizationsPath}/jobs${params.size ? `?${params}` : ''}`,
        { signal },
      )
    },
    getOptimizationJob: (id: string, signal?: AbortSignal) =>
      json<OptimizationJobDetail>(`${optimizationsPath}/jobs/${encodeURIComponent(id)}`, { signal }),
    createOptimizationJob: (payload: OptimizationJobCreate) =>
      json<OptimizationJobDetail>(`${optimizationsPath}/jobs`, writeJson('POST', payload)),
    cancelOptimizationJob: (id: string) =>
      json<OptimizationJobDetail>(`${optimizationsPath}/jobs/${encodeURIComponent(id)}/cancel`, { method: 'POST' }),
    promoteOptimizationJob: (id: string, payload: PromoteJobRequest = {}) =>
      json<OptimizationPromotionView>(
        `${optimizationsPath}/jobs/${encodeURIComponent(id)}/promote`,
        writeJson('POST', payload),
      ),
    rollbackOptimizationTarget: (target: OptimizationTarget, payload: RollbackTargetRequest = { mode: 'previous' }) =>
      json<TargetStatusSummary>(
        `${optimizationsPath}/targets/${encodeURIComponent(target)}/rollback`,
        writeJson('POST', payload),
      ),
    openOptimizationEvents: (id: string, signal?: AbortSignal) =>
      request(optimizationJobEventsUrl(id), {
        headers: { Accept: 'text/event-stream' },
        signal,
      }),
    listOptimizationProviders: (signal?: AbortSignal) =>
      json<LLMProviderListResponse>(`${optimizationsPath}/providers`, { signal }),
    createOptimizationProvider: (payload: LLMProviderCreateRequest) =>
      json<LLMProviderView>(`${optimizationsPath}/providers`, writeJson('POST', payload)),
    updateOptimizationProvider: (id: string, payload: LLMProviderUpdateRequest) =>
      json<LLMProviderView>(
        `${optimizationsPath}/providers/${encodeURIComponent(id)}`,
        writeJson('PATCH', payload),
      ),
    async deleteOptimizationProvider(id: string) {
      await request(`${optimizationsPath}/providers/${encodeURIComponent(id)}`, { method: 'DELETE' })
    },
    probeOptimizationProvider: (payload: LLMProviderProbeRequest) =>
      json<LLMProviderProbeResponse>(`${optimizationsPath}/providers/probe`, writeJson('POST', payload)),
    refreshOptimizationProviderModels: (id: string) =>
      json<LLMProviderRefreshModelsResponse>(
        `${optimizationsPath}/providers/${encodeURIComponent(id)}/models`,
        { method: 'POST' },
      ),
  }
}

export type FleetApi = ReturnType<typeof createApi>

export function errorMessage(error: unknown) {
  return error instanceof Error ? error.message : 'Request failed'
}
