/**
 * useChatOrchestration 拆出的任务确认 / 执行行为（行为零变更）。
 */
import type { Ref } from 'vue'
import type { useCanonicalChatTaskBridge } from '../useCanonicalChatTaskBridge'
import type { useChatResponseAttach } from '../useChatResponseAttach'
import type { useChatTaskList } from '../useChatTaskList'
import type { useShipmentTask } from '../useShipmentTask'
import type { ShipmentTask } from '../useShipmentTask'
import { asRecord, asString } from '@/utils/typeGuards'
import {
  buildShipmentDownloadUrl,
  buildTaskCompletedDescription,
  errorMessage,
  extractShipmentExecutionContext,
  asShipmentTask,
  plannerExecutionState,
  type ChatOrchestrationAddAndSaveMessage,
} from './chatOrchestrationShared'

type TaskListApi = ReturnType<typeof useChatTaskList>
type ShipmentTaskApi = ReturnType<typeof useShipmentTask>

export interface ChatOrchestrationTaskExecutionDeps {
  captureCurrent: () => () => boolean
  currentTask: Ref<ShipmentTask | null>
  isExecuting: Ref<boolean>
  orderNumberFetching: Ref<boolean>
  canonicalTaskBridge: Pick<
    ReturnType<typeof useCanonicalChatTaskBridge>,
    'hasCanonicalTarget' | 'invalidateStagedTask' | 'stageCanonicalTask' | 'executeCanonicalTask' | 'cancelCanonicalTask'
  >
  hydrateTaskOrderNumber: ShipmentTaskApi['hydrateTaskOrderNumber']
  enrichShipmentPreviewProducts: ShipmentTaskApi['enrichShipmentPreviewProducts']
  lastShipmentExecution: ShipmentTaskApi['lastShipmentExecution']
  addAndSaveMessage: ChatOrchestrationAddAndSaveMessage
  createTaskId: TaskListApi['createTaskId']
  upsertTask: TaskListApi['upsertTask']
  taskList: TaskListApi['taskList']
  getLastAiMessageRef: ReturnType<typeof useChatResponseAttach>['getLastAiMessageRef']
  persistTaskPanelStateForSession: (targetSessionId?: string) => void
  handleAutoAction: (action: unknown, userMessage?: string) => void
}

export function useChatOrchestrationTaskExecution(deps: ChatOrchestrationTaskExecutionDeps) {
  const {
    currentTask,
    isExecuting,
    orderNumberFetching,
    canonicalTaskBridge,
    hydrateTaskOrderNumber,
    enrichShipmentPreviewProducts,
    lastShipmentExecution,
    addAndSaveMessage,
    createTaskId,
    upsertTask,
    taskList,
    getLastAiMessageRef,
    persistTaskPanelStateForSession,
    handleAutoAction,
  } = deps

  const previews = new WeakMap<ShipmentTask, Promise<unknown>>()
  let orderRevision = 0

  async function refetchTaskOrderNumber() {
    const t = currentTask.value
    if (!t || t.type !== 'shipment_generate' || t.completed || t.agentReceiptPending || orderNumberFetching.value || isExecuting.value) return
    if (previews.has(t)) return
    const revision = ++orderRevision
    const current = deps.captureCurrent()
    orderNumberFetching.value = true
    try {
      await hydrateTaskOrderNumber(t, {
        force: true, isCurrent: () => revision === orderRevision && current() && currentTask.value === t,
      })
    } finally {
      if (currentTask.value === t) orderNumberFetching.value = false
    }
  }

  function setCustomOrderNumber(value: string) {
    const t = currentTask.value
    if (!t || t.agentReceiptPending || isExecuting.value) return
    orderRevision++
    canonicalTaskBridge.invalidateStagedTask(t, value)
    t.customOrderNumber = value
    if (value.trim()) t.orderNumberUnconfirmed = false
  }

  function showTaskConfirm(task: unknown) {
    orderNumberFetching.value = false
    currentTask.value = asShipmentTask(task)
    // Use the same Vue proxy that the order and product readers compare against.
    const nextTask = currentTask.value

    if (nextTask.completed || nextTask.orderNumberUnconfirmed || nextTask.agentReceiptPending || asRecord(nextTask).requires_token || nextTask.data?.requires_token
      || !canonicalTaskBridge.hasCanonicalTarget(nextTask)) return
    if (nextTask.type !== 'shipment_generate' || asRecord(nextTask).agentRunId) {
      void canonicalTaskBridge.stageCanonicalTask(nextTask).catch(() => {
        /* execution stays blocked */
      })
      return
    }

    const existingOrderNo = String(
      nextTask.customOrderNumber || nextTask.order_number || nextTask.data?.order_number || nextTask.document?.order_number || '',
    ).trim()

    if (existingOrderNo) {
      nextTask.customOrderNumber = existingOrderNo
      void canonicalTaskBridge.stageCanonicalTask(nextTask).catch(() => {
        /* execution stays blocked */
      })
      return
    }

    nextTask.customOrderNumber = ''
    const current = deps.captureCurrent()
    const revision = ++orderRevision
    const isCurrent = () => current() && currentTask.value === nextTask
    const preview = Promise.allSettled([
      hydrateTaskOrderNumber(nextTask, { isCurrent: () => revision === orderRevision && isCurrent() }),
      enrichShipmentPreviewProducts(nextTask, isCurrent),
    ])
    orderNumberFetching.value = true
    previews.set(nextTask, preview)
    void preview.then(() => {
      previews.delete(nextTask)
      if (currentTask.value === nextTask) orderNumberFetching.value = false
      if (revision === orderRevision && isCurrent() && !isExecuting.value && nextTask.customOrderNumber) {
        void canonicalTaskBridge.stageCanonicalTask(nextTask).catch(() => {
          /* execution stays blocked */
        })
      }
    })
  }

  async function confirmTask(): Promise<void> {
    if (!currentTask.value || isExecuting.value || (orderNumberFetching.value && !previews.has(currentTask.value))) return

    const task = currentTask.value
    const waitingAuthorization = Boolean(asRecord(task).requires_token || task.data?.requires_token)
    if (waitingAuthorization && !task.agentReceiptPending && !String(asRecord(task).agentRunId || '').trim()) {
      const state = plannerExecutionState(task)
      const message = state === 'unknown' ? '原任务结果待核对，请在任务工作区核对；未重复提交。'
        : '原任务仍在等待授权，请在任务工作区处理；未重复提交。'
      await addAndSaveMessage('[任务] ' + message, 'ai', { workflowAction: state })
      return
    }
    if (!canonicalTaskBridge.hasCanonicalTarget(task)) {
      const message = '任务未开始：缺少有效能力契约，请重新选择可用能力。'
      currentTask.value = { ...task, completed: false, description: message, data: { ...task.data, execution_state: 'not_started' } }
      await addAndSaveMessage('[任务] ' + message, 'ai', { workflowAction: 'not_started' })
      return
    }
    const current = deps.captureCurrent()
    const shipment = task.type === 'shipment_generate' && !task.agentReceiptPending && !asRecord(task).agentRunId
    const preview = previews.get(task)
    if (task.orderNumberUnconfirmed && !task.agentReceiptPending) return
    if (shipment && (preview || !String(task.customOrderNumber || '').trim())) {
      isExecuting.value = true
      try {
        await (preview ?? hydrateTaskOrderNumber(task))
        if (task.orderNumberUnconfirmed) return
        if (!current() || currentTask.value !== task) return
      } finally {
        isExecuting.value = false
      }
    }
    const payload = { ...(task.payload || {}) }
    if (shipment) {
      const customOrderNumber = String(task?.customOrderNumber || '').trim()
      payload.params = { ...(payload.params || {}) }
      if (customOrderNumber) {
        payload.params.order_number = customOrderNumber
      } else if (Object.prototype.hasOwnProperty.call(payload.params, 'order_number')) {
        delete payload.params.order_number
      }
    }

    isExecuting.value = true
    let keepTaskCard = false
    // Resolve the local row only after the bridge has bound the original run.
    // A pending admission may have a task ID but no run ID until its first read.
    function shipmentRow() {
      const taskId = asString(asRecord(task).agentTaskId)
      const runId = asString(asRecord(task).agentRunId)
      const rows = taskList.value.filter(row => row.type === 'shipment' && row.source === 'shipment'
        && (taskId ? row.payload?.taskId === taskId : !row.payload?.taskId && !!runId))
      const existing = rows.find(row => runId && row.payload?.activeRunId === runId)
        ?? rows.find(row => taskId && !row.payload?.activeRunId && row.payload?.rawRunStatus === 'unknown')
      return existing?.id ?? createTaskId('shipment')
    }

    function finishShipment(message: string, state: string) {
      if (task.type !== 'shipment_generate' || !current() || currentTask.value !== task) return
      const cancelled = state === 'cancelled'
      upsertTask({
        id: shipmentRow(), type: 'shipment', source: 'shipment', title: '发货单生成任务',
        status: cancelled ? 'cancelled' : 'failed', stage: cancelled ? '已取消' : '执行失败',
        error: cancelled ? undefined : message,
        payload: { activeRunId: asRecord(task).agentRunId, taskId: asRecord(task).agentTaskId, rawRunStatus: state },
      })
    }

    try {
      const canonicalResult = await canonicalTaskBridge.executeCanonicalTask(task, asRecord(payload.params))
      if (!current() || currentTask.value !== task) return
      if (!canonicalResult) {
        const message = '任务未开始：缺少有效能力契约，请重新选择可用能力。'
        currentTask.value = { ...task, completed: false, description: message, data: { ...task.data, execution_state: 'not_started' } }
        await addAndSaveMessage('[任务] ' + message, 'ai', { workflowAction: 'not_started' })
        keepTaskCard = true
        return
      }

      const data = asRecord(await canonicalResult.json().catch(() => ({})))
      if (!current() || currentTask.value !== task) return

      const executionState = String(data.execution_state || '')
      if (!['completed', 'failed', 'cancelled', 'interrupted', 'rejected'].includes(executionState)) {
        const message = String(data.message || '任务结果待核对，请查看原任务进度。')
        await addAndSaveMessage('[任务] ' + message, 'ai')
        if (!current() || currentTask.value !== task) return
        keepTaskCard = true
        currentTask.value = { ...task, completed: false, description: message }
        if (task.type === 'shipment_generate') upsertTask({
          id: shipmentRow(), type: 'shipment', source: 'shipment', title: '发货单生成任务',
          status: ['queued', 'accepted'].includes(executionState) ? 'queued'
            : ['planning', 'running', 'retrying'].includes(executionState) ? 'running'
              : executionState === 'paused' ? 'paused' : 'blocked',
          stage: message, payload: { activeRunId: data.run_id, taskId: data.task_id, rawRunStatus: executionState },
        })
        return
      }

      if (data?.requires_token) {
        const state = plannerExecutionState(data)
        const message = state === 'unknown' ? '原任务结果待核对，请在任务工作区核对。'
          : String(data.message || data.token_description || '原任务正在等待授权，请在任务工作区处理。').trim()
        await addAndSaveMessage('[任务] ' + message, 'ai', { workflowAction: state })
        if (!current() || currentTask.value !== task) return
        keepTaskCard = true
        if (task.type === 'shipment_generate') upsertTask({
          id: shipmentRow(), type: 'shipment', source: 'shipment', title: '发货单生成任务',
          status: 'blocked', stage: message,
          payload: { activeRunId: data.run_id, taskId: data.task_id, rawRunStatus: state },
        })
        currentTask.value = {
          ...task,
          completed: false,
          data: { ...task.data, requires_token: true, execution_state: state },
          description: `${message}（未重新执行）`,
        }
        return
      }

      if (canonicalResult.ok) {
        const successMsg = String(data.message || data.msg || '任务执行成功')
        const shipmentDocUrl = task?.type === 'shipment_generate' ? buildShipmentDownloadUrl(data) : ''
        await addAndSaveMessage('[成功] ' + successMsg, 'ai', {
          ...(shipmentDocUrl ? { shipmentDownloadUrl: shipmentDocUrl } : {}),
        })
        if (!current() || currentTask.value !== task) return
        if (task?.type === 'shipment_generate') {
          const shipmentTaskId = shipmentRow()
          lastShipmentExecution.value = {
            ...extractShipmentExecutionContext(data),
            taskListId: shipmentTaskId,
          }
          upsertTask({
            id: shipmentTaskId,
            type: 'shipment',
            source: 'shipment',
            title: '发货单生成任务',
            status: 'running',
            progress: 70,
            payload: { activeRunId: data.run_id, taskId: data.task_id, rawRunStatus: executionState },
            stage: '发货单已生成，待打印',
            summary: buildTaskCompletedDescription(successMsg, data),
            messageRef: getLastAiMessageRef(),
          })
        }
        currentTask.value = {
          ...task,
          title: `${task.title || '任务'}（已完成）`,
          description: buildTaskCompletedDescription(successMsg, data),
          order_number:
            asString(data.order_number) || asString(asRecord(data.data).order_number) || asString(asRecord(data.document).order_number),
          downloadUrl: task?.type === 'shipment_generate' ? buildShipmentDownloadUrl(data) : '',
          completed: true,
        }
        keepTaskCard = true

        if (task.switch_view) {
          handleAutoAction({ type: task.switch_view })
        }
      } else {
        const errMsg = String(data.message || data.msg || data.error || `执行失败 (HTTP ${canonicalResult.status})`)
        const cancelled = executionState === 'cancelled'
        await addAndSaveMessage(cancelled ? '[任务] 原任务已取消' : '[失败] 任务执行失败：' + errMsg, 'ai')
        finishShipment(errMsg, executionState)
      }
    } catch (e: unknown) {
      if (!current() || currentTask.value !== task) return
      const original = asRecord(task)
      if (original.agentRunId || (original.agentTaskId && ![400, 422].includes(Number(asRecord(e).status)))) {
        const detail = errorMessage(e, '网络错误')
        const message = detail.includes('勿重复提交') ? detail : detail + '。原任务结果尚未确认，请先核对原任务，勿重复提交。'
        keepTaskCard = true
        currentTask.value = { ...task, agentReceiptPending: true, completed: false, description: message }
        if (task.type === 'shipment_generate') upsertTask({
          id: shipmentRow(), type: 'shipment', source: 'shipment', title: '发货单生成任务',
          status: 'blocked', stage: message, payload: { activeRunId: original.agentRunId, taskId: original.agentTaskId, rawRunStatus: 'unknown' },
        })
        await addAndSaveMessage('[任务] ' + message, 'ai')
        return
      }
      const msg = errorMessage(e, '网络错误')
      await addAndSaveMessage('[失败] 任务执行失败：' + msg, 'ai')
      finishShipment(msg, 'failed')
    } finally {
      isExecuting.value = false
      if (current() && !keepTaskCard && currentTask.value === task) {
        currentTask.value = null
      }
    }
  }

  function cancelTask() {
    canonicalTaskBridge.cancelCanonicalTask(currentTask.value)
    currentTask.value = null
    orderNumberFetching.value = false
    persistTaskPanelStateForSession()
  }

  return {
    showTaskConfirm,
    setCustomOrderNumber,
    refetchTaskOrderNumber,
    confirmTask,
    cancelTask,
  }
}
