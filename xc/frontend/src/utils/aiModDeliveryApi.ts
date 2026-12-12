import { readWithDeadline } from '@/utils/readDeadline'
import { apiFetch } from '@/utils/apiBase'
import { asArray, asRecord, asString } from '@/utils/typeGuards'
import { resolveChatIdentity } from '@/utils/chatStorageKeys'

export type AiModDeliveryProgress = {
  sessionId: string
  status: string
  label: string
  snapshot: Record<string, unknown>
}

export type AiModDeliveryResult = {
  sessionId: string
  modId: string
  installMessage: string
  snapshot: Record<string, unknown>
}

const AI_MOD_PATTERNS = [
  /(?:^|[，,。！？!?；;\n])\s*(?:请(?:帮我|给我|为我)?|帮我|给我|为我|我想|我需要)?(?:做|生成|创建|开发|定制)[^，,。！？!?；;：:\n]{0,18}(?:mod|模块|小程序|工具|应用|系统|审批流|工作流)(?=$|[\s，,。！？!?；;：:])/i,
  /(?:^|[，,。！？!?；;\n])\s*(?:mod|模块|审批流|工作流)(?:请|帮我|给我|为我|需要|要|的|来|\s){0,18}(?:做|生成|创建|开发|定制)(?=$|[\s，,。！？!?；;：:])/i,
]

export function aiModBriefFromChat(text: string): string {
  const brief = String(text || '').trim()
  if (brief.length < 3 || !AI_MOD_PATTERNS.some((pattern) => pattern.test(brief))) return ''
  return brief
}

export class AiModDeliveryUnconfirmed extends Error {
  constructor(stage: string, sessionId?: string) {
    super(`MOD ${stage}结果未确认。${sessionId ? '会话编号 ' + sessionId + '。' : ''}请先核对工作台和已安装列表，勿重复提交。`)
  }
}

async function deliveryReceipt(
  path: string, stage: string, timeoutMs: number, sessionId?: string, init?: RequestInit,
) {
  const unknown = new AiModDeliveryUnconfirmed(stage, sessionId)
  const { response, payload } = await readWithDeadline(async signal => {
    const response = await apiFetch(path, { ...init, signal })
    const payload = asRecord(await response.json())
    return { response, payload }
  }, timeoutMs, unknown.message).catch(() => { throw unknown })
  if (payload.success === false || (response.status >= 400 && response.status < 500 && response.status !== 408)) {
    throw new Error(asString(payload.detail || payload.message) || `HTTP ${response.status}`)
  }
  if (!response.ok || payload.success !== true) throw unknown
  return { message: asString(payload.message), data: asRecord(payload.data) }
}

function progressLabel(snapshot: Record<string, unknown>): string {
  const steps = asArray<Record<string, unknown>>(snapshot.steps)
  const running = steps.find((step) => asString(step.status) === 'running')
  if (running) return asString(running.message || running.label || running.name) || '正在生成 MOD…'
  const lastDone = [...steps].reverse().find((step) => asString(step.status) === 'done')
  return asString(lastDone?.message || lastDone?.label || lastDone?.name) || '正在生成 MOD…'
}

export async function startAiModDelivery(brief: string): Promise<{ sessionId: string }> {
  const { data } = await deliveryReceipt('/api/mod-store/ai-delivery/sessions', '创建', 100_000, undefined, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ brief }),
  })
  const sessionId = typeof data.session_id === 'string' ? data.session_id.trim() : ''
  if (!sessionId) throw new AiModDeliveryUnconfirmed('创建')
  return { sessionId }
}

export async function getAiModDeliveryProgress(sessionId: string, timeoutMs = 70_000): Promise<AiModDeliveryProgress> {
  const { data: snapshot } = await deliveryReceipt(
    `/api/mod-store/ai-delivery/sessions/${encodeURIComponent(sessionId)}`, '进度查询', timeoutMs, sessionId,
  )
  if ((snapshot.session_id !== undefined && snapshot.session_id !== sessionId)
    || typeof snapshot.status !== 'string' || !snapshot.status.trim()) {
    throw new AiModDeliveryUnconfirmed('进度查询', sessionId)
  }
  return {
    sessionId,
    status: snapshot.status,
    label: progressLabel(snapshot),
    snapshot,
  }
}

export async function installAiModDelivery(sessionId: string): Promise<{ message: string; data: Record<string, unknown> }> {
  const { message, data } = await deliveryReceipt(
    `/api/mod-store/ai-delivery/sessions/${encodeURIComponent(sessionId)}/install`, '安装', 120_000, sessionId, { method: 'POST' },
  )
  return { message: message || 'MOD 已安装', data }
}

function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => window.setTimeout(resolve, ms))
}

export async function generateAndInstallAiMod(
  brief: string,
  options: {
    intervalMs?: number
    maxRounds?: number
    onProgress?: (progress: AiModDeliveryProgress) => void
    isCurrent?: () => boolean
  } = {},
): Promise<AiModDeliveryResult> {
  const identity = resolveChatIdentity()
  const ensureCurrent = () => {
    if (identity !== resolveChatIdentity() || options.isCurrent?.() === false) throw new Error('账号或 MOD 已切换，生成会话已保留，请返回原账号继续')
  }
  ensureCurrent()
  const { sessionId } = await startAiModDelivery(brief)
  const intervalMs = Math.max(10, options.intervalMs ?? 2000)
  const maxRounds = Math.max(1, options.maxRounds ?? 300)
  const deadline = Date.now() + 600_000
  let latest: AiModDeliveryProgress | null = null
  for (let round = 0; round < maxRounds; round += 1) {
    ensureCurrent()
    const remaining = deadline - Date.now()
    if (remaining <= 0) break
    latest = await getAiModDeliveryProgress(sessionId, Math.min(70_000, remaining))
    ensureCurrent()
    options.onProgress?.(latest)
    if (latest.status === 'done') break
    if (latest.status === 'error' || latest.status === 'failed') {
      throw new Error(asString(latest.snapshot.error) || 'MOD 生成失败')
    }
    if (round + 1 < maxRounds) await sleep(Math.min(intervalMs, Math.max(0, deadline - Date.now())))
  }
  if (!latest || latest.status !== 'done') throw new AiModDeliveryUnconfirmed('生成', sessionId)
  const artifact = asRecord(latest.snapshot.artifact)
  const modId = typeof artifact.mod_id === 'string' ? artifact.mod_id.trim() : ''
  if (!modId) throw new AiModDeliveryUnconfirmed('生成', sessionId)
  ensureCurrent()
  const installed = await installAiModDelivery(sessionId)
  ensureCurrent()
  if (installed.data.id !== modId) throw new AiModDeliveryUnconfirmed('安装', sessionId)
  return {
    sessionId,
    modId,
    installMessage: installed.message,
    snapshot: latest.snapshot,
  }
}
