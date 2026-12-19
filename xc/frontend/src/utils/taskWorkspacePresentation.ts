import type { AgentStateDimensions, AgentTaskSummary } from '@/api/agentRuns'
import { taskHasUncertainReceipt } from '@/utils/agentRunExecution'

type StateSource = AgentStateDimensions & Partial<AgentTaskSummary> & { metadata?: Record<string, unknown> }

function dimension(task: StateSource, key: keyof AgentStateDimensions): string {
  const saved = task.metadata?.state_dimensions
  const snapshot = saved && typeof saved === 'object' && !Array.isArray(saved) ? saved as AgentStateDimensions : {}
  const value = task[key] ?? snapshot[key]
  return typeof value === 'string' ? value : ''
}

export function taskStateDimensions(source: StateSource | null | undefined): Required<AgentStateDimensions> {
  return {
    execution_status: source && dimension(source, 'execution_status') || 'unknown',
    approval_status: source && dimension(source, 'approval_status') || 'unknown',
    verification_status: source && dimension(source, 'verification_status') || 'unknown',
    delivery_status: source && dimension(source, 'delivery_status') || 'unknown',
  }
}

function executionLabelStatus(source: StateSource | null | undefined, savedStatus: string): string {
  if (savedStatus !== 'unknown' || !source || taskHasUncertainReceipt(source as AgentTaskSummary)) return savedStatus
  const lifecycleStatus = String(source.status || '').trim()
  if (lifecycleStatus === 'succeeded') return 'completed'
  if (lifecycleStatus === 'timed_out' || lifecycleStatus === 'rejected') return lifecycleStatus === 'timed_out' ? 'failed' : 'cancelled'
  return ['completed', 'failed', 'cancelled'].includes(lifecycleStatus) ? lifecycleStatus : savedStatus
}

const dimensionLabels: Record<keyof AgentStateDimensions, { title: string, values: Record<string, string> }> = {
  execution_status: {
    title: '执行',
    values: { not_started: '未开始', queued: '排队中', running: '执行中', waiting: '等待中', paused: '已暂停', completed: '已完成', partial: '部分完成', failed: '失败', cancelled: '已取消' },
  },
  approval_status: {
    title: '审批',
    values: { not_required: '无需审批', pending: '待审批', approved: '已批准', rejected: '已拒绝', expired: '已过期' },
  },
  verification_status: {
    title: '核验',
    values: { not_started: '未开始', pending: '待核验', running: '核验中', passed: '已通过', failed: '未通过', inconclusive: '待核对', blocked: '已阻断', cancelled: '已取消', not_required: '无需核验' },
  },
  delivery_status: {
    title: '交付',
    values: { not_started: '未开始', withheld: '暂缓', ready: '可交付', pending: '待交付', delivered: '已写入会话', failed: '失败' },
  },
}

/** Display independent facts, using terminal lifecycle status only as a legacy execution-label fallback. */
export function taskStateLabels(source: StateSource | null | undefined) {
  const states = taskStateDimensions(source)
  return (Object.keys(dimensionLabels) as (keyof AgentStateDimensions)[]).map(key => {
    const status = key === 'execution_status' ? executionLabelStatus(source, states[key]) : states[key]
    return {
      key,
      title: dimensionLabels[key].title,
      status,
      value: dimensionLabels[key].values[status] || '未确定',
    }
  })
}

export function taskStatusOf(task: AgentTaskSummary | null | undefined): string {
  if (!task || taskHasUncertainReceipt(task)) return 'unknown'
  const status = task.status || 'unknown'
  if (['cancelled', 'rejected', 'paused'].includes(status)) return status
  if (taskNeedsApproval(task)) return 'waiting_approval'
  if (status === 'waiting_user') {
    const progress = task.progress
    if (progress?.status === status && progress.attempt === task.attempt && Number.isSafeInteger(task.attempt) && task.attempt > 0) {
      if (progress.wait_reason === 'authorization') return 'waiting_auth'
      if (progress.wait_reason === 'input') return 'waiting_input'
    }
    return task.attention_state === 'input_required' ? 'waiting_input' : status
  }
  if (dimension(task, 'execution_status') === 'completed') {
    const verification = dimension(task, 'verification_status')
    if (verification === 'running') return 'verifying'
    if (verification === 'failed') return 'verification_failed'
    if (['not_started', 'pending', 'inconclusive', 'blocked', 'unknown'].includes(verification)) return 'waiting_verification'
    if (['passed', 'not_required'].includes(verification)) {
      const delivery = dimension(task, 'delivery_status')
      if (delivery === 'failed') return 'delivery_failed'
      if (['ready', 'pending'].includes(delivery)) return 'waiting_delivery'
    }
  }
  return status
}

export function taskUnreadCount(task: AgentTaskSummary | null | undefined): number {
  if (!task) return 0
  return Math.max(0, Number(task.unread_count ?? (task.attention_state === 'result_unread' ? 1 : 0)) || 0)
}

export function taskNeedsApproval(task: AgentTaskSummary | null | undefined): boolean {
  if (!task || taskHasUncertainReceipt(task)) return false
  return task.approval_required === true || task.attention_state === 'approval_required' || dimension(task, 'approval_status') === 'pending'
}

export function taskProgressDetail(task: AgentTaskSummary | null | undefined): string {
  const progress = task?.progress
  if (!progress) return ''
  if (progress.basis === 'status' && progress.status === 'blocked'
    && (task.status !== 'blocked' || !Number.isInteger(task.attempt) || task.attempt < 1 || task.attempt !== progress.attempt)) return ''
  return progress.detail
}

export function taskProgressPercent(task: AgentTaskSummary | null | undefined): number {
  if (!task) return 0
  const value = Number(task.progress?.percent)
  if (Number.isFinite(value)) return Math.max(0, Math.min(100, Math.round(value)))
  return dimension(task, 'execution_status') === 'completed' || taskStatusOf(task) === 'completed' ? 100 : 0
}

export function taskStatusLabel(status: string | undefined): string {
  return (
    {
      queued: '排队中',
      claimed: '执行中',
      planning: '规划中',
      running: '执行中',
      retrying: '重试中',
      waiting_user: '等待处理',
      waiting_approval: '等待审批',
      waiting_input: '等待补充信息',
      waiting_auth: '等待授权',
      verifying: '核验中',
      waiting_verification: '等待核验',
      verification_failed: '核验未通过',
      waiting_delivery: '等待交付',
      delivery_failed: '交付失败',
      unknown: '结果待核对',
      accepted: '已受理',
      paused: '已暂停',
      blocked: '已阻断',
      completed: '已完成',
      succeeded: '已完成',
      timed_out: '执行超时',
      rejected: '已拒绝',
      failed: '失败',
      cancelled: '已取消',
      pending: '待执行',
      skipped: '已跳过',
    }[String(status || '')] || String(status || '未知')
  )
}
