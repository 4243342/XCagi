/**
 * Graph Run 批量执行与单任务派发。
 *
 * 由 AdminDutyEmployeeGraph.vue 原文机械迁出。
 */
import { onScopeDispose, watch } from 'vue'
import { useAuthStore } from '../../../stores/auth'
import { waitForReceipt } from '../../../application/workbenchReceipt'
import { api } from '../../../api'
import { deliveryError, publishButlerTask } from '../../../utils/agent/butlerTaskBus'
import { isDeployedDutyRosterRow, isVirtualEmployee } from './adminDutyConstants'
import type { AdminDutyState } from './useAdminDutyState'
import type { AdminDutyData } from './useAdminDutyData'
import type { AdminDutySelection } from './useAdminDutySelection'
import type { AdminDutyExec } from './useAdminDutyExec'
import type { DutyGraphRun, RunNodeStatus } from './adminDutyTypes'

export function useAdminDutyRun(
  s: AdminDutyState,
  data: AdminDutyData,
  selection: AdminDutySelection,
  exec: AdminDutyExec,
) {
  const { employees, runTargetId, runTaskBrief, runInputJson, runIncludeDependencies,
          runAllowHighRisk, runMaxConcurrency, runBusy, runError, latestRun,
          runNodeStatusMap, selectedEmp, taskBrief, taskInputJson, dispatchConfirmHighRisk,
          taskRunning, taskResult, taskError } = s
  const { selectedCapability } = selection
  const { loadPhase2, loadCapabilities } = data
  const { fetchExecMetrics } = exec
  const auth = useAuthStore()
  let runPollTimer = 0
  let graphVersion = 0
  let dispatchVersion = 0
  let graphWait: AbortController | undefined
  let dispatchWait: AbortController | undefined
  const commandWait = 15 * 60_000

  function clearDispatch() {
    dispatchVersion++
    dispatchWait?.abort()
    dispatchWait = undefined
    taskRunning.value = false
    taskResult.value = taskError.value = null
  }
  watch(() => selectedEmp.value?.id, clearDispatch, { flush: 'sync' })
  watch(() => auth.user?.id, () => {
    stopRunPolling()
    clearDispatch()
    latestRun.value = null
    runNodeStatusMap.value = {}
    runError.value = ''
  }, { flush: 'sync' })
  onScopeDispose(() => {
    stopRunPolling()
    clearDispatch()
  })

function parseJsonObjectInput(raw: string): Record<string, unknown> {
  const text = String(raw || '').trim()
  if (!text) return {}
  let parsed: unknown
  try {
    parsed = JSON.parse(text)
  } catch (err: unknown) {
    throw new Error(err instanceof Error ? err.message : 'input_data JSON 解析失败')
  }
  if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
    throw new Error('input_data 必须是 JSON 对象')
  }
  return parsed as Record<string, unknown>
}


function applyRunNodeStatus(run: DutyGraphRun | null) {
  if (!run || !Array.isArray(run.nodes)) {
    runNodeStatusMap.value = {}
    return
  }
  const next: Record<string, RunNodeStatus> = {}
  for (const node of run.nodes) {
    const eid = String(node?.employee_id ?? '').trim()
    if (!eid) continue
    const raw = String(node?.status ?? '').trim() as RunNodeStatus
    next[eid] = (['pending', 'running', 'success', 'failed', 'skipped'] as RunNodeStatus[]).includes(raw)
      ? raw
      : 'idle'
  }
  runNodeStatusMap.value = next
}


function stopRunPolling() {
  graphVersion++
  runBusy.value = false
  graphWait?.abort()
  graphWait = undefined
  clearTimeout(runPollTimer)
  runPollTimer = 0
}

function checkedRun(value: unknown, targetId: string, runId?: number): DutyGraphRun {
  const run = value as DutyGraphRun
  if (!Number.isSafeInteger(run?.id) || run.id <= 0 || (runId !== undefined && run.id !== runId)
      || !targetId || run.target_employee_id !== targetId || !Array.isArray(run.nodes)
      || !['pending', 'running', 'completed', 'failed', 'blocked'].includes(run.status)) {
    throw new Error('无法核对原任务编号、员工或状态，请核对执行记录，勿重复提交。')
  }
  return run
}

async function pollRunDetail(runId: number) {
  if (runBusy.value || (latestRun.value && latestRun.value.id !== runId)) return
  stopRunPolling()
  const version = graphVersion
  const target = latestRun.value?.target_employee_id || runTargetId.value
  const until = Date.now() + commandWait
  const controller = new AbortController()
  graphWait = controller
  runError.value = ''
  async function refresh() {
    if (version !== graphVersion) return
    try {
      const remaining = until - Date.now()
      if (remaining <= 0) throw new Error('查看进度超时')
      const result = await waitForReceipt(Math.min(12_000, remaining),
        signal => api.adminDutyGraphRunDetail(runId, signal), controller.signal)
      if (version !== graphVersion) return
      const run = checkedRun(result, target, runId)
      latestRun.value = run
      applyRunNodeStatus(run)
      if (run.status === 'running' || run.status === 'pending') {
        runPollTimer = window.setTimeout(refresh, Math.min(2000, Math.max(0, until - Date.now())))
      }
    } catch (err) {
      if (version !== graphVersion) return
      const reason = err instanceof Error && err.message.includes('超时') ? '读取超时' : '状态未确认'
      runError.value = '任务 #' + runId + ' ' + reason + '，请核对原任务，勿重复提交。'
    }
  }
  await refresh()
}

async function startGraphRun() {
  if (runBusy.value) return
  const targetId = String(runTargetId.value || '').trim()
  if (!targetId) {
    runError.value = '请选择目标员工'
    return
  }
  if (!runTaskBrief.value.trim()) {
    runError.value = '请填写任务 brief'
    return
  }
  let inputData: Record<string, unknown> = {}
  try {
    inputData = parseJsonObjectInput(runInputJson.value)
  } catch (err: unknown) {
    runError.value = err instanceof Error ? err.message : String(err)
    return
  }
  stopRunPolling()
  const version = graphVersion
  latestRun.value = null
  runNodeStatusMap.value = {}
  // The server executes synchronously. Stop waiting without cancelling or replaying the write.
  graphWait = new AbortController()
  runBusy.value = true
  runError.value = ''
  try {
    const result = await waitForReceipt(commandWait, () => api.adminDutyGraphRunStart({
      target_employee_id: targetId,
      task: runTaskBrief.value.trim(),
      input_data: inputData,
      include_dependencies: runIncludeDependencies.value,
      max_concurrency: Number(runMaxConcurrency.value) || 2,
      allow_high_risk_real_run: runAllowHighRisk.value,
    }), graphWait.signal)
    if (version !== graphVersion) return
    const run = checkedRun(result, targetId)
    latestRun.value = run
    applyRunNodeStatus(run)
    if (run.status === 'running' || run.status === 'pending') {
      runBusy.value = false
      void pollRunDetail(run.id)
    }
    const refreshVersion = graphVersion
    setTimeout(() => {
      if (refreshVersion !== graphVersion) return
      void loadPhase2(employees.value.filter(isDeployedDutyRosterRow))
      void loadCapabilities(employees.value.filter(isDeployedDutyRosterRow))
    }, 1200)
  } catch (err: unknown) {
    if (version === graphVersion) runError.value = commandError(err)
  } finally {
    if (version === graphVersion) runBusy.value = false
  }
}


function commandError(error: unknown) {
  return error instanceof Error && error.message !== '等待回执超时'
    ? error.message : '等待执行回执超时，后台任务可能仍在运行，请核对执行记录，勿重复提交。'
}

async function dispatchTask() {
  if (!selectedEmp.value || !taskBrief.value.trim() || taskRunning.value) return
  // 数字管家无后端 execute 接口；点击「派发执行」直接转走事件总线，让浮窗管家接手。
  if (isVirtualEmployee(selectedEmp.value.id)) {
    publishTaskToButler()
    return
  }
  if (selectedCapability.value?.risk?.high_risk && !dispatchConfirmHighRisk.value) {
    taskError.value = '该员工包含高风险动作，请先勾选二次确认后再执行'
    return
  }
  let inputData: Record<string, unknown> = {}
  try {
    inputData = parseJsonObjectInput(taskInputJson.value)
  } catch (err: unknown) {
    taskError.value = err instanceof Error ? err.message : String(err)
    return
  }
  const employee = selectedEmp.value
  const version = ++dispatchVersion
  dispatchWait = new AbortController()
  taskRunning.value = true
  taskResult.value  = null
  taskError.value   = null
  try {
    const res = await waitForReceipt(commandWait, () =>
      api.executeEmployeeTask(employee.id, taskBrief.value.trim(), inputData), dispatchWait.signal) as Record<string, unknown>
    if (version !== dispatchVersion) return
    // Normalise result to a readable string
    if (typeof res === 'string') {
      taskResult.value = res
    } else if (res?.summary) {
      taskResult.value = String(res.summary)
    } else {
      const summary = {
        duration_ms: Number(res?.duration_ms ?? 0) || 0,
        llm_tokens: Number(res?.llm_tokens ?? 0) || 0,
        cognition_error: typeof res?.cognition_error === 'string' ? res.cognition_error : '',
        result: res?.result ?? null,
      }
      taskResult.value = JSON.stringify(summary, null, 2)
    }
    // Refresh health + execution list for this employee after execution
    setTimeout(() => {
      if (version !== dispatchVersion) return
      void loadPhase2([employee])
      void loadCapabilities([employee])
      void fetchExecMetrics(false)
    }, 1500)
  } catch (e: unknown) {
    if (version === dispatchVersion) taskError.value = commandError(e)
  } finally {
    if (version === dispatchVersion) taskRunning.value = false
  }
}


function publishTaskToButler() {
  if (!selectedEmp.value || !taskBrief.value.trim() || taskRunning.value) return
  if (selectedCapability.value?.risk?.high_risk && !dispatchConfirmHighRisk.value) {
    taskError.value = '该员工包含高风险动作，请先勾选二次确认后再发布'
    return
  }
  let inputData: Record<string, unknown> = {}
  try {
    inputData = parseJsonObjectInput(taskInputJson.value)
  } catch (err: unknown) {
    taskError.value = err instanceof Error ? err.message : String(err)
    return
  }
  const emp = selectedEmp.value
  const delivery = publishButlerTask({
    source: 'admin-duty-graph',
    employeeId: emp.id,
    employeeName: emp.name || emp.id,
    brief: taskBrief.value.trim(),
    inputData,
    includeDependencies: runIncludeDependencies.value,
    allowHighRisk: dispatchConfirmHighRisk.value || runAllowHighRisk.value,
    maxConcurrency: Number(runMaxConcurrency.value) || 2,
  })
  taskError.value = deliveryError(delivery.admission) || null
  taskResult.value = taskError.value ? null : `数字管家已在当前页面接收「${emp.name || emp.id}」任务，请在对话中查看进度。停止对话或离开页面会清空等待中的任务。`
}


  return { startGraphRun, stopRunPolling, pollRunDetail, dispatchTask, publishTaskToButler, applyRunNodeStatus }
}

export type AdminDutyRun = ReturnType<typeof useAdminDutyRun>
