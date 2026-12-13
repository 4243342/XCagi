import { asRecord } from '@/utils/typeGuards'
import { apiFetch } from '@/utils/apiBase'

export type CodexSuperEmployeeMessage = {
  id: string
  role: 'user' | 'assistant' | 'system'
  body: string
  created_at: string
  status?: string
  dispatch_request_id?: string
  kind?: 'dispatcher' | 'codex_result' | string
  task_id?: string
  task_status?: string
  subtask_id?: string
  device_name?: string
}

export type CodexSuperEmployeeDispatch = {
  request_id: string
  status: string
  agent_task_id?: string
  accepted?: boolean
  queued?: boolean
  device_scope?: string
  reason?: string
  outbox_path?: string
}

export type CodexSuperEmployeeApiScope = 'admin' | 'mobile'

export type CodexSuperEmployeeApiOptions = {
  scope?: CodexSuperEmployeeApiScope
}

const jsonHeaders: HeadersInit = { 'Content-Type': 'application/json' }

function codexEndpoint(scope: CodexSuperEmployeeApiScope = 'admin'): string {
  return scope === 'mobile' ? '/api/mobile/v1/admin/codex-super-employee/messages' : '/api/admin/codex-super-employee/messages'
}

export async function readSuperEmployeeJson<T = Record<string, unknown>>(res: Response): Promise<T> {
  // A gateway can return an unrelated JSON body, even one resembling a
  // successful receipt. Treat the HTTP failure before examining the payload.
  if (res.status < 200 || res.status >= 300) {
    throw Object.assign(new Error(res.status === 401 ? '未登录' : `请求失败（HTTP ${res.status}）`), { status: res.status })
  }
  const ct = res.headers.get('content-type') || ''
  if (!ct.toLowerCase().includes('application/json')) {
    throw new TypeError(`请求失败（HTTP ${res.status}）`)
  }
  return (await res.json()) as T
}

function errorMessage(value: unknown, fallback: string): string {
  return typeof value === 'string' && value.trim() ? value : fallback
}

function unwrapCodexPayload<T extends Record<string, unknown>>(
  data: T & { data?: unknown; success?: boolean; message?: unknown },
  fallback: string,
): T {
  if (data.success === false) {
    throw new Error(errorMessage(data.message, fallback))
  }
  if (data.data && typeof data.data === 'object' && !Array.isArray(data.data)) {
    const payload = data.data as T & { success?: boolean; message?: unknown }
    if (payload.success === false) {
      throw new Error(errorMessage(payload.message, fallback))
    }
    return payload
  }
  return data
}

export function superEmployeeWriteHeaders(context?: Record<string, unknown>): HeadersInit {
  const id = context?.request_id
  return typeof id === 'string' && /^[A-Za-z0-9_.-]{1,128}$/.test(id)
    ? { ...jsonHeaders, 'Idempotency-Key': id }
    : jsonHeaders
}

// The host reports success only on completion. Recognize a pending run only
// when both receipt layers agree with the submitted request and each other.
export function pendingSuperEmployeeDispatch(raw: unknown, expected: unknown): CodexSuperEmployeeDispatch | null {
  const outer = asRecord(raw)
  if (typeof expected !== 'string' || !expected.trim()) return null
  const body = outer.success === true && outer.data ? asRecord(outer.data) : outer
  const dispatch = asRecord(body.dispatch)
  if (body.success !== false || body.requires_reconciliation === true || body.error_code
    || typeof body.task_id !== 'string' || !body.task_id.trim() || body.task_id !== dispatch.agent_task_id
    || typeof body.run_id !== 'string' || !body.run_id.trim() || body.run_id !== body.agent_run_id
    || body.run_id !== dispatch.run_id || body.run_id !== dispatch.agent_run_id
    || dispatch.request_id !== expected) return null
  const state = body.execution_state
  if (state === 'waiting_approval') {
    if (body.agent_status !== 'waiting_user' || dispatch.status !== state
      || body.pending_approval !== true || body.requires_approval !== true) return null
  } else if (state === 'queued' || state === 'running') {
    if (body.pending_approval || body.requires_approval || (body.agent_status !== state
      && !(state === 'queued' && body.agent_status === 'blocked'))
      || !['accepted', 'queued', 'running'].includes(String(dispatch.status))) return null
  } else return null
  return { request_id: expected, status: state, agent_task_id: body.task_id }
}

export async function fetchCodexSuperEmployeeMessages(options: CodexSuperEmployeeApiOptions = {}): Promise<CodexSuperEmployeeMessage[]> {
  const res = await apiFetch(codexEndpoint(options.scope), { headers: jsonHeaders })
  const data = await readSuperEmployeeJson<{
    success?: boolean
    message?: string
    messages?: CodexSuperEmployeeMessage[]
    data?: { messages?: CodexSuperEmployeeMessage[] }
  }>(res)
  const payload = unwrapCodexPayload(data, '加载 Codex 对话失败')
  return payload.messages ?? []
}

export async function sendCodexSuperEmployeeMessage(
  message: string,
  context?: Record<string, unknown>,
  options: CodexSuperEmployeeApiOptions = {},
): Promise<{
  dispatch?: CodexSuperEmployeeDispatch
  message?: CodexSuperEmployeeMessage
  assistant_message?: CodexSuperEmployeeMessage
  messages: CodexSuperEmployeeMessage[]
}> {
  const res = await apiFetch(codexEndpoint(options.scope), {
    method: 'POST',
    headers: superEmployeeWriteHeaders(context),
    body: JSON.stringify({ message, context: context ?? {} }),
  })
  const data = await readSuperEmployeeJson<{
    success?: boolean
    message?: CodexSuperEmployeeMessage | string
    assistant_message?: CodexSuperEmployeeMessage
    dispatch?: CodexSuperEmployeeDispatch
    messages?: CodexSuperEmployeeMessage[]
    data?: {
      message?: CodexSuperEmployeeMessage | string
      assistant_message?: CodexSuperEmployeeMessage
      dispatch?: CodexSuperEmployeeDispatch
      messages?: CodexSuperEmployeeMessage[]
    }
  }>(res)
  const pending = res.status === 200 && pendingSuperEmployeeDispatch(data, context?.request_id)
  if (pending) return { dispatch: pending, messages: [] }
  const payload = unwrapCodexPayload(data, 'Codex 调用失败')
  return {
    dispatch: payload.dispatch,
    message: payload.message && typeof payload.message === 'object' ? payload.message : undefined,
    assistant_message: payload.assistant_message,
    messages: payload.messages ?? [],
  }
}
