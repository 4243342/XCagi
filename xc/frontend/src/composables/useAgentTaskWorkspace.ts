import { AuthenticatedEventStream } from '@/utils/authenticatedEventStream'
import { readWithDeadline } from '@/utils/readDeadline'
import { getCurrentInstance, onActivated, onBeforeUnmount, onDeactivated, ref, type Ref } from 'vue'
import agentRunsApi from '@/api/agentRuns'
import { approveTaskRun } from '@/api/agentRunApproval'
import type { AgentTaskSummary } from '@/api/agentRuns'
import { buildFullApiUrl } from '@/api/core'
import type { TaskItem } from './useChatPersistence'
import { activeRunIdOfTask, conversationIdOfTask, recoverTaskHistory, taskControlSnapshot, taskSummariesToTaskItems } from '@/utils/agentTaskWorkspaceModel'
import { AGENT_TERMINAL_STATES, isQueuedControlConflict } from '@/utils/agentRunExecution'
import { completeFirstAiTaskFromRun } from '@/constants/productFlow'

const chatWorkspaceHiders = new Set<() => void>()

export type TaskControlAction = 'pause' | 'resume' | 'cancel' | 'retry' | 'approve'
export type TaskControlState = { pending?: TaskControlAction; error?: string; message?: string; needsVerification?: boolean }
export type TaskSyncState = { checking: boolean; stale: boolean; lastVerifiedAt: number; error: string }

export interface UseAgentTaskWorkspaceOptions {
  taskList: Ref<TaskItem[]>
  activeTaskId: Ref<string>
  expandedTaskIds: Ref<string[]>
  sortTaskList: () => void
  onPersist?: () => void
  onOpenConversation?: (conversationId: string) => Promise<void>
  onJumpToMessage?: (task: TaskItem) => void
}

export function useAgentTaskWorkspace(options: UseAgentTaskWorkspaceOptions) {
  let refreshTimer: number | null = null
  let reconnectTimer: number | null = null
  let taskStream: AuthenticatedEventStream | null = null
  let refreshInFlight: Promise<void> | null = null
  let refreshController: AbortController | null = null
  let reconnectFailures = 0
  const taskControlStates = ref<Record<string, TaskControlState>>({})
  const taskSyncState = ref<TaskSyncState>({ checking: false, stale: true, lastVerifiedAt: 0, error: '' })
  let lifecycleVersion = 0
  let snapshotRevision = 0
  let navigationVersion = 0

  const approvalReads = new Set<() => void>()

  function dismissObsoleteReads() {
    approvalReads.forEach(check => check())
  }

  function invalidateSelection() {
    navigationVersion++
    dismissObsoleteReads()
  }

  // A list already in flight when a control settles cannot verify its outcome.
  let readSequence = 0
  const verification = new Map<string, { runId: string; attempt: number; after: number }>()

  function applyTaskItems(serverTasks: TaskItem[], readId?: number, partial = false, damaged = false): void {
    if (!partial) snapshotRevision += 1
    // A mixed snapshot can refresh individual tasks, but cannot prove that
    // another task disappeared or supersede an outstanding full read.
    const incoming = new Set(serverTasks.map(task => task.id))
    const retained = options.taskList.value.filter(task => task.type === 'agent_task'
      ? partial && !incoming.has(task.id)
      : task.type !== 'agent_run')
    options.taskList.value = [...serverTasks, ...retained]
    const known = new Set(options.taskList.value.map((task) => task.id))
    options.expandedTaskIds.value = options.expandedTaskIds.value.filter((id) => known.has(id))
    if (!known.has(options.activeTaskId.value)) {
      options.activeTaskId.value = options.taskList.value[0]?.id || ''
    }
    options.sortTaskList()
    options.onPersist?.()
    if (readId === undefined) {
      taskSyncState.value = {
        ...taskSyncState.value, checking: false, stale: true,
        error: '任务列表暂时不可用，当前显示运行历史和上次核实的任务。请重新核对状态后操作。',
      }
      dismissObsoleteReads()
      return
    }
    if (damaged) {
      markStale()
      taskSyncState.value.error = '部分任务记录异常，已更新可核对的进度。可打开单个任务核对详情，或刷新完整列表后再操作。'
      return
    }
    dismissObsoleteReads()
    if (!partial) taskSyncState.value = { checking: false, stale: false, lastVerifiedAt: Date.now(), error: '' }
    for (const task of serverTasks) {
      const check = verification.get(task.id)
      if (!check || readId <= check.after) continue
      const status = String(task.payload?.rawRunStatus || '').trim()
      const currentRun = activeRunIdOfTask(task)
      if (!status || status === 'unknown' || !currentRun) continue
      const changed = currentRun !== check.runId
      const attempt = Number(task.payload?.attempt)
      if (changed && !(check.attempt > 0 && attempt > check.attempt)) continue
      verification.delete(task.id)
      const state = taskControlStates.value[task.id]
      if (changed) state.message = '任务已切换到新的运行，请查看当前状态后继续操作。'
      if (state.pending) continue
      state.error = ''
      state.message ||= '已重新核对任务状态，请查看当前状态后继续操作。'
      state.needsVerification = false
    }
  }

  // Compare only server snapshots. Display timestamps can include Date.now()
  // placeholders or partial history and must not outrank a confirmed task.
  type TaskVersion = { attempt: number; runId: string; updated: number; readId: number; capabilities: Partial<Record<TaskControlAction, boolean>> }
  let verifiedTasks = new Map<string, TaskVersion>()

  function applyServerTasks(tasks: AgentTaskSummary[], readId: number): boolean {
    // Reject both copies of a duplicate before projecting either one.
    const seen = new Set<string>()
    const duplicates = new Set<string>()
    for (const task of tasks) {
      if (seen.has(task?.task_id)) duplicates.add(task.task_id)
      else if (task?.task_id) seen.add(task.task_id)
    }
    const validRunId = (id: unknown) => typeof id === 'string' && !!id.trim()
    const next = new Map<string, TaskVersion>()
    const fresh: AgentTaskSummary[] = []
    const items: TaskItem[] = []
    let damaged = false
    for (const task of tasks) {
      if (typeof task?.task_id !== 'string' || !task.task_id.trim() || duplicates.has(task.task_id)
        || (task.attempt !== undefined && (!Number.isSafeInteger(task.attempt) || task.attempt < 1))
        || typeof task.status !== 'string' || !task.status.trim()
        || (task.active_run_id != null && !validRunId(task.active_run_id))
        || (task.active_run != null && !validRunId(task.active_run.run_id))
        || (task.active_run_id && task.active_run && task.active_run_id !== task.active_run.run_id)
        || (task.runs != null && (!Array.isArray(task.runs) || task.runs.some(run => !validRunId(run?.run_id))))) {
        damaged = true
        continue
      }
      const previous = verifiedTasks.get(task.task_id)
      const runId = task.active_run_id || task.active_run?.run_id || ''
      const updated = Date.parse(task.updated_at || task.active_run?.updated_at || '')
      // Legacy summaries can omit attempt. They cannot supersede a numbered retry.
      const attempt = task.attempt ?? 1
      if (previous) {
        if (attempt < previous.attempt) continue
        if (attempt === previous.attempt) {
          if (previous.readId > readId && !(updated > previous.updated)) continue
          if (previous.runId && previous.runId !== runId) {
            // Older servers may return the original attempt number on a retry.
            // Only the new run explicitly named in its receipt can replace it.
            const expected = verification.get(`agent_task_${task.task_id}`)
            if (!runId || expected?.runId !== runId || expected.attempt !== attempt + 1) {
              damaged = true
              continue
            }
          }
          if (Number.isFinite(previous.updated) && !(updated >= previous.updated)) continue
        }
      }
      try {
        items.push(...taskSummariesToTaskItems([task]))
      } catch {
        damaged = true
        continue
      }
      const snapshot = taskControlSnapshot(task)
      const capabilities = { ...snapshot.capabilities }
      if (snapshot.pendingControl) capabilities[snapshot.pendingControl] = false
      next.set(task.task_id, { attempt, runId, updated, readId, capabilities })
      fresh.push(task)
    }
    // A poll that started before a mixed stream update cannot remove a task
    // found only in that update. A later complete poll can still retire it.
    const partial = fresh.length !== tasks.length || [...verifiedTasks].some(
      ([id, previous]) => previous.readId > readId && !seen.has(id),
    )
    if (partial && !fresh.length) {
      if (damaged) markStale()
      return false
    }
    items.sort((left, right) => right.updatedAt - left.updatedAt)
    if (!damaged) fresh.forEach((task) => {
      const runs = [...(Array.isArray(task.runs) ? task.runs : []), ...(task.active_run ? [task.active_run] : [])]
      runs.forEach((run) => completeFirstAiTaskFromRun(run))
    })
    if (partial) next.forEach((version, id) => verifiedTasks.set(id, version))
    else verifiedTasks = next
    applyTaskItems(items, readId, partial, damaged)
    return !partial
  }

  async function refreshTasks(afterAction = false): Promise<void> {
    if (hiddenByLeave) return
    const requestedVersion = lifecycleVersion
    while (refreshInFlight) {
      await refreshInFlight
      if (!afterAction || requestedVersion !== lifecycleVersion || hiddenByLeave) return
    }
    const readId = ++readSequence
    const requestedRevision = snapshotRevision
    const controller = new AbortController()
    refreshController = controller
    const isCurrent = () => refreshController === controller && requestedVersion === lifecycleVersion && requestedRevision === snapshotRevision
    taskSyncState.value.checking = true
    const request = (async () => {
      try {
        // One wall-clock budget covers URL resolution, both reads and JSON decoding.
        const result = await readWithDeadline(async signal => {
          try {
            const response = await agentRunsApi.listTasks({ limit: 200, compact: true }, signal)
            if (response?.success === false || !Array.isArray(response?.data)) throw new Error('任务状态读取失败')
            return { tasks: response.data }
          } catch (error) {
            const status = Number((error as { status?: number } | null)?.status)
            if (signal.aborted || !isCurrent() || [401, 403, 429].includes(status)) throw error
            const response = await agentRunsApi.listRuns({ limit: 200, compact: true }, signal)
            if (response?.success === false || !Array.isArray(response?.data)) throw new Error('任务状态读取失败')
            return { runs: response.data }
          }
        }, 30_000, '任务列表读取超时', controller)
        if (!isCurrent() || controller.signal.aborted) return
        if (result.tasks) {
          applyServerTasks(result.tasks, readId)
        } else {
          const { items, recovered } = recoverTaskHistory(result.runs, options.taskList.value)
          recovered.forEach((run) => completeFirstAiTaskFromRun(run))
          applyTaskItems(items)
        }
      } catch {
        if (isCurrent()) markStale()
      } finally {
        if (refreshController === controller) {
          refreshController = null
          taskSyncState.value.checking = false
        }
      }
    })()
    refreshInFlight = request
    try { await request } finally { if (refreshInFlight === request) refreshInFlight = null }
  }

  function markStale(): void {
    taskSyncState.value.stale = true
    dismissObsoleteReads()
    taskSyncState.value.error = taskSyncState.value.lastVerifiedAt
      ? '任务列表暂时无法更新，显示的是上次核实的状态。任务可能仍在执行，请勿重复提交。'
      : '暂时无法读取任务列表。已提交的任务可能仍在执行，请勿重复提交。'
  }

  let pageHidden = false
  let hiddenByLeave = false

  function scheduleReconnect(): void {
    if (pageHidden || reconnectTimer !== null || typeof window === 'undefined') return
    const delay = Math.min(60_000, 1500 * 2 ** Math.min(reconnectFailures++, 6))
    reconnectTimer = window.setTimeout(() => {
      reconnectTimer = null
      connectTaskStream()
    }, delay)
  }

  function connectTaskStream(): void {
    if (typeof window === 'undefined' || typeof fetch === 'undefined') return
    if (typeof agentRunsApi.taskEventStreamPath !== 'function') return
    taskStream?.close()
    const requestedVersion = lifecycleVersion
    const stream = new AuthenticatedEventStream(buildFullApiUrl(agentRunsApi.taskEventStreamPath()))
    taskStream = stream
    const isCurrent = () => requestedVersion === lifecycleVersion && taskStream === stream
    taskStream.addEventListener('task.snapshot', (event) => {
      if (!isCurrent()) return
      try {
        const snapshot = JSON.parse((event as MessageEvent).data)
        if (!Array.isArray(snapshot)) throw new Error('invalid task snapshot')
        if (applyServerTasks(snapshot as AgentTaskSummary[], ++readSequence)) refreshController?.abort()
        reconnectFailures = 0
      } catch { markStale() }
    })
    const disconnect = () => {
      if (!isCurrent()) return
      taskStream = null
      stream.close()
      // The server rotates this feed every minute. Verify once via HTTP on
      // disconnect, then rely on the normal poll during a sustained outage.
      if (reconnectFailures === 0) void refreshTasks()
      scheduleReconnect()
    }
    taskStream.addEventListener('stream.closed', disconnect)
    taskStream.onerror = disconnect
    taskStream.addEventListener('stream.unauthorized', () => {
      if (!isCurrent()) return
      taskStream = null
      stream.close()
      refreshController?.abort()
      markStale()
    })
  }

  function start(): void {
    if (hiddenByLeave) return
    pageHidden = false
    void refreshTasks()
    connectTaskStream()
    if (refreshTimer !== null) return
    refreshTimer = window.setInterval(() => void refreshTasks(), 15000)
  }

  function stop(): void {
    lifecycleVersion += 1
    dismissObsoleteReads()
    refreshInFlight = null
    verification.clear()
    verifiedTasks.clear()
    taskControlStates.value = {}
    taskSyncState.value = { checking: false, stale: true, lastVerifiedAt: 0, error: '' }
    releaseHiddenPageTimers()
  }

  function releaseHiddenPageTimers(): void {
    pageHidden = true
    refreshController?.abort()
    refreshController = null
    refreshInFlight = null
    taskSyncState.value.checking = false
    reconnectFailures = 0
    const stream = taskStream
    taskStream = null
    if (refreshTimer !== null) window.clearInterval(refreshTimer)
    if (reconnectTimer !== null) window.clearTimeout(reconnectTimer)
    refreshTimer = null
    reconnectTimer = null
    stream?.close()
    if (reconnectTimer !== null) window.clearTimeout(reconnectTimer)
    reconnectTimer = null
  }

  let resumeAfterPageShow = false
  function hideCachedPage(): void {
    invalidateSelection()
    const active = refreshTimer !== null || reconnectTimer !== null || taskStream !== null
    if (!active) return
    hiddenByLeave = true
    resumeAfterPageShow = true
    releaseHiddenPageTimers()
  }
  if (getCurrentInstance()) {
    chatWorkspaceHiders.add(hideCachedPage)
    onDeactivated(() => { for (const hide of chatWorkspaceHiders) hide() })
    onActivated(() => {
      if (!resumeAfterPageShow) return
      resumeAfterPageShow = false
      hiddenByLeave = false
      start()
    })
    onBeforeUnmount(() => { hideCachedPage(); chatWorkspaceHiders.delete(hideCachedPage) })
  }

  async function selectTask(task: TaskItem): Promise<void> {
    if (hiddenByLeave) return
    const requestedVersion = lifecycleVersion
    invalidateSelection()
    const navigation = navigationVersion
    const current = () => requestedVersion === lifecycleVersion && navigation === navigationVersion && !hiddenByLeave
    options.activeTaskId.value = task.id
    if (!options.expandedTaskIds.value.includes(task.id)) {
      options.expandedTaskIds.value = [...options.expandedTaskIds.value, task.id]
    }
    options.onPersist?.()
    const conversationId = conversationIdOfTask(task)
    if (conversationId && options.onOpenConversation) {
      await options.onOpenConversation(conversationId)
      if (!current()) return
      await refreshTasks()
      if (!current() || !options.taskList.value.some(row => row.id === task.id && row.type === 'agent_task')) return
      options.activeTaskId.value = task.id
      if (!options.expandedTaskIds.value.includes(task.id)) {
        options.expandedTaskIds.value = [...options.expandedTaskIds.value, task.id]
      }
      options.onPersist?.()
      return
    }
    options.onJumpToMessage?.(task)
  }

  async function controlTask(taskId: string, action: TaskControlAction): Promise<void> {
    if (hiddenByLeave || taskSyncState.value.stale || taskControlStates.value[taskId]?.pending || taskControlStates.value[taskId]?.needsVerification) return
    const requestedVersion = lifecycleVersion
    const task = options.taskList.value.find((item) => item.id === taskId)
    if (!task || task.type !== 'agent_task') return
    const runId = activeRunIdOfTask(task)
    if (!runId) return
    const labels: Record<TaskControlAction, string> = { pause: '暂停', resume: '恢复', cancel: '取消', retry: '重试', approve: '审批' }
    taskControlStates.value[taskId] = { pending: action }
    const state = taskControlStates.value[taskId]
    const check = { runId, attempt: Number(task.payload?.attempt ?? 1) }
    const navigation = navigationVersion
    const selected = options.activeTaskId.value
    const status = task.payload?.rawRunStatus
    const serverId = String(task.payload?.taskId)
    const controller = action === 'approve' ? new AbortController() : undefined
    let dismissed = false
    const current = () => {
      if (requestedVersion !== lifecycleVersion || navigation !== navigationVersion || hiddenByLeave
          || selected !== options.activeTaskId.value || taskSyncState.value.stale) return false
      const latest = options.taskList.value.find(row => row.id === taskId && row.type === 'agent_task')
      const verified = verifiedTasks.get(serverId)
      return !!latest && activeRunIdOfTask(latest) === runId && Number(latest.payload?.attempt ?? 1) === check.attempt
        && status !== 'unknown' && latest.payload?.rawRunStatus === status
        && verified?.runId === runId && verified.attempt === check.attempt && verified.capabilities[action] !== false
    }
    const dismissIfObsolete = () => {
      if (!controller || controller.signal.aborted || current()) return
      dismissed = true
      controller.abort()
    }
    let accepted = false
    try {
      if (!current()) return
      if (controller) approvalReads.add(dismissIfObsolete)
      const result = action === 'approve'
        ? await approveTaskRun(runId, current, {
            controller,
            // Navigation can dismiss a read, never a submitted command.
            onGrant: () => { approvalReads.delete(dismissIfObsolete) },
          })
        : await ({ pause: agentRunsApi.pauseRun, resume: agentRunsApi.resumeRun, cancel: agentRunsApi.cancelRun, retry: agentRunsApi.retryRun })[action](runId)
      if (requestedVersion !== lifecycleVersion) return
      if (result?.success !== true || (result.data && 'task_id' in result.data && result.data.task_id !== task.payload?.taskId)
          || (action !== 'retry' && result.data?.run_id && result.data.run_id !== runId)) {
        throw new Error('task control rejected')
      }
      accepted = true
      check.runId = result.data?.run_id || runId
      if (check.runId !== runId) check.attempt += 1
      verification.set(taskId, { ...check, after: readSequence })
      await refreshTasks(true)
      if (requestedVersion !== lifecycleVersion) return
      if (taskSyncState.value.stale || verification.has(taskId)) throw new Error('task readback failed')
      state.message ||= `${labels[action]}请求已提交，已重新核对任务状态。`
    } catch (reason) {
      if (dismissed || requestedVersion !== lifecycleVersion) return
      if (!accepted && isQueuedControlConflict(reason, action, runId, serverId)) {
        verification.set(taskId, { ...check, after: readSequence })
        await refreshTasks(true)
        if (requestedVersion !== lifecycleVersion) return
        if (!taskSyncState.value.stale && !verification.has(taskId)) {
          state.message ||= '未重复提交，已重新核对原任务状态。'
          return
        }
      }
      state.error = `${labels[action]}${accepted ? '请求已提交，但当前结果无法核实' : '未确认成功'}。任务可能仍在执行，请先重新核对状态，勿重复提交。`
      state.message = undefined
      verification.set(taskId, { ...check, after: readSequence })
      state.needsVerification = true
      markStale()
    } finally {
      approvalReads.delete(dismissIfObsolete)
      if (requestedVersion === lifecycleVersion) {
        delete state.pending
        taskControlStates.value[taskId] = { ...state }
      }
    }
  }

  async function archiveCompletedTasks(): Promise<void | false> {
    if (hiddenByLeave || (taskSyncState.value.stale && options.taskList.value.some(task => task.type === 'agent_task'))) return false
    const requestedVersion = lifecycleVersion
    const ids = new Set(options.taskList.value
      .filter(task => task.type === 'agent_task' && AGENT_TERMINAL_STATES.has(String(task.payload?.rawRunStatus || '')))
      .map(task => String(task.payload?.taskId || '').trim())
      .filter(Boolean))
    if (!ids.size) return
    const results = await Promise.allSettled(Array.from(ids, id => agentRunsApi.archiveTask(id)))
    if (requestedVersion !== lifecycleVersion) return
    await refreshTasks(true)
    if (requestedVersion !== lifecycleVersion) return
    const failure = results.find(result => result.status === 'rejected')
    if (failure?.status === 'rejected') throw failure.reason
  }

  return {
    taskControlStates,
    taskSyncState,
    archiveCompletedTasks,
    invalidateSelection,
    controlTask,
    refreshTasks,
    selectTask,
    start,
    stop,
  }
}
