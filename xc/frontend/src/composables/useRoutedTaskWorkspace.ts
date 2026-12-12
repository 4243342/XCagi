import { computed, watch, type Ref } from 'vue'
import agentRunsApi from '@/api/agentRuns'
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
  syncSessionMessages: () => Promise<unknown>
}) {
  async function withFeedback(action: () => Promise<unknown>): Promise<void> {
    try { await action() } catch (reason) {
      showAppToast(reason instanceof Error && reason.message ? reason.message : APPROVAL_GRANT_REJECTED_MESSAGE, 'error', { duration: 8000 })
    }
  }
  return {
    approveTaskWithFeedback: (taskId: string) => withFeedback(() => options.approveTask(taskId)),
    approveRunFromChat: (runId: string, expectedStepId?: string) => {
      const session = options.currentSessionId.value
      const isCurrent = () => session === options.currentSessionId.value
      return withFeedback(async () => {
        try {
          await approveRunWithFreshGrant(runId, { runtimeContext: { source: 'chat_run_trace_approval' }, expectedStepId, isCurrent })
        } finally {
          if (isCurrent()) await options.syncSessionMessages()
        }
      })
    },
  }
}
