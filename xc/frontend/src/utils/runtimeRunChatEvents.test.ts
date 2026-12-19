import { describe, expect, it } from 'vitest'
import type { AgentRunEvent } from '@/api/agentRuns'
import { runtimeRunChatEvents, runtimeRunFeedbackText, runtimeRunThinkingSteps } from './runtimeRunChatEvents'

function event(event_type: string, data: Record<string, unknown> = {}): AgentRunEvent {
  return { event_id: event_type, run_id: 'run-1', event_type, data }
}

describe('durable runtime events in chat', () => {
  it('shows model activity and safe progress without exposing unverified draft text', () => {
    expect(runtimeRunChatEvents(event('runtime.model.started'))).toEqual([{ type: 'model_activity' }])
    expect(runtimeRunChatEvents(event('runtime.xiaox.item.completed', {
      item_type: 'agentMessage', text: 'unverified draft',
    }))).toEqual([])
  })

  it('shows admission backoff and refusal without exposing route details', () => {
    const deferred = event('runtime.model.admission_deferred', { route_identity: 'private-route' })
    const denied = event('runtime.model.admission_denied')
    expect(runtimeRunChatEvents(deferred)).toEqual([
      { type: 'thinking', delta: '模型暂时无法准入，小C正在等待重试…' },
    ])
    const body = runtimeRunFeedbackText([deferred, deferred, denied], 'run-1', '等待回执')
    expect(body).toContain('已收到 2 条')
    expect(body).toContain('正在等待重试')
    expect(body).toContain('尚未发送模型请求')
    expect(body).not.toContain('private-route')
  })

  it('distinguishes queue, worker and tool failures without displaying private event details', () => {
    const body = runtimeRunFeedbackText([
      event('runtime.queued'), event('runtime.xiaox.started'), event('tool.started', {
        step_id: 'one', tool_id: 'health', action: 'read', params: { body: 'private-payload' },
      }),
      event('tool.failed', { error: 'private-provider' }), event('runtime.execution.uncertain'),
    ], 'run-1', '核对进度')
    expect(body).toContain('任务已入队')
    expect(body).toContain('后台已开始执行')
    expect(body).toContain('工具调用失败')
    expect(body).toContain('后台执行结果尚未确认')
    expect(body).not.toMatch(/private-|执行成功/)
    expect(runtimeRunChatEvents(event('runtime.admission.failed', { error_code: 'private-error' })))
      .toEqual([{ type: 'thinking', delta: '任务未能启动，正在读取失败回执。' }])
  })

  it('keeps tool completion pending until a business receipt is verified', () => {
    expect(runtimeRunChatEvents(event('runtime.xiaox.item.started', {
      item_type: 'mcpToolCall', item_id: 'call-1', tool_id: 'excel_analysis', action: 'read',
    }))).toMatchObject([{ type: 'tool_call', phase: 'started', node_id: 'call-1' }])
    expect(runtimeRunChatEvents(event('runtime.xiaox.item.completed', {
      item_type: 'mcpToolCall', item_id: 'call-1', status: 'completed',
    }))).toMatchObject([{ type: 'tool_call', phase: 'progress', node_id: 'call-1' }])
  })

  it('distinguishes loss of the stream, pending receipt and settled metering without disclosing diagnostics', () => {
    const original = { failure_kind: 'model_stream_interrupted', failure_reason: 'private-provider-body' }
    const events = [
      event('runtime.model.failure', original),
      event('runtime.model.receipt_pending', { gateway_state: 'settling' }),
      event('runtime.model.reconciled', { model_request_id: 'private-request-id' }),
      event('runtime.model.failed'),
    ]
    const feedback = runtimeRunFeedbackText(events, 'run-1', '等待任务回执')
    expect(feedback).toContain('上游模型连接中断')
    expect(feedback).toContain('上游正在结算')
    expect(feedback).toContain('已核对原模型请求的终态和用量')
    expect(feedback).toContain('原模型请求已记录为失败')
    expect(feedback).not.toMatch(/private-|任务已完成|工具执行成功/)
    expect(runtimeRunChatEvents(event('runtime.model.failure', { failure_reason: 'model_stream_interrupted' })))
      .toEqual([{ type: 'thinking', delta: '模型请求未完成，正在核对原请求状态…' }])
    expect(runtimeRunChatEvents(event('runtime.model.receipt_pending', { gateway_state: 'private-error' })))
      .toEqual([{ type: 'thinking', delta: '原模型请求的终态回执尚未核实。' }])
  })

  it('does not infer capacity refusal from free text, unknown codes or unrelated verdicts', () => {
    for (const data of [
      { status: 'unavailable', failure_reason: 'goal_verification_context_exhausted' },
      { status: 'unavailable', failure_kind: 'private provider response' },
      { status: 'needs_work', failure_kind: 'goal_verification_context_exhausted' },
    ]) {
      expect(runtimeRunChatEvents(event('runtime.goal.verified', data)))
        .toEqual([{ type: 'thinking', delta: '目标核验未通过，请查看原任务回执。' }])
    }
  })

  it('uses the runtime goal status when reporting verification', () => {
    expect(runtimeRunChatEvents(event('runtime.goal.verified', { status: 'verified' })))
      .toEqual([{ type: 'thinking', delta: '目标核验已通过。' }])
    expect(runtimeRunChatEvents(event('runtime.goal.verified', { status: 'needs_work' })))
      .toEqual([{ type: 'thinking', delta: '目标核验未通过，请查看原任务回执。' }])
  })
})


describe('incremental active chat body', () => {
  it('grows only from the original durable run and does not expose drafts or claim tool success', () => {
    const start = event('runtime.model.started')
    const finish = event('runtime.model.completed')
    const tool = event('runtime.xiaox.item.completed', { item_type: 'mcpToolCall', status: 'completed' })
    const draft = event('runtime.xiaox.item.completed', { item_type: 'agentMessage', text: 'private draft' })
    const foreign = { ...finish, event_id: 'foreign', run_id: 'other-run' }
    expect(runtimeRunFeedbackText([], 'run-1', '等待执行')).toBe('等待执行')
    const first = runtimeRunFeedbackText([start], 'run-1', '执行中')
    const next = runtimeRunFeedbackText([start, start, finish, { ...draft, event_id: 'draft' }, foreign, tool], 'run-1', '执行中')
    expect(first).toContain('1. 小C正在分析任务')
    expect(next).toContain('已收到 3 条')
    expect(next).toContain('2. 模型响应已完成')
    expect(next).toContain('3. 工具调用结束，等待后续响应')
    expect(next).not.toContain('private draft')
    expect(next).not.toContain('工具执行成功')
  })

  it('bounds displayed history while retaining the cumulative evidence count', () => {
    const events = Array.from({ length: 12 }, (_, i) => ({ ...event('runtime.model.completed'), event_id: String(i) }))
    const body = runtimeRunFeedbackText(events, 'run-1', '等待回执')
    expect(body).toContain('已收到 12 条，显示最近 8 条')
    expect(body).toContain('5. 模型响应已完成')
    expect(body).toContain('12. 模型响应已完成')
    expect(body).not.toContain('\n\n4. ')
    expect(body).toContain('等待回执')
  })
})

describe('stage summaries from the durable run ledger', () => {
  it('replays in order by event identity without importing another conversation turn', () => {
    const row = (id: string, turn: string, text: string): AgentRunEvent => ({
      ...event('runtime.xiaox.turn.completed', {
        protocol: 'xiaox.lifecycle.v1', stage_summary: text, harness: { turn_id: turn },
      }), event_id: id,
    })
    const first = row('evt-1', 'turn-1', '阶段一')
    const second = row('evt-2', 'turn-1', '阶段二')
    const other = row('evt-3', 'turn-2', '另一轮')
    expect(runtimeRunThinkingSteps([first, first, other, second], 'turn-1')).toBe('阶段一\n阶段二')
  })

  it('surfaces active step repair/retry progress and whitelisted failure reasons without leaking raw text', () => {
    expect(runtimeRunChatEvents(event('step.repair_applied'))).toEqual([
      { type: 'thinking', delta: '检测到步骤异常，正在应用受控修复…' },
    ])
    expect(runtimeRunChatEvents(event('step.retry_scheduled'))).toEqual([
      { type: 'thinking', delta: '正在自动重试失败的步骤…' },
    ])
    expect(runtimeRunChatEvents(event('runtime.model.failure', { failure_kind: 'xiaox_rate_limit' }))).toEqual([
      { type: 'thinking', delta: '模型服务触发限流，正在核对原请求状态…' },
    ])
    expect(runtimeRunChatEvents(event('tool.failed', {
      error_code: 'tool_rate_limited',
      error: 'SECRET provider detail',
    }))).toMatchObject([
      { type: 'tool_call', phase: 'progress', label: '工具调用失败（调用过于频繁，正在等待或稍后可重试），等待任务处理…' },
    ])
    expect(runtimeRunChatEvents(event('tool.failed', {
      error_code: 'unknown_private_code',
      error: 'SECRET provider detail',
    }))).toMatchObject([
      { type: 'tool_call', phase: 'progress', label: '工具调用失败，等待任务处理…' },
    ])
  })
})
