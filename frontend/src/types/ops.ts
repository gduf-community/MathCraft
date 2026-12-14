/** 管理员 V2 只读运行契约；以 backend/app/schemas/ops.py 为准。 */
export const opsStatuses = ['accepted', 'running', 'completed', 'failed', 'canceled', 'unknown'] as const
export type OpsStatus = typeof opsStatuses[number]
export const opsEntrypoints = ['parameterized', 'conversation'] as const
export type OpsEntrypoint = typeof opsEntrypoints[number]
export const opsErrorCodes = [
  'NEED_CONFIRM', 'MODEL_ERROR', 'RETRIEVAL_ERROR', 'GENERATION_ERROR',
  'NO_PERSISTABLE_QUESTIONS', 'PERSISTENCE_ERROR', 'TASK_SUBMISSION_ERROR',
  'EXECUTION_ERROR', 'USER_CANCELED', 'EXECUTION_INTERRUPTED', 'OUTCOME_UNKNOWN', 'UNKNOWN',
] as const
export type OpsErrorCode = typeof opsErrorCodes[number]

export interface OpsFilters {
  from?: string
  to?: string
  owner_user_id?: string
  entrypoint?: OpsEntrypoint
  status?: OpsStatus
  session_id?: string
  task_id?: string
  batch_id?: string
}
export interface OpsQuery extends OpsFilters {
  limit?: number
  offset?: number
}
export interface OpsMeta {
  schema_version: 'v2'
  generated_at: string
}
export interface OpsWindow {
  from: string
  to: string
  time_basis: 'accepted_at'
}
export interface OpsRun {
  run_id: string
  entrypoint: OpsEntrypoint
  owner_user_id: string
  session_id: string | null
  task_id: string | null
  bank_id: string | null
  document_id: string | null
  batch_id: string | null
  status: OpsStatus
  requested_count: number | null
  delivered_count: number | null
  error_code: OpsErrorCode | null
  accepted_at: string
  started_at: string | null
  finished_at: string | null
  last_observed_at: string | null
}
export interface OpsOverview extends OpsMeta {
  window: OpsWindow
  total_runs: number
  status_counts: Record<OpsStatus, number>
  recent_runs: OpsRun[]
}
export interface OpsPage {
  limit: number
  offset: number
  has_more: boolean
}
export interface OpsRuns extends OpsMeta {
  window: OpsWindow
  items: OpsRun[]
  page: OpsPage
}
export const opsDiagnosticValues = {
  kind: ['candidate_schema', 'no_candidates', 'model_error', 'http', 'timeout', 'connection', 'invalid_json', 'context_limit',
    'missing_key', 'image_unsupported', 'invalid_termination', 'turn_budget_exceeded'],
  stage: ['planning', 'candidate', 'refill', 'question_turn', 'chat', 'execution'],
  client: ['sdk', 'llm'],
  source: ['personal', 'platform', 'deployment'],
  provider: ['invalid_api_key', 'insufficient_quota', 'insufficient_balance', 'rate_limit_exceeded',
    'context_length_exceeded', 'invalid_request_error', 'authentication_error', 'rate_limit_error',
    'server_error', 'invalid_value', 'unsupported_parameter', 'model_not_found', 'messages',
    'model', 'max_tokens', 'response_format', 'tools', 'other'],
  shapeField: ['error', 'message', 'code', 'type', 'param', 'content'],
  shapeType: ['object', 'array', 'string', 'number', 'boolean', 'null'],
  finish: ['stop', 'length', 'tool_calls', 'content_filter', 'function_call'],
  formatError: ['truncated', 'invalid_syntax', 'top_level_non_object', 'schema_mismatch', 'empty_candidates'],
} as const
type DiagnosticValue<K extends keyof typeof opsDiagnosticValues> = typeof opsDiagnosticValues[K][number]

export interface OpsModelDiagnostic {
  kind: DiagnosticValue<'kind'>
  stage: DiagnosticValue<'stage'> | null
  client: DiagnosticValue<'client'> | null
  source: DiagnosticValue<'source'> | null
  model_ref: string | null
  fallback: boolean
  http_status: number | null
  request_ref: string | null
  provider_code: DiagnosticValue<'provider'> | null
  provider_type: DiagnosticValue<'provider'> | null
  provider_param: DiagnosticValue<'provider'> | null
  response_shape: Partial<Record<DiagnosticValue<'shapeField'>, DiagnosticValue<'shapeType'>>>
  finish_reason: DiagnosticValue<'finish'> | null
  response_fragment: string | null
  json_error_position: number | null
  format_error: DiagnosticValue<'formatError'> | null
}
export interface OpsRunDetail extends OpsMeta {
  run: OpsRun
  model_observations?: OpsModelDiagnostic[]
  diagnostics_truncated?: boolean
  model_diagnostic: OpsModelDiagnostic | null
}
export interface OpsClient {
  getOverview(query: OpsFilters, signal: AbortSignal): Promise<OpsOverview>
  listRuns(query: OpsQuery, signal: AbortSignal): Promise<OpsRuns>
  getRun(runId: string, signal: AbortSignal): Promise<OpsRunDetail>
}
