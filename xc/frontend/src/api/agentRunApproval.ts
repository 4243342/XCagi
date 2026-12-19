import { readWithDeadline } from '@/utils/readDeadline'
import agentRunsApi from './agentRuns'
import type { AgentRunResponse } from './agentRuns'

/** 确认凭证失效时给用户看的提示（#2289）；后端 403 校验保持不变。 */
export const APPROVAL_GRANT_REJECTED_MESSAGE =
  '确认凭证已过期或与当前步骤不匹配，已自动重新获取但仍无法继续。请刷新任务后再点「审批并执行」，或在对话里重新下达指令。'
export const APPROVAL_GRANT_MISSING_MESSAGE = '服务端未提供当前步骤的直接审批凭证。请在原任务详情查看待办事项或审批工作台入口。'

interface ApproveOptions {
  controller?: AbortController
  runtimeContext?: Record<string, unknown>
  expectedStepId?: string
  expectedNode?: { node_id?: string; tool_id?: string; action?: string }
  expectedEventId?: string
  onGrant?: (stepId: string, eventId?: string) => void
  /** 取到凭证后、真正继续前再确认调用方仍然有效（如工作区已切换则放弃）。 */
  isCurrent?: () => boolean
}

function isForbidden(error: unknown): boolean {
  return Boolean(error && typeof error === 'object' && (error as { status?: unknown }).status === 403)
}

function approvalError(error: unknown): Error {
  const message = error instanceof Error ? error.message : typeof error === 'string' ? error : ''
  if (/computer_execute|computer_observe|本机控制|tool_permission_denied|desktop_automation|桌面权限/i.test(message)) {
    return new Error('本机控制未授权，桌面操作被拒绝。请先在本机小X打开「本机控制」并确认授权，再点「审批并执行」。')
  }
  return error instanceof Error ? error : new Error(message || '审批执行失败，请稍后重试。')
}

/**
 * 每次都现取凭证再继续；仅在提交返回 403 时重新获取一次凭证，核对原审批后重试。
 * 仍被拒绝则抛出可直接展示的错误，绝不静默失败。调用方失效时返回 null 且不继续。
 */
export async function approveRunWithFreshGrant(runId: string, options: ApproveOptions = {}): Promise<AgentRunResponse | null> {
  // A late read cannot authorize a command, and a late 403 cannot restart
  // the approval. An already submitted command retains its original outcome.
  return readWithDeadline(
    signal => requestApproval(runId, options, signal),
    30_000,
    '审批等待超时，结果尚未确认。请核对原任务，勿重复提交。',
    options.controller,
  )
}

async function requestApproval(runId: string, options: ApproveOptions, signal: AbortSignal): Promise<AgentRunResponse | null> {
  type Decision = { tool: string; action: string; step: string; event?: string }
  const attempt = async (target?: Decision): Promise<AgentRunResponse | null> => {
    if (signal.aborted || (options.isCurrent && !options.isCurrent())) return null
    const snapshot = await agentRunsApi.getRun(runId)
    if (signal.aborted || (options.isCurrent && !options.isCurrent())) return null
    if (snapshot.success === false) throw new Error(snapshot.message || '未能读取原任务')
    const approval = snapshot.approval
    if ((snapshot.data?.run_id && snapshot.data.run_id !== runId)
      || (approval?.run_id && approval.run_id !== runId)) return null
    const grant = String(approval?.grant || '').trim()
    if (!approval || !grant || snapshot.capabilities?.approve === false) throw new Error(APPROVAL_GRANT_MISSING_MESSAGE)
    if (options.expectedStepId && approval.step_id !== options.expectedStepId) return null
    const node = options.expectedNode
    if (node?.node_id && !options.expectedStepId) {
      const step = snapshot.data?.steps?.find(step => step.step_id === approval.step_id)
      if (!step || step.node_id !== node.node_id || (node.tool_id && node.tool_id !== step.tool_id)
        || (node.action && node.action !== step.action)) return null
    }
    // Match the host's latest waiting event, never an older occurrence of the same step.
    const waiting = snapshot.data?.events?.slice().reverse().find(event => event.event_type === 'step.waiting_user')
    if (waiting && (waiting.run_id !== runId || waiting.data?.step_id !== approval.step_id)) return null
    if (options.expectedEventId && waiting?.event_id !== options.expectedEventId) return null
    const decision = { tool: approval.tool_id, action: approval.action, step: approval.step_id, event: waiting?.event_id }
    if (target && (target.tool !== decision.tool || target.action !== decision.action
      || target.step !== decision.step || target.event !== decision.event)) return null
    options.onGrant?.(approval.step_id, waiting?.event_id)
    if (signal.aborted || (options.isCurrent && !options.isCurrent())) return null
    // Only a rejected submission can justify refreshing a grant. A forbidden
    // detail read must not start a new attempt.
    try {
      return await agentRunsApi.continueRun(runId, {
        approval_grant: grant,
        ...(options.runtimeContext ? { runtime_context: options.runtimeContext } : {}),
      })
    } catch (error) {
      const message = error instanceof Error ? error.message : ''
      if (/computer_execute|computer_observe|本机控制|tool_permission_denied|desktop_automation|桌面权限/i.test(message)) {
        throw approvalError(error)
      }
      if (!isForbidden(error)) throw approvalError(error)
      if (target) throw new Error(APPROVAL_GRANT_REJECTED_MESSAGE)
      return attempt(decision)
    }
  }
  return attempt()
}

/** Task center actions require an acknowledgement for the selected run. */
export async function approveTaskRun(
  runId: string,
  isCurrent: () => boolean,
  options: Pick<ApproveOptions, 'controller' | 'onGrant'> = {},
): Promise<AgentRunResponse> {
  const result = await approveRunWithFreshGrant(runId, { ...options, isCurrent })
  if (!result) throw new Error('原审批步骤已变化，请重新核对任务状态。')
  if (result.success !== true || result.data?.run_id !== runId) {
    throw new Error('未收到原任务的审批回执，请核对任务状态，勿重复提交。')
  }
  return result
}
