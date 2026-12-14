import type { AgentRun, AgentTaskSummary } from '@/api/agentRuns'
import { asArray, asRecord, asString } from '@/utils/typeGuards'

export const AGENT_TERMINAL_STATES: ReadonlySet<string> = new Set(['completed', 'succeeded', 'failed', 'timed_out', 'cancelled', 'rejected'])

const EXECUTION_EVENT_TYPES = new Set(['tool.started', 'tool.completed', 'tool.failed', 'step.waiting_user', 'step.blocked'])

/** A chat lifecycle is not an agent execution. Show task state only with execution evidence. */
export function hasAgentRunExecutionEvidence(events: unknown): boolean {
  return asArray(events).some((event) => {
    const row = asRecord(event)
    return EXECUTION_EVENT_TYPES.has(asString(row.event_type).trim())
  })
}

export function hasConfirmedAgentRunExecution(events: unknown): boolean {
  return asArray(events).some((event) => {
    const row = asRecord(event)
    return asString(row.event_type).trim() === 'tool.completed'
  })
}

export function runHasUncertainReceipt(run: AgentRun): boolean {
  const recovery = run.metadata?.recovery as { state?: string } | undefined
  const nodeOutputs = asRecord(run.final_output?.node_outputs)
  const outputs = [run.final_output, ...Object.values(nodeOutputs).map(asRecord), ...(run.steps || []).map((step) => step.output)]
  const completed = ['completed', 'succeeded', 'success'].includes(run.status)
  return (
    run.status === 'unknown' ||
    recovery?.state === 'manual_reconciliation_required' ||
    outputs.some((output) => {
      const signals = [output?.outcome, output?.execution_outcome, output?.execution_state, output?.status,
        output?.agent_status, output?.run_status, asRecord(output?.data).agent_status, asRecord(output?.data).run_status].map((value) =>
        String(value || '')
          .trim()
          .toLowerCase(),
      )
      return (
        output?.reconciliation_required === true || output?.requires_reconciliation === true || output?.outcome_unknown === true ||
        signals.some((value) => ['unknown', 'outcome_unknown'].includes(value)) ||
        (completed &&
          (output?.success === false ||
            output?.pending_approval === true ||
            output?.requires_token === true ||
            signals.some((value) =>
              [
                'waiting',
                'pending',
                'accepted',
                'inflight',
                'in_progress',
                'waiting_approval',
                'waiting_user',
                'waiting_input',
                'waiting_auth',
                'pending_approval',
                'approval_required',
                'failed',
                'failure',
                'fail',
                'error',
                'cancelled',
                'canceled',
                'blocked',
                'running',
                'queued',
                'retrying',
                'paused',
              ].includes(value),
            )))
      )
    })
  )
}

/** Lightweight task streams retain the same receipt boundary as full run details. */
export function activeRunOfSummary(task: AgentTaskSummary): AgentRun | undefined {
  return task.active_run && (!task.active_run_id || task.active_run.run_id === task.active_run_id)
    ? task.active_run
    : task.runs?.find(run => run.run_id === task.active_run_id)
}

export function pendingTaskAction(task?: AgentTaskSummary | null) {
  const command = task?.control_command
  const runId = task?.active_run_id || task?.active_run?.run_id
  return task && runId && command?.status === 'requested'
    && command.task_id === task.task_id && command.run_id === runId ? command.action : undefined
}

export function taskHasUncertainReceipt(task: AgentTaskSummary): boolean {
  const activeRun = activeRunOfSummary(task)
  return task.status === 'unknown' || task.metadata?.reconciliation_required === true || Boolean(activeRun && runHasUncertainReceipt(activeRun))
}

/** A rejected duplicate may trigger a fresh read, never a control acknowledgement. */
export function isQueuedControlConflict(reason: unknown, action: string, runId: string, taskId: string): boolean {
  const error = asRecord(reason)
  const body = asRecord(error.data)
  const run = asRecord(body.data)
  const context = asRecord(asRecord(run.metadata).task_context)
  const execution = asRecord(body.execution)
  const result = asRecord(body.runtime_result)
  return (action === 'resume' || action === 'retry') && error.status === 409
    && body.success === false && body.error_code === 'binding_conflict'
    && result.ok === false && result.error_code === 'binding_conflict' && result.run_id === runId
    && run.run_id === runId && run.status === 'queued' && (!('task_id' in run) || run.task_id === taskId)
    && (!('task_id' in context) || context.task_id === taskId)
    && execution.run_id === runId && execution.task_id === taskId && execution.state === 'queued'
}
