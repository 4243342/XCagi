import { computed, getCurrentInstance, getCurrentScope, onActivated, onDeactivated, onScopeDispose, ref, watch, type Ref } from 'vue'
import { APPROVAL_GRANT_REJECTED_MESSAGE, approveRunWithFreshGrant } from '@/api/agentRunApproval'
import { showAppToast } from './useAppToast'
import agentRunsApi, { type AgentStateDimensions, type AgentTaskSummary } from '@/api/agentRuns'
import { captureAuthSession, getAuthSessionEpoch } from '@/utils/authSessionCache'
import type { TaskItem } from './useChatPersistence'
import { taskNeedsApproval, taskProgressDetail, taskProgressPercent, taskStateDimensions, taskStatusLabel, taskStatusOf, taskUnreadCount } from '@/utils/taskWorkspacePresentation'

export interface RoutedTaskWorkspaceProps {
  workspaceTaskId?: string
  workspaceConversationId?: string
}

interface RoutedTaskWorkspaceOptions {
  props: RoutedTaskWorkspaceProps
  currentSessionId: Ref<string>
  taskList: Ref<TaskItem[]>
  filteredTaskList: Ref<TaskItem[]>
  activeTaskId: Ref<string>
  taskSummaries?: Ref<AgentTaskSummary[]>
  loadSession: (conversationId: string) => Promise<void>
}

export function resolveWorkspaceSessionId(props: RoutedTaskWorkspaceProps): string {
  return String(props.workspaceConversationId || props.workspaceTaskId || '').trim()
}

/** Pick the actionable approval node for the conversation currently open. */
export function selectConversationApprovalTask(
  tasks: readonly AgentTaskSummary[] | undefined,
  conversationId: string,
  rootTaskId = '',
): AgentTaskSummary | null {
  const sessionId = String(conversationId || '').trim()
  if (!sessionId) return null
  const rootId = String(rootTaskId || '').trim()
  const candidates = (tasks || []).filter(task =>
    task?.conversation_id === sessionId && taskNeedsApproval(task),
  )
  if (!candidates.length) return null

  const rank = (task: AgentTaskSummary): number => {
    let value = Date.parse(String(task.updated_at || task.created_at || '')) || 0
    if (rootId) {
      if (task.root_run_id === rootId && task.task_id !== rootId) value += 10 ** 15
      else if (task.task_id === rootId || task.root_run_id === rootId) value += 10 ** 14
    }
    if (task.task_id !== task.root_run_id) value += 10 ** 12
    if (task.active_run_id && task.active_run_id !== task.task_id) value += 10 ** 10
    if (task.attention_state === 'approval_required' || task.approval_required === true) value += 10 ** 8
    return value
  }

  return candidates.reduce((best, task) => rank(task) > rank(best) ? task : best)
}

function headerProgressDetail(summary: AgentTaskSummary | null | undefined): string {
  const progress = summary?.progress
  if (!progress) return ''
  return progress.basis === 'files' || (progress.basis === 'status' && progress.status === 'blocked')
    ? taskProgressDetail(summary)
    : ''
}

export function useRoutedTaskWorkspace(options: RoutedTaskWorkspaceOptions) {
  const workspaceTaskId = computed(() => String(options.props.workspaceTaskId || '').trim())
  const workspaceMode = computed(() => Boolean(workspaceTaskId.value))
  const visibleTaskList = computed(() => {
    if (!workspaceTaskId.value) return options.taskList.value
    return options.taskList.value.filter((task) => String(task.payload?.taskId || '') === workspaceTaskId.value)
  })
  const visibleFilteredTaskList = computed(() => {
    if (!workspaceTaskId.value) return options.filteredTaskList.value
    const visibleIds = new Set(visibleTaskList.value.map((task) => task.id))
    return options.filteredTaskList.value.filter((task) => visibleIds.has(task.id))
  })
  const visibleActiveTaskId = computed(() => {
    if (!workspaceTaskId.value) return options.activeTaskId.value
    return visibleTaskList.value.some((task) => task.id === options.activeTaskId.value)
      ? options.activeTaskId.value
      : visibleTaskList.value[0]?.id || ''
  })
  const activeWorkspaceTask = computed(
    () => visibleTaskList.value.find((task) => task.id === visibleActiveTaskId.value) || visibleTaskList.value[0] || null,
  )
  const activeWorkspaceSummary = computed(() => options.taskSummaries?.value?.find((task) => task.task_id === workspaceTaskId.value) || null)
  const workspaceHeader = computed(() => {
    const summary = activeWorkspaceSummary.value
    const localTask = activeWorkspaceTask.value
    const payload = localTask?.payload || {}
    const rawStatus = String(summary?.status || payload.rawRunStatus || localTask?.status || '')
    const summaryProgress = summary ? taskProgressPercent(summary) : undefined
    const detail = headerProgressDetail(summary)
    const stage = summary?.progress?.stage || localTask?.stage || taskStatusLabel(rawStatus)
    return {
      title: String(summary?.title || localTask?.title || workspaceTaskId.value),
      status: rawStatus,
      stage: stage === '等待依赖解除' ? '任务已阻塞，请核对原因' : String(stage),
      progress: summary?.progress?.indeterminate ? undefined : summaryProgress ?? localTask?.progress,
      ...(detail ? { detail } : {}),
      unreadCount: taskUnreadCount(summary),
      approvalRequired: taskNeedsApproval(summary),
      stateDimensions: taskStateDimensions(summary || payload.stateDimensions as AgentStateDimensions | undefined),
      attempt: Number(summary?.attempt || payload.attempt || 1),
      runCount: Number(summary?.run_count || payload.runCount || 1),
      capabilities: (summary?.capabilities || payload.capabilities || {}) as Record<string, boolean>,
      ...(summary ? { stateSource: summary } : {}),
    }
  })
  const conversationApprovalTask = computed(() => selectConversationApprovalTask(
    options.taskSummaries?.value,
    options.currentSessionId.value,
    workspaceTaskId.value,
  ))
  const contextControlTaskId = computed(() =>
    conversationApprovalTask.value?.task_id || workspaceTaskId.value,
  )
  const contextHeader = computed(() => {
    const approval = conversationApprovalTask.value
    if (!approval) return workspaceHeader.value
    const root = options.taskSummaries?.value.find(task =>
      task.task_id === approval.root_run_id || task.task_id === workspaceTaskId.value,
    ) || null
    const rawStatus = taskStatusOf(approval)
    const stage = approval.progress?.stage || taskStatusLabel(rawStatus)
    const detail = headerProgressDetail(approval)
    return {
      ...workspaceHeader.value,
      title: String(root?.title || approval.title || workspaceHeader.value.title),
      status: rawStatus,
      stage: stage === '等待依赖解除' ? '任务已阻塞，请核对原因' : String(stage),
      ...(detail ? { detail } : {}),
      progress: approval.progress?.indeterminate ? undefined : taskProgressPercent(approval),
      unreadCount: taskUnreadCount(approval),
      approvalRequired: true,
      stateDimensions: taskStateDimensions(approval),
      attempt: Number(approval.attempt || 1),
      runCount: Number(approval.run_count || 1),
      capabilities: approval.capabilities || {},
      stateSource: approval,
    }
  })
  const showContextBar = computed(() => workspaceMode.value || Boolean(conversationApprovalTask.value))

  watch(
    () => resolveWorkspaceSessionId(options.props),
    (conversationId) => {
      if (conversationId && conversationId !== options.currentSessionId.value) {
        void options.loadSession(conversationId)
      }
    },
  )

  return {
    activeWorkspaceTask,
    activeWorkspaceSummary,
    contextControlTaskId,
    contextHeader,
    conversationApprovalTask,
    showContextBar,
    visibleActiveTaskId,
    visibleFilteredTaskList,
    visibleTaskList,
    workspaceMode,
    workspaceHeader,
    workspaceTaskId,
  }
}

/** A list summary owns current status; a separate detail may only enrich the same snapshot. */
export function resolveWorkspaceTaskMessageSource(
  summary: AgentTaskSummary | null,
  detail: AgentTaskSummary | null,
) {
  const task = summary || detail
  const selectRun = (source: AgentTaskSummary | null) => {
    // History is not current-run evidence: the server independently validates
    // active_run against task, attempt, ownership and viewer before publishing it.
    const run = source?.active_run
    const id = source?.active_run_id
    return run && (!id || run.run_id === id) ? run : null
  }
  const embedded = selectRun(summary)
  const fallback = selectRun(detail)
  const sameIdentity = summary && detail
    && summary.task_id === detail.task_id && summary.user_id === detail.user_id
    && summary.tenant_id === detail.tenant_id && summary.attempt === detail.attempt
    && summary.status === detail.status
    && Boolean(summary.active_run_id && summary.active_run_id === (detail.active_run_id || fallback?.run_id))
  const sameSnapshot = summary && sameIdentity && summary.status === fallback?.status
    && summary.active_run_id === fallback?.run_id
  const rejected = summary?.active_run === null || (summary && detail && sameIdentity && detail.active_run === null
    && !(Date.parse(summary.updated_at || '') > Date.parse(detail.updated_at || '')))
  const run = rejected ? null : embedded || (!summary || sameSnapshot ? fallback : null)
  return { summary: task, run, status: String(task?.status || run?.status || '').trim() }
}

/** Read the fallback detail only for the still-current task, run and authenticated page. */
export function useWorkspaceTaskDetail(options: {
  workspaceTaskId: Ref<string>
  activeWorkspaceSummary: Ref<AgentTaskSummary | null>
  pageScopeKey: () => string
}) {
  const detail = ref<AgentTaskSummary | null>(null)
  const active = ref(true)
  if (getCurrentInstance()) {
    onDeactivated(() => { active.value = false })
    onActivated(() => { active.value = true })
  }
  watch([
    options.workspaceTaskId,
    () => options.activeWorkspaceSummary.value?.task_id,
    () => options.activeWorkspaceSummary.value?.active_run_id,
    () => Boolean(options.activeWorkspaceSummary.value?.active_run),
    () => options.activeWorkspaceSummary.value?.status,
    () => options.activeWorkspaceSummary.value?.attempt,
    options.pageScopeKey,
    getAuthSessionEpoch,
    active,
  ] as const, async ([taskId, , runId, hasRun, , attempt, , , isActive], _, onCleanup) => {
    detail.value = null
    if (!taskId || hasRun || !isActive) return
    const controller = new AbortController()
    const isOwnerCurrent = captureAuthSession()
    const isCurrent = () => !controller.signal.aborted && isOwnerCurrent()
    onCleanup(() => controller.abort())
    // Retire synchronously even across A→B→A, but coalesce reads in the same tick.
    await Promise.resolve()
    if (!isCurrent()) return
    try {
      const response = await agentRunsApi.getTask(taskId, undefined, controller.signal)
      const data = response?.data
      if (isCurrent() && response?.success && data?.task_id === taskId
        && (!runId || (data.active_run_id || data.active_run?.run_id) === runId)
        && (attempt === undefined || data.attempt === attempt)) {
        detail.value = data
      }
    } catch { /* Keep the current task summary fallback. */ }
  }, { immediate: true, flush: 'sync' })
  return detail
}

export function useTaskApprovalFeedback(options: {
  currentSessionId: Ref<string>
  approveTask: (taskId: string) => Promise<unknown>
  pageScopeKey?: () => string
  syncSessionMessages: (options?: { isCurrent: () => boolean }) => Promise<unknown>
}) {
  const pending = new Map<string, { controller: AbortController; submitted: boolean }>()
  let revision = 0
  let active = true
  function retire() {
    revision++
    for (const [id, entry] of pending) {
      // Already issued commands keep their lock until the original request settles.
      if (entry.submitted) continue
      pending.delete(id)
      entry.controller.abort()
    }
  }
  function leave() {
    active = false
    retire()
  }
  watch([options.currentSessionId, () => options.pageScopeKey?.()], retire, { flush: 'sync' })
  if (getCurrentScope()) onScopeDispose(leave)
  if (getCurrentInstance()) {
    onDeactivated(leave)
    onActivated(() => { active = true })
  }

  async function withFeedback(action: () => Promise<unknown>): Promise<void> {
    const started = revision
    if (!active) return
    try { await action() } catch (reason) {
      if (started !== revision) return
      showAppToast(reason instanceof Error && reason.message ? reason.message : APPROVAL_GRANT_REJECTED_MESSAGE, 'error', { duration: 8000 })
    }
  }
  return {
    approveTaskWithFeedback: (taskId: string) => withFeedback(() => options.approveTask(taskId)),
    approveRunFromChat: async (runId: string, expectedStepId?: string, expectedEventId?: string) => {
      if (!active || pending.has(runId)) return
      const started = revision
      const isCurrent = () => active && started === revision
      const entry = { controller: new AbortController(), submitted: false }
      pending.set(runId, entry)
      try {
        await withFeedback(async () => {
          try {
            const result = await approveRunWithFreshGrant(runId, {
              runtimeContext: { source: 'chat_run_trace_approval' }, expectedStepId, expectedEventId, isCurrent,
              controller: entry.controller,
              onGrant: () => { entry.submitted = true },
            })
            if (result === null && isCurrent()) throw new Error('原审批步骤已变化，请重新核对任务状态。')
          } finally {
            if (isCurrent()) await options.syncSessionMessages({ isCurrent })
          }
        })
      } finally {
        if (pending.get(runId) === entry) pending.delete(runId)
      }
    },
  }
}
