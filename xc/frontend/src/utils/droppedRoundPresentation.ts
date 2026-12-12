import { requiresTurnReconciliation } from './turnReconciliation'
import agentRunsApi from '@/api/agentRuns'
import chatApi from '@/api/chat'
import { runHasUncertainReceipt } from './agentRunExecution'
import { readWithDeadline } from './readDeadline'
import { asArray, asRecord, asString } from './typeGuards'

export type DroppedRoundStatus =
  | 'completed'
  | 'failed'
  | 'blocked'
  | 'interrupted'
  | 'unknown'
  | 'running'
  | 'queued'
  | 'waiting_approval'
  | 'waiting_auth'
  | 'waiting_input'

export interface ActiveChatTurn {
  turnId: string
  runId: string
  taskId?: string
  status: 'running' | 'queued' | 'waiting_approval' | 'paused' | 'blocked' | 'waiting_input' | 'waiting_auth'
  message: string
}

interface DroppedRoundPresentation {
  status: DroppedRoundStatus
  text: string
  workflowAction: string
  pendingTextTurn?: boolean
  receiptConflict?: boolean
  activeTurn?: ActiveChatTurn
  savedMessage?: Record<string, unknown>
}

export function activeChatTurnStatus(raw: string): ActiveChatTurn['status'] | undefined {
  if (raw === 'waiting_user' || raw === 'waiting_approval') return 'waiting_approval'
  if (raw === 'waiting_input' || raw === 'waiting_auth') return raw
  if (raw === 'queued' || raw === 'pending') return 'queued'
  if (raw === 'paused' || raw === 'blocked') return raw
  if (['running', 'planning', 'retrying'].includes(raw)) return 'running'
}

export function readActiveChatTurn(value: unknown): ActiveChatTurn | undefined {
  const body = asRecord(value)
  const row = asRecord(body.active_turn || asRecord(body.data).active_turn)
  const turnId = asString(row.turn_id).trim()
  const runId = asString(row.run_id).trim()
  const status = activeChatTurnStatus(asString(row.status).trim().toLowerCase())
  const taskId = asString(row.task_id).trim()
  return turnId && runId && status ? { turnId, runId, status, ...(taskId ? { taskId } : {}), message: asString(row.message).trim() } : undefined
}

export function activeChatTurnMessage(turn: ActiveChatTurn): string {
  if (turn.message) return turn.message
  if (turn.status === 'waiting_auth') return '原任务正在等待授权，请到任务工作区核对。'
  if (turn.status === 'waiting_input') return '原任务正在等待补充信息，请到任务工作区核对。'
  if (turn.status === 'blocked') return '请先核对原任务的回执，再决定如何继续。'
  if (turn.status === 'waiting_approval') return '原任务正在等待确认。'
  if (turn.status === 'paused') return '原任务已暂停。'
  return turn.status === 'queued' ? '原任务仍在排队。' : '原任务仍在执行，正在读取进度。'
}

export function droppedRoundPresentation(input: {
  reachable: boolean
  serverStatus?: string | null
  serverText?: string | null
}): DroppedRoundPresentation {
  if (!input.reachable) {
    return {
      status: 'unknown',
      workflowAction: 'unknown',
      text: '连接中断，结果未知。请核对原任务后再决定是否重试，未标记为成功。',
    }
  }
  const status = String(input.serverStatus || '').trim().toLowerCase()
  const text = String(input.serverText || '').trim()
  if ((status === 'completed' || status === 'succeeded') && text) {
    return { status: 'completed', workflowAction: 'completed', text }
  }
  if (status === 'running' || status === 'queued' || status === 'waiting_approval') {
    return {
      status,
      workflowAction: status,
      text: '原任务仍在服务端处理，未标记为成功。请稍后核对，勿重复提交。',
    }
  }
  if (status === 'interrupted') {
    return {
      status: 'interrupted',
      workflowAction: 'interrupted',
      text: '本轮已中断，未标记为成功。请核对原任务后再决定是否重试。',
    }
  }
  if (status === 'failed') {
    return { status: 'failed', workflowAction: 'failed', text: text || '服务端确认本轮失败。' }
  }
  if (status === 'blocked') {
    return { status: 'blocked', workflowAction: 'blocked', text: text || '原任务已阻断，请核对回执。' }
  }
  return {
    status: 'unknown',
    workflowAction: 'unknown',
    text: '连接中断，服务端状态未确认。未标记为成功，请核对原任务，勿重复提交。',
  }
}
function matchingTurnReceipt(body: Record<string, unknown>, turnId: string) {
  const receipt = asRecord(body.turn_receipt)
  if (turnId && asString(receipt.turn_id) === turnId && (asString(receipt.run_id).trim()
    || (receipt.receipt_kind === 'turn' && receipt.durable === true))) return receipt
}

interface ExpectedTurn {
  sessionId?: string
  runId?: string
}

function savedTurnDetails(row: Record<string, unknown>) {
  let metadata = asRecord(row.metadata)
  if (typeof row.metadata === 'string' && row.metadata) {
    try { metadata = asRecord(JSON.parse(row.metadata)) } catch { return }
  }
  const summary = asRecord(metadata.summary)
  const harness = asRecord(metadata.business_harness)
  // Neither UI projection may hide a different identity or an unfinished action.
  const ui = [asRecord(row.ui_payload), asRecord(metadata.ui)]
  const present = (id: unknown) => id != null && id !== ''
  const turns = [...ui.map(value => value.turnId), harness.turn_id, summary.turn_id, row.turn_id].filter(present)
  const runs = [...ui.map(value => value.runId), harness.run_id, summary.run_id, row.run_id].filter(present)
  return { summary, turns, runs, ui, status: row.status }
}

function preventsCompletion(value: unknown) {
  const status = asString(value).trim().toLowerCase()
  return Boolean(activeChatTurnStatus(status))
    || ['failed', 'interrupted', 'cancelled', 'rejected', 'unknown', 'outcome_unknown'].includes(status)
}

function savedReceiptConflict(
  details: ReturnType<typeof savedTurnDetails>, turnId: string, runId: string, completed: boolean,
): 'conflict' | 'pending' | undefined {
  if (!details || details.turns.some(id => id !== turnId)
    || details.runs.some(id => typeof id !== 'string' || !id.trim() || id !== (runId || details.runs[0]))) return 'conflict'
  if (!completed) return
  const { summary, ui, status } = details
  if (summary.success === false || requiresTurnReconciliation(summary) || ui.some(requiresTurnReconciliation)) return 'conflict'
  const states = [summary.status, status, ...ui.map(value => value.workflowAction)].filter(preventsCompletion)
  if (states.some(value => !activeChatTurnStatus(asString(value).trim().toLowerCase()))) return 'conflict'
  // A queued placeholder may still be replaced after its worker has finished.
  if (states.length) return 'pending'
}

// Missing rows can still arrive. Ambiguous references or other identities must
// never supply the text, files or evidence needed to unblock this turn.
function referencedReply(
  rows: unknown[], receipt: Record<string, unknown>, turnId: string,
): { savedMessage?: Record<string, unknown>; conflict?: 'conflict' | 'pending' } {
  const id = receipt.message_id
  if (typeof id !== 'number' || !Number.isSafeInteger(id) || id <= 0) return { conflict: 'conflict' }
  const matches = rows.filter(value => asRecord(value).id === id)
  if (!matches.length) return { conflict: 'pending' }
  const row = asRecord(matches[0])
  if (matches.length !== 1 || (row.role !== 'assistant' && row.role !== 'ai')) return { conflict: 'conflict' }
  const completed = ['completed', 'succeeded'].includes(asString(receipt.execution_state || receipt.status).trim().toLowerCase())
  const conflict = savedReceiptConflict(savedTurnDetails(row), turnId, asString(receipt.run_id), completed)
  if (conflict) return { conflict }
  if (typeof row.content !== 'string' || !row.content.trim()) return { conflict: 'pending' }
  return { savedMessage: row }
}

/** History stores turn identity and the outcome in metadata, sometimes as JSON. */
export function droppedRoundFromHistory(conversation: unknown, turnId: string, expected: ExpectedTurn = {}): DroppedRoundPresentation {
  const body = asRecord(conversation)
  const activeTurn = readActiveChatTurn(body)
  const receipt = matchingTurnReceipt(body, turnId)
  const unknown = () => droppedRoundPresentation({ reachable: true })
  if (!turnId || body.success === false || asRecord(body.data).success === false
    || (expected.sessionId && body.id !== undefined && body.id !== expected.sessionId)) return unknown()
  if (activeTurn && (activeTurn.turnId !== turnId || (expected.runId && activeTurn.runId !== expected.runId))) return unknown()
  if (body.turn_receipt != null && (!receipt || (expected.runId && receipt.run_id !== expected.runId))) return unknown()
  const rows = asArray(body.messages ?? asRecord(body.data).messages)
  const { savedMessage, conflict } = receipt?.message_id != null && body.durable === true
    ? referencedReply(rows, receipt, turnId) : {}
  const savedBlockedReceipt = activeTurn?.status === 'blocked' && savedMessage && receipt?.run_id === activeTurn.runId
  if (activeTurn?.turnId === turnId && !savedBlockedReceipt) {
    const status = activeTurn.status === 'blocked' ? 'unknown'
      : activeTurn.status === 'paused' ? 'waiting_approval' : activeTurn.status
    return { status, workflowAction: activeTurn.status, text: activeChatTurnMessage(activeTurn), activeTurn }
  }
  if (receipt) {
    const uncertain = requiresTurnReconciliation(receipt)
    const presentation = droppedRoundPresentation({
      reachable: true, serverStatus: uncertain ? 'unknown' : asString(receipt.execution_state || receipt.status), serverText: asString(receipt.message),
    })
    if (presentation.status === 'completed' && (receipt.success === false || preventsCompletion(receipt.status))) {
      if (receipt.success !== false && activeChatTurnStatus(asString(receipt.status).trim().toLowerCase())) return unknown()
      return { ...unknown(), receiptConflict: true }
    }
    if (conflict === 'conflict') return { ...unknown(), receiptConflict: true }
    if (receipt.message_id != null && !savedMessage && presentation.status === 'completed') return unknown()
    return { ...presentation, ...(savedMessage && !uncertain ? { savedMessage: { ...savedMessage, durable: true } } : {}) }
  }
  // A durable text turn can be processing before there is an agent run to watch.
  const pending = asRecord(body.active_turn)
  if (turnId && body.success !== false && pending.turn_id === turnId && pending.receipt_kind === 'turn'
    && pending.durable === true && !pending.run_id && pending.status === 'running') {
    return { status: 'running', workflowAction: 'unknown', pendingTextTurn: true,
      text: '原任务仍在执行，正在核对本轮回复，请勿重复提交。' }
  }
  if (turnId && body.success !== false) {
    for (const raw of [...rows].reverse()) {
      const row = asRecord(raw)
      if (row.role !== 'assistant' && row.role !== 'ai') continue
      const details = savedTurnDetails(row)
      if (!details?.turns.includes(turnId)) continue
      if (row.id != null && rows.filter(value => asRecord(value).id === row.id).length !== 1) return unknown()
      if (savedReceiptConflict(details, turnId, expected.runId || '', false)) return unknown()
      const { summary } = details
      const state = asString(summary.status || row.status).trim().toLowerCase()
      const serverStatus = state === 'outcome_unknown' ? 'unknown'
        : summary.success === false && ['completed', 'succeeded'].includes(state) ? 'failed'
        : ['completed', 'succeeded', 'failed', 'interrupted', 'running', 'queued', 'waiting_approval', 'unknown'].includes(state) ? state
        : summary.success === false ? 'failed'
          : summary.success === true && !summary.status && !row.status ? 'completed' : 'unknown'
      if (['completed', 'succeeded'].includes(serverStatus) && savedReceiptConflict(details, turnId, expected.runId || '', true)) return unknown()
      return { ...droppedRoundPresentation({ reachable: true, serverStatus, serverText: asString(row.content) }),
        ...(body.durable === true ? { savedMessage: { ...row, durable: true } } : {}) }
    }
  }
  return droppedRoundPresentation({ reachable: true })
}

export function readDroppedTurnHistory(sessionId: string, turnId: string | undefined) {
  return readWithDeadline(
    signal => chatApi.getConversation(sessionId, { turn_id: turnId }, signal),
    8_000, '原对话回执读取超时',
  )
}

/** Read the persisted turn first; only an exact failed run may fill a missing receipt. */
export async function readDroppedRoundOutcome(
  sessionId: string,
  turnId: string | undefined,
  runId: string,
  isActive: () => boolean,
): Promise<ReturnType<typeof droppedRoundPresentation>> {
  let presentation = droppedRoundPresentation({ reachable: false })
  try {
    const convo = await readDroppedTurnHistory(sessionId, turnId)
    presentation = droppedRoundFromHistory(convo, turnId || '', { sessionId, runId })
    // An explicit unknown turn is a receipt, even if one of its runs failed.
    if (turnId && matchingTurnReceipt(asRecord(convo), turnId)) return presentation
  } catch {
    // The original conversation may not be available after disconnecting.
  }
  if (presentation.activeTurn || presentation.status !== 'unknown' || !runId || !isActive()) return presentation
  try {
    const receipt = await readWithDeadline(
      signal => agentRunsApi.getRun(runId, signal),
      8_000, '原任务状态读取超时',
    )
    const run = receipt.data
    if (receipt.success && run?.run_id === runId && run.status === 'failed' && !runHasUncertainReceipt(run)) {
      return droppedRoundPresentation({ reachable: true, serverStatus: run.status, serverText: run.error })
    }
  } catch {
    // Keep the unknown state if the authoritative run cannot be read.
  }
  return presentation
}
