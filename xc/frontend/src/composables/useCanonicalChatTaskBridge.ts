import { watch, type Ref } from 'vue'
import { captureAuthSession } from '@/utils/authSessionCache'
import agentRunsApi, { type AgentRun, type AgentRunResponse } from '../api/agentRuns'
import { readWithDeadline } from '@/utils/readDeadline'
import { asRecord } from '@/utils/typeGuards'
import { runHasUncertainReceipt } from '@/utils/agentRunExecution'
import { taskStatusLabel } from '@/utils/taskWorkspacePresentation'
import type { ShipmentTask } from './useShipmentTask'

type DynamicShipmentTask = ShipmentTask & Record<string, unknown>

interface CanonicalChatTaskBridgeOptions {
  sessionId: Ref<string>
  captureCurrent?: (confirmation?: ShipmentTask) => () => boolean
  createTaskId: (prefix: string) => string
  refreshTasks: (afterAction?: boolean) => Promise<void>
}

export function useCanonicalChatTaskBridge(options: CanonicalChatTaskBridgeOptions) {
  // The workspace owns list deadlines and stale-state reporting. Its availability
  // must never change the outcome of an individual task or delay its receipt.
  async function refreshList(afterAction: boolean) {
    try { await options.refreshTasks(afterAction) } catch { /* Keep the original receipt. */ }
  }

  let generation = 0
  watch(options.sessionId, () => { generation++ }, { flush: 'sync' })
  function captureConversation(confirmation?: ShipmentTask) {
    const account = captureAuthSession()
    const viewCurrent = options.captureCurrent?.(confirmation)
    const original = generation
    return () => {
      if (original !== generation || !account() || viewCurrent?.() === false) throw new Error('原会话已切换，请在原任务中核对。')
    }
  }
  const staging = new Map<string, Promise<AgentRunResponse>>()
  function canonicalTaskRequest(
    task: ShipmentTask,
    paramsOverride?: Record<string, unknown>,
  ): { toolId: string; action: string; params: Record<string, unknown> } | null {
    const payload = asRecord(task.payload)
    const requestedToolId = String(payload.tool_id || asRecord(payload.params).tool_id || task.tool_id || '').trim()
    const rawAction = String(payload.action || asRecord(payload.params).action || '').trim()
    const toolId = requestedToolId === 'shipment_generate' ? 'shipment_orders' : requestedToolId
    const action = requestedToolId === 'shipment_generate' ? 'generate' : rawAction
    if (!toolId || !action) return null
    const params = { ...(paramsOverride || asRecord(payload.params)) }
    const orderNumber = String(task.customOrderNumber || task.order_number || '').trim()
    if (toolId === 'shipment_orders' && action === 'generate' && orderNumber) {
      params.order_number = orderNumber
    }
    return { toolId, action, params }
  }

  function hasCanonicalTarget(task: ShipmentTask): boolean {
    const card = task as DynamicShipmentTask
    return Boolean(String(card.agentRunId || '').trim() || canonicalTaskRequest(task)
      || (card.agentReceiptPending && typeof card.agentTaskId === 'string' && card.agentTaskId.trim()))
  }

  function submitTask(task: ShipmentTask, taskId: string, request: NonNullable<ReturnType<typeof canonicalTaskRequest>>) {
    return agentRunsApi.createTask({
      task_id: taskId,
      title: String(task.title || '智能任务'),
      message: String(task.description || task.title || '智能任务'),
      tool_id: request.toolId,
      action: request.action,
      params: request.params,
      runtime_context: { conversation_id: String(options.sessionId.value || ''), source: 'chat_task_card' },
    })
  }

  // Older run receipts omit task_context. An explicit conflicting identity
  // must never become the result or cancellation evidence for this card.
  function checkTaskIdentity(run: AgentRun | undefined, expected: unknown) {
    const actual = asRecord(run?.metadata?.task_context).task_id
    if (actual == null) return
    if (typeof actual !== 'string' || !actual.trim() || (expected && actual !== expected)) {
      throw new Error('原任务标识不匹配，请在任务工作区核对原任务。')
    }
  }

  function cancelledBeforeExecution(receipt: AgentRunResponse): boolean {
    const run = receipt.data
    return Boolean(run?.status === 'cancelled' && !runHasUncertainReceipt(run) &&
      Array.isArray(run.tool_calls) && !run.tool_calls.length && run.steps?.length &&
      run.steps.every(step => ['pending', 'waiting_user', 'skipped'].includes(step.status || '') &&
        !step.started_at && !step.finished_at && !step.attempt_count && !Object.keys(asRecord(step.output)).length) &&
      !Object.keys(asRecord(run.final_output?.node_outputs)).length &&
      asRecord(run.metadata?.execution).state !== 'active' && (!receipt.execution || receipt.execution.execution_count === 0))
  }

  async function readOriginalRun(runId: string, taskId: unknown): Promise<AgentRunResponse> {
    const receipt = await readWithDeadline(
      signal => agentRunsApi.getRun(runId, signal),
      12_000,
      '原任务回执读取超时，请核对原任务，勿重复提交',
    )
    if (receipt.success !== true || receipt.data?.run_id !== runId || !receipt.data.status) {
      throw new Error('原任务回执不匹配，请核对任务状态')
    }
    checkTaskIdentity(receipt.data, taskId)
    return receipt
  }

  async function stageCanonicalTask(task: ShipmentTask, paramsOverride?: Record<string, unknown>): Promise<AgentRunResponse | null> {
    const mutableTask = task as DynamicShipmentTask
    const checkConversation = captureConversation()
    if (mutableTask.agentReceiptPending && !mutableTask.agentRunId) {
      if (!mutableTask.agentTaskId) throw new Error('缺少原任务编号，请从任务工作区核对。')
      const id = String(mutableTask.agentTaskId)
      const result = await readWithDeadline(signal => agentRunsApi.getTask(id, undefined, signal), 12_000, '原任务核对超时')
      checkConversation()
      if (mutableTask.agentTaskId !== id || result.success !== true || result.data?.task_id !== id || !result.data.active_run_id) {
        throw new Error('尚未核实原任务，请稍后核对。')
      }
      const active = result.data.active_run_id
      if (typeof active !== 'string' || !active.trim() || mutableTask.agentRunId) throw new Error('尚未核实原任务，请稍后核对。')
      const receipt = await readOriginalRun(active, id)
      checkConversation()
      if (mutableTask.agentTaskId !== id || mutableTask.agentRunId || !mutableTask.agentReceiptPending) {
        throw new Error('原任务已变更，请核对当前任务')
      }
      mutableTask.agentRunId = active
      return receipt
    }
    const runId = String(mutableTask.agentRunId || '')
    if (runId) {
      const originalTaskId = mutableTask.agentTaskId
      const receipt = await readOriginalRun(runId, originalTaskId)
      checkConversation()
      if (mutableTask.agentRunId !== runId || mutableTask.agentTaskId !== originalTaskId) {
        throw new Error('原任务已变更，请核对当前任务')
      }
      if (!mutableTask.agentReceiptPending && mutableTask.agentRestageRequested && cancelledBeforeExecution(receipt)) {
        delete mutableTask.agentRunId
        delete mutableTask.agentTaskId
        delete mutableTask.agentCancelRequested
        delete mutableTask.agentRestageRequested
        return stageCanonicalTask(task, paramsOverride)
      }
      return receipt
    }
    const request = canonicalTaskRequest(task, paramsOverride)
    if (!request) return null
    const taskId = String(mutableTask.agentTaskId || options.createTaskId('chat_task'))
    mutableTask.agentTaskId = taskId
    if (staging.has(taskId)) return staging.get(taskId)!
    const pending = submitTask(task, taskId, request).then(async (created) => {
      checkConversation()
      if (mutableTask.agentTaskId !== taskId || created.success !== true || !created.data?.run_id || !created.data.status) {
        throw new Error('任务回执不完整，请核对原任务')
      }
      checkTaskIdentity(created.data, taskId)
      mutableTask.agentRunId = created.data.run_id
      if (mutableTask.agentCancelRequested) {
        await agentRunsApi.cancelRun(created.data.run_id)
        checkConversation()
        const receipt = await readOriginalRun(created.data.run_id, taskId)
        checkConversation()
        return receipt
      }
      return created
    }).catch(error => {
      if (mutableTask.agentTaskId === taskId && ![400, 422].includes(Number(asRecord(error).status))) {
        mutableTask.agentReceiptPending = true
      }
      throw error
    }).finally(() => {
      staging.delete(taskId)
      void refreshList(true)
    })
    staging.set(taskId, pending)
    return pending
  }

  async function executeCanonicalTask(task: ShipmentTask, paramsOverride?: Record<string, unknown>): Promise<Response | null> {
    const request = canonicalTaskRequest(task, paramsOverride)
    // Detect edits while awaiting the server; only the server fingerprint authorizes a matching request.
    const preview = JSON.stringify([canonicalTaskRequest(task), paramsOverride])
    const mutableTask = task as DynamicShipmentTask
    const checkConversation = captureConversation(task)
    const readOnly = Boolean(mutableTask.agentReceiptPending)
    let refreshAfterRead = Boolean(mutableTask.agentRunId || readOnly)
    const created = await stageCanonicalTask(task, paramsOverride)
    checkConversation()
    if (!created) return null
    if (!created?.data) throw new Error('任务持久化失败')
    let run: AgentRun = created.data
    let confirmationMessage = ''
    if (!readOnly && request && run.status === 'waiting_user' && !runHasUncertainReceipt(run) && !mutableTask.agentCancelRequested && created.approval?.grant) {
      const taskId = String(asRecord(run.metadata?.task_context).task_id || mutableTask.agentTaskId || '').trim()
      let checked: AgentRunResponse | null = null
      if (!taskId) confirmationMessage = '原任务标识缺失，未批准执行；请在任务工作区核对原任务。'
      else if (mutableTask.agentTaskId && mutableTask.agentTaskId !== taskId) confirmationMessage = '原任务标识不匹配，未批准执行；请在任务工作区核对原任务。'
      else {
        try {
          // The existing server fingerprint validates the current preview; this same task ID never starts another execution.
          checked = await submitTask(task, taskId, request)
        } catch (error) {
          confirmationMessage = Number(asRecord(error).status) === 409
            ? '预演参数或授权范围已变化，未批准原任务；请取消后重新预演。'
            : '暂时无法核对当前预演与原任务，未批准执行；请稍后核对原任务。'
        }
      }
      checkConversation()
      if (checked) {
        if (mutableTask.agentRunId !== run.run_id || (mutableTask.agentTaskId && mutableTask.agentTaskId !== taskId)) {
          throw new Error('原任务已变更，请核对当前任务')
        }
        if (checked.success !== true || checked.data?.run_id !== run.run_id) throw new Error('原任务回执不匹配，请核对任务状态')
        checkTaskIdentity(checked.data, taskId)
        run = checked.data
        mutableTask.agentTaskId = taskId
        if (JSON.stringify([canonicalTaskRequest(task), paramsOverride]) !== preview) {
          confirmationMessage = '预演在确认期间已变化，未批准执行；请核对最新内容后再次确认。'
        } else if (run.status === 'waiting_user' && !runHasUncertainReceipt(run) && !mutableTask.agentCancelRequested && checked.approval?.grant) {
          refreshAfterRead = false
          const approved = await agentRunsApi.continueRun(run.run_id, {
            approval_grant: checked.approval.grant,
            runtime_context: { source: 'chat_task_card_approval' },
          }).finally(() => { void refreshList(true) })
          checkConversation()
          if (mutableTask.agentRunId !== run.run_id || mutableTask.agentTaskId !== taskId) {
            throw new Error('原任务已变更，请核对当前任务')
          }
          if (approved.success !== true || approved.data?.run_id !== run.run_id || !approved.data.status) throw new Error('审批结果不可用，请核对原任务')
          checkTaskIdentity(approved.data, taskId)
          run = approved.data
        }
      }
    }
    const nodeOutputs = asRecord(run.final_output).node_outputs
    const outputRows = Object.values(asRecord(nodeOutputs))
    const taskOutput = asRecord(outputRows[outputRows.length - 1])
    const status = runHasUncertainReceipt(run) ? 'unknown' : run.status
    const completed = status === 'completed' && taskOutput.success !== false
    const terminal = ['completed', 'failed', 'cancelled', 'interrupted', 'rejected'].includes(status)
    // A progress check cannot double as confirmation if a grant arrives during the read.
    const canConfirm = status === 'waiting_user' && request && !mutableTask.agentCancelRequested
      && readOnly && created.approval?.grant
    if (terminal || canConfirm) delete mutableTask.agentReceiptPending
    else mutableTask.agentReceiptPending = true
    const responseBody = {
      ...taskOutput,
      success: completed,
      run_id: run.run_id,
      task_id: String((task as DynamicShipmentTask).agentTaskId || ''),
      execution_state: status,
      requires_reconciliation: status === 'unknown',
      message: confirmationMessage || (status === 'unknown' ? '结果待核对，请查看原任务回执，勿重复提交。'
        : terminal ? taskOutput.message || run.error || (completed ? '任务执行成功' : '任务执行未完成')
          : `任务${taskStatusLabel(status)}，请在任务工作区查看原任务进度。`),
    }
    if (refreshAfterRead) void refreshList(false)
    return {
      ok: completed,
      status: completed ? 200 : terminal || status === 'unknown' ? 409 : 202,
      json: async () => responseBody,
    } as Response
  }

  function invalidateStagedTask(task: ShipmentTask, nextOrderNumber: string): void {
    const mutableTask = task as DynamicShipmentTask
    const runId = String(mutableTask.agentRunId || '')
    if (nextOrderNumber === task.customOrderNumber || (!runId && !staging.has(String(mutableTask.agentTaskId || '')))) return
    mutableTask.agentCancelRequested = true
    mutableTask.agentRestageRequested = true
    if (!runId) return
    const taskId = mutableTask.agentTaskId
    const checkConversation = captureConversation()
    void agentRunsApi.cancelRun(runId).then((receipt) => {
      checkConversation()
      if (receipt.success !== true || receipt.data?.run_id !== runId || !cancelledBeforeExecution(receipt)) return
      if (mutableTask.agentRunId !== runId || mutableTask.agentTaskId !== taskId) return
      checkTaskIdentity(receipt.data, taskId)
      delete mutableTask.agentRunId
      delete mutableTask.agentTaskId
      delete mutableTask.agentCancelRequested
      delete mutableTask.agentRestageRequested
    }).catch(() => { /* Retain the original identity until cancellation is confirmed. */ })
      .finally(() => { void refreshList(true) })
  }

  function cancelCanonicalTask(task: ShipmentTask | null): void {
    const mutableTask = task as DynamicShipmentTask | null
    if (!mutableTask) return
    mutableTask.agentCancelRequested = true
    const runId = String(mutableTask.agentRunId || '')
    if (runId) void agentRunsApi.cancelRun(runId).catch(() => { /* Read the original task to reconcile. */ })
      .finally(() => { void refreshList(true) })
  }

  return { hasCanonicalTarget, stageCanonicalTask, executeCanonicalTask, invalidateStagedTask, cancelCanonicalTask }
}
