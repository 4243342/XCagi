import { requiresTurnReconciliation } from '@/composables/chat-orchestration/chatOrchestrationShared'
import type { UiChatMessage } from '@/types/chat-ui'
import { asRecord } from '@/utils/typeGuards'

export type ChatExecutionRecord = NonNullable<UiChatMessage['execution']>

type ExecutionEvidence = { committed?: unknown; effect?: unknown; outcome?: unknown }

export function conflictingChatExecution(execution?: ExecutionEvidence | null, notStarted = false): boolean {
  if (!execution) return false
  const effect = String(execution.effect || '').trim().toLowerCase()
  const outcome = String(execution.outcome || '').trim().toLowerCase()
  const write = ['created', 'committed', 'partial'].includes(effect)
  const noWrite = notStarted || outcome === 'not_executed' || outcome === 'none'
  if (noWrite && (write || execution.committed === true || outcome === 'partial')) return true
  return (write && execution.committed !== true)
    || (outcome === 'partial' && typeof execution.committed !== 'boolean')
}

export function readChatExecution(payload: unknown): ChatExecutionRecord | undefined {
  const row = asRecord(payload)
  const data = asRecord(row.data)
  const nested = asRecord(data.data)
  const layers = [row, data, nested]
  const records = layers.filter(item => item.execution).map(item => asRecord(item.execution))
  const raw = records[0] ?? {}
  const notStarted = layers.some(item => item.execution_started === false)
  const noWrite = notStarted || layers.some(item => ['none', 'not_executed'].includes(String(item.execution_outcome)))
  const partial = layers.some(item => item.execution_outcome === 'partial')
  // 网关与业务响应可能各自携带回执。外层旧预览不能盖过内层已写入的证据。
  const mixed = records.slice(1).some(other =>
    (typeof other.committed === 'boolean' && other.committed !== raw.committed)
    || (other.outcome === 'partial' && raw.outcome !== 'partial')
    || (other.effect === 'partial' && raw.effect !== 'partial')
    || (raw.committed === true && ['none', 'not_executed'].includes(String(other.outcome))))
  // 缺失字段沿用旧预览；明确冲突的身份、范围或确认资格必须待核对。
  const conflictingPreview = raw.effect === 'preview' && (
    records.slice(1).some(other => (other.confirmable != null && other.confirmable !== true)
      || (other.committed != null && other.committed !== false)
      || (other.effect != null && other.effect !== 'preview')
      || (other.outcome != null && !['', 'none', 'not_executed'].some(outcome => outcome === other.outcome)))
    || [
      ['idempotency_key', 'idempotencyKey'], ['tenant_id', 'tenantId'], ['intent'],
      ['customer_count', 'customerCount'], ['product_count', 'productCount'],
    ].some(keys => new Set(records.flatMap(record => keys.map(key => record[key]))
      .filter(value => value != null)).size > 1)
  )
  const uncertain = requiresTurnReconciliation(row) || requiresTurnReconciliation(raw) || raw.effect === 'unknown'
    || mixed || conflictingPreview || records.some(record => conflictingChatExecution(record, noWrite))
    || (partial && (noWrite || raw.committed !== true))
  if (!uncertain && typeof raw.committed !== 'boolean') {
    // 模型/规划阶段就失败时，后端会明确标记尚未开始执行：本回合没有任何业务写入。
    if (notStarted) {
      return { idempotencyKey: '', intent: '', committed: false, effect: 'none', outcome: 'not_executed' }
    }
    return undefined
  }
  return {
    idempotencyKey: String(raw.idempotency_key || raw.idempotencyKey || ''),
    intent: String(raw.intent || ''),
    committed: raw.committed === true,
    ...(typeof raw.confirmable === 'boolean' ? { confirmable: raw.confirmable } : {}),
    effect: uncertain ? 'unknown' : String(raw.effect || 'none'),
    outcome: uncertain ? 'unknown' : partial ? 'partial' : String(raw.outcome || ''),
    tenantId: String(raw.tenant_id || raw.tenantId || ''),
    customerCount: typeof raw.customer_count === 'number' ? raw.customer_count : typeof raw.customerCount === 'number' ? raw.customerCount : null,
    productCount: typeof raw.product_count === 'number' ? raw.product_count : typeof raw.productCount === 'number' ? raw.productCount : null,
  }
}

export type ChatExecutionOutcome = 'not_executed' | 'partial' | 'unknown' | 'succeeded'

type ChatExecutionLike = { intent?: string; committed?: boolean; effect?: string; outcome?: string } | null | undefined

/**
 * 失败语义三档：未执行 / 已执行结果未知 / 部分成功。
 * 优先采用后端显式 outcome，再按 committed + effect 推导。
 */
export function chatExecutionOutcome(execution: ChatExecutionLike): ChatExecutionOutcome {
  const raw = String(execution?.outcome || '').toLowerCase()
  if (conflictingChatExecution(execution) || raw === 'unknown' || execution?.effect === 'unknown') return 'unknown'
  if (raw === 'not_executed' || raw === 'none') return 'not_executed'
  if (raw === 'partial') return 'partial'
  if (execution?.effect === 'partial') return 'partial'
  if (execution?.committed === true) return 'succeeded'
  if (execution?.committed === false || execution?.effect === 'none' || execution?.effect === 'preview') return 'not_executed'
  return 'unknown'
}

/** 不要笼统说「写入状态未确认」：未执行、部分成功、结果未知要给出不同指引。 */
export function chatFailureRecoveryText(execution?: ChatExecutionLike): string {
  switch (chatExecutionOutcome(execution)) {
    case 'not_executed':
      if (execution?.intent === 'business_read' && execution.committed === false && execution.effect === 'none') {
        return '本轮只读查询未完成，请重新查询缺失的数据。'
      }
      return '本轮未提交写入，重试只会重新请求模型。'
    case 'partial':
      return '部分步骤已写入、部分未完成。请先核对下方结果，勿整轮重复提交。'
    case 'succeeded':
      return '请先核对上方错误和任务状态。重试只会重新请求模型，已提交的业务操作不会再次执行，也不会撤销。'
    default:
      return '本轮结果未知，请先核对原任务。涉及写入时不要重复提交。'
  }
}

export function modelOutcomeFromText(text: string): 'healthy' | 'degraded' | 'ignore' {
  const plain = text.trim()
  if (!plain) return 'ignore'
  if (/模型未返回可显示|请求超时|模型服务暂时|对话连接已超时|流式对话失败|处理失败|本轮回复已结束，但没有收到正文/.test(plain)) {
    return 'degraded'
  }
  return 'healthy'
}


const CHAT_DB_DIAGNOSTIC = /(?:\b(?:psycopg2?|sqlalchemy)\.(?:errors|exc)\.|\b(?:sqlite3|asyncpg)\.(?:[A-Za-z]+Error|exceptions\.)|\[\s*(?:SQL|parameters)\s*:|\bsqlalche\.me\/e\/)/i
export const CHAT_DATABASE_ERROR = 'CHAT_DATABASE_ERROR'
export const CHAT_DATABASE_ERROR_TEXT = 'CHAT_DATABASE_ERROR：数据库服务异常，请联系管理员核对。'

export function hasChatDatabaseFailure(raw: string): boolean {
  return raw.includes(CHAT_DATABASE_ERROR) || CHAT_DB_DIAGNOSTIC.test(raw)
}

/** History may contain unsanitized legacy exceptions. Never display or copy their details. */
export function safeChatFailureBody(raw: string): string {
  return hasChatDatabaseFailure(raw) ? CHAT_DATABASE_ERROR_TEXT : raw
}

/** Format the fixed, host-authored qualification hint, including older history.
 * Do not infer or transform arbitrary shell commands in model/user text. */
export function formatChatFailureMarkdown(raw: string): string {
  return safeChatFailureBody(raw).replace(
    '修复后可在模型设置中重新运行验收，或使用 xcagi-brain --timeout 600 runtime-check --retry。',
    typeof window !== 'undefined' && window.xcagiAdminControl
      ? '这是原任务当时的验收结果。请查看本机小X的当前验收状态，重新验收不会重放原任务。'
      : '修复后可在模型设置中重新运行验收，或使用：\n\n```bash\nxcagi-brain --timeout 600 runtime-check --retry\n```\n',
  )
}
