import type { UIMessage } from 'ai'

export interface WorkspaceFileEntry {
  path: string
  kind: 'input' | 'artifact' | 'workspace'
  sha256?: string
  revision?: string
  size_bytes: number
}

interface ChildMessage {
  id: string
  role: 'assistant'
  parts: FleetMessage['parts']
}

export interface WebCall {
  id: string
  tool: 'web_search' | 'web_open'
  target: string
  outcome: 'running' | 'results' | 'no_results' | 'opened' | 'truncated' | 'reused' | 'suppressed' | 'failed' | 'exhausted' | 'interrupted'
  elapsed_ms: number | null
  used: number | null
  limit: number | null
  requested?: boolean | null
}

export interface TurnDetails {
  runtime: 'dspy.RLM' | null
  root_actions: number
  child_rlms: number
  sub_lm_queries: number
  elapsed_ms: number | null
  completion: 'submit' | 'iteration_limit' | 'unknown' | 'failed' | 'timeout' | 'cancelled'
  trace_url: string | null
}

export interface RunActivity {
  id: string
  parent_id: string | null
  kind: 'sandbox' | 'worker' | 'skill_route' | 'skill_context' | 'skill_tool' | 'memory'
    | 'project_search' | 'project_catalog' | 'project_excerpt' | 'project_file' | 'predict' | 'model' | 'output_parse' | 'publish' | 'omitted'
  status: 'running' | 'completed' | 'failed' | 'interrupted' | 'skipped' | 'recovered'
  elapsed_ms: number | null
  file_id?: string
  project_id?: string
  thread_id?: string
  exchange_id?: string
  freshness?: string
  count?: number
  reused?: boolean
  pinned?: boolean
  pinned_skills?: string[]
  routing_unavailable?: boolean
  skills?: string[]
  tool?: string
  memories?: number
  procedures?: number
  path?: string
  revision?: number
  historical?: boolean
  selected?: boolean
  artifacts?: number
  omitted?: number
  role?: 'decision' | 'primary' | 'submodel'
  model?: string
  input_tokens?: number
  output_tokens?: number
  cached?: boolean
  error?: 'structured_output' | 'xml_output' | 'operation_failed' | 'timeout'
  evidence?: ExecutionEvidence
}

export interface ExecutionEvidence {
  signature?: unknown
  inputs?: unknown
  outputs?: unknown
  workspace?: unknown
  python?: { code?: string; action?: number; status?: string; result?: unknown; error?: string; submission?: boolean }
  note?: { source: string; text: string }
  events?: string[]
  artifacts?: string[]
  excerpt?: string
  truncated?: boolean
}

export interface RecordedSpan {
  id: string
  parent_id: string | null
  name: string
  status: string
  elapsed_ms: number | null
  evidence: ExecutionEvidence
}

type FleetData = {
  skills: { skills: { name: string; score: number; source?: 'pinned' | 'automatic' }[] }
  'file-tree': { files: WorkspaceFileEntry[] }
  'web-call': WebCall
  'turn-details': TurnDetails
  'python-submission': { tool_call_id: string }
  'run-activity': RunActivity
}

type FleetTools = {
  python_exec: { input: string; output: string | Record<string, unknown> }
  subagent: {
    input: { task: string; kind: 'subagent' | 'llm_query' }
    output: ChildMessage
  }
}

export type FleetMessage = UIMessage<unknown, FleetData, FleetTools>
export type FleetPart = FleetMessage['parts'][number]
