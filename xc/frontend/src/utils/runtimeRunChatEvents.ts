import type { AgentRunEvent } from '@/api/agentRuns'
import type { PlannerSseEvent } from '@/utils/chatSseStream'
import { asRecord, asString } from '@/utils/typeGuards'
import { actionDisplayName, executionActorLabel, toolDisplayName } from '@/utils/toolLabels'

const progressByEvent = new Map([
  ['runtime.queued', '任务已入队，等待执行。'],
  ['runtime.worker.claimed', '后台已接单，正在检查运行条件。'],
  ['runtime.goal.bound', '已读取任务目标，正在准备执行。'],
  ['runtime.planning_policy.bound', '已确认执行策略，正在启动任务。'],
  ['runtime.xiaox.started', '后台已开始执行本轮任务。'],
  ['runtime.admission.failed', '任务未能启动，正在读取失败回执。'],
  ['runtime.execution.uncertain', '后台执行结果尚未确认，正在核对原任务。'],
  ['runtime.model.completed', '模型响应已完成，任务仍在执行…'],
  ['runtime.model.admission_deferred', '模型暂时无法准入，小C正在等待重试…'],
  ['runtime.model.admission_denied', '模型准入重试未获放行，尚未发送模型请求。'],
  ['runtime.model.reconciled', '已核对原模型请求的终态和用量，本次核对未重发请求。'],
  ['runtime.model.failed', '原模型请求已记录为失败，任务无法继续，本轮没有自动重发。'],
  ['runtime.model.failure', '模型请求未完成：上游结果尚未确认，系统为避免重复扣费暂不重发，原任务已转入待核对。'],
  ['runtime.goal.verification.started', '正在独立核对任务目标与操作回执…'],
])

/** Project durable SDK observations into the existing chat event vocabulary. */
export function runtimeRunChatEvents(event: AgentRunEvent, turnId?: string): PlannerSseEvent[] {
  const data = asRecord(event.data)
  // Keep the run cursor intact, but don't show another turn's notes in this reply.
  const eventTurn = asRecord(data.harness).turn_id
  if (turnId !== undefined && eventTurn && eventTurn !== turnId) return []
  const type = asString(event.event_type)
  if (type === 'runtime.model.delta') {
    const output: PlannerSseEvent[] = []
    const reasoning = asString(data.reasoning).trim()
    const reply = asString(data.reply).trim()
    if (reasoning) output.push({ type: 'thinking', delta: `思考：${reasoning}` })
    if (reply) output.push({ type: 'thinking', delta: `生成：${reply}` })
    return output
  }
  if (type === 'runtime.model.failure' && data.failure_kind === 'model_stream_interrupted')
    return [{ type: 'thinking', delta: '上游模型连接中断，原请求的结果待核对。' }]
  const progress = progressByEvent.get(type)
  if (progress) return [{ type: 'thinking', delta: progress }]
  if (type === 'runtime.model.started' || type === 'runtime.xiaox.turn.started')
    return [{ type: 'model_activity' }]
  if (type === 'runtime.model.receipt_pending') {
    const note = data.gateway_state === 'settling' ? '上游正在结算，原模型请求的回执待核对。'
      : data.gateway_state === 'processing' ? '上游仍在处理原模型请求，正在等待回执。'
      : '原模型请求的终态回执尚未核实。'
    return [{ type: 'thinking', delta: note }]
  }
  if (type === 'runtime.goal.verified' && data.status === 'unavailable'
    && data.failure_kind === 'goal_verification_context_exhausted')
    return [{ type: 'thinking', delta: '目标核验内容超过上下文容量，尚不能确认任务完成。请核对原任务，勿重复提交。' }]
  if (type === 'runtime.goal.verified')
    return [{ type: 'thinking', delta: data.status === 'verified' ? '目标核验已通过。' : '目标核验未通过，请查看原任务回执。' }]
  if (type === 'runtime.xiaox.turn.completed') {
    const summary = data.protocol === 'xiaox.lifecycle.v1' ? asString(data.stage_summary).trim() : ''
    return [{ type: 'thinking', delta: summary || '执行轮次已结束，正在读取原任务回执…' }]
  }
  const nativeTool = (type === 'runtime.xiaox.item.started' || type === 'runtime.xiaox.item.completed')
    && data.item_type === 'mcpToolCall'
  if (!nativeTool && !['tool.started', 'tool.completed', 'tool.failed'].includes(type)) return []
  const started = type.endsWith('.started')
  const failed = type === 'tool.failed' || data.status === 'failed'
  return [{
    type: 'tool_call', phase: started ? 'started' : 'progress',
    node_id: asString(nativeTool ? data.item_id : data.node_id || data.step_id),
    tool_id: asString(data.tool_id || data.tool), action: asString(data.action || data.name),
    label: started ? '正在调用授权工具…' : nativeTool ? '工具调用已返回，等待后续处理…' : failed ? '工具调用失败，等待任务处理…' : '工具调用结束，等待后续响应…',
  }]
}


/** Active chat body is a bounded read-only projection, never a final reply or a new receipt. */
export function runtimeRunFeedbackText(events: AgentRunEvent[], runId: string, statusText: string, turnId?: string): string {
  const seen = new Set<string>()
  const notes: string[] = []
  for (const event of events) {
    if (event.run_id !== runId || !event.event_id || seen.has(event.event_id)) continue
    seen.add(event.event_id)
    for (const projected of runtimeRunChatEvents(event, turnId)) {
      if (projected.type === 'model_activity') {
        notes.push(event.event_type === 'runtime.xiaox.turn.started' ? '已进入新的执行轮次。' : executionActorLabel('小C正在分析任务…'))
      } else if (projected.type === 'thinking') {
        notes.push(projected.delta)
      } else if (projected.type === 'tool_call') {
        if (projected.phase === 'started') {
          const tool = toolDisplayName(projected.tool_id || '')
          const action = actionDisplayName(projected.action || '')
          // Do not copy unknown identifiers, arguments, output or candidate text into chat.
          const safeTool = tool === (projected.tool_id || '').trim().replace(/[_-]+/g, ' ') ? '授权工具' : tool
          const safeAction = action === (projected.action || '').trim().toLowerCase().replace(/[_-]+/g, ' ') ? '执行' : action
          notes.push(`正在使用${safeTool}${safeAction}…`)
        } else {
          notes.push(projected.label || '工具调用结束，等待后续响应…')
        }
      }
    }
  }
  if (!notes.length) return statusText
  const start = Math.max(0, notes.length - 8)
  const recent = notes.slice(start).map((note, index) => `${start + index + 1}. ${note}`)
  return [statusText, `执行进展（已收到 ${notes.length} 条，显示最近 ${recent.length} 条）`, ...recent].join('\n\n')
}

/** Rebuild ordered notes from the original SQL ledger, not a transport buffer. */
export function runtimeRunThinkingSteps(events: AgentRunEvent[], turnId: string): string {
  const seen = new Set<string>()
  const notes: string[] = []
  for (const event of events) {
    if (!event.event_id || seen.has(event.event_id)) continue
    seen.add(event.event_id)
    for (const projected of runtimeRunChatEvents(event, turnId)) {
      if (projected.type === 'thinking') notes.push(projected.delta)
    }
  }
  return notes.join('\n')
}
