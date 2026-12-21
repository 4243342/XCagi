import { readWithDeadline } from '@/utils/readDeadline'
import { AuthenticatedEventStream } from '@/utils/authenticatedEventStream'
import { computed, ref } from 'vue'
import { defineStore } from 'pinia'
import agentRunsApi from '@/api/agentRuns'
import { approveTaskRun } from '@/api/agentRunApproval'
import type { AgentTaskResponse, AgentTaskRuntime, AgentTaskSummary } from '@/api/agentRuns'
import { buildFullApiUrl, shouldRetryRead } from '@/api/core'
import { AGENT_TERMINAL_STATES, isQueuedControlConflict, pendingTaskAction, taskHasUncertainReceipt } from '@/utils/agentRunExecution'
import { taskEmployeeIds } from '@/utils/workflowEmployeeTaskState'
import { taskNeedsApproval, taskStatusOf } from '@/utils/taskWorkspacePresentation'

let sessionUnauthorizedBound = false
type TaskControlAction = 'approve' | 'pause' | 'cancel' | 'resume' | 'retry'

// Include URL resolution and session refresh in the budget. A stalled adapter
// must release the UI even if it ignores the underlying fetch cancellation.
const LIST_READ_TIMEOUT_MS = 30_000

async function readTaskState<T>(
  label: string,
  read: (signal: AbortSignal) => Promise<T>,
  controller: AbortController,
  timeoutMs = 12_000,
): Promise<T> {
  return readWithDeadline(read, timeoutMs, `${label}读取超时，请重试`, controller)
}

function errorMessage(error: unknown): string {
  if (error instanceof Error && error.message) return error.message
  return '工作区列表暂时不可用'
}

function isUnauthorized(error: unknown): boolean {
  const status = Number((error as { status?: number } | null)?.status || 0)
  return status === 401 || status === 403
}

function controlRunId(task: AgentTaskSummary) {
  return task.active_run_id || task.active_run?.run_id
}

function validTaskSnapshot(task: AgentTaskSummary): boolean {
  if (!task || typeof task.task_id !== 'string' || !task.task_id.trim()
      || typeof task.status !== 'string' || !task.status.trim()) return false
  const objects = (rows: unknown) => rows == null || (Array.isArray(rows)
    && rows.every(row => row !== null && typeof row === 'object' && !Array.isArray(row)))
  if (!objects(task.runs)) return false
  const validRun = (run: NonNullable<AgentTaskSummary['active_run']>) =>
    typeof run.run_id === 'string' && !!run.run_id.trim()
    && (run.user_id === undefined || run.user_id === task.user_id)
    && objects(run.steps) && objects(run.events)
  return (task.active_run == null || (validRun(task.active_run)
    && (!task.active_run_id || task.active_run_id === task.active_run.run_id)))
    && (task.runs ?? []).every(validRun)
}

function validSummaries(rows: AgentTaskSummary[]): AgentTaskSummary[] {
  // Count before validation so a broken copy cannot select a conflicting run.
  const counts = new Map<string, number>()
  for (const row of rows) {
    if (typeof row?.task_id === 'string') counts.set(row.task_id, (counts.get(row.task_id) ?? 0) + 1)
  }
  // A lightweight update can advance the run ID before replacing the embedded
  // run. Keep the new summary without attributing the old run to this attempt.
  return rows.map(row => row?.active_run_id && row.active_run?.run_id && row.active_run.run_id !== row.active_run_id
    ? { ...row, active_run: undefined }
    : row).filter(row => validTaskSnapshot(row) && counts.get(row.task_id) === 1)
}

function hasRequestedDetail(response: AgentTaskResponse, id: string): response is AgentTaskResponse & { data: AgentTaskSummary } {
  const task = response?.data
  return response?.success === true && task?.task_id === id && validTaskSnapshot(task) &&
    !('snapshot_only' in task && task.snapshot_only) && Number.isSafeInteger(task.attempt) && task.attempt > 0
}

function taskStatusBehind(detail: AgentTaskSummary, latest: AgentTaskSummary | null, verifyDetail = false): boolean {
  if (!latest || latest.task_id !== detail.task_id || latest.user_id !== detail.user_id || latest.tenant_id !== detail.tenant_id
    || latest.attempt !== detail.attempt || !controlRunId(detail) || controlRunId(latest) !== controlRunId(detail)
    || latest.status === detail.status) return false
  const summaryAt = Date.parse(latest.updated_at || '')
  const detailAt = Date.parse(detail.updated_at || '')
  // An equal-timestamp detail that disagrees with the observed state is not verified.
  // For list merging alone, retain the existing terminal-state precedence.
  return summaryAt > detailAt || (summaryAt === detailAt && (verifyDetail
    || (AGENT_TERMINAL_STATES.has(latest.status) && !AGENT_TERMINAL_STATES.has(detail.status))))
}

function mergeListSnapshot(incoming: AgentTaskSummary, known?: AgentTaskSummary | null): AgentTaskSummary {
  // A reconnect may replay the last progress tick after the terminal event.
  // Explicit reconciliation evidence must still reach the task controls.
  if (known && taskStatusBehind(incoming, known) && !taskHasUncertainReceipt(incoming)) return known
  const merged = mergeTaskSnapshot(incoming, known)
  // An explicit rejection is not a compact omission. A replay without a
  // newer timestamp cannot reattach that run to the same task/attempt.
  if (known?.active_run === null && merged.task_id === known.task_id
      && merged.user_id === known.user_id && merged.tenant_id === known.tenant_id
      && merged.attempt === known.attempt && merged.status === known.status
      && controlRunId(merged) === controlRunId(known)
      && !(Date.parse(merged.updated_at || '') > Date.parse(known.updated_at || ''))) {
    return { ...merged, active_run: null, runs: known.runs ?? merged.runs, capabilities: known.capabilities }
  }
  return merged
}

function mergeDetailWithSummary(detail: AgentTaskSummary, summary: AgentTaskSummary, confirmedSummary = false): AgentTaskSummary {
  // Do not promote a prior snapshot's output or run history into the current
  // summary. Task and run status can legitimately differ in one server reply.
  const runId = controlRunId(summary)
  if (detail.task_id !== summary.task_id || detail.user_id !== summary.user_id || detail.tenant_id !== summary.tenant_id
      || detail.attempt !== summary.attempt || detail.status !== summary.status || !runId || controlRunId(detail) !== runId
      || (detail.active_run && summary.active_run && detail.active_run.status !== summary.active_run.status)) return summary
  return {
    ...detail,
    ...summary,
    runs: confirmedSummary ? summary.runs ?? detail.runs : detail.runs ?? summary.runs,
    // Preserve the server's explicit rejection; undefined is a lightweight omission.
    active_run: summary.active_run === null
      ? null
      : detail.active_run && summary.active_run
        ? { ...detail.active_run, ...summary.active_run }
        : summary.active_run ?? detail.active_run,
    capabilities: summary.active_run === null ? summary.capabilities
      : Object.keys(summary.capabilities || {}).length ? summary.capabilities : detail.capabilities,
  }
}

function mergeTaskSnapshot(incoming: AgentTaskSummary, known?: AgentTaskSummary | null): AgentTaskSummary {
  if (known?.task_id === incoming.task_id) {
    if (
      known.attempt > incoming.attempt ||
      (known.attempt === incoming.attempt && Date.parse(known.updated_at || '') > Date.parse(incoming.updated_at || ''))
    )
      return known
  }
  if (known?.task_id === incoming.task_id && known.active_run_id === incoming.active_run_id && !taskEmployeeIds(incoming).length) {
    const ids = taskEmployeeIds(known)
    if (ids.length)
      incoming = { ...incoming, metadata: { ...incoming.metadata, employee_ids: ids, employee_id: ids.length === 1 ? ids[0] : '' } }
  }
  if (
    known?.progress?.basis !== 'files' ||
    known.task_id !== incoming.task_id ||
    !incoming.active_run_id ||
    known.active_run_id !== incoming.active_run_id
  )
    return incoming
  if (incoming.progress?.basis === 'files') {
    const knownAt = Date.parse(known.progress.updated_at || '')
    const incomingAt = Date.parse(incoming.progress.updated_at || '')
    if (!(knownAt > incomingAt)) return incoming
  }
  return { ...incoming, progress: known.progress }
}

export const useAgentTaskCenterStore = defineStore('agentTaskCenter', () => {
  const tasks = ref<AgentTaskSummary[]>([])
  const compactDetailHeartbeat = ref(0)
  const selectedTask = ref<AgentTaskSummary | null>(null)
  const selectedTaskId = ref('')
  const drawerOpen = ref(false)
  const loading = ref(false)
  const actionPending = ref('')
  const connected = ref(false)
  const stale = ref(true)
  const lastVerifiedAt = ref(0)
  const error = ref('')
  type DetailRead = { taskId: string; status: 'idle' | 'loading' | 'refreshing' | 'ready' | 'failed'; message: string; retryOutsideList?: boolean }
  const detailRead = ref<DetailRead>({ taskId: '', status: 'idle', message: '' })
  const selectedDetailRead = computed<DetailRead>(() => detailRead.value.taskId === selectedTaskId.value
    ? detailRead.value
    : { taskId: selectedTaskId.value, status: 'idle', message: '' })
  const runtime = ref<AgentTaskRuntime>({ running: false, max_workers: 4, active_count: 0 })
  const runtimeConfirmed = ref(false)
  let runtimeController: AbortController | null = null
  let listController: AbortController | null = null
  let controlRead: AbortController | null = null
  type PendingApproval = { owner?: AbortSignal; controller: AbortController; submitted: boolean; dismissed: boolean }
  let pendingApproval: PendingApproval | null = null
  function dismissApproval() {
    if (!pendingApproval) return
    pendingApproval.dismissed = true
    // A command already sent must keep its readback, even after the drawer closes.
    if (!pendingApproval.submitted) pendingApproval.controller.abort()
  }
  // Keep an uncertain admission across route changes in this app only. The
  // draft is never written to browser storage or sent by a navigation event.
  const pendingEmployeeSubmission = ref<{
    taskId: string; scope: string; employeeId: string; task: string; skill: string
  } | null>(null)
  const pendingRetries = new Map<string, { runId: string; attempt: number }>()
  let detailController: AbortController | null = null
  let stream: AuthenticatedEventStream | null = null
  let reconnectTimer: number | null = null
  let fallbackTimer: number | null = null
  let reconnectFailures = 0
  let started = false
  let authPaused = false
  let scopeVersion = 0
  let detailRequestVersion = 0
  let selectionVersion = 0
  let snapshotRevision = 0
  let refreshInFlight: Promise<void> | null = null
  let detailInFlight: Promise<void> | null = null

  const attentionCount = computed(() => tasks.value.filter((task) => [
    'waiting_user', 'waiting_approval', 'waiting_input', 'waiting_auth', 'waiting_verification', 'verification_failed',
    'waiting_delivery', 'delivery_failed', 'blocked', 'failed', 'unknown',
  ].includes(taskStatusOf(task))).length)
  const unreadCount = computed(() =>
    tasks.value.reduce(
      (total, task) => total + Math.max(0, Number(task.unread_count ?? (task.attention_state === 'result_unread' ? 1 : 0)) || 0),
      0,
    ),
  )
  const approvalCount = computed(() => tasks.value.filter(taskNeedsApproval).length)
  const activeCount = computed(
    () => tasks.value.filter((task) => ['queued', 'planning', 'running', 'retrying', 'paused'].includes(task.status)).length,
  )

  function replaceTasks(snapshot: AgentTaskSummary[], confirmed?: AgentTaskSummary): void {
    if (!Array.isArray(snapshot)) throw new Error('任务快照格式无效')
    const valid = validSummaries(snapshot)
    if (snapshot.length && !valid.length) throw new Error('任务快照格式无效')
    snapshotRevision += 1
    stale.value = valid.length !== snapshot.length
    error.value = stale.value ? '部分任务记录无法核对，请刷新任务列表' : ''
    if (!stale.value) lastVerifiedAt.value = Date.now()
    const previous = new Map(tasks.value.map((task) => [task.task_id, task]))
    tasks.value = valid.map((task) => {
      const merged = mergeListSnapshot(mergeListSnapshot(task, previous.get(task.task_id)), selectedTask.value)
      // A list without a newer revision cannot undo the post-command read.
      if (confirmed && merged.task_id === confirmed.task_id && merged.attempt === confirmed.attempt
          && controlRunId(merged) === controlRunId(confirmed)
          && !(Date.parse(merged.updated_at || '') > Date.parse(confirmed.updated_at || ''))) {
        return mergeDetailWithSummary(merged, confirmed, true)
      }
      return merged
    })
    if (!selectedTaskId.value) return
    const summary = tasks.value.find((task) => task.task_id === selectedTaskId.value)
    if (summary) {
      const detail = selectedTask.value
      const sameRun = detail?.task_id === summary.task_id && detail.active_run_id === summary.active_run_id && detail.attempt === summary.attempt
      // The workspace can start its first read with only a selected ID.
      // Compare against the previous list before replacing that first detail.
      const prior = detail?.task_id === summary.task_id ? detail : previous.get(summary.task_id)
      const readStatus = selectedDetailRead.value.status
      const superseded = readStatus === 'loading' && prior && (
        summary.attempt > prior.attempt ||
        (controlRunId(prior) && controlRunId(summary) && controlRunId(prior) !== controlRunId(summary))
      )
      if (superseded || (!sameRun && (readStatus === 'ready' || readStatus === 'refreshing'))) {
        detailRequestVersion++
        detailController?.abort()
        detailRead.value = { taskId: selectedTaskId.value, status: 'idle', message: '' }
      }
      selectedTask.value = sameRun ? mergeDetailWithSummary(detail, summary) : summary
      if (superseded) void refreshDetail()
    }
  }

  async function refreshRuntime(): Promise<void> {
    if (runtimeController) return
    const controller = new AbortController()
    runtimeController = controller
    try {
      const response = await readTaskState('执行服务状态', signal => agentRunsApi.getTaskRuntime(signal), controller)
      if (controller !== runtimeController) return
      if (response.success === false || typeof response.data?.running !== 'boolean') {
        runtimeConfirmed.value = false
        return
      }
      runtime.value = response.data
      runtimeConfirmed.value = true
    } catch (reason) {
      if (controller !== runtimeController) return
      runtimeConfirmed.value = false
      if (isUnauthorized(reason)) pauseForLoggedOutSession()
    } finally {
      if (controller === runtimeController) runtimeController = null
    }
  }

  async function refresh(afterAction = false, background = false, confirmed?: AgentTaskSummary): Promise<void> {
    const requestedScopeVersion = scopeVersion
    while (refreshInFlight) {
      await refreshInFlight
      if (!afterAction || requestedScopeVersion !== scopeVersion) return
    }
    const requestedRevision = snapshotRevision
    // Runtime aggregation is independent of the list. Sample it once per
    // refresh, never once per SSE update under a burst of task progress.
    void refreshRuntime()
    loading.value = !background
    const controller = new AbortController()
    listController = controller
    const request = (async () => {
      try {
        const taskResponse = await readTaskState('任务列表', signal => agentRunsApi.listTasks({ limit: 200, compact: true }, signal), controller, LIST_READ_TIMEOUT_MS)
        if (requestedScopeVersion !== scopeVersion) return
        if (taskResponse.success === false || !Array.isArray(taskResponse.data)) {
          throw new Error('任务状态读取失败，保留上次记录，请刷新核对')
        }
        // A slower HTTP response must not erase an already-applied stream update.
        if (requestedRevision === snapshotRevision) {
          replaceTasks(taskResponse.data, confirmed === selectedTask.value ? confirmed : undefined)
        } else {
          // Older stored tasks may lack the identity projection until their next write.
          // Enrich matching runs from the detail response without losing newer tasks.
          const details = new Map(validSummaries(taskResponse.data).map((task) => [task.task_id, task]))
          tasks.value = tasks.value.map((task) => mergeTaskSnapshot(task, details.get(task.task_id)))
        }
      } catch (reason) {
        if (requestedScopeVersion !== scopeVersion) return
        if (isUnauthorized(reason)) {
          pauseForLoggedOutSession()
          return
        }
        if (requestedRevision !== snapshotRevision) return
        error.value = errorMessage(reason)
        stale.value = true
      } finally {
        if (controller === listController) listController = null
        if (requestedScopeVersion === scopeVersion) loading.value = false
      }
    })()
    refreshInFlight = request
    try {
      await request
    } finally {
      if (refreshInFlight === request) refreshInFlight = null
    }
  }

  function refreshDetail(): Promise<void> {
    return startDetailRead(false)
  }

  function refreshOutsideList(): Promise<void> {
    // Only a failed heartbeat on a previously verified detail earns one retry.
    // A second failure leaves the manual retry control in place.
    return startDetailRead(selectedDetailRead.value.status === 'ready')
  }

  function startDetailRead(heartbeat: boolean): Promise<void> {
    if (detailInFlight && ['loading', 'refreshing'].includes(selectedDetailRead.value.status)) return detailInFlight
    const request = readSelectedDetail(heartbeat)
    detailInFlight = request
    return request.finally(() => {
      if (detailInFlight === request) detailInFlight = null
    })
  }

  async function readSelectedDetail(heartbeat: boolean): Promise<void> {
    if (!selectedTaskId.value) return
    const requestedTaskId = selectedTaskId.value
    const requestedScopeVersion = scopeVersion
    const requestVersion = ++detailRequestVersion
    detailController?.abort()
    const controller = new AbortController()
    detailController = controller
    const refreshing = selectedDetailRead.value.status === 'ready' && selectedTask.value?.task_id === requestedTaskId
    detailRead.value = { taskId: requestedTaskId, status: refreshing ? 'refreshing' : 'loading', message: '' }
    const isCurrent = () =>
      requestedScopeVersion === scopeVersion && requestedTaskId === selectedTaskId.value && requestVersion === detailRequestVersion
    try {
      const noBaseline = selectedTask.value?.task_id !== requestedTaskId
        && !tasks.value.some(task => task.task_id === requestedTaskId)
      const response = await readTaskState('任务详情', async signal => {
        const first = await agentRunsApi.getTask(requestedTaskId, undefined, signal)
        if (signal.aborted || !isCurrent() || !hasRequestedDetail(first, requestedTaskId)) return first
        // A list update can overtake an in-flight detail read even within one run.
        // Share the original deadline and allow at most one additional GET.
        const latest = selectedTask.value
        const newerAttempt = noBaseline && latest?.task_id === requestedTaskId
          && latest.user_id === first.data.user_id && latest.tenant_id === first.data.tenant_id
          && Number.isSafeInteger(latest.attempt) && latest.attempt > first.data.attempt
        if (!newerAttempt && !taskStatusBehind(first.data, latest, true)) return first
        return agentRunsApi.getTask(requestedTaskId, undefined, signal)
      }, controller)
      if (!isCurrent()) return
      if (!hasRequestedDetail(response, requestedTaskId)) {
        throw new Error('任务详情读取失败，请刷新核对')
      }
      if (taskStatusBehind(response.data, selectedTask.value, true)) {
        throw new Error('任务状态已更新，详情尚未同步，请重新读取')
      }
      publishDetail(response.data)
    } catch (reason) {
      if (!isCurrent()) return
      const message = reason instanceof Error && reason.message ? reason.message : '任务详情读取失败，请刷新核对'
      const retryOutsideList = heartbeat && (controller.signal.aborted || shouldRetryRead(reason, {}))
      detailRead.value = { taskId: requestedTaskId, status: 'failed', message, ...(retryOutsideList && { retryOutsideList }) }
      error.value = errorMessage(reason)
    } finally {
      if (controller === detailController) detailController = null
    }
  }

  function publishDetail(detail: AgentTaskSummary, select = false) {
    const requestedTaskId = detail.task_id
    const summary = tasks.value.find((task) => task.task_id === requestedTaskId)
    for (const known of [summary, selectedTask.value]) {
      if (known?.task_id !== requestedTaskId) continue
      if (known.user_id !== detail.user_id || known.tenant_id !== detail.tenant_id
        || (known.attempt === detail.attempt && controlRunId(known) && controlRunId(known) !== controlRunId(detail))) {
        throw new Error('任务归属或当前运行不一致，请重新读取详情')
      }
    }
    const latest = mergeTaskSnapshot(mergeTaskSnapshot(detail, summary), selectedTask.value)
    if (latest.active_run_id !== detail.active_run_id || latest.attempt !== detail.attempt) {
      throw new Error('任务的当前运行已变更，请重新读取详情')
    }
    if (select) {
      showTaskList()
      selectedTaskId.value = requestedTaskId
    }
    selectedTask.value = mergeDetailWithSummary(detail, latest)
    detailRead.value = { taskId: requestedTaskId, status: 'ready', message: '' }
    if (!stale.value) error.value = ''
  }

  // A submitted task may have left the 200-row window. Do not replace the
  // current selection until the original detail and current run agree.
  async function recoverSubmittedTask(id: string, controller: AbortController, current: () => boolean) {
    const version = scopeVersion
    const selection = selectionVersion
    const previousSelection = selectedTaskId.value
    const response = await readTaskState('原任务', signal => agentRunsApi.getTask(id, undefined, signal), controller)
    if (version !== scopeVersion || selection !== selectionVersion || selectedTaskId.value !== previousSelection || !current() || controller.signal.aborted) return false
    if (!hasRequestedDetail(response, id) || typeof response.data.active_run_id !== 'string'
      || !response.data.active_run_id.trim()) return false
    publishDetail(response.data, true)
    return true
  }

  async function openTask(taskId: string): Promise<void> {
    if (selectedTaskId.value !== taskId) {
      dismissApproval()
      selectionVersion++
    }
    selectedTaskId.value = taskId
    drawerOpen.value = true
    selectedTask.value = tasks.value.find((task) => task.task_id === taskId) || null
    await refreshDetail()
  }

  async function markTaskRead(taskId: string, observedVersion: string): Promise<AgentTaskSummary | undefined> {
    const id = String(taskId || '').trim()
    if (!id || !observedVersion) return
    const requestedScopeVersion = scopeVersion
    try {
      const response = await agentRunsApi.markTaskRead(id, observedVersion)
      if (requestedScopeVersion !== scopeVersion) return
      const updated = response.data
      if (response.success !== true || updated?.task_id !== id || !validTaskSnapshot(updated) || updated.result_read_version !== observedVersion ||
          updated.attention_state !== '') return
      const summary = tasks.value.find((task) => task.task_id === id)
      for (const current of [summary, selectedTask.value]) {
        if (current?.task_id !== id) continue
        if (current.result_read_version && current.result_read_version !== observedVersion) return
        if (current.active_run_id && current.active_run_id !== updated.active_run_id) return
        if (current.attempt !== updated.attempt) return
      }
      const task = mergeTaskSnapshot(mergeTaskSnapshot(updated, summary), selectedTask.value)
      tasks.value = tasks.value.map((current) => (current.task_id === id ? { ...current, ...task } : current))
      if (selectedTaskId.value === id) selectedTask.value = task
      error.value = ''
      return updated
    } catch (reason) {
      if (requestedScopeVersion !== scopeVersion) return
      error.value = errorMessage(reason)
    }
  }

  function closeDrawer(): void {
    if (!pendingApproval?.owner) dismissApproval()
    drawerOpen.value = false
  }

  function showTaskList(): void {
    dismissApproval()
    selectionVersion++
    detailRequestVersion += 1
    detailController?.abort()
    detailRead.value = { taskId: '', status: 'idle', message: '' }
    selectedTask.value = null
    selectedTaskId.value = ''
  }

  async function applyControl(
    task: AgentTaskSummary, action: TaskControlAction, current: () => boolean, approval: PendingApproval | null,
  ): Promise<{ runId: string; alreadyQueued: boolean }> {
    if (!current()) throw new Error('任务的当前运行或可用操作已变更，请重新读取详情核对')
    const runId = controlRunId(task)
    if (!runId) throw new Error('工作区当前没有可控制的运行')
    let result
    try {
      result =
        action === 'approve'
          ? await approveTaskRun(runId, current, approval ? {
              controller: approval.controller,
              onGrant: () => { approval.submitted = true },
            } : undefined)
          : await {
              pause: agentRunsApi.pauseRun,
              cancel: agentRunsApi.cancelRun,
              resume: agentRunsApi.resumeRun,
              retry: agentRunsApi.retryRun,
            }[action](runId)
    } catch (reason) {
      if (isQueuedControlConflict(reason, action, runId, task.task_id)) return { runId, alreadyQueued: true }
      throw reason
    }
    if (result?.success === false) throw new Error(result.message || '任务操作未被服务端接受')
    const receipt = result?.data
    if (result?.success !== true || typeof receipt?.run_id !== 'string' || !receipt.run_id.trim()
        || (action !== 'retry' && receipt.run_id !== runId)
        || ('task_id' in receipt && receipt.task_id !== task.task_id)) {
      throw new Error('任务操作回执不符，请核对原任务，勿重复提交')
    }
    return { runId: receipt.run_id, alreadyQueued: false }
  }

  async function controlTask(taskId: string, action: TaskControlAction, owner?: AbortSignal): Promise<void> {
    const id = String(taskId || '').trim()
    if (!id || actionPending.value || owner?.aborted) return
    const observed = selectedTask.value?.task_id === id ? selectedTask.value : tasks.value.find(task => task.task_id === id)
    const requestedScopeVersion = scopeVersion
    const selected = selectedTaskId.value === id
    const selection = selectionVersion
    const currentSelection = () => requestedScopeVersion === scopeVersion &&
      (!selected || (selectedTaskId.value === id && selectionVersion === selection))
    actionPending.value = action
    error.value = ''
    const controller = new AbortController()
    const approval: PendingApproval | null = action === 'approve' && selected
      ? { controller, owner, submitted: false, dismissed: false } : null
    pendingApproval = approval
    const dismiss = () => { if (pendingApproval === approval) dismissApproval() }
    owner?.addEventListener('abort', dismiss, { once: true })
    try {
      controlRead = controller
      const response = await readTaskState('操作前任务详情', signal => agentRunsApi.getTask(id, undefined, signal), controller)
      if (!currentSelection() || approval?.dismissed) return
      if (!hasRequestedDetail(response, id)) throw new Error('工作区任务不存在或状态读取失败')
      if (observed && (controlRunId(observed) !== controlRunId(response.data) || observed.attempt !== response.data.attempt)) {
        throw new Error('任务的当前运行已变更，请重新读取详情')
      }
      const detail = response.data
      const pending = pendingRetries.get(id)
      if (pending && controlRunId(detail) !== pending.runId && !(detail.attempt > pending.attempt)) {
        throw new Error('重试已提交，尚未读取到新运行，请刷新核对，勿重复提交')
      }
      if (taskHasUncertainReceipt(detail)) throw new Error('当前任务结果待核对，勿重复提交')
      pendingRetries.delete(id)
      // A worker may still be applying this exact request even when the run
      // status permits a new command. Keep other actions available.
      const latestTask = () => selected ? selectedTask.value : tasks.value.find(row => row.task_id === id)
      if (pendingTaskAction(latestTask()) === action) return
      if (pendingTaskAction(detail) === action) {
        if (selected) publishDetail(detail)
        else void refresh(true)
        return
      }
      const sameTarget = () => {
        if (!currentSelection() || approval?.dismissed) return false
        const latest = latestTask()
        if (latest && taskHasUncertainReceipt(latest)) return false
        // A button can be withdrawn while the pre-command GET is pending.
        if (detail.capabilities?.[action] === false || latest?.capabilities?.[action] === false) return false
        return !latest || (latest.task_id === id && controlRunId(latest) === controlRunId(detail)
          && latest.attempt === detail.attempt)
      }
      const { runId: expectedRunId, alreadyQueued } = await applyControl(detail, action, sameTarget, approval)
      if (requestedScopeVersion !== scopeVersion) return
      if (action === 'retry' && expectedRunId && expectedRunId !== controlRunId(detail)) {
        pendingRetries.set(id, { runId: expectedRunId, attempt: detail.attempt + 1 })
      }
      const unconfirmed = alreadyQueued
        ? '未重复提交，原任务当前状态无法核实，请刷新核对'
        : '操作已提交，但当前状态无法核实，请刷新核对，勿重复提交'
      if (!currentSelection()) return
      if (selected) {
        // Do not join a detail read started before this command. The canonical
        // task can be older than the list window or absent during a refresh.
        detailRequestVersion++
        detailController?.abort()
        detailRead.value = { taskId: id, status: 'refreshing', message: '' }
        const version = detailRequestVersion
        const after = await readWithDeadline(
          signal => agentRunsApi.getTask(id, undefined, signal), 12_000,
          alreadyQueued ? unconfirmed : '操作已提交，读取原任务超时，请刷新核对，勿重复提交', controller,
        )
        if (!currentSelection()) return
        if (!hasRequestedDetail(after, id) || controlRunId(after.data) !== expectedRunId
          || taskHasUncertainReceipt(after.data)) throw new Error(unconfirmed)
        if (version === detailRequestVersion || selectedDetailRead.value.status === 'idle') {
          publishDetail(after.data)
        } else if (selectedDetailRead.value.status !== 'ready' || !selectedTask.value
          || controlRunId(selectedTask.value) !== expectedRunId || taskHasUncertainReceipt(selectedTask.value)) {
          throw new Error(unconfirmed)
        }
        void refresh(true, true, selectedTask.value ?? undefined)
      } else {
        await refresh(true)
        if (!currentSelection()) return
        const current = tasks.value.find(task => task.task_id === id)
        if (stale.value || !current || controlRunId(current) !== expectedRunId || taskHasUncertainReceipt(current)) {
          throw new Error(unconfirmed)
        }
      }
      pendingRetries.delete(id)
    } catch (reason) {
      if (!currentSelection() || (approval?.dismissed && !approval.submitted)) return
      if (selected && selectedDetailRead.value.status === 'refreshing') {
        detailRead.value = { taskId: id, status: 'failed', message: errorMessage(reason) }
      }
      error.value = errorMessage(reason)
      stale.value = true
    } finally {
      owner?.removeEventListener('abort', dismiss)
      if (requestedScopeVersion === scopeVersion) {
        pendingApproval = null
        controlRead = null
        actionPending.value = ''
      }
    }
  }

  async function control(action: TaskControlAction): Promise<void> {
    if (selectedTask.value) await controlTask(selectedTask.value.task_id, action)
  }

  async function archiveSelected(): Promise<void> {
    const task = selectedTask.value
    if (!task || !AGENT_TERMINAL_STATES.has(task.status) || actionPending.value) return
    const requestedScopeVersion = scopeVersion
    actionPending.value = 'archive'
    try {
      await agentRunsApi.archiveTask(task.task_id)
      if (requestedScopeVersion !== scopeVersion) return
      if (selectedTask.value?.task_id === task.task_id && selectedTask.value.active_run_id === task.active_run_id) {
        selectedTask.value = null
        selectedTaskId.value = ''
      }
      await refresh(true)
    } catch (reason) {
      if (requestedScopeVersion !== scopeVersion) return
      error.value = errorMessage(reason)
    } finally {
      if (requestedScopeVersion === scopeVersion) actionPending.value = ''
    }
  }

  function connectStream(): void {
    if (!started || typeof window === 'undefined' || typeof fetch === 'undefined') return
    stream?.close()
    stream = new AuthenticatedEventStream(buildFullApiUrl(agentRunsApi.taskEventStreamPath()))
    const connection = stream
    const requestedScopeVersion = scopeVersion
    const isCurrent = () => started && stream === connection && requestedScopeVersion === scopeVersion
    stream.addEventListener('task.snapshot', (event) => {
      if (!isCurrent()) return
      try {
        replaceTasks(JSON.parse((event as MessageEvent).data) as AgentTaskSummary[])
        reconnectFailures = 0
        connected.value = true
        if (drawerOpen.value && selectedTaskId.value) void refreshDetail()
      } catch {
        error.value = '任务快照格式无效'
        stale.value = true
      }
    })
    stream.addEventListener('stream.unauthorized', () => {
      if (!isCurrent()) return
      pauseForLoggedOutSession()
    })
    stream.addEventListener('stream.closed', () => {
      if (!isCurrent()) return
      connected.value = false
      stale.value = true
      stream?.close()
      stream = null
      scheduleReconnect()
    })
    stream.onerror = () => {
      if (!isCurrent()) return
      connected.value = false
      stale.value = true
      stream?.close()
      stream = null
      scheduleReconnect()
    }
  }

  function resetScopedReads(): void {
    pendingApproval = null
    pendingRetries.clear()
    pendingEmployeeSubmission.value = null
    controlRead?.abort()
    controlRead = null
    runtimeController?.abort()
    runtimeController = null
    runtimeConfirmed.value = false
    runtime.value = { running: false, max_workers: 4, active_count: 0 }
    listController?.abort()
    detailController?.abort()
  }

  function pauseForLoggedOutSession(): void {
    if (authPaused) return
    authPaused = true
    scopeVersion += 1
    resetScopedReads()
    detailRead.value = { taskId: '', status: 'idle', message: '' }
    error.value = ''
    tasks.value = []
    selectedTask.value = null
    selectedTaskId.value = ''
    loading.value = false
    actionPending.value = ''
    lastVerifiedAt.value = 0
    refreshInFlight = null
    stop()
    if (typeof window !== 'undefined') {
      window.dispatchEvent(new CustomEvent('xcagi:session-unauthorized'))
    }
  }

  function scheduleReconnect(): void {
    if (!started || authPaused || reconnectTimer !== null || typeof window === 'undefined') return
    if (typeof document !== 'undefined' && document.visibilityState === 'hidden') return
    // Only a valid task snapshot resets retry count, not a TCP handshake.
    const delayMs = Math.min(60_000, 1500 * 2 ** Math.min(reconnectFailures++, 6))
    reconnectTimer = window.setTimeout(() => {
      reconnectTimer = null
      connectStream()
    }, delayMs)
  }

  function onForeground(): void {
    if (!started || authPaused || typeof document === 'undefined') return
    if (document.visibilityState === 'hidden') {
      stream?.close()
      stream = null
      connected.value = false
      stale.value = true
      if (reconnectTimer !== null) window.clearTimeout(reconnectTimer)
      reconnectTimer = null
      return
    }
    void refresh()
    if (drawerOpen.value && selectedTaskId.value) void refreshDetail()
    if (!stream) connectStream()
  }

  function resumeAfterLogin(): void {
    authPaused = false
    start()
  }

  function start(): void {
    if (started || authPaused) return
    started = true
    void refresh()
    if (typeof document === 'undefined' || document.visibilityState !== 'hidden') connectStream()
    if (typeof window !== 'undefined') {
      fallbackTimer = window.setInterval(() => {
        if (typeof document !== 'undefined' && document.visibilityState === 'hidden') return
        // The stream already updates badge counts. Only the open drawer needs full receipts.
        if (connected.value && !stale.value && !drawerOpen.value) {
          // Wake the existing selected-detail watcher without another list request.
          compactDetailHeartbeat.value++
          void refreshRuntime()
          return
        }
        void refresh(false, true)
      }, 15000)
      window.addEventListener('focus', onForeground)
      document.addEventListener('visibilitychange', onForeground)
    }
  }

  function stop(): void {
    started = false
    if (typeof window !== 'undefined') {
      window.removeEventListener('focus', onForeground)
      document.removeEventListener('visibilitychange', onForeground)
    }
    reconnectFailures = 0
    connected.value = false
    stale.value = true
    stream?.close()
    stream = null
    if (reconnectTimer !== null) window.clearTimeout(reconnectTimer)
    if (fallbackTimer !== null) window.clearInterval(fallbackTimer)
    reconnectTimer = null
    fallbackTimer = null
  }

  function restartForScope(): void {
    const shouldRestart = started
    stop()
    scopeVersion += 1
    resetScopedReads()
    detailRead.value = { taskId: '', status: 'idle', message: '' }
    refreshInFlight = null
    snapshotRevision += 1
    lastVerifiedAt.value = 0
    actionPending.value = ''
    tasks.value = []
    selectedTask.value = null
    selectedTaskId.value = ''
    loading.value = false
    error.value = ''
    if (shouldRestart) start()
  }

  if (typeof window !== 'undefined' && !sessionUnauthorizedBound) {
    sessionUnauthorizedBound = true
    window.addEventListener('xcagi:session-unauthorized', () => pauseForLoggedOutSession())
  }

  return {
    tasks,
    compactDetailHeartbeat,
    selectedTask,
    selectedTaskId,
    drawerOpen,
    loading,
    actionPending,
    connected,
    stale,
    lastVerifiedAt,
    error,
    selectedDetailRead,
    runtime,
    runtimeConfirmed,
    attentionCount,
    unreadCount,
    approvalCount,
    activeCount,
    archiveSelected,
    closeDrawer,
    control,
    controlTask,
    markTaskRead,
    openTask,
    recoverSubmittedTask,
    pendingEmployeeSubmission,
    refresh,
    refreshDetail,
    refreshOutsideList,
    restartForScope,
    resumeAfterLogin,
    showTaskList,
    start,
    stop,
  }
})
