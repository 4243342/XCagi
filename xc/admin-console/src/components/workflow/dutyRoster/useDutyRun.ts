/**
 * 图运行（协作图 run）、任务派发与轮询。
 *
 * 由 DutyRosterGraphPanel.vue 原文机械切分而来（行为保持不变）。
 */
import type { DutyRosterState } from './useDutyRosterState'
import type { RunNodeStatus, DutyGraphRun } from './dutyRosterTypes'
import type { DutyData } from './useDutyRosterData'
import type { DutyExec } from './useDutyExec'
import type { DutySelection } from './useDutySelection'
import { managementTask, isManagementEmployee } from './managementTask'
import { ref, watch, onScopeDispose } from 'vue'
import { productReadAccountEpoch } from '@host/utils/productReadAccountScope'
import { getAuthSessionEpoch } from '@host/utils/authSessionCache'
import { publishButlerTask } from '@host/utils/butlerTaskBus'
import { readWithDeadline } from '@host/utils/readDeadline'
import api from '../../../api/xcmaxMarketProxy'
import { isVirtualEmployee, parseJsonObjectInput } from './dutyRosterConstants'
export function useDutyRun(s: DutyRosterState, data: DutyData, exec: DutyExec, selection: DutySelection) {
  const { employees, missingLocalPackIds, healthMap, depsMap, loading, loadingP2, error, loadWarning, llmStatusMap, llmFernetConfigured, llmStatusFailed, empLlmMap, viewMode, showGapPanel, gapFocusHint, autoRefresh, countdown, capabilityMap, capLoading, runNodeStatusMap, loopRuntimeStatus, showStatsDetail, showMoreActions, detailCollapsed, empCapabilityViewMap, showNoKeyPanel, noKeyLoading, noKeyError, noKeyData, noKeyBusyRow, showAllHandsPanel, allHandsBusy, allHandsError, allHandsReport, allHandsWithResearch, allHandsExpanded, allHandsPlainOpen, allHandsPlainText, allHandsPlainLoading, allHandsPlainReqGen, allHandsMeetingMinutes, allHandsMeetingMinutesEmail, allHandsSessionId, allHandsQuestion, allHandsProgress, showRunPanel, runTargetId, runTaskBrief, runInputJson, runIncludeDependencies, runAllowHighRisk, runMaxConcurrency, runBusy, runError, latestRun, flowNodes, flowEdges, taskBrief, taskInputJson, dispatchConfirmHighRisk, taskRunning, taskResult, taskError, showDispatch, selectedEmp, selectedWorkshop, workshopRouteCopied, execItems, execTotal, execLoading, execLoadingMore, execError, onDutyEmployees, healthLevel, empAreaColor, llmActLevel, anyProviderHasUsableKey, runStatusLevel, capabilityLevel, capabilityColor, capabilityLabel, isDeployedDutyRosterRow } = s
  const { buildRosterEmployeeRows, load, butlerEmployeeRow, seedVirtualEmployees, loadPhase2, loadCapabilities, startAutoRefresh, stopAutoRefresh } = data
  const { fetchExecMetrics } = exec
  const { selectedHealth, selectedDeps, selectedCapabilityView, isSelectedVirtual, selectedLlm, selectedCapability, selectedRunNode } = selection

const managementTaskId = ref('')
const managementRequestKey = ref('')
let taskGeneration = 0
let taskWait: AbortController | undefined
function resetTask() {
  taskGeneration++
  managementTaskId.value = managementRequestKey.value = ''
  taskWait?.abort()
  taskWait = undefined
  taskRunning.value = false
  taskResult.value = taskError.value = null
}
watch([() => selectedEmp.value?.id, productReadAccountEpoch, getAuthSessionEpoch], resetTask, { flush: 'sync' })
onScopeDispose(resetTask)

let runPollTimer = 0
let graphVersion = 0
let graphWait: AbortController | undefined
const commandWait = 15 * 60_000
const unknownResult = '执行结果未确认，后台任务可能仍在运行，请核对执行记录，勿重复提交。'

watch([productReadAccountEpoch, getAuthSessionEpoch], () => {
  stopRunPolling()
  latestRun.value = null
  runNodeStatusMap.value = {}
  runError.value = ''
}, { flush: 'sync' })
onScopeDispose(stopRunPolling)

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
      const result = await readWithDeadline(
        signal => api.adminDutyGraphRunDetail(runId, signal),
        Math.min(12_000, remaining), '读取超时', controller)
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
  if (isManagementEmployee(targetId)) {
    const employee = employees.value.find(row => row.id === targetId)
    if (!employee || employee.source === 'v1_catalog') {
      runError.value = '请先核对管理岗位部署状态。'
      return
    }
    if (taskRunning.value || managementRequestKey.value) {
      runError.value = '请先在员工详情中核对原任务。'
      return
    }
    if (showDispatch.value && taskBrief.value.trim() &&
      (selectedEmp.value?.id !== targetId || taskBrief.value !== runTaskBrief.value || taskInputJson.value !== runInputJson.value)) {
      runError.value = '员工详情中已有其他草稿，请先处理或收起原草稿。'
      return
    }
    // Never translate graph-wide settings into authorization for a host command.
    selectedEmp.value = employee
    taskBrief.value = runTaskBrief.value
    taskInputJson.value = runInputJson.value
    dispatchConfirmHighRisk.value = false
    taskResult.value = taskError.value = null
    if (viewMode.value === 'client') viewMode.value = 'hub'
    showDispatch.value = true
    showRunPanel.value = false
    runError.value = ''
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
    const result = await readWithDeadline(signal => api.adminDutyGraphRunStart({
      target_employee_id: targetId,
      task: runTaskBrief.value.trim(),
      input_data: inputData,
      include_dependencies: runIncludeDependencies.value,
      max_concurrency: Number(runMaxConcurrency.value) || 2,
      allow_high_risk_real_run: runAllowHighRisk.value,
    }, signal), commandWait, unknownResult, graphWait)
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


function commandError(err: unknown) {
  const failure = err as { status?: number, data?: { data?: { detail?: { code?: string, message?: string } } } }
  const status = failure?.status
  const detail = failure?.data?.data?.detail
  if ((status === 409 || status === 410) && detail?.code === 'management_dispatch_required') {
    return detail.message || '该岗位须通过管理端小 X 派工。'
  }
  if (status === 401 || status === 403) return '未获授权，请核对市场管理员登录状态和员工使用权限。'
  if (status === 422) return '任务参数未通过校验，请核对任务内容和市场服务版本。'
  return unknownResult
}

async function showManagementTask(input: Record<string, unknown>, key = '') {
  const employee = selectedEmp.value?.id
  if (!employee || !isManagementEmployee(employee) || taskRunning.value) return
  const generation = ++taskGeneration
  const current = () => generation === taskGeneration
  taskRunning.value = true
  taskError.value = taskResult.value = null
  if (!key) managementTaskId.value = ''
  try {
    const receipt = await managementTask(employee, taskBrief.value.trim(), input, key, current)
    if (!current()) return
    managementRequestKey.value = receipt.key
    managementTaskId.value = receipt.taskId || managementTaskId.value
    if (receipt.error) taskError.value = receipt.message
    else taskResult.value = receipt.message
  } catch (error) {
    if (current()) taskError.value = error instanceof Error ? error.message : unknownResult
  } finally {
    if (current()) taskRunning.value = false
  }
}

async function refreshManagementTask() {
  if (managementRequestKey.value) await showManagementTask({}, managementRequestKey.value)
}

async function dispatchTask() {
  if (managementRequestKey.value) return refreshManagementTask()
  if (!selectedEmp.value || !taskBrief.value.trim() || taskRunning.value) return
  // 数字管家仅分析，不向员工执行接口派发。
  if (isVirtualEmployee(selectedEmp.value.id)) {
    return publishTaskToButler()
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
  if (isManagementEmployee(selectedEmp.value.id)) return showManagementTask(inputData)
  const generation = ++taskGeneration
  const employee = selectedEmp.value
  taskRunning.value = true
  taskResult.value  = null
  taskError.value   = null
  try {
    taskWait = new AbortController()
    const res = await readWithDeadline(signal =>
      api.executeEmployeeTask(employee.id, taskBrief.value.trim(), inputData, signal),
      commandWait, unknownResult, taskWait) as Record<string, unknown>
    if (generation !== taskGeneration) return
    if (!res || (typeof res === 'object' && (res.ok === false || res.success === false
      || res.status === 'failed' || (res.employee_id != null && res.employee_id !== employee.id)))) {
      taskError.value = unknownResult
      return
    }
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
      if (generation !== taskGeneration) return
      void loadPhase2([employee])
      void loadCapabilities([employee])
      void fetchExecMetrics(false)
    }, 1500)
  } catch (e: unknown) {
    if (generation === taskGeneration) taskError.value = commandError(e)
  } finally {
    if (generation === taskGeneration) taskRunning.value = false
  }
}

async function publishTaskToButler() {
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
  const generation = ++taskGeneration
  const current = () => generation === taskGeneration
  taskRunning.value = true
  taskError.value = taskResult.value = null
  try {
    const answer = await publishButlerTask({
      source: 'admin-duty-graph', employeeId: emp.id, employeeName: emp.name || emp.id,
      brief: taskBrief.value.trim(), inputData, includeDependencies: runIncludeDependencies.value,
      maxConcurrency: Number(runMaxConcurrency.value) || 2,
    }, current)
    if (current()) taskResult.value = answer
  } catch (error) {
    if (current()) taskError.value = error instanceof Error ? error.message : '管家结果未确认，请核对原任务。'
  } finally {
    if (current()) taskRunning.value = false
  }
}

// ─────────────────────────────────────────────────────────────────────────────
// Selection

  return {
    applyRunNodeStatus,
    stopRunPolling,
    pollRunDetail,
    startGraphRun,
    managementTaskId, managementRequestKey, refreshManagementTask,
    dispatchTask,
    publishTaskToButler,
  }
}

export type DutyRun = ReturnType<typeof useDutyRun>
