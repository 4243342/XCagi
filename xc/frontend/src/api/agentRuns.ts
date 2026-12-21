import { api } from './core'
import { readWithDeadline } from '@/utils/readDeadline'
import type { ApiResponse } from '@/types/api'
import type { DraftArtifactDownload } from '@/utils/agentArtifactDownloads'
import { getActiveExtensionModHeaders } from '@/utils/apiBase'

export interface FeedbackArtifactVersion {
  run_id: string
  artifact_id: string
  sha256: string
}

/** Shared observation fields; identifiers are diagnostic, never authorization. */
export interface ExecutionObservation {
  trace_id?: string
  span_id?: string
  parent_span_id?: string
  request_id?: string
  task_id?: string
  run_id?: string
  step_id?: string
  node_id?: string
  call_id?: string
  attempt?: number
  duration_ms?: number
  error_code?: string
  error_type?: string
}

export interface AgentRunEvent extends ExecutionObservation {
  event_id: string
  run_id: string
  event_type: string
  message?: string
  data?: Record<string, unknown>
  created_at?: string
  sequence?: number
}

export interface AgentRunStep {
  step_id: string
  node_id: string
  tool_id: string
  action: string
  params?: Record<string, unknown>
  risk?: string
  idempotent?: boolean
  description?: string
  depends_on?: string[]
  status?: string
  output?: Record<string, unknown>
  error?: string
  started_at?: string
  finished_at?: string
  duration_ms?: number
  attempt_count?: number
}

export interface AgentToolCall {
  call_id: string
  step_id?: string
  node_id?: string
  tool_id?: string
  action?: string
  status?: string
  started_at?: string
  finished_at?: string
  duration_ms?: number
  cost_units?: number
  metadata?: Record<string, unknown>
  output?: Record<string, unknown>
}

export interface AgentArtifact {
  artifact_id: string
  run_id?: string
  artifact_type?: string
  name?: string
  source?: string
  uri?: string
  mime_type?: string
  summary?: string
  created_at?: string
  metadata?: Record<string, unknown>
}

/** Independent observations from the original task ledger; never authorization. */
export interface AgentStateDimensions {
  execution_status?: string
  approval_status?: string
  verification_status?: string
  delivery_status?: string
}

export interface NativeContextCapacity {
  scope: 'last_execution_request'
  unit: 'tokens'
  route_identity: string | null
  usage_basis: 'responses.usage.input_tokens' | null
  status: 'observed' | 'unknown'
  request_id: string
  attempt: number | null
  observed_at: number | null
  window_capacity: number | null
  auto_compact_at: number | null
  recent_input: number | null
  recent_input_ratio: number | null
  current_remaining: null
}

export interface AgentRun extends AgentStateDimensions {
  scheduled_for?: string
  outcome_uncertain?: boolean
  context_capacity?: NativeContextCapacity
  run_id: string
  user_id: string
  message: string
  status: string
  plan_id?: string
  intent?: string
  steps?: AgentRunStep[]
  tool_calls?: AgentToolCall[]
  artifacts?: AgentArtifact[]
  intermediate_artifacts?: AgentArtifact[]
  draft_artifacts?: DraftArtifactDownload[]
  events?: AgentRunEvent[]
  final_output?: Record<string, unknown>
  error?: string
  metadata?: Record<string, unknown>
  created_at?: string
  updated_at?: string
}

export interface AgentRunEventsResponse {
  success: boolean
  data: AgentRunEvent[]
  count?: number
  message?: string
}

export interface CreateAgentRunPayload {
  message: string
  runtime_context?: Record<string, unknown>
  auto_execute?: boolean
}

export interface ContinueAgentRunPayload {
  approval_grant: string
  runtime_context?: Record<string, unknown>
}

export interface ObserveAgentToolPayload {
  message: string
  tool_id: string
  action: string
  params: Record<string, unknown>
  output: Record<string, unknown>
  response?: string
  source?: string
  runtime_context?: Record<string, unknown>
}

export interface AgentRunReference {
  run_id: string
  status: string
  task_id: string
}

export interface AgentTaskCapabilities {
  pause: boolean
  cancel: boolean
  retry: boolean
  approve: boolean
  resume: boolean
  evidence: boolean
}

export interface AgentApprovalGrant {
  grant: string
  run_id: string
  step_id: string
  tool_id: string
  action: string
  expires_at: number
}

export type AgentVerificationStatus = 'verified' | 'failed' | 'inconclusive' | 'pending' | 'not_required' | 'not_verified'

export interface AgentVerificationReport {
  protocol?: string
  status: AgentVerificationStatus
  accepted: boolean
  independently_verified_steps?: number
  contract_only_steps?: number
  steps: Array<Record<string, unknown>>
}

export interface AgentRunResponse extends ApiResponse<AgentRun> {
  feedback_receipt?: { request_id: string; event_id: string; artifact_version?: FeedbackArtifactVersion }
  feedback_reconciliation_required?: boolean
  feedback_target?: { turn_id: string; session_id: string }
  approval?: AgentApprovalGrant
  capabilities?: AgentTaskCapabilities
  control_command?: AgentTaskControlCommand
  execution?: AgentTaskExecution
  verification?: AgentVerificationReport
  deduplicated?: boolean
}

export interface AgentTaskControlCommand {
  command_id: string
  task_id: string
  run_id: string
  action: 'pause' | 'cancel' | 'resume'
  status: 'requested' | 'applied' | 'superseded' | 'rejected'
  requested_by?: string
  created_at?: string
  applied_at?: string
}

export interface AgentTaskExecution {
  run_id: string
  task_id: string
  user_id: string
  tenant_id?: string
  state: 'queued' | 'claimed' | 'paused' | 'blocked' | 'completed' | 'failed' | 'cancelled'
  priority: number
  available_at?: string
  lease_owner?: string
  lease_expires_at?: string
  heartbeat_at?: string
  execution_count: number
  recovery_count: number
  requested_by?: string
  last_error_code?: string
  created_at?: string
  updated_at?: string
  finished_at?: string
}

export interface AgentTaskRuntime {
  running: boolean
  max_workers: number
  active_count: number
  progress?: AgentTaskProgressOverview
  executor?: { host: string; workspace_root: string; engine: string }
}

export interface AgentTaskProgress {
  wait_reason?: 'authorization' | 'approval' | 'input'
  percent: number
  completed_units: number
  settled_units: number
  total_units: number
  current_unit: number
  stage: string
  detail: string
  status: string
  attempt: number
  indeterminate: boolean
  basis: 'steps' | 'status' | 'files'
  updated_at?: string
}

export interface AgentTaskProgressOverview {
  task_count: number
  active_count: number
  attention_count: number
  completed_count: number
  overall_percent: number
}

export interface AgentTaskSummary extends AgentStateDimensions {
  task_id: string
  user_id: string
  tenant_id?: string
  title: string
  source: string
  task_type: string
  status: string
  result_read_version?: string
  attention_state?: string
  unread_count?: number
  approval_required?: boolean
  active_run_id?: string
  root_run_id?: string
  conversation_id?: string
  workspace_id?: string
  workspace_path?: string
  workspace_isolation?: string
  attempt: number
  run_count: number
  progress?: AgentTaskProgress
  archived_at?: string
  metadata?: Record<string, unknown>
  created_at?: string
  updated_at?: string
  runs?: AgentRun[]
  history_next?: string
  active_run?: AgentRun | null
  capabilities?: AgentTaskCapabilities
  control_command?: AgentTaskControlCommand
  execution?: AgentTaskExecution
}

export interface AgentTaskListResponse extends ApiResponse<AgentTaskSummary[]> {
  count?: number
}

export interface AgentTaskResponse extends ApiResponse<AgentTaskSummary> {}

export interface AgentDeliveryManifest {
  protocol: 'xcagi.delivery.v1'
  run_id: string
  task_id: string
  scope: { user_id: string; tenant_id: string; mod_id: string }
  goal_digest: string
  verification_report_digest: string
  evidence_digest: string
  response_digest: string
  result_digest: string
  generation: number
  artifacts: { run_id: string; artifact_id: string; sha256: string; name: string; uri: string }[]
  manifest_sha256: string
}

export interface AgentDeliveryAcceptance {
  decision: 'accept' | 'reject'
  request_id: string
  manifest_sha256: string
  result_digest: string
  decided_by: string
  decided_at: string
  notes: string
  repair_requested: boolean
  repair_blocked_reason?: string
}

export interface AgentDeliveryReview {
  manifest: AgentDeliveryManifest
  acceptance: AgentDeliveryAcceptance | null
}

export interface AgentDeliveryDecision {
  decision: 'accept' | 'reject'
  request_id: string
  manifest_sha256: string
  notes: string
}

export interface CreateAgentTaskPayload {
  task_id: string
  title: string
  message?: string
  tool_id: string
  action: string
  params: Record<string, unknown>
  runtime_context?: Record<string, unknown>
}

// Limit the wait for a receipt, including session refresh and response decoding.
// Aborting a request cannot roll back a command already accepted by the server.
function postForReceipt<T>(url: string, body: unknown, timeoutMs = 15_000, activeModId?: string): Promise<T> {
  return readWithDeadline(
    signal => api.post<T>(url, body, {
      signal, timeoutMs, retry: false,
      ...(activeModId ? { headers: { 'X-XCAGI-Active-Mod-Id': activeModId } } : {}),
    }),
    timeoutMs, '任务操作回执超时，请核对原任务状态，勿重复提交。',
  )
}

function requestTaskResult<T>(url: string, body?: AgentDeliveryDecision | Record<string, never>): Promise<T> {
  const timeoutMs = 30_000
  return readWithDeadline(signal => {
    const options = { signal, timeoutMs, quiet: true, retry: false, headers: getActiveExtensionModHeaders(url) }
    return body === undefined ? api.get<T>(url, {}, options) : api.post<T>(url, body, options)
  }, timeoutMs, '任务成果回执超时，请先核对原任务状态，勿重复提交。')
}

async function controlRun<T extends AgentRun | AgentRunReference>(
  runId: string, action: 'pause' | 'resume' | 'cancel' | 'retry', body: Record<string, unknown> = {},
): Promise<ApiResponse<T>> {
  const result = await postForReceipt<ApiResponse<T>>(`/api/agent/runs/${encodeURIComponent(runId)}/${action}`, body)
  if (result?.success === false) return result
  const run = result?.data
  // A retry may create a new run. All other lifecycle commands target the original.
  if (result?.success !== true || typeof run?.run_id !== 'string' || !run.run_id.trim()
    || (action !== 'retry' && run.run_id !== runId) || typeof run.status !== 'string' || !run.status.trim()) {
    throw new Error('任务操作回执不完整或运行不符，请核对原任务状态，勿重复提交。')
  }
  return result
}

export const agentRunsApi = {
  downloadArtifact(runId: string, artifactId: string, signal?: AbortSignal): Promise<Response> {
    const url = `/api/agent/runs/${encodeURIComponent(runId)}/artifacts/${encodeURIComponent(artifactId)}`
    return signal ? api.download(url, {}, { signal, retry: false }) : api.download(url)
  },

  downloadArtifactUrl(uri: string): Promise<Response> {
    return api.download(uri)
  },

  createRun(payload: CreateAgentRunPayload): Promise<ApiResponse<AgentRun>> {
    return api.post<ApiResponse<AgentRun>>('/api/agent/runs', payload)
  },

  createTask(payload: CreateAgentTaskPayload, signal?: AbortSignal): Promise<AgentRunResponse> {
    if (signal) return api.post<AgentRunResponse>('/api/agent/tasks', payload, { signal, retry: false })
    return postForReceipt<AgentRunResponse>('/api/agent/tasks', payload, 30_000)
  },

  listTasks(params: { limit?: number; include_archived?: boolean; compact?: boolean } = {}, signal?: AbortSignal): Promise<AgentTaskListResponse> {
    // 列表轮询可省略模型请求日志，打开任务详情时仍读取完整记录。
    return api.get<AgentTaskListResponse>('/api/agent/tasks', params, {
      timeoutMs: 30_000, quiet: true, ...(signal ? { signal, retry: false } : {}),
    })
  },

  getTask(taskId: string, historyBefore?: string, signal?: AbortSignal): Promise<AgentTaskResponse> {
    return api.get<AgentTaskResponse>(`/api/agent/tasks/${encodeURIComponent(taskId)}`, historyBefore ? { history_before: historyBefore } : {}, { timeoutMs: 30_000, quiet: true, retry: false, signal })
  },

  markTaskRead(taskId: string, observedVersion: string): Promise<AgentTaskResponse> {
    return postForReceipt<AgentTaskResponse>(`/api/agent/tasks/${encodeURIComponent(taskId)}/read`, { observed_version: observedVersion })
  },

  getTaskDelivery(taskId: string): Promise<ApiResponse<AgentDeliveryReview>> {
    const url = `/api/agent/tasks/${encodeURIComponent(taskId)}/delivery`
    return requestTaskResult<ApiResponse<AgentDeliveryReview>>(url)
  },

  decideTaskDelivery(taskId: string, decision: AgentDeliveryDecision): Promise<ApiResponse<AgentDeliveryReview>> {
    const url = `/api/agent/tasks/${encodeURIComponent(taskId)}/delivery`
    return requestTaskResult<ApiResponse<AgentDeliveryReview>>(url, decision)
  },

  getTaskRuntime(signal?: AbortSignal): Promise<ApiResponse<AgentTaskRuntime>> {
    return api.get<ApiResponse<AgentTaskRuntime>>('/api/agent/task-runtime', {}, { timeoutMs: 30_000, quiet: true, retry: false, signal })
  },

  taskEventStreamPath(): string {
    return '/api/agent/tasks/events/stream'
  },

  async archiveTask(taskId: string): Promise<AgentTaskResponse> {
    const result = await postForReceipt<AgentTaskResponse>(`/api/agent/tasks/${encodeURIComponent(taskId)}/archive`, {})
    if (result?.success !== true || result.data?.task_id !== taskId || typeof result.data.archived_at !== 'string' || !result.data.archived_at.trim()) {
      throw new Error('未取得该任务的归档回执，请刷新核对。')
    }
    return result
  },

  observeTool(payload: ObserveAgentToolPayload, signal?: AbortSignal): Promise<ApiResponse<AgentRunReference>> {
    return api.post<ApiResponse<AgentRunReference>>('/api/agent/runs/observed-tool', payload, { signal, retry: false, timeoutMs: 15_000 })
  },

  continueRun(runId: string, payload: ContinueAgentRunPayload, activeModId?: string): Promise<AgentRunResponse> {
    const url = `/api/agent/runs/${encodeURIComponent(runId)}/continue`
    return postForReceipt<AgentRunResponse>(url, payload, 30_000, activeModId)
  },

  answerClarification(runId: string, payload: { step_id: string; parameters: Record<string, unknown>; file_upload_id?: string }): Promise<AgentRunResponse> {
    return postForReceipt<AgentRunResponse>(`/api/agent/runs/${encodeURIComponent(runId)}/clarification`, payload)
  },

  pauseRun(runId: string): Promise<ApiResponse<AgentRun>> {
    return controlRun<AgentRun>(runId, 'pause')
  },

  cancelRun(runId: string): Promise<ApiResponse<AgentRun>> {
    return controlRun<AgentRun>(runId, 'cancel')
  },

  resumeRun(runId: string, runtimeContext: Record<string, unknown> = {}): Promise<ApiResponse<AgentRun>> {
    return controlRun<AgentRun>(runId, 'resume', { runtime_context: runtimeContext })
  },

  sendQueuedFeedback(runId: string, turnId: string, message: string, requestId: string, artifactVersion?: FeedbackArtifactVersion, signal?: AbortSignal) {
    const url = `/api/agent/runs/${encodeURIComponent(runId)}/resume`
    return api.post<AgentRunResponse>(
      url, { request_id: requestId, message, runtime_context: { queued_feedback_for_turn: turnId, ...(artifactVersion ? { artifact_version: artifactVersion } : {}) } },
      { timeoutMs: 15_000, quiet: true, retry: false, signal, headers: getActiveExtensionModHeaders(url) },
    )
  },

  retryRun(runId: string): Promise<ApiResponse<AgentRunReference>> {
    return controlRun<AgentRunReference>(runId, 'retry')
  },

  verifyRun(runId: string): Promise<AgentRunResponse> {
    const url = `/api/agent/runs/${encodeURIComponent(runId)}/verify`
    return requestTaskResult<AgentRunResponse>(url, {})
  },

  getRun(runId: string, signal?: AbortSignal, feedbackRequestId?: string): Promise<AgentRunResponse> {
    const url = `/api/agent/runs/${encodeURIComponent(runId)}`
    const headers = getActiveExtensionModHeaders(url)
    return api.get<AgentRunResponse>(url, feedbackRequestId ? { feedback_request_id: feedbackRequestId } : {}, { timeoutMs: 30_000, quiet: true,
      ...(Object.keys(headers).length ? { headers } : {}), ...(signal ? { signal } : {}) })
  },

  listRuns(params: { limit?: number; compact?: boolean } = {}, signal?: AbortSignal): Promise<ApiResponse<AgentRun[]>> {
    return api.get<ApiResponse<AgentRun[]>>('/api/agent/runs', params, {
      timeoutMs: 30_000, quiet: true, ...(signal ? { signal, retry: false } : {}),
    })
  },

  listEvents(runId: string, params: { after_event_id?: string } = {}, signal?: AbortSignal): Promise<AgentRunEventsResponse> {
    return api.get<AgentRunEventsResponse>(`/api/agent/runs/${encodeURIComponent(runId)}/events`, params, {
      timeoutMs: 30_000, quiet: true, ...(signal ? { signal, retry: false } : {}),
    })
  },

  eventStreamPath(runId: string, afterEventId?: string): string {
    const base = `/api/agent/runs/${encodeURIComponent(runId)}/events/stream`
    return afterEventId ? `${base}?after_event_id=${encodeURIComponent(afterEventId)}` : base
  },
}

export default agentRunsApi
