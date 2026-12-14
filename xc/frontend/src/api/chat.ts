import { clientShellRequestHeaders, withClientShellHeaders } from '@/utils/clientShell'
import { readWithDeadline } from '@/utils/readDeadline'
import { api, buildFullApiUrl } from './core'
import { readCurrentMarketAccessToken } from './marketAccount'
import { readCsrfTokenFromCookie } from '@/utils/csrfCookie'
import type { RequestOptions } from './core'
import type { ApiResponse } from '@/types/api'
import type { ChatRequest, ChatResponse, ChatSession } from '@/types/chat'
import type { ChatModelRoute } from '@/utils/chatModelRoute'
import { readPlannerSseResponse, resolveChatStreamPath, type PlannerSseEvent } from '@/utils/chatSseStream'
import { createTraceId } from '@/utils/networkStability'
import { asRecord, asString } from '@/utils/typeGuards'
import { getActiveExtensionModHeaders } from '@/utils/apiBase'
import {
  resolvePlannerChatBatchPath,
  resolvePlannerChatPath,
  resolvePlannerIntentTestPath,
} from '@/utils/plannerChatPaths'

export type { PlannerSseEvent }

interface ChatContextParams {
  user_id?: string
  source?: string
  mode?: string
  [key: string]: string | undefined
}

export type ChatStreamRequestInit = RequestInit

function readMarketBearerHeader(): Record<string, string> {
  const token = readCurrentMarketAccessToken()
  if (!token) return {}
  return { Authorization: token.toLowerCase().startsWith('bearer ') ? token : `Bearer ${token}` }
}

/**
 * Planner 请求可能同时携带市场授权 Bearer 和本地桌面会话。市场 Bearer 不是本地
 * FastAPI 可验证的 access/session token，不能据此跳过双提交 CSRF；只要同源 Cookie
 * 中已有令牌，就显式带上对应请求头。
 */
function withChatCsrfHeader(headers: Record<string, string>): Record<string, string> {
  const hasCsrfHeader = Object.entries(headers).some(([key, value]) => key.toLowerCase() === 'x-csrf-token' && String(value || '').trim())
  if (hasCsrfHeader) return headers
  const token = readCsrfTokenFromCookie()
  return token ? { ...headers, 'X-CSRF-Token': token } : headers
}

function withMarketAuthorization(options: RequestOptions = {}): RequestOptions {
  const existing = options.headers as Record<string, string> | undefined
  if (existing?.Authorization || existing?.authorization) {
    return { ...options, headers: withChatCsrfHeader({ ...existing }) }
  }
  const auth = readMarketBearerHeader()
  if (!auth.Authorization) return options
  return {
    ...options,
    headers: withChatCsrfHeader({
      ...existing,
      ...auth,
    }),
  }
}

/** Planner SSE：非 2xx 时解析 JSON 错误文案 */
export async function parseChatStreamErrorResponse(res: Response, onRouteMetadata?: (value: unknown) => void): Promise<string> {
  let msg = `流式请求失败（${res.status}）`
  try {
    const ct = res.headers.get('content-type') || ''
    if (ct.includes('application/json')) {
      const j = asRecord(await res.json())
      onRouteMetadata?.(j.route_metadata || asRecord(j.detail).route_metadata)
      msg = asString(j.message || j.detail) || msg
    }
  } catch {
    /* ignore */
  }
  return msg
}

function waitForConversationChange<T>(
  submit: (options: RequestOptions) => Promise<T>,
  action: string,
  timeoutMs = 20_000,
): Promise<T> {
  return readWithDeadline(
    signal => submit({ signal, retry: false, quiet: true }),
    timeoutMs,
    `${action}结果未确认，请先刷新会话并核对原记录。`,
  )
}

function saveForReceipt(path: string, payload: unknown): Promise<ApiResponse<unknown>> {
  const timeoutMs = 20_000
  return readWithDeadline(
    signal => api.post<ApiResponse<unknown>>(path, payload, { signal, timeoutMs, retry: false }),
    timeoutMs,
    '消息保存未确认，请仅重试保存。',
  )
}

export const chatApi = {
  getModelStatus(signal?: AbortSignal): Promise<{ ok: boolean; degraded?: boolean; provider: string; model: string } & Partial<ChatModelRoute>> {
    return api.get('/api/conversation/model-status', {}, { signal, retry: false, timeoutMs: 20_000, cache: 'no-store' })
  },

  followPlatformModel(signal?: AbortSignal): Promise<{ ok: boolean }> {
    return api.put('/api/conversation/model-preference', { mode: 'platform' }, { signal, retry: false, timeoutMs: 30_000 })
  },

  sendChat(payload: ChatRequest, options: RequestOptions = {}): Promise<ApiResponse<ChatResponse>> {
    return api.post<ApiResponse<ChatResponse>>(resolvePlannerChatPath(), payload, withMarketAuthorization(options))
  },

  /**
   * 真实 Planner SSE：``POST`` + ``text/event-stream``，返回原生 ``Response``（``body`` 为流）。
   * 与 ``api.post`` 不同，不能用 JSON/blob 封装。
   */
  sendChatStream(payload: ChatRequest & Record<string, unknown>, init: ChatStreamRequestInit = {}): Promise<Response> {
    const { headers: hdr, ...rest } = init
    const url = buildFullApiUrl(resolveChatStreamPath())
    const body = JSON.stringify(payload)
    const headers = withClientShellHeaders(withChatCsrfHeader({
      'Content-Type': 'application/json',
      'X-Request-ID': createTraceId(),
      ...readMarketBearerHeader(),
      ...getActiveExtensionModHeaders(url),
      ...(hdr instanceof Headers || Array.isArray(hdr) ? Object.fromEntries(new Headers(hdr).entries()) : hdr),
    }))
    return fetch(url, {
      method: 'POST',
      credentials: 'include',
      headers,
      body,
      ...rest,
    })
  },

  resumeChatStream(turnId: string, signal?: AbortSignal, after?: string): Promise<Response> {
    const query = new URLSearchParams({ turn_id: turnId })
    if (after) query.set('after', after)
    return fetch(`${buildFullApiUrl('/api/ai/chat/stream/resume')}?${query}`, {
      method: 'GET',
      credentials: 'include',
      headers: { 'X-Request-ID': createTraceId(), ...readMarketBearerHeader(), ...getActiveExtensionModHeaders(), ...clientShellRequestHeaders() },
      cache: 'no-store',
      signal,
    })
  },

  /**
   * 发起流式对话并读完 SSE（直到 ``done`` / ``error``）。``!res.ok`` 时抛错（文案来自 JSON）。
   */
  async consumeChatStream(
    payload: ChatRequest & Record<string, unknown>,
    onEvent: (ev: PlannerSseEvent) => void,
    init: ChatStreamRequestInit = {},
  ): Promise<void> {
    const res = await chatApi.sendChatStream(payload, init)
    if (!res.ok) {
      throw new Error(await parseChatStreamErrorResponse(res))
    }
    await readPlannerSseResponse(res, onEvent)
  },

  getContext(params: ChatContextParams = {}): Promise<ApiResponse<ChatSession>> {
    return api.get<ApiResponse<ChatSession>>('/api/ai/context', params)
  },

  clearContext(data: { user_id?: string } = {}): Promise<ApiResponse<void>> {
    return api.post<ApiResponse<void>>('/api/ai/context/clear', data)
  },

  getConfig(): Promise<ApiResponse<unknown>> {
    return api.get<ApiResponse<unknown>>('/api/ai/config')
  },

  testIntent(data: unknown): Promise<ApiResponse<unknown>> {
    return api.post<ApiResponse<unknown>>(resolvePlannerIntentTestPath(), data)
  },

  /** 批量对话：多条消息一次 HTTP，按宿主契约执行。 */
  sendChatBatch(
    payload: ChatRequest & { messages: string[] },
    options: RequestOptions = {},
  ): Promise<ApiResponse<{ success: boolean; results: ChatResponse[]; count: number; batch?: boolean }>> {
    return api.post(resolvePlannerChatBatchPath(), payload, withMarketAuthorization(options))
  },

  getActiveConversation(): Promise<ApiResponse<{ conversation_id: string }>> {
    return readWithDeadline(
      signal => api.get<ApiResponse<{ conversation_id: string }>>('/api/conversations/active', {}, {
        signal, timeoutMs: 20_000, cache: 'no-store', retry: false, quiet: true,
      }),
      20_000, '读取最近会话超时',
    )
  },

  getConversations(params: Record<string, unknown> = {}, signal?: AbortSignal): Promise<ApiResponse<ChatSession[]>> {
    return api.get<ApiResponse<ChatSession[]>>('/api/conversations/sessions', params, {
      timeoutMs: 20_000, ...(signal ? { signal, retry: false, quiet: true } : {}),
    })
  },

  clearConversations(data: Record<string, unknown> = {}): Promise<ApiResponse<{ deleted: number }>> {
    return waitForConversationChange(
      options => api.post<ApiResponse<{ deleted: number }>>('/api/conversations/sessions/clear', data, options),
      '清空历史',
    )
  },

  getConversation(sessionId: string, params: { limit?: number; before_id?: number; turn_id?: string } = {}, signal?: AbortSignal): Promise<ApiResponse<ChatSession>> {
    return api.get<ApiResponse<ChatSession>>(`/api/conversations/${sessionId}`, params, {
      timeoutMs: 20_000, cache: 'no-store', ...(signal ? { signal, retry: false, quiet: true } : {}),
    })
  },

  renameConversation(sessionId: string, title: string): Promise<ApiResponse<{ success: boolean }>> {
    return waitForConversationChange(
      options => api.put<ApiResponse<{ success: boolean }>>(`/api/conversations/${sessionId}/title`, { title }, options),
      '重命名',
    )
  },

  deleteConversation(sessionId: string): Promise<ApiResponse<{ success: boolean }>> {
    return waitForConversationChange(
      options => api.delete<ApiResponse<{ success: boolean }>>(`/api/conversations/${sessionId}`, {}, options),
      '删除会话',
    )
  },

  /** 撤回业务结果后，由服务端确认截断会话。 */
  recallMessage(sessionId: string, messageId: number): Promise<ApiResponse & { deleted?: number; rolled_back?: number }> {
    return waitForConversationChange(
      options => api.post<ApiResponse & { deleted?: number; rolled_back?: number }>(
        `/api/conversations/${encodeURIComponent(sessionId)}/messages/${messageId}/recall`,
        {},
        options,
      ),
      '撤回消息及相关业务操作',
      90_000,
    )
  },

  /** 按本轮幂等键核对工具写入状态（失败卡片的「核对写入状态」）。 */
  reconcileTurn(turnId: string, signal?: AbortSignal): Promise<ApiResponse<{ success: boolean; execution?: { idempotency_key?: string; intent?: string; effect?: string; committed?: boolean; message?: string } }>> {
    return api.get<ApiResponse<{ success: boolean; execution?: { idempotency_key?: string; intent?: string; effect?: string; committed?: boolean; message?: string } }>>(
      `/api/conversations/turns/${encodeURIComponent(turnId)}/reconcile`,
      {}, { signal, cache: 'no-store', retry: false, quiet: true },
    )
  },

  retryTurnPersistence(sessionId: string, turnId: string, expectedRevision: number): Promise<ApiResponse<unknown>> {
    return saveForReceipt(`/api/conversations/${encodeURIComponent(sessionId)}/turns/${encodeURIComponent(turnId)}/persist`,
      { expected_revision: expectedRevision })
  },

  saveMessage(payload: unknown): Promise<ApiResponse<unknown>> {
    return saveForReceipt('/api/conversations/message', payload)
  },

  newConversation(data: Record<string, unknown> = {}): Promise<ApiResponse<{ session_id: string }>> {
    return api.post<ApiResponse<{ session_id: string }>>('/api/ai/conversation/new', data)
  },
}

export default chatApi
