import { req, authHeaders, requestBlob, requestStreamBlob, requestStreamResponse as authenticatedStreamResponse } from './shared'
import { ApiError } from '../infrastructure/http/client'
import type { OrchStepLike } from '../utils/orchestrationSteps'

export interface WorkbenchSessionResponse {
  [key: string]: unknown
  session_id?: string
  status?: string
  error?: string
  intent?: string
  workflow_name?: string
  steps?: OrchStepLike[]
  artifact?: Record<string, unknown>
  script_result?: {
    outputs?: Array<{ filename: string; download_url: string }>
    stderr?: string
    stdout?: string
  }
  validate_warnings?: string[]
}

export interface KnowledgeItem {
  [key: string]: unknown
  text?: string
  content?: string
  snippet?: string
  source?: string
  document_id?: string
  filename?: string
  page_no?: number
  pageNo?: number
}

export interface KnowledgeStatusResponse extends Record<string, unknown> {
  embedding?: Record<string, unknown> & { configured?: boolean }
}

export interface KnowledgeDocumentResponse extends Record<string, unknown> {
  document?: { doc_id?: string; docId?: string }
  embedding?: Record<string, unknown>
}

export interface KnowledgeDocumentsResponse extends Record<string, unknown> {
  documents?: Array<Record<string, unknown>>
}

export interface KnowledgeRetrieveResponse extends Record<string, unknown> {
  items?: KnowledgeItem[]
  chunks?: KnowledgeItem[]
}

const requestStreamResponse = (url: string, init: RequestInit = {}) => fetch(url, init)

export const workbench = {
  workbenchWebSearch: (body: { query: string; max_results?: number; max_chars?: number }) =>
    req('/api/workbench/web-search', { method: 'POST', body: JSON.stringify(body) }),
  workbenchResearchContext: (body: unknown) => req('/api/workbench/research-context', { method: 'POST', body: JSON.stringify(body) }),
  workbenchStartSession: (body: unknown) =>
    req<WorkbenchSessionResponse>('/api/workbench/sessions', {
      method: 'POST',
      body: JSON.stringify(body),
    }),
  workbenchStartSessionWithFiles: (body: unknown, files: File[]) => {
    const fd = new FormData()
    fd.append('metadata', JSON.stringify(body || {}))
    for (const f of files || []) fd.append('files', f)
    return req<WorkbenchSessionResponse>('/api/workbench/sessions', { method: 'POST', body: fd })
  },
  workbenchStartScriptSession: (metadata: unknown, files: File[]) => {
    const fd = new FormData()
    fd.append('metadata', JSON.stringify(metadata || {}))
    for (const f of files || []) fd.append('files', f)
    return req<WorkbenchSessionResponse>('/api/workbench/script-sessions', {
      method: 'POST',
      body: fd,
    })
  },
  workbenchGetSession: (sessionId: string, signal?: AbortSignal) => {
    const path = `/api/workbench/sessions/${encodeURIComponent(sessionId)}`
    return signal ? req<WorkbenchSessionResponse>(path, { signal }) : req<WorkbenchSessionResponse>(path)
  },
  streamEmployeeAiDraft: (brief: string, opts?: { provider?: string; model?: string; suggestedId?: string }) =>
    requestStreamResponse('/api/workbench/employee-ai/draft', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', ...authHeaders() },
      body: JSON.stringify({
        brief,
        provider: opts?.provider || undefined,
        model: opts?.model || undefined,
        suggested_id: opts?.suggestedId || undefined,
      }),
    }),
  employeeAiDraftJob: (jobId: string) =>
    req<{ job_id: string; status: string; events: Array<Record<string, unknown>> }>(
      `/api/workbench/employee-ai/draft/jobs/${encodeURIComponent(jobId)}`,
    ),
  employeeAiDraftHistory: (limit = 30) =>
    req<{
      ok: boolean
      items: Array<{
        id: string
        brief: string
        suggested_id: string
        name: string
        role: string
        version?: string
        created_at: number
      }>
    }>(`/api/workbench/employee-ai/draft/history?limit=${encodeURIComponent(String(limit))}`),
  employeeAiDraftHistoryItem: (historyId: string) =>
    req<{
      ok: boolean
      id: string
      brief: string
      suggested_id: string
      name: string
      role: string
      created_at: number
      manifest: Record<string, unknown> | null
      events: Array<Record<string, unknown>>
    }>(`/api/workbench/employee-ai/draft/history/${encodeURIComponent(historyId)}`),
  refineSystemPrompt: (body: { current_prompt: string; instruction: string; role_context?: string; provider?: string; model?: string }) =>
    req<{ improved_prompt?: string; diff_explanation?: string }>('/api/workbench/employee-ai/refine-prompt', {
      method: 'POST',
      body: JSON.stringify(body),
    }),
  workbenchEdgeTts: (text: string, voice?: string, rate?: number) =>
    requestBlob('/api/workbench/tts/edge', {
      method: 'POST',
      body: JSON.stringify({
        text,
        ...(voice ? { voice } : {}),
        ...(rate != null && Number.isFinite(rate) ? { rate } : {}),
      }),
    }),
  workbenchEdgeTtsStream: (text: string, voice?: string, rate?: number) =>
    requestStreamBlob('/api/workbench/tts/edge/stream', {
      method: 'POST',
      body: JSON.stringify({
        text,
        ...(voice ? { voice } : {}),
        ...(rate != null && Number.isFinite(rate) ? { rate } : {}),
      }),
    }),
  listStudioAssets: (params?: { offset?: number; limit?: number }) => {
    const o = params?.offset ?? 0
    const l = params?.limit ?? 50
    return req(`/api/workbench/studio-assets?offset=${encodeURIComponent(String(o))}&limit=${encodeURIComponent(String(l))}`)
  },
  uploadStudioAsset: (file: File, opts?: { kind?: string; metadata?: Record<string, unknown> }) => {
    const form = new FormData()
    form.append('file', file)
    if (opts?.kind) form.append('kind', opts.kind)
    if (opts?.metadata && Object.keys(opts.metadata).length) form.append('metadata', JSON.stringify(opts.metadata))
    return req('/api/workbench/studio-assets', { method: 'POST', body: form })
  },
  deleteStudioAsset: (id: number) => req(`/api/workbench/studio-assets/${encodeURIComponent(String(id))}`, { method: 'DELETE' }),
  patchStudioAssetMetadata: (id: number, metadata: Record<string, unknown>) =>
    req(`/api/workbench/studio-assets/${encodeURIComponent(String(id))}`, {
      method: 'PATCH',
      body: JSON.stringify({ metadata }),
    }),
  downloadStudioAssetBlob: (id: number) => requestBlob(`/api/workbench/studio-assets/${encodeURIComponent(String(id))}/file`),
}

export const knowledge = {
  knowledgeStatus: () => req<KnowledgeStatusResponse>('/api/knowledge/status'),
  knowledgeListDocuments: () => req<KnowledgeDocumentsResponse>('/api/knowledge/documents'),
  knowledgeUploadDocument: (file: File, opts?: { embeddingProvider?: string; embeddingModel?: string }) => {
    const form = new FormData()
    form.append('file', file)
    if (opts?.embeddingProvider) form.append('embedding_provider', opts.embeddingProvider)
    if (opts?.embeddingModel) form.append('embedding_model', opts.embeddingModel)
    return req<KnowledgeDocumentResponse>('/api/knowledge/documents', {
      method: 'POST',
      body: form,
    })
  },
  knowledgeDeleteDocument: (docId: string) => req(`/api/knowledge/documents/${encodeURIComponent(docId)}`, { method: 'DELETE' }),
  knowledgeExtractText: (file: File) => {
    const form = new FormData()
    form.append('file', file)
    return req<{ text?: string }>('/api/knowledge/extract-text', {
      method: 'POST',
      body: form,
      timeoutMs: 600_000,
    })
  },
  knowledgeSearch: (query: string, limit = 6, opts?: { embeddingProvider?: string; embeddingModel?: string }) =>
    req<KnowledgeRetrieveResponse>('/api/knowledge/search', {
      method: 'POST',
      body: JSON.stringify({
        query,
        limit,
        embedding_provider: opts?.embeddingProvider,
        embedding_model: opts?.embeddingModel,
      }),
    }),
  knowledgeV2Status: () => req('/api/knowledge/v2/status'),
  knowledgeV2ListCollections: (params?: { ownerKind?: string; ownerId?: string }) => {
    const qs: string[] = []
    if (params?.ownerKind) qs.push(`owner_kind=${encodeURIComponent(params.ownerKind)}`)
    if (params?.ownerId !== undefined && params?.ownerId !== null) qs.push(`owner_id=${encodeURIComponent(String(params.ownerId))}`)
    const suffix = qs.length ? `?${qs.join('&')}` : ''
    return req(`/api/knowledge/v2/collections${suffix}`)
  },
  knowledgeV2CreateCollection: (body: {
    owner_kind?: string
    owner_id?: string
    name: string
    description?: string
    visibility?: string
    embedding_model?: string
    embedding_dim?: number
  }) => req('/api/knowledge/v2/collections', { method: 'POST', body: JSON.stringify(body) }),
  knowledgeV2UpdateCollection: (id: number, body: { name?: string; description?: string; visibility?: string }) =>
    req(`/api/knowledge/v2/collections/${encodeURIComponent(String(id))}`, {
      method: 'PATCH',
      body: JSON.stringify(body),
    }),
  knowledgeV2DeleteCollection: (id: number) => req(`/api/knowledge/v2/collections/${encodeURIComponent(String(id))}`, { method: 'DELETE' }),
  knowledgeV2ListDocuments: (id: number) => req(`/api/knowledge/v2/collections/${encodeURIComponent(String(id))}/documents`),
  knowledgeV2UploadDocument: (id: number, file: File, opts?: { embeddingProvider?: string; embeddingModel?: string }) => {
    const form = new FormData()
    form.append('file', file)
    if (opts?.embeddingProvider) form.append('embedding_provider', opts.embeddingProvider)
    if (opts?.embeddingModel) form.append('embedding_model', opts.embeddingModel)
    return req(`/api/knowledge/v2/collections/${encodeURIComponent(String(id))}/documents`, {
      method: 'POST',
      body: form,
    })
  },
  knowledgeV2DeleteDocument: (id: number, docId: string) =>
    req(`/api/knowledge/v2/collections/${encodeURIComponent(String(id))}/documents/${encodeURIComponent(docId)}`, { method: 'DELETE' }),
  knowledgeV2ShareCollection: (id: number, body: { grantee_kind: string; grantee_id: string; permission?: string }) =>
    req(`/api/knowledge/v2/collections/${encodeURIComponent(String(id))}/share`, {
      method: 'POST',
      body: JSON.stringify(body),
    }),
  knowledgeV2Unshare: (id: number, membershipId: number) =>
    req(`/api/knowledge/v2/collections/${encodeURIComponent(String(id))}/share/${encodeURIComponent(String(membershipId))}`, {
      method: 'DELETE',
    }),
  knowledgeV2Retrieve: (body: {
    query: string
    top_k?: number
    min_score?: number
    employee_id?: string | null
    workflow_id?: number | null
    org_id?: string | null
    collection_ids?: number[]
    embedding_provider?: string | null
    embedding_model?: string | null
  }) =>
    req<KnowledgeRetrieveResponse>('/api/knowledge/v2/retrieve', {
      method: 'POST',
      body: JSON.stringify(body),
    }),
}

export const openApiConnectors = {
  openApiListConnectors: () => req('/api/openapi-connectors/'),
  openApiGetConnector: (id: number | string) => req(`/api/openapi-connectors/${encodeURIComponent(String(id))}`),
  openApiImportConnector: (payload: unknown) => req('/api/openapi-connectors/import', { method: 'POST', body: JSON.stringify(payload) }),
  openApiDeleteConnector: (id: number | string) => req(`/api/openapi-connectors/${encodeURIComponent(String(id))}`, { method: 'DELETE' }),
  openApiSaveCredentials: (id: number | string, authType: string, config: unknown) =>
    req(`/api/openapi-connectors/${encodeURIComponent(String(id))}/credentials`, {
      method: 'PUT',
      body: JSON.stringify({ auth_type: authType, config }),
    }),
  openApiDeleteCredentials: (id: number | string) =>
    req(`/api/openapi-connectors/${encodeURIComponent(String(id))}/credentials`, {
      method: 'DELETE',
    }),
  openApiToggleOperation: (id: number | string, operationId: string, enabled: boolean) =>
    req(`/api/openapi-connectors/${encodeURIComponent(String(id))}/operations/${encodeURIComponent(operationId)}`, {
      method: 'PATCH',
      body: JSON.stringify({ enabled }),
    }),
  openApiTestOperation: (id: number | string, operationId: string, payload: unknown) =>
    req(`/api/openapi-connectors/${encodeURIComponent(String(id))}/operations/${encodeURIComponent(operationId)}/test`, {
      method: 'POST',
      body: JSON.stringify(payload || {}),
    }),
  openApiPublishWorkflowNode: (id: number | string, payload: unknown) =>
    req(`/api/openapi-connectors/${encodeURIComponent(String(id))}/publish-workflow-node`, {
      method: 'POST',
      body: JSON.stringify(payload || {}),
    }),
  openApiListLogs: (id: number | string, limit = 50, offset = 0) =>
    req(`/api/openapi-connectors/${encodeURIComponent(String(id))}/logs?limit=${limit}&offset=${offset}`),
}

export interface CustomerServiceIntakeConfirmation {
  source_message_id: number
  kind: 'invalid' | 'out_of_scope'
}

export interface CustomerServiceIssueDecision {
  decision: 'resolved' | 'reopen'
  note: string
  idempotency_key: string
}

export const customerService = {
  customerServiceChat: (payload: {
    message: string
    session_id?: number | null
    context?: Record<string, unknown>
    image_data_url?: string
    intake_confirmation?: CustomerServiceIntakeConfirmation
  }) =>
    req('/api/customer-service/chat', {
      method: 'POST',
      body: JSON.stringify(payload),
      // 后端建单后的 incident 派发已异步；前端仍加超时，避免「处理中…」永久卡住
      timeoutMs: 30_000,
    }),
  customerServiceSessions: () => req('/api/customer-service/sessions', { timeoutMs: 15_000 }),
  customerServiceSessionDetail: (id: number | string) =>
    req(`/api/customer-service/sessions/${encodeURIComponent(String(id))}`, { timeoutMs: 15_000 }),
  customerServiceTickets: (status = '') =>
    req(`/api/customer-service/tickets${status ? `?status=${encodeURIComponent(status)}` : ''}`, {
      timeoutMs: 15_000,
    }),
  customerServiceTicketDetail: (id: number | string) =>
    req(`/api/customer-service/tickets/${encodeURIComponent(String(id))}`, { timeoutMs: 15_000 }),
  customerServiceTicketTranscript: (id: number | string, beforeId?: number, signal?: AbortSignal) => {
    const cursor = beforeId === undefined ? '' : `&transcript_before_id=${encodeURIComponent(String(beforeId))}`
    return req(`/api/customer-service/tickets/${encodeURIComponent(String(id))}?include_transcript=true${cursor}`, {
      timeoutMs: 15_000,
      ...(signal ? { signal } : {}),
    })
  },
  customerServiceTicketTranscriptImage: (id: number | string, messageId: number, signal: AbortSignal) =>
    requestBlob(
      `/api/customer-service/tickets/${encodeURIComponent(String(id))}?transcript_image_message_id=${encodeURIComponent(String(messageId))}`,
      {
        method: 'GET',
        signal,
      },
    ),
  customerServiceIssueDecision: (id: number, payload: CustomerServiceIssueDecision) =>
    req(`/api/customer-service/issues/${encodeURIComponent(String(id))}/decision`, {
      method: 'POST',
      body: JSON.stringify(payload),
      timeoutMs: 15_000,
    }),
  customerServiceActions: (ticketId?: number | string) =>
    req(`/api/customer-service/actions${ticketId ? `?ticket_id=${encodeURIComponent(String(ticketId))}` : ''}`, {
      timeoutMs: 15_000,
    }),
  customerServiceStandards: () => req('/api/customer-service/standards', { timeoutMs: 15_000 }),
  customerServiceCreateStandard: (payload: unknown) =>
    req('/api/customer-service/standards', { method: 'POST', body: JSON.stringify(payload || {}) }),
  customerServiceUpdateStandard: (id: number | string, payload: unknown) =>
    req(`/api/customer-service/standards/${encodeURIComponent(String(id))}`, {
      method: 'PUT',
      body: JSON.stringify(payload || {}),
    }),
  customerServiceIntegrations: () => req('/api/customer-service/integrations'),
  customerServiceCreateIntegration: (payload: unknown) =>
    req('/api/customer-service/integrations', {
      method: 'POST',
      body: JSON.stringify(payload || {}),
    }),
  customerServiceUpdateIntegration: (id: number | string, payload: unknown) =>
    req(`/api/customer-service/integrations/${encodeURIComponent(String(id))}`, {
      method: 'PUT',
      body: JSON.stringify(payload || {}),
    }),
}

type CorpChatPayload = {
  messages: Array<{ role: string; content: unknown }>
  page_id?: string
  page_context?: string
  max_tokens?: number
  visitor_id?: string
  visitor_label?: string
}

const CORP_PROGRESS_LABELS: Record<string, string> = {
  connected: '咨询服务已连接',
  received: '已收到需求，正在识别问题',
  context: '正在查阅产品与业务资料',
  planning: '正在分析需求并设计企业方案',
  matching: '正在匹配模块、员工并核对配置',
  answering: '正在生成答复',
  retrying: '正在重新生成完整答复',
  validating: '正在核对答复完整性',
}

async function withConsultationDeadline<T>(caller: AbortSignal | undefined, ms: number,
  run: (signal: AbortSignal) => Promise<T>): Promise<T> {
  caller?.throwIfAborted()
  const controller = new AbortController()
  let rejectWait!: (reason: unknown) => void
  const cancelled = new Promise<never>((_, reject) => { rejectWait = reject })
  const stop = (reason: unknown) => {
    rejectWait(reason)
    controller.abort(reason)
  }
  const abort = () => stop(caller?.reason)
  caller?.addEventListener('abort', abort, { once: true })
  const timer = setTimeout(() => stop(new ApiError('本轮咨询超时，请重试。', 408)), ms)
  try {
    return await Promise.race([cancelled, run(controller.signal)])
  } finally {
    clearTimeout(timer)
    caller?.removeEventListener('abort', abort)
    controller.abort()
  }
}

async function streamCorpChat(
  payload: CorpChatPayload,
  onProgress?: (message: string) => void,
  onContent?: (text: string) => void,
  signal?: AbortSignal,
): Promise<unknown> {
  return withConsultationDeadline(signal, 105_000, async requestSignal => {
    const response = await authenticatedStreamResponse('/api/agent/butler/corp-chat/stream', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', Accept: 'text/event-stream' },
      body: JSON.stringify(payload),
      signal: requestSignal,
    })
    if (requestSignal.aborted) {
      void response.body?.cancel().catch(() => undefined)
      requestSignal.throwIfAborted()
    }
    if (!response.headers.get('content-type')?.includes('text/event-stream') || !response.body) {
      throw new ApiError('咨询服务没有返回事件流', 503)
    }
    const reader = response.body.getReader()
    const cancelRead = () => { void reader.cancel().catch(() => undefined) }
    requestSignal.addEventListener('abort', cancelRead, { once: true })
    const decoder = new TextDecoder()
    let content = ''
    let buffer = ''
    try {
      while (true) {
        const { done, value } = await reader.read()
        requestSignal.throwIfAborted()
        buffer += decoder.decode(value, { stream: !done })
        let boundary: RegExpExecArray | null
        while ((boundary = /\r?\n\r?\n/.exec(buffer))) {
          requestSignal.throwIfAborted()
          const frame = buffer.slice(0, boundary.index)
          buffer = buffer.slice(boundary.index + boundary[0].length)
          const data = frame.split(/\r?\n/).filter(line => line.startsWith('data:')).map(line => line.slice(5).trimStart()).join('\n')
          if (!data) continue
          const event = JSON.parse(data)
          if (event.type === 'progress') {
            const label = CORP_PROGRESS_LABELS[event.phase]
            if (label && Number.isFinite(event.elapsed_seconds) && event.elapsed_seconds >= 0) {
              onProgress?.(label + ' · ' + Math.floor(event.elapsed_seconds) + ' 秒')
            }
          } else if (event.type === 'delta' && typeof event.text === 'string') {
            content += event.text
            onContent?.(content)
          } else if (event.type === 'reset') {
            content = ''
            onContent?.(content)
          } else if (event.type === 'result' && event.result && typeof event.result === 'object') {
            return event.result
          } else if (event.type === 'error') {
            throw new ApiError('本轮咨询未完成', Number(event.status) || 503, { detail: event.detail })
          }
        }
        if (done) break
      }
    } finally {
      requestSignal.removeEventListener('abort', cancelRead)
      reader.releaseLock()
    }
    throw new ApiError('本轮未收到完整答复，请重试。', 503, { detail: '本轮未收到完整答复，请重试。' })
  })
}

export const butler = {
  agentCorpChat: (
    payload: CorpChatPayload,
    onProgress?: (message: string) => void,
    onContent?: (text: string) => void,
    signal?: AbortSignal,
  ) => onProgress || onContent
    ? streamCorpChat(payload, onProgress, onContent, signal)
    : withConsultationDeadline(signal, 100_000, requestSignal =>
      req('/api/agent/butler/corp-chat', { method: 'POST', body: JSON.stringify(payload), timeoutMs: 100_000, signal: requestSignal })),
  agentCorpIntakeFill: (payload: { message: string; current_draft?: Record<string, unknown>; page_summary?: string; advisor_context?: string }, signal?: AbortSignal) =>
    withConsultationDeadline(signal, 12_000, requestSignal =>
      req('/api/agent/butler/corp-intake-fill', { method: 'POST', body: JSON.stringify(payload), signal: requestSignal })),
  agentButlerChat: (payload: { messages: unknown[]; request_id: string; conversation_id?: number | null; page_context?: string }, signal?: AbortSignal) =>
    req('/api/agent/butler/chat', { method: 'POST', body: JSON.stringify(payload), signal }),
  agentButlerChatStream: (payload: { messages: unknown[]; request_id: string; conversation_id?: number | null; page_context?: string }, signal?: AbortSignal) =>
    requestStreamResponse('/api/agent/butler/chat/stream', {
      method: 'POST',
      signal,
      headers: {
        'Content-Type': 'application/json',
        Accept: 'text/event-stream',
        ...authHeaders(),
      },
      body: JSON.stringify(payload),
    }),
  csSsotRetrieve: (payload: { query: string; top_k?: number }) =>
    req<KnowledgeRetrieveResponse>('/api/agent/butler/cs-ssot/retrieve', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  listButlerSkills: (signal?: AbortSignal) => signal ? req('/api/agent/butler/skills', { signal }) : req('/api/agent/butler/skills'),
  recordButlerAction: (payload: {
    route: string
    action: string
    args?: Record<string, unknown>
    risk: string
    status: 'success' | 'failed' | 'cancelled'
  }) => req('/api/agent/butler/actions', { method: 'POST', body: JSON.stringify(payload) }),
  updateButlerSkillActive: (id: number | string, isActive: boolean, signal?: AbortSignal) =>
    req(`/api/agent/butler/skills/${encodeURIComponent(String(id))}`, {
      ...(signal ? { signal } : {}),
      method: 'PATCH',
      body: JSON.stringify({ is_active: isActive }),
    }),
  butlerOrchestrateStart: (payload: {
    target_type: 'mod' | 'workflow' | 'employee'
    target_id: string
    brief: string
    scope?: string
    focus_paths?: string[]
    with_snapshot?: boolean
    provider?: string
    model?: string
  }, signal?: AbortSignal) => req('/api/agent/butler/orchestrate', { method: 'POST', body: JSON.stringify(payload), signal }),
  butlerAllHandsReportStartSession: (payload: {
    employee_ids?: string[]
    with_research?: boolean
    max_employees?: number
    concurrency?: number
    user_question?: string
    synthesize?: boolean
  }, signal?: AbortSignal) =>
    req('/api/agent/butler/all-hands-report/sessions', {
      signal,
      method: 'POST',
      body: JSON.stringify(payload || {}),
    }),
  butlerAllHandsReport: (payload: {
    employee_ids?: string[]
    with_research?: boolean
    max_employees?: number
    concurrency?: number
    user_question?: string
    synthesize?: boolean
  }) =>
    req('/api/agent/butler/all-hands-report', {
      method: 'POST',
      body: JSON.stringify(payload || {}),
    }),
}
