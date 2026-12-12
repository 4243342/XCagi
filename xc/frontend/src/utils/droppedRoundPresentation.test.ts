import { describe, expect, it } from 'vitest'
import { droppedRoundFromHistory, droppedRoundPresentation } from './droppedRoundPresentation'

describe('droppedRoundPresentation', () => {
  const turn_receipt = { turn_id: 't', run_id: 'r', message_id: 8, status: 'completed', message: '完成' }
  const assistant = { id: 8, role: 'assistant', content: '历史内容' }

  it('does not accept a failed history envelope as a confirmed or active turn', () => {
    for (const active_turn of [undefined, { turn_id: 't', run_id: 'r', status: 'running' }]) {
      const result = droppedRoundFromHistory({ success: false, durable: true, turn_receipt, active_turn, messages: [assistant] }, 't')
      expect(result.status).toBe('unknown')
      expect(result.savedMessage).toBeUndefined()
      expect(result.activeTurn).toBeUndefined()
    }
  })

  it.each([
    { ...assistant, role: 'user' },
    { ...assistant, metadata: JSON.stringify({ summary: { turn_id: 'other' } }) },
    { ...assistant, ui_payload: { turnId: 't' }, metadata: { business_harness: { turn_id: 'other' } } },
    { ...assistant, turn_id: 'other' },
    { ...assistant, metadata: '{broken' },
  ])('keeps a blocked turn when the referenced row is not its reply %j', row => {
    const result = droppedRoundFromHistory({ durable: true, turn_receipt, messages: [row],
      active_turn: { turn_id: 't', run_id: 'r', status: 'blocked' } }, 't')
    expect(result.activeTurn?.status).toBe('blocked')
    expect(result.savedMessage).toBeUndefined()
  })

  it('does not project a mixed identity from fallback history or a referenced message', () => {
    const row = { ...assistant, ui_payload: { turnId: 't' }, metadata: { summary: { turn_id: 'other', success: true } } }
    const history = { durable: true, messages: [row] }
    expect(droppedRoundFromHistory(history, 't').status).toBe('unknown')
    expect(droppedRoundFromHistory({ ...history, turn_receipt }, 't').savedMessage).toBeUndefined()
  })

  it('does not use an ambiguous message reference to unblock a turn', () => {
    const history = { durable: true, messages: [assistant, { ...assistant, content: '另一条' }], turn_receipt,
      active_turn: { turn_id: 't', run_id: 'r', status: 'blocked' } }
    expect(droppedRoundFromHistory(history, 't').activeTurn?.status).toBe('blocked')
    expect(droppedRoundFromHistory({ ...history, active_turn: undefined }, 't').savedMessage).toBeUndefined()
  })

  it('keeps exact legacy assistant references without embedded turn metadata', () => {
    const history = { durable: true, messages: [assistant], turn_receipt }
    expect(droppedRoundFromHistory(history, 't')).toMatchObject({ status: 'completed', savedMessage: assistant })
  })

  it.each([
    { data: { success: false }, messages: [assistant] },
    { durable: false, messages: [assistant] },
    { messages: [{ ...assistant, role: 'user' }] },
    { messages: [assistant, assistant] },
    { messages: [] },
    { messages: [{ ...assistant, content: '' }] },
    { messages: [{ ...assistant, turn_id: false }] },
    { messages: [{ ...assistant, ui_payload: { turnId: 't' }, metadata: { ui: { runId: 'other' } } }] },
  ])('does not announce a completed receipt whose stored answer is unverified %j', fields => {
    const result = droppedRoundFromHistory({ durable: true, turn_receipt, ...fields }, 't')
    expect(result.status).toBe('unknown')
    expect(result.savedMessage).toBeUndefined()
  })

  it('never uses a colliding message ID as fallback evidence even without an explicit receipt', () => {
    const row = { ...assistant, metadata: { summary: { turn_id: 't', success: true } } }
    const result = droppedRoundFromHistory({ durable: true, messages: [assistant, row] }, 't')
    expect(result.status).toBe('unknown')
    expect(result.savedMessage).toBeUndefined()
  })

  it.each([
    { turnId: 'other' }, { runId: 'other' }, { workflowAction: 'waiting_auth' }, { execution: { effect: 'unknown' } },
  ])('checks both UI records when falling back to the original turn %j', ui => {
    const row = { ...assistant, ui_payload: { turnId: 't', runId: 'r' }, metadata: { ui, summary: { success: true } } }
    const result = droppedRoundFromHistory({ durable: true, messages: [row] }, 't', { runId: 'r' })
    expect(result.status).toBe('unknown')
    expect(result.savedMessage).toBeUndefined()
  })

  const complete = { turn_id: 'turn', run_id: 'run', status: 'completed', message: '旧结果' }
  const expected = { sessionId: 'session', runId: 'run' }
  it.each(['waiting_auth', 'waiting_input'])('preserves the original %s action after a disconnect', status => {
    const shown = droppedRoundFromHistory({
      success: true, durable: true, id: 'session',
      active_turn: { turn_id: 'turn', run_id: 'run', status },
    }, 'turn', expected)
    expect(shown).toMatchObject({ status, workflowAction: status, activeTurn: { status } })
  })
  it.each([
    { id: 'other', turn_receipt: complete },
    { success: false, turn_receipt: complete },
    { turn_receipt: { ...complete, run_id: 'other' } },
    { turn_receipt: { ...complete, run_id: '', receipt_kind: 'turn', durable: true } },
    { active_turn: { ...complete, run_id: 'other', status: 'running' } },
    { turn_receipt: { ...complete, result: { outcome_unknown: true } } },
    { turn_receipt: { ...complete, turn_id: 'other' } },
    { turn_receipt: { ...complete, message_id: 7 }, durable: true },
  ])('拒绝不匹配或待核对的历史回执 %j，包括附带的旧消息', fields => {
    const shown = droppedRoundFromHistory({ ...fields, messages: [
      { id: 7, role: 'assistant', content: '旧结果', metadata: { summary: {
        turn_id: 'turn', run_id: 'other', success: true,
      } } },
    ] }, 'turn', expected)
    expect(shown.status).toBe('unknown')
    expect(shown.text).not.toContain('旧结果')
    expect(shown.activeTurn).toBeUndefined()
    expect(shown.savedMessage).toBeUndefined()
  })

  it.each([
    { success: false },
    { status: 'failed', execution_state: 'completed' },
    { execution: { effect: 'unknown' } },
    { data: { execution: { outcome: 'unknown' } } },
    { execution: { requires_reconciliation: true } },
  ])('不把待核对或自相矛盾的回执作为完成结果 %j', patch => {
    const result = droppedRoundFromHistory({ turn_receipt: { ...complete, ...patch } }, 'turn', expected)
    expect(result.status).toBe('unknown')
    expect(result.text).not.toContain('旧结果')
  })

  it.each([
    { ui: { execution: { effect: 'unknown' } } },
    { ui: { execution: { outcome: 'unknown' } } },
    { ui: { workflowAction: 'waiting_auth' } },
    { ui: { workflowAction: 'waiting_input' } },
    { ui: { workflowAction: 'paused' } },
    { ui: { workflowAction: 'retrying' } },
  ])('检查持久消息和回执中的待处理状态 %j', metadata => {
    const row = { id: 7, role: 'assistant', content: '旧结果',
      metadata: JSON.stringify({ summary: { turn_id: 'turn', run_id: 'run', success: true }, ...metadata }) }
    for (const turn_receipt of [undefined, { ...complete, message_id: 7 }]) {
      const result = droppedRoundFromHistory({ durable: true, turn_receipt, messages: [row] }, 'turn', expected)
      expect(result.status).toBe('unknown')
      expect(result.savedMessage).toBeUndefined()
      expect(result.text).not.toContain('旧结果')
    }
  })

  it('已知运行时仍可读回同会话同轮次同运行的回复', () => {
    expect(droppedRoundFromHistory({ id: 'session', turn_receipt: complete }, 'turn', expected))
      .toMatchObject({ status: 'completed', text: '旧结果' })
  })

  it.each(['queued', 'running', 'unknown'])('不把 %s 消息当作已完成的朗读正文', status => {
    const shown = droppedRoundFromHistory({ durable: true, turn_receipt: { ...complete, message_id: 7 },
      messages: [{ id: 7, role: 'assistant', content: '执行中', metadata: { summary: { status, turn_id: 'turn' } } }],
    }, 'turn', expected)
    expect(shown.savedMessage).toBeUndefined()
    expect(shown.status).toBe('unknown')
  })

  it('accepts an exact durable text turn and rejects an unproven missing run', () => {
    const turn_receipt = { turn_id: 'turn-text', status: 'completed', message: '持久文本回复' }
    expect(droppedRoundFromHistory({ turn_receipt }, 'turn-text').status).toBe('unknown')
    expect(droppedRoundFromHistory({ turn_receipt: { ...turn_receipt, receipt_kind: 'turn', durable: true } }, 'turn-text'))
      .toMatchObject({ status: 'completed', text: '持久文本回复' })
  })
  it('uses the original task receipt before a saved queued acknowledgement', () => {
    const conversation = { success: true, turn_receipt: {
      turn_id: 'turn-1', run_id: 'run-1', status: 'failed', message: '原导入任务未完成。',
    }, messages: [{ role: 'assistant', content: '已排队', metadata: {
      summary: { turn_id: 'turn-1', success: true, status: 'queued' },
    } }] }
    expect(droppedRoundFromHistory(conversation, 'turn-1')).toMatchObject({ status: 'failed' })
    expect(droppedRoundFromHistory(conversation, 'turn-2').status).toBe('unknown')
  })
  it('does not turn a contradictory persisted completion into success', () => {
    expect(droppedRoundFromHistory({ turn_receipt: {
      turn_id: 'turn-1', run_id: 'run-1', status: 'completed', message: '成功', requires_reconciliation: true,
    } }, 'turn-1').status).toBe('unknown')
  })
  it('shows a completed server reply and nothing else as success', () => {
    expect(droppedRoundPresentation({ reachable: true, serverStatus: 'completed', serverText: '已经写入。' })).toMatchObject({
      status: 'completed', text: '已经写入。',
    })
    expect(droppedRoundPresentation({ reachable: true, serverStatus: 'completed', serverText: '' }).status).toBe('unknown')
  })

  it('keeps a dropped connection unknown until the server answers', () => {
    const unknown = droppedRoundPresentation({ reachable: false })
    expect(unknown.status).toBe('unknown')
    expect(unknown.text).toContain('未标记为成功')
  })

  it.each(['running', 'queued', 'waiting_approval', 'interrupted', 'failed'] as const)('keeps %s distinct from completed', (status) => {
    const shown = droppedRoundPresentation({ reachable: true, serverStatus: status, serverText: '半句' })
    expect(shown.status).toBe(status)
    expect(shown.workflowAction).not.toBe('completed')
  })

  it.each(['object', 'json'])('reads the matching turn from persisted %s metadata', encoding => {
    const metadata = { summary: { turn_id: 'turn-1', success: true } }
    const conversation = { success: true, messages: [
      { role: 'assistant', content: 'other turn', metadata: { summary: { turn_id: 'turn-2', success: true } } },
      { role: 'assistant', content: '已写入', metadata: encoding === 'json' ? JSON.stringify(metadata) : metadata },
    ] }
    expect(droppedRoundFromHistory(conversation, 'turn-1')).toMatchObject({ status: 'completed', text: '已写入' })
    expect(droppedRoundFromHistory(conversation, '').status).toBe('unknown')
    expect(droppedRoundFromHistory(conversation, 'missing-turn').status).toBe('unknown')
  })

  it.each([
    [{ summary: { success: false, status: 'completed' } }, 'failed'],
    [{ summary: { success: true, status: 'running' } }, 'running'],
    [{ summary: { success: true, status: 'unknown' } }, 'unknown'],
    [{ summary: { success: false, status: 'unknown' } }, 'unknown'],
    [{ ui: { workflowAction: 'completed' } }, 'unknown'],
    [{}, 'unknown'],
  ])('requires a server outcome rather than text or a client completion label', (metadata, status) => {
    const row = { role: 'assistant', content: '一段回复', metadata: {
      ...metadata, business_harness: { turn_id: 'turn-1' },
    } }
    expect(droppedRoundFromHistory({ data: { messages: [row] } }, 'turn-1').status).toBe(status)
    expect(droppedRoundFromHistory({ messages: [{ ...row, role: 'user' }] }, 'turn-1').status).toBe('unknown')
  })
})
