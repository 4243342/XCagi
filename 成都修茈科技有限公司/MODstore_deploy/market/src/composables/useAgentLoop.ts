/**
 * 统一 SSE Agent 循环消费层。
 *
 * 把四种后端事件源（employee-draft / script-workflow / vibe-code / mod-session）
 * 抽象为统一的 AgentRun，写入 useWorkbenchStore。
 *
 * 每种 source 有不同的 endpoint 和事件 schema，内部分流解析后对外暴露一致的接口。
 */

import { watch } from 'vue'
import { req } from '../api/shared'
import { getAccessToken } from '../infrastructure/storage/tokenStore'
import { useWorkbenchStore } from '../stores/workbench'
import type { AgentRun, AgentEvent, AgentEventStatus, AgentRunSource } from '../stores/workbench'

function uid(): string {
  return Math.random().toString(36).slice(2) + Date.now().toString(36)
}


export interface PendingEmployeeDraft {
  jobId: string
  brief: string
  startedAt: number
}

const PENDING_DRAFT_KEY = 'xcagi_employee_draft_job_v1'
const PENDING_DRAFT_TTL_MS = 2 * 60 * 60 * 1000

function savePendingEmployeeDraft(pending: PendingEmployeeDraft) {
  if (typeof localStorage === 'undefined') return
  try {
    localStorage.setItem(PENDING_DRAFT_KEY, JSON.stringify(pending))
  } catch {
    /* private mode / quota */
  }
}

export function clearPendingEmployeeDraft() {
  if (typeof localStorage === 'undefined') return
  try {
    localStorage.removeItem(PENDING_DRAFT_KEY)
  } catch {
    /* ignore */
  }
}

export function loadPendingEmployeeDraft(): PendingEmployeeDraft | null {
  if (typeof localStorage === 'undefined') return null
  try {
    const raw = localStorage.getItem(PENDING_DRAFT_KEY)
    if (!raw) return null
    const data = JSON.parse(raw) as Partial<PendingEmployeeDraft>
    if (!data?.jobId || typeof data.jobId !== 'string') return null
    if (data.startedAt && Date.now() - data.startedAt > PENDING_DRAFT_TTL_MS) {
      clearPendingEmployeeDraft()
      return null
    }
    return { jobId: data.jobId, brief: String(data.brief || ''), startedAt: Number(data.startedAt || Date.now()) }
  } catch {
    return null
  }
}

function createEmployeeDraftJobId(): string {
  const c = (globalThis as unknown as { crypto?: { randomUUID?: () => string } }).crypto
  if (c && typeof c.randomUUID === 'function') return `ed-${c.randomUUID()}`
  return `ed-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`
}

function abortError(): Error {
  const err = new Error('已停止等待')
  err.name = 'AbortError'
  return err
}


function isResumableDraftError(e: unknown): boolean {
  const err = e as Error & { status?: number }
  if (!err) return false
  if (Number(err.status || 0) > 0) return false
  const msg = String(err.message || '')
  if (msg === '无法读取 SSE 流') return false
  if (err instanceof TypeError) return true
  return msg === '流意外结束'
}

function sleepAbortable(ms: number, signal: AbortSignal): Promise<void> {
  return new Promise((resolve, reject) => {
    if (signal.aborted) {
      reject(signal.reason || abortError())
      return
    }
    const timer = setTimeout(() => {
      signal.removeEventListener('abort', onAbort)
      resolve()
    }, ms)
    const onAbort = () => {
      clearTimeout(timer)
      reject(signal.reason || abortError())
    }
    signal.addEventListener('abort', onAbort, { once: true })
  })
}

async function pollEmployeeDraftJob(
  jobId: string,
  onEvent: (ev: Record<string, unknown>) => boolean,
  startIndex: number,
  signal: AbortSignal,
) {
  let idx = Math.max(0, startIndex)
  const url = `/api/workbench/employee-ai/draft/jobs/${encodeURIComponent(jobId)}`
  while (true) {
    signal.throwIfAborted()
    let job: { status?: string; events?: Array<Record<string, unknown>> } | null = null
    try {
      job = await req<{ job_id: string; status: string; events: Array<Record<string, unknown>> }>(url, { signal })
    } catch (e) {
      if ((e as Error)?.name === 'AbortError') throw e
      const status = Number((e as { status?: number })?.status || 0)
      if (status === 404) {
        clearPendingEmployeeDraft()
        throw new Error('生成任务不存在或已过期，请重试')
      }
      if (status >= 400 && status < 500) {
        clearPendingEmployeeDraft()
        throw e
      }
      await sleepAbortable(3000, signal)
      continue
    }
    const events = Array.isArray(job?.events) ? job.events : []
    for (; idx < events.length; idx++) {
      if (onEvent(events[idx])) return
    }
    if (job?.status === 'done' || job?.status === 'error') return
    await sleepAbortable(2000, signal)
  }
}

function nowEvent(stage: string, label: string, payload: unknown, status: AgentEventStatus): AgentEvent {
  return { id: uid(), stage, label, payload, status, ts: Date.now() }
}

// ─── Employee-draft (6-stage SSE) ────────────────────────────────────────────

const STAGE_LABELS: Record<string, string> = {
  parse_intent: '解析意图',
  resolve_workflow: '绑定工作流',
  design_v2: '设计员工配置',
  suggest_skills: '推荐技能',
  suggest_pricing: '定价建议',
  assemble: '组装 Manifest',
  generate_code: '生成代码',
}

function applyEmployeeDraftEvent(store: ReturnType<typeof useWorkbenchStore>, runId: string, ev: Record<string, unknown>) {
  store.applyEmployeeDraftSseEvent(ev)

  const event = ev.event as string
  const stage = ev.stage as string
  const label = STAGE_LABELS[stage] ?? stage

  if (event === 'heartbeat' || event === 'review_reply' || event === 'clarification_question') {
    return
  }

  if (event === 'stage_start') {
    store.pushRunEvent(runId, nowEvent(stage, label, null, 'running'))
    return
  }
  if (event === 'stage_progress') {
    // Progress messages are non-structural; update event payload
    store.pushRunEvent(runId, nowEvent(stage, label, { message: ev.message }, 'running'))
    return
  }
  if (event === 'stage_done') {
    store.pushRunEvent(runId, nowEvent(stage, label, ev.data ?? null, 'done'))
    return
  }
  if (event === 'stage_error') {
    store.pushRunEvent(runId, nowEvent(stage, label, { error: ev.error }, 'error'))
    return
  }
  if (event === 'pipeline_done') {
    const manifest = (ev.manifest as Record<string, unknown>) ?? null
    store.finishRun(runId, 'done', manifest)
    return
  }
  if (event === 'pipeline_error') {
    store.pushRunEvent(runId, nowEvent('pipeline', '流水线错误', { error: ev.error }, 'error'))
    store.finishRun(runId, 'error', null)
  }
}

// ─── Script-workflow SSE ─────────────────────────────────────────────────────

const SCRIPT_STAGE_LABELS: Record<string, string> = {
  context: '上下文分析',
  plan: '生成计划',
  code: '编写代码',
  check: '代码检查',
  run: '执行运行',
  observe: '观察输出',
  repair: '修复错误',
  done: '完成',
  error: '错误',
}

function applyScriptWorkflowEvent(store: ReturnType<typeof useWorkbenchStore>, runId: string, ev: Record<string, unknown>) {
  const event = String(ev.event ?? ev.type ?? '')
  const label = SCRIPT_STAGE_LABELS[event] ?? event
  const status: AgentEventStatus = event === 'done' ? 'done' : event === 'error' ? 'error' : 'running'

  if (event === 'done') {
    store.pushRunEvent(runId, nowEvent(event, label, ev, 'done'))
    store.finishRun(runId, 'done', null)
    return
  }
  if (event === 'error') {
    store.pushRunEvent(runId, nowEvent(event, label, ev, 'error'))
    store.finishRun(runId, 'error', null)
    return
  }
  store.pushRunEvent(runId, nowEvent(event, label, ev, status))
}

// ─── Generic SSE reader ───────────────────────────────────────────────────────

const EVENT_WAIT_MS = 120_000

async function consumeSse(url: string, body: unknown, ctrl: AbortController, onEvent: (ev: Record<string, unknown>) => boolean) {
  const { signal } = ctrl
  signal.throwIfAborted()
  let timer: ReturnType<typeof setTimeout> | undefined
  function arm() {
    clearTimeout(timer)
    timer = setTimeout(() => ctrl.abort(new Error('等待工作台事件超时，执行结果尚未确认')), EVENT_WAIT_MS)
  }
  const stopped = () => rejectWait(signal.reason)
  let rejectWait: (reason: unknown) => void
  const stop = new Promise<never>((_, reject) => {
    rejectWait = reject
  })
  signal.addEventListener('abort', stopped)
  arm()
  try {
    await Promise.race([
      stop,
      readEvents(url, body, signal, (ev) => {
        if (ev.event || ev.type) arm()
        return onEvent(ev)
      }),
    ])
  } finally {
    clearTimeout(timer)
    signal.removeEventListener('abort', stopped)
    ctrl.abort()
  }
}

async function readEvents(url: string, body: unknown, signal: AbortSignal, onEvent: (ev: Record<string, unknown>) => boolean) {
  const token = getAccessToken()
  const headers: Record<string, string> = { 'Content-Type': 'application/json' }
  if (token) headers['Authorization'] = `Bearer ${token}`

  const response = await fetch(url, {
    method: 'POST',
    headers,
    body: JSON.stringify(body),
    signal,
  })

  signal.throwIfAborted()
  if (!response.ok) {
    let msg = `HTTP ${response.status}`
    try {
      const b = await response.json()
      msg = b?.detail || b?.error || msg
    } catch {
      /* ignore */
    }
    const httpError = new Error(msg) as Error & { status?: number }
    httpError.status = response.status
    throw httpError
  }

  const reader = response.body?.getReader()
  if (!reader) throw new Error('无法读取 SSE 流')

  const decoder = new TextDecoder()
  let buffer = ''
  const cancel = () => {
    void reader.cancel().catch(() => {})
  }
  signal.addEventListener('abort', cancel)
  try {
    while (true) {
      const { done, value } = await reader.read()
      signal.throwIfAborted()
      buffer += decoder.decode(value, { stream: !done })
      const lines = buffer.split('\n')
      buffer = done ? '' : (lines.pop() ?? '')
      for (const line of lines) {
        if (!line.startsWith('data:')) continue
        let ev: unknown
        try {
          ev = JSON.parse(line.slice(5))
        } catch {
          continue
        }
        if (!ev || typeof ev !== 'object' || Array.isArray(ev)) continue
        signal.throwIfAborted()
        if (onEvent(ev as Record<string, unknown>)) return
      }
      if (done) throw new Error('流意外结束')
    }
  } finally {
    signal.removeEventListener('abort', cancel)
    if (!signal.aborted) cancel()
    reader.releaseLock()
  }
}

// ─── Public API ──────────────────────────────────────────────────────────────

export function useAgentLoop() {
  const store = useWorkbenchStore()

  async function startEmployeeRun(
    brief: string,
    jobId: string,
    opts?: {
      provider?: string
      model?: string
      suggestedId?: string
      signal?: AbortSignal
      resumeOnly?: boolean
    },
  ) {
    const runId = uid()
    const run: AgentRun = {
      id: runId,
      source: 'employee-draft' as AgentRunSource,
      brief,
      status: 'running',
      events: [],
      manifest: null,
      startedAt: Date.now(),
      endedAt: null,
    }
    store.startRun(run)
    store.resetEmployeeDraftPipeline()
    store.employeeDraftStatus.phase = 'running'

    const ctrl = new AbortController()
    const stop = () => ctrl.abort()
    const unwatch = watch([() => store.target, () => store.currentRunId], stop, { flush: 'sync' })
    opts?.signal?.addEventListener('abort', stop)
    if (opts?.signal?.aborted) stop()
    let lastStageError = ''
    let sawTerminal = false
    let appliedCount = 0

    const onEvent = (ev: Record<string, unknown>) => {
      if (ev.event === 'stage_error' && ev.error) lastStageError = String(ev.error)
      if (ev.event !== 'heartbeat') appliedCount += 1
      applyEmployeeDraftEvent(store, runId, ev)
      if (ev.event === 'pipeline_done' || ev.event === 'pipeline_error') {
        sawTerminal = true
        clearPendingEmployeeDraft()
        return true
      }
      return false
    }

    function makePollSignal() {
      const pc = new AbortController()
      const onOuterAbort = () => pc.abort()
      opts?.signal?.addEventListener('abort', onOuterAbort)
      const unwatchPoll = watch(
        [() => store.target, () => store.currentRunId],
        () => {
          if (store.currentRunId !== runId) pc.abort()
        },
        { flush: 'sync' },
      )
      if (opts?.signal?.aborted) pc.abort()
      return {
        signal: pc.signal,
        cleanup: () => {
          opts?.signal?.removeEventListener('abort', onOuterAbort)
          unwatchPoll()
        },
      }
    }

    try {
      if (opts?.resumeOnly) {
        const ps = makePollSignal()
        try {
          await pollEmployeeDraftJob(jobId, onEvent, 0, ps.signal)
        } finally {
          ps.cleanup()
        }
        if (!sawTerminal) throw new Error(lastStageError || '生成未完成，请重试')
      } else {
        savePendingEmployeeDraft({ jobId, brief, startedAt: Date.now() })
        try {
          await consumeSse(
            '/api/workbench/employee-ai/draft',
            {
              brief,
              provider: opts?.provider || undefined,
              model: opts?.model || undefined,
              suggested_id: opts?.suggestedId || undefined,
              job_id: jobId,
            },
            ctrl,
            onEvent,
          )
        } catch (e: unknown) {
          if (sawTerminal) {
            /* already finished */
          } else if ((e as Error)?.name === 'AbortError' || opts?.signal?.aborted) {
            throw e
          } else if (isResumableDraftError(e)) {
            // iOS Safari / network disconnect / SSE early EOF: keep server-side job and resume by job_id
            const ps = makePollSignal()
            try {
              await pollEmployeeDraftJob(jobId, onEvent, appliedCount, ps.signal)
            } finally {
              ps.cleanup()
            }
            if (!sawTerminal) throw new Error(lastStageError || '生成未完成，请重试')
          } else {
            throw e
          }
        }
      }
    } catch (e: unknown) {
      const current = store.agentRuns.find((item) => item.id === runId)
      if (current?.status === 'running') {
        const rawMessage = (e as Error)?.name === 'AbortError' ? '已停止等待' : (e as Error)?.message || String(e)
        const message = rawMessage === '流意外结束' && lastStageError ? lastStageError : rawMessage
        if (store.currentRunId === runId && store.employeeDraftStatus.phase === 'running') {
          store.employeeDraftStatus.phase = 'error'
          store.employeeDraftStatus.fatalError = message
        }
        store.pushRunEvent(runId, nowEvent('network', message, {}, 'error'))
        store.finishRun(runId, 'error', null)
        if ((e as Error)?.name === 'AbortError') clearPendingEmployeeDraft()
      }
    } finally {
      unwatch()
      opts?.signal?.removeEventListener('abort', stop)
    }

    return { runId, abort: () => ctrl.abort() }
  }

  async function runEmployeeDraft(
    brief: string,
    opts?: { provider?: string; model?: string; suggestedId?: string; signal?: AbortSignal },
  ) {
    clearPendingEmployeeDraft()
    const jobId = createEmployeeDraftJobId()
    return startEmployeeRun(brief, jobId, opts)
  }

  async function resumeEmployeeDraft(opts?: { signal?: AbortSignal }) {
    const pending = loadPendingEmployeeDraft()
    if (!pending?.jobId) return null
    return startEmployeeRun(pending.brief || '', pending.jobId, { ...opts, resumeOnly: true })
  }

  async function runScriptWorkflow(payload: Record<string, unknown>) {
    const runId = uid()
    const run: AgentRun = {
      id: runId,
      source: 'script-workflow' as AgentRunSource,
      brief: String(payload.description || payload.brief || '脚本工作流'),
      status: 'running',
      events: [],
      manifest: null,
      startedAt: Date.now(),
      endedAt: null,
    }
    store.startRun(run)

    const ctrl = new AbortController()
    try {
      await consumeSse('/api/script-workflows/sessions', payload, ctrl, (ev) => {
        applyScriptWorkflowEvent(store, runId, ev)
        const event = ev.event ?? ev.type
        return event === 'done' || event === 'error'
      })
    } catch (e: unknown) {
      store.pushRunEvent(runId, nowEvent('network', '网络错误', { error: String(e) }, 'error'))
      store.finishRun(runId, 'error', null)
    }

    return { runId, abort: () => ctrl.abort() }
  }

  return { runEmployeeDraft, resumeEmployeeDraft, runScriptWorkflow }
}
