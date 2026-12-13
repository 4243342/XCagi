import { computed, getCurrentInstance, getCurrentScope, onActivated, onDeactivated, onScopeDispose, watch, type Ref } from 'vue'
import { APPROVAL_GRANT_REJECTED_MESSAGE, approveRunWithFreshGrant } from '@/api/agentRunApproval'
import { showAppToast } from './useAppToast'
import type { AgentStateDimensions, AgentTaskSummary } from '@/api/agentRuns'
import type { TaskItem } from './useChatPersistence'
import { taskNeedsApproval, taskProgressDetail, taskProgressPercent, taskStateDimensions, taskStatusLabel, taskUnreadCount } from '@/utils/taskWorkspacePresentation'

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
  const activeWorkspaceSummary = computed(() => options.taskSummaries?.value.find((task) => task.task_id === workspaceTaskId.value) || null)
  const workspaceHeader = computed(() => {
    const summary = activeWorkspaceSummary.value
    const localTask = activeWorkspaceTask.value
    const payload = localTask?.payload || {}
    const rawStatus = String(summary?.status || payload.rawRunStatus || localTask?.status || '')
    const summaryProgress = summary ? taskProgressPercent(summary) : undefined
    const progress = summary?.progress
    const detail = progress?.basis === 'files' || (progress?.basis === 'status' && progress.status === 'blocked')
      ? taskProgressDetail(summary) : ''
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
    }
  })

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
    visibleActiveTaskId,
    visibleFilteredTaskList,
    visibleTaskList,
    workspaceMode,
    workspaceHeader,
    workspaceTaskId,
  }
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
