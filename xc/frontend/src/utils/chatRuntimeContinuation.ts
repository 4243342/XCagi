import type { ChatRuntimeContinuation, UiChatMessage } from '@/types/chat-ui'
import type { ChatPlannerPayload } from '@/types/chat'
import { asRecord, asString } from '@/utils/typeGuards'

const WAITING = new Set(['waiting_user', 'waiting_approval'])
const RUNTIMES = new Set(['codex', 'xiaox'])
/** Active work keeps its run id for event following, but never blocks a new turn. */
const FOLLOWING = new Set(['queued', 'running'])

function keepsRunId(status: string): boolean {
  return WAITING.has(status) || FOLLOWING.has(status)
}

export function restoreRuntimeContinuation(raw: unknown, preserveLocalHints = false): ChatRuntimeContinuation | undefined {
  const value = asRecord(raw)
  const status = asString(value.status).trim()
  const sessionId = asString(value.sessionId).trim()
  if (!status || status.length > 64 || !sessionId || sessionId.length > 512) return undefined
  const runId = value.runId
  if (runId !== null && (typeof runId !== 'string' || !/^[\w.:-]{1,256}$/.test(runId))) return undefined
  return { runId: keepsRunId(status) ? runId as string | null : null, status, sessionId,
    ...(preserveLocalHints && WAITING.has(status) && typeof runId === 'string' && value.unreconciledApprovalTrace === true
      ? { unreconciledApprovalTrace: true as const } : {}),
    ...(preserveLocalHints && WAITING.has(status) && typeof runId === 'string' && value.matchedTerminalReceipt === true
      ? { matchedTerminalReceipt: true as const } : {}) }
}

/** Historical wire labels identify the same runtime, not another executor. */
export function isFixedRuntimePayload(payload: ChatPlannerPayload): boolean {
  const outer = asString(payload.runtime).trim()
  const inner = asString(asRecord(payload.data).runtime).trim()
  return Boolean(outer || inner) && (!outer || RUNTIMES.has(outer)) && (!inner || RUNTIMES.has(inner))
}

export function runtimeContinuationFromPayload(payload: ChatPlannerPayload): ChatRuntimeContinuation | undefined {
  if (!isFixedRuntimePayload(payload)) return undefined
  const update = asRecord(payload.runtime_context_update)
  return restoreRuntimeContinuation({
    runId: update.agent_runtime_run_id,
    status: update.status || runtimeExecutionState(payload),
    sessionId: update.conversation_id,
  })
}

export function runtimeExecutionState(payload: ChatPlannerPayload): string {
  return asString(payload.execution_state || asRecord(payload.data).execution_state).trim()
}

export function isRuntimeWaiting(payload: ChatPlannerPayload): boolean {
  return isFixedRuntimePayload(payload)
    && WAITING.has(runtimeExecutionState(payload))
}

/** The durable queue accepted the turn; follow the run instead of finalizing. */
export function isRuntimeQueued(payload: ChatPlannerPayload): boolean {
  return isFixedRuntimePayload(payload)
    && runtimeExecutionState(payload) === 'queued'
}

function pendingReply(message: UiChatMessage): boolean {
  const status = message.runtimeContinuation?.status
  return message.workflowAction === 'queued' || message.workflowAction === 'running'
    || status === 'queued' || status === 'running'
}

/** A persisted assistant reply that has finished rendering its original turn. */
export function isSettledAssistantReply(message: UiChatMessage): boolean {
  return message.role === 'ai' && !!message.turnId && message.serverMessageId != null
    && !message.streamingShell && !pendingReply(message)
}

/** An optimistic local progress bubble that has not been bound to a server row yet. */
export function isLocalAssistantPlaceholder(message: UiChatMessage): boolean {
  if (message.role !== 'ai' || !message.turnId || message.serverMessageId != null) return false
  return !String(message.persistence?.id || '').startsWith('server:')
}

/** Drop live progress fields before a settled server reply replaces a local placeholder. */
export function clearTransientProgress(message: UiChatMessage): void {
  delete message.streamingShell
  delete message.streamStatus
  delete message.streamStartedAt
  delete message.waitingHint
  delete message.toolProgressLabel
  delete message.executionProgress
  // Discard the actionable trace, not the earlier veto on implicit cleanup.
  // An explicit server continuation will replace this local hint as before.
  const continuation = message.runtimeContinuation
  if (message.agentRunTrace && continuation?.runId && WAITING.has(continuation.status)) {
    message.runtimeContinuation = { ...continuation, unreconciledApprovalTrace: true }
  }
  delete message.agentRunTrace
  delete message.liveSteps
  delete message.trace
  delete message.todoSteps
  delete message.nodeResults
  delete message.thinkingSteps
}

/** Clear an older pointer only for the same explicitly settled server run. */
export function clearSettledRuntimeContinuation(local: UiChatMessage, server: UiChatMessage, sessionId: string, serverRunId: string): void {
  const previous = local.runtimeContinuation
  if (!previous || previous.sessionId !== sessionId
    || !previous.runId || previous.runId !== serverRunId || local.role !== 'ai' || local.turnId !== server.turnId
    || server.runtimeContinuation || !isSettledAssistantReply(server)
    || server.execution?.outcome === 'unknown' || server.execution?.effect === 'unknown') return
  if (WAITING.has(previous.status)) {
    if (server.workflowAction !== 'completed' && server.workflowAction !== 'failed') return
    // A parent pointer also fences automatic approval of child runs. Do not remove
    // that fence without independently reconciling the associated approval evidence.
    if (previous.unreconciledApprovalTrace || previous.matchedTerminalReceipt || local.approvalCard || local.agentRunTrace
      || server.approvalCard || server.agentRunTrace) {
      // The matching terminal receipt closes implicit routing, not the approval fence.
      // Only a later explicit server continuation may replace this local hint.
      local.runtimeContinuation = { ...previous, matchedTerminalReceipt: true }
      return
    }
  } else if (!FOLLOWING.has(previous.status) || server.workflowAction !== 'completed') return
  delete local.runtimeContinuation
}

export function withoutSettledQueueReplies(messages: UiChatMessage[], hiddenIds?: Set<number>): UiChatMessage[] {
  const queued = pendingReply
  const settledTurns = new Set(messages.filter(message => message.role === 'ai' && message.turnId
    && !message.streamingShell && !queued(message)).map(message => message.turnId))
  const legacyQueue = messages.filter(message => message.role === 'ai' && queued(message) && !settledTurns.has(message.turnId))
  return messages.filter((message, index) => {
    if (message.role !== 'ai' || !queued(message)) return true
    const before = messages[index - 1], after = messages[index + 1]
    // Older clients saved final replies without turn IDs. Only use an unambiguous, adjacent receipt.
    const legacyReply = legacyQueue.length === 1 && !!message.turnId && !!message.serverMessageId
      && before?.role === 'user' && before.turnId === message.turnId
      && after?.role === 'ai' && !after.turnId && !!after.serverMessageId && after.workflowAction === 'reply_completed'
    if (!settledTurns.has(message.turnId) && !legacyReply) return true
    if (message.serverMessageId) hiddenIds?.add(message.serverMessageId)
    return false
  })
}

/** Only the latest actual assistant reply can ask to continue its parent. */
export function pendingRuntimeRunId(messages: UiChatMessage[], sessionId: string): string | undefined {
  const latest = [...messages].reverse().find(message => message.role === 'ai' && !message.streamingShell)
  // Earlier receipts saved unknown outcomes with a waiting_user pointer.
  if (latest?.workflowAction === 'unknown' || latest?.execution?.outcome === 'unknown'
    || latest?.execution?.effect === 'unknown') return undefined
  const continuation = restoreRuntimeContinuation(latest?.runtimeContinuation, true)
  if (!continuation || continuation.sessionId !== sessionId || !WAITING.has(continuation.status)
    || continuation.matchedTerminalReceipt) return undefined
  return continuation.runId || undefined
}
