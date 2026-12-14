import type { AgentArtifact, AgentRun, AgentRunEvent, AgentRunStep, AgentTaskCapabilities, AgentTaskSummary, AgentToolCall } from '@/api/agentRuns'
import type { TaskItem, TaskStatus } from '@/composables/useChatPersistence'
import { asArray, asRecord, asString } from '@/utils/typeGuards'
import { activeRunOfSummary, runHasUncertainReceipt, taskHasUncertainReceipt } from '@/utils/agentRunExecution'
import { taskStateDimensions, taskStatusOf } from '@/utils/taskWorkspacePresentation'

export type TaskWorkspaceRun = AgentRun & { capabilities?: AgentTaskCapabilities }

export interface AgentTaskContext {
  task_id: string
  turn_id: string
  title: string
  conversation_id: string
  root_run_id: string
  parent_run_id: string
  attempt: number
  workspace_id: string
  workspace_path: string
  isolation: string
}

function timestamp(value: unknown): number {
  const parsed = Date.parse(asString(value))
  return Number.isFinite(parsed) ? parsed : 0
}

export function retainTaskHistory(tasks: TaskItem[], limit: number): TaskItem[] {
  const terminal = new Set<TaskStatus>(['success', 'failed', 'cancelled'])
  const recent = [...tasks].sort((a, b) => (b.updatedAt || b.startedAt || 0) - (a.updatedAt || a.startedAt || 0))
  const ongoing = recent.filter((task) => !terminal.has(task.status))
  return [...ongoing, ...recent.filter((task) => terminal.has(task.status)).slice(0, Math.max(0, limit - ongoing.length))]
}

function taskContextOf(run: AgentRun): AgentTaskContext {
  const metadata = asRecord(run.metadata)
  const raw = asRecord(metadata.task_context)
  const runtime = asRecord(metadata.runtime_context)
  const conversationId = asString(raw.conversation_id || runtime.conversation_id || runtime.session_id).trim()
  return {
    task_id: asString(raw.task_id || run.run_id).trim(),
    turn_id: asString(raw.turn_id || runtime.turn_id).trim(),
    title: asString(raw.title || run.message).trim(),
    conversation_id: conversationId,
    root_run_id: asString(raw.root_run_id || run.run_id).trim(),
    parent_run_id: asString(raw.parent_run_id).trim(),
    attempt: Math.max(1, Number(raw.attempt || 1) || 1),
    workspace_id: asString(raw.workspace_id || runtime.workspace_id || runtime.workspace).trim(),
    workspace_path: asString(raw.workspace_path || runtime.worktree_path || runtime.workspace_path || runtime.cwd).trim(),
    isolation: asString(raw.isolation || 'business_workspace').trim(),
  }
}

function displayStatus(raw: string): TaskStatus {
  if (['planning', 'running', 'retrying'].includes(raw)) return 'running'
  if (raw === 'paused') return 'paused'
  if (['waiting_user', 'waiting_approval', 'blocked'].includes(raw)) return 'blocked'
  if (raw === 'completed' || raw === 'succeeded') return 'success'
  if (raw === 'failed' || raw === 'timed_out') return 'failed'
  if (raw === 'cancelled') return 'cancelled'
  return raw === 'queued' || raw === 'accepted' ? 'queued' : 'blocked'
}

function stageOf(raw: string): string {
  const labels: Record<string, string> = {
    queued: '排队中',
    planning: '正在生成执行计划',
    running: '执行中',
    retrying: '正在重试',
    waiting_user: '等待处理',
    waiting_approval: '等待审批',
    waiting_input: '等待补充信息',
    waiting_auth: '等待授权',
    accepted: '已受理，等待执行',
    unknown: '结果待核对，请查看原任务回执',
    blocked: '任务已阻塞，请核对原因',
    paused: '已暂停，可继续',
    completed: '任务完成',
    succeeded: '任务完成',
    timed_out: '执行超时',
    rejected: '已拒绝',
    failed: '执行失败',
    cancelled: '已中断',
  }
  return labels[raw] || '状态待同步'
}

function latestRun(runs: TaskWorkspaceRun[]): TaskWorkspaceRun {
  const sorted = [...runs].sort((left, right) => {
    const updated = timestamp(right.updated_at) - timestamp(left.updated_at)
    if (updated !== 0) return updated
    return right.run_id.localeCompare(left.run_id)
  })
  const active = sorted.find((run) =>
    ['planning', 'running', 'retrying', 'waiting_user', 'blocked', 'paused', 'queued'].includes(asString(run.status)),
  )
  return active || sorted[0]
}

function exactProgress(steps: AgentRunStep[], status: string): number | undefined {
  if (!steps.length) return undefined
  const settled = steps.filter((step) => ['completed', 'failed', 'skipped'].includes(asString(step.status))).length
  const percent = Math.round((settled / steps.length) * 100)
  return status === 'completed' ? percent : Math.min(99, percent)
}

function evidenceOf(runs: AgentRun[]) {
  const artifacts = runs.flatMap((run) => asArray<AgentArtifact>(run.artifacts))
  const metadataEvidence = runs.flatMap((run) => {
    const metadata = asRecord(run.metadata)
    const evidence = metadata.delivery_evidence || metadata.delivery
    return Array.isArray(evidence) ? evidence : evidence ? [evidence] : []
  })
  return {
    artifacts,
    delivery: metadataEvidence,
    artifact_count: artifacts.length,
    event_count: runs.reduce((count, run) => count + asArray(run.events).length, 0),
    completed_tool_count: runs.reduce(
      (count, run) => count + asArray<AgentToolCall>(run.tool_calls).filter((call) => asString(call.status) === 'completed').length,
      0,
    ),
  }
}

function capabilitiesOf(run: TaskWorkspaceRun) {
  const status = asString(run.status)
  if (runHasUncertainReceipt(run)) return { approve: false, pause: false, resume: false, cancel: false, retry: false, evidence: true }
  if (run.capabilities) return run.capabilities
  return {
    // Historical run lists lack controls and can include approvals owned by the workspace.
    approve: false,
    pause: ['queued', 'planning', 'running', 'retrying', 'waiting_user'].includes(status),
    resume: status === 'paused',
    cancel: ['queued', 'planning', 'running', 'retrying', 'waiting_user', 'paused', 'blocked'].includes(status),
    retry: ['failed', 'cancelled', 'blocked'].includes(status) && !asRecord(run.metadata).non_retryable,
    evidence: true,
  }
}

export function groupAgentRunsIntoTasks(runs: TaskWorkspaceRun[], activeRunId?: string): TaskItem[] {
  const groups = new Map<string, TaskWorkspaceRun[]>()
  asArray<TaskWorkspaceRun>(runs).forEach((run) => {
    if (!asString(run.run_id).trim()) return
    const context = taskContextOf(run)
    const key = context.task_id || run.run_id
    groups.set(key, [...(groups.get(key) || []), run])
  })

  return [...groups.entries()]
    .map(([taskId, groupedRuns]) => {
      const ordered = [...groupedRuns].sort((left, right) => timestamp(left.created_at) - timestamp(right.created_at))
      const current = ordered.find(run => run.run_id === activeRunId) || latestRun(ordered)
      const context = taskContextOf(current)
      const firstContext = taskContextOf(ordered[0])
      const steps = asArray<AgentRunStep>(current.steps)
      const toolCalls = ordered.flatMap((run) => asArray<AgentToolCall>(run.tool_calls))
      const events = ordered.flatMap((run) => asArray<AgentRunEvent>(run.events))
      const evidence = evidenceOf(ordered)
      const rawStatus = runHasUncertainReceipt(current) ? 'unknown' : asString(current.status)
      const status = displayStatus(rawStatus)
      const title = firstContext.title || context.title || asString(ordered[0].message) || taskId
      const error = status === 'failed' ? asString(current.error || '任务执行失败') : ''
      return {
        id: `agent_task_${taskId}`,
        type: 'agent_task',
        source: 'agent' as const,
        title,
        status,
        progress: exactProgress(steps, rawStatus),
        stage: stageOf(rawStatus === 'waiting_user' && current.approval_status === 'pending' ? 'waiting_approval' : rawStatus),
        summary:
          status === 'success'
            ? `任务已完成 · ${ordered.length} 次运行 · ${toolCalls.length} 次工具调用`
            : `${ordered.length} 次运行 · ${toolCalls.length} 次工具调用`,
        error,
        startedAt: timestamp(ordered[0].created_at) || Date.now(),
        updatedAt: timestamp(current.updated_at) || Date.now(),
        payload: {
          serverBacked: true,
          taskId,
          turnId: context.turn_id || firstContext.turn_id,
          conversationId: context.conversation_id || firstContext.conversation_id,
          activeRunId: current.run_id,
          rootRunId: context.root_run_id,
          parentRunId: context.parent_run_id,
          attempt: context.attempt,
          workspaceId: context.workspace_id || firstContext.workspace_id,
          workspacePath: context.workspace_path || firstContext.workspace_path,
          workspaceIsolation: context.isolation || firstContext.isolation,
          runIds: ordered.map((run) => run.run_id),
          runCount: ordered.length,
          steps,
          toolCalls,
          agentEvents: events,
          artifacts: evidence.artifacts,
          deliveryEvidence: evidence.delivery,
          artifactCount: evidence.artifact_count,
          eventCount: evidence.event_count,
          completedToolCount: evidence.completed_tool_count,
          finalOutput: current.final_output || {},
          contextCapacity: current.context_capacity,
          capabilities: capabilitiesOf(current),
          rawRunStatus: rawStatus,
          stateDimensions: taskStateDimensions(current),
        },
      }
    })
    .sort((left, right) => right.updatedAt - left.updatedAt)
}

// A bounded run list has no active_run_id. Match the server's unique highest
// attempt rule for projection recovery, never the most recently updated worker.
export function recoverTaskHistory(runs: AgentRun[], known: TaskItem[]) {
  const groups = new Map<string, AgentRun[]>()
  const ids = new Map<string, string>()
  const rejected = new Set<string>()
  const recovered: AgentRun[] = []
  for (const run of runs) {
    if (!run || typeof run !== 'object') continue
    const context = asRecord(asRecord(run.metadata).task_context)
    const runId = typeof run.run_id === 'string' ? run.run_id.trim() : ''
    const taskId = typeof context.task_id === 'string' ? context.task_id.trim() : runId
    // A damaged newer attempt must not promote an earlier result. Repeated
    // run IDs invalidate both groups, independent of the order of the rows.
    if (runId && ids.has(runId)) {
      rejected.add(ids.get(runId)!)
      rejected.add(taskId)
    }
    if (runId) ids.set(runId, taskId)
    if (!taskId || !runId || runId !== run.run_id || (context.task_id != null && typeof context.task_id !== 'string')
        || typeof run.status !== 'string' || !run.status.trim()
        || (context.attempt !== undefined && (!Number.isSafeInteger(context.attempt) || Number(context.attempt) < 1))
        || [run.steps, run.tool_calls, run.events, run.artifacts].some(rows => rows != null &&
          (!Array.isArray(rows) || rows.some(row => !row || typeof row !== 'object' || Array.isArray(row))))) {
      rejected.add(taskId)
      continue
    }
    const group = groups.get(taskId) || []
    group.push(run)
    groups.set(taskId, group)
  }

  // The latest 200 runs can omit entire tasks. Absence is not an archive receipt.
  const items = new Map(known.filter(item => item.type === 'agent_task').map(item => [item.id, item]))
  for (const [taskId, history] of groups) {
    if (rejected.has(taskId)) continue
    const highest = Math.max(...history.map(run => taskContextOf(run).attempt))
    const candidates = history.filter(run => taskContextOf(run).attempt === highest)
    if (candidates.length !== 1) continue
    const current = candidates[0]
    const previous = items.get(`agent_task_${taskId}`)
    if (previous) {
      const attempt = Number(previous.payload?.attempt)
      const previousId = activeRunIdOfTask(previous)
      if (highest < attempt || (highest === attempt && previousId && previousId !== current.run_id)) continue
      if (previousId === current.run_id && previous.updatedAt && timestamp(current.updated_at) < previous.updatedAt) continue
    }
    const [item] = groupAgentRunsIntoTasks(history, current.run_id)
    items.set(item.id, item)
    recovered.push(current)
  }
  return { items: [...items.values()].sort((a, b) => (b.updatedAt || 0) - (a.updatedAt || 0)), recovered }
}

// Use server controls for commands. Status-based display defaults are not a server decision.
export function taskControlSnapshot(task: AgentTaskSummary) {
  const command = task.control_command
  const runId = task.active_run_id || task.active_run?.run_id
  const controlCommand = command && runId && command.task_id === task.task_id && command.run_id === runId ? command : undefined
  const pendingControl = controlCommand?.status === 'requested' ? controlCommand.action : undefined
  const uncertain = taskHasUncertainReceipt(task)
  const active: TaskWorkspaceRun | undefined = activeRunOfSummary(task)
  const capabilities = uncertain
    ? { approve: false, pause: false, resume: false, cancel: false, retry: false, evidence: true }
    : task.capabilities ?? active?.capabilities
  return { controlCommand, pendingControl, uncertain, capabilities }
}

export function taskSummariesToTaskItems(tasks: AgentTaskSummary[]): TaskItem[] {
  return asArray<AgentTaskSummary>(tasks)
    .map((summary) => {
      const runs = asArray<AgentRun>(summary.runs)
      const activeRun = activeRunOfSummary(summary)
      // The history may lag behind the dedicated snapshot, even for the same run.
      const history = activeRun
        ? [...runs.filter(run => run.run_id !== activeRun.run_id), activeRun]
        : runs
      const activeId = summary.active_run_id || activeRun?.run_id
      const groups = groupAgentRunsIntoTasks(history, activeId)
      const base = activeId ? groups.find(item => activeRunIdOfTask(item) === activeId) : groups[0]
      const { controlCommand, pendingControl, uncertain, capabilities } = taskControlSnapshot(summary)
      const rawStatus = uncertain ? 'unknown' : asString(summary.status || activeRun?.status || 'unknown')
      const controls = capabilities || asRecord(base?.payload).capabilities || {}
      const available = pendingControl ? { ...controls, [pendingControl]: false } : controls
      const taskStage = uncertain
        ? stageOf('unknown')
        : pendingControl === 'pause'
          ? '正在请求暂停'
          : pendingControl === 'cancel'
            ? '正在请求取消'
            : pendingControl === 'resume'
              ? '正在请求恢复'
              : rawStatus === 'waiting_user'
                ? stageOf(taskStatusOf(summary))
                : summary.progress?.stage === '等待依赖解除' ? stageOf(rawStatus) : summary.progress?.stage || stageOf(rawStatus)
      const updatedAt = timestamp(summary.updated_at || activeRun?.updated_at) || Date.now()
      const canonicalProgress = summary.progress?.percent
      const hasCanonicalProgress = Number.isFinite(canonicalProgress)
      const summaryMetadata = asRecord(summary.metadata)
      const summaryArtifacts = asArray<AgentArtifact>(summaryMetadata.artifacts)
      if (!base) {
        const businessResult = asRecord(summaryMetadata.business_result)
        return {
          id: `agent_task_${summary.task_id}`,
          type: 'agent_task',
          source: 'agent' as const,
          title: asString(summary.title || summary.task_id),
          status: displayStatus(rawStatus),
          progress: !summary.progress?.indeterminate && hasCanonicalProgress ? canonicalProgress : undefined,
          stage: taskStage,
          summary: `${Number(summary.run_count || 0)} 次运行`,
          startedAt: timestamp(summary.created_at) || updatedAt,
          updatedAt,
          payload: {
            serverBacked: true,
            taskId: summary.task_id,
            conversationId: summary.conversation_id,
            workspaceId: summary.workspace_id,
            workspacePath: summary.workspace_path,
            workspaceIsolation: summary.workspace_isolation,
            attempt: summary.attempt,
            activeRunId: summary.active_run_id,
            runCount: Number(summary.run_count || 0),
            resultReadVersion: summary.result_read_version,
            attentionState: summary.attention_state || '',
            controlCommand,
            execution: summary.execution,
            capabilities: available,
            rawRunStatus: rawStatus,
            stateDimensions: taskStateDimensions(summary),
            artifacts: summaryArtifacts,
            finalOutput: Object.keys(businessResult).length ? { business_result: businessResult } : {},
          },
        }
      }
      return {
        ...base,
        id: `agent_task_${summary.task_id}`,
        title: asString(summary.title || base.title),
        status: displayStatus(rawStatus),
        progress: summary.progress?.indeterminate ? undefined : hasCanonicalProgress ? canonicalProgress : base.progress,
        stage: taskStage,
        updatedAt,
        payload: {
          ...(base.payload || {}),
          serverBacked: true,
          taskId: summary.task_id,
          conversationId: summary.conversation_id?.trim() || base.payload?.conversationId,
          workspaceId: summary.workspace_id?.trim() || base.payload?.workspaceId,
          workspacePath: summary.workspace_path?.trim() || base.payload?.workspacePath,
          workspaceIsolation: summary.workspace_isolation?.trim() || base.payload?.workspaceIsolation,
          attempt: summary.attempt ?? base.payload?.attempt,
          activeRunId: summary.active_run_id || activeRun?.run_id,
          contextCapacity: activeRun?.context_capacity || (activeRun ? undefined : asRecord(base.payload).contextCapacity),
          runCount: Number(summary.run_count || history.length),
          resultReadVersion: summary.result_read_version,
          attentionState: summary.attention_state || '',
          controlCommand,
          execution: summary.execution,
          capabilities: available,
          rawRunStatus: rawStatus,
          stateDimensions: taskStateDimensions(summary),
          artifacts: asRecord(base.payload).artifacts && asArray(asRecord(base.payload).artifacts).length
            ? asRecord(base.payload).artifacts
            : summaryArtifacts,
        },
      }
    })
    .sort((left, right) => right.updatedAt - left.updatedAt)
}

export function activeRunIdOfTask(task: TaskItem): string {
  return asString(asRecord(task.payload).activeRunId).trim()
}

export function conversationIdOfTask(task: TaskItem): string {
  return asString(asRecord(task.payload).conversationId).trim()
}
