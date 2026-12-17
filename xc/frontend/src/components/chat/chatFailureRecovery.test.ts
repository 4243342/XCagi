import { describe, expect, it } from 'vitest'
import { chatFailureRecoveryText, readChatExecution, safeChatFailureBody } from './chatFailureRecovery'

describe('chat failure recovery', () => {
  it('separates not-executed, unknown and partial outcomes without claiming a kept write', () => {
    expect(chatFailureRecoveryText(undefined)).toContain('结果未知')
    expect(chatFailureRecoveryText(undefined)).not.toContain('已执行')
    expect(chatFailureRecoveryText({ effect: 'unknown', committed: false })).toContain('结果未知')
    expect(chatFailureRecoveryText({ effect: 'preview', committed: false })).toContain('本轮未提交写入')
    expect(chatFailureRecoveryText({ effect: 'partial', committed: true })).toContain('部分步骤已写入')
    expect(chatFailureRecoveryText({ outcome: 'not_executed', committed: false })).toContain('本轮未提交写入')
    expect(chatFailureRecoveryText({ committed: false })).not.toContain('不会撤销')
    expect(chatFailureRecoveryText({ committed: true })).toContain('不会再次执行')
    expect(chatFailureRecoveryText({ committed: true })).toContain('也不会撤销')
  })

  it('reads the server execution record', () => {
    const record = readChatExecution({
      execution: {
        idempotency_key: 'turn-1',
        intent: 'bulk_destructive',
        committed: false,
        effect: 'preview',
        tenant_id: 'demo',
        customer_count: 2,
        product_count: 5,
      },
    })
    expect(record).toMatchObject({ idempotencyKey: 'turn-1', committed: false, effect: 'preview', tenantId: 'demo', customerCount: 2, productCount: 5 })
  })

  it('treats a turn that never started executing as having no business write', () => {
    const record = readChatExecution({
      success: false,
      execution_state: 'failed',
      data: { action: 'workflow_planning_failed', execution_started: false },
    })
    expect(record).toMatchObject({ committed: false, effect: 'none', outcome: 'not_executed' })
    expect(chatFailureRecoveryText(record)).toContain('本轮未提交写入')
  })

  it('keeps an unknown outcome when the server never marked execution as started', () => {
    expect(readChatExecution({ success: false, data: { action: 'workflow_planning_failed' } })).toBeUndefined()
    expect(chatFailureRecoveryText(undefined)).toContain('结果未知')
  })

  it.each([
    { data: { execution_outcome: 'unknown' } },
    { result: { outcome_unknown: true } },
    { data: { tool_records: [{ output: { requires_reconciliation: true } }] } },
    { execution: { effect: 'unknown' } },
  ])('retains the original uncertain receipt over an earlier no-start hint', receipt => {
    const record = readChatExecution({ execution_started: false, ...receipt })
    expect(record?.outcome).toBe('unknown')
    expect(chatFailureRecoveryText(record)).toContain('不要重复提交')
  })

  it('reconciliation overrides a stale pre-execution hint', () => {
    const record = readChatExecution({
      execution_state: 'unknown',
      requires_reconciliation: true,
      execution: { committed: false, outcome: 'not_executed', effect: 'none' },
    })
    expect(record).toMatchObject({ outcome: 'unknown', effect: 'unknown' })
    expect(chatFailureRecoveryText(record)).toContain('不要重复提交')
  })
})

describe('database diagnostic projection', () => {
  it('removes the complete exception including SQL and parameter values', () => {
    const raw = '处理失败：(psycopg2.errors.UndefinedColumn) column private_table.secret does not exist\n[SQL: SELECT private_table.secret FROM private_table]\n[parameters: {"user_id_1": 1}]'
    expect(safeChatFailureBody(raw)).toBe('CHAT_DATABASE_ERROR：数据库服务异常，请联系管理员核对。')
    expect(safeChatFailureBody('SELECT total FROM orders')).toBe('SELECT total FROM orders')
  })
})

it('distinguishes a failed business read from an uncertain write', () => {
  const execution = { intent: 'business_read', committed: false, effect: 'none', outcome: 'not_executed' }
  expect(chatFailureRecoveryText(readChatExecution({ execution }))).toContain('只读查询')
  expect(chatFailureRecoveryText(readChatExecution({ execution, reconciliation_required: true }))).toContain('不要重复提交')
})

describe('conflicting write evidence', () => {
  it.each([
    { execution: { effect: 'partial' } },
    { data: { execution: { outcome: 'partial' } } },
    { data: { data: { execution: { committed: true, effect: 'created' } } } },
    { execution_outcome: 'partial' },
    { execution: { effect: 'committed', committed: false } },
  ])('never turns mixed evidence into a no-write hint %#', payload => {
    const record = readChatExecution({ execution_started: false, ...payload })
    expect(record?.outcome).toBe('unknown')
    expect(chatFailureRecoveryText(record)).toContain('不要重复提交')
  })

  it.each([
    { outcome: 'not_executed', committed: true, effect: 'committed' },
    { outcome: 'none', committed: false, effect: 'partial' },
    { committed: false, effect: 'created' },
  ])('keeps contradictory stored receipts unconfirmed %#', execution => {
    expect(chatFailureRecoveryText(execution)).toContain('结果未知')
    expect(readChatExecution({ execution })?.outcome).toBe('unknown')
  })
})

it('keeps a confirmed partial write distinct from a no-write receipt and an unknown result', () => {
  const record = readChatExecution({ execution_outcome: 'partial', execution: { committed: true, effect: 'committed' } })
  expect(chatFailureRecoveryText(record)).toContain('部分步骤已写入')
  expect(readChatExecution({ execution_outcome: 'partial', execution: { committed: true, outcome: 'none' } })?.outcome).toBe('unknown')
})

describe('mixed receipt envelopes', () => {
  const preview = { committed: false, effect: 'preview', confirmable: true }
  const written = { committed: true, effect: 'committed' }

  it.each([
    { execution: preview, data: { execution: written } },
    { execution: written, data: { data: { execution: preview } } },
    { execution: preview, data: { execution: { effect: 'partial' } } },
    { execution: written, data: { execution_outcome: 'not_executed' } },
    { execution_started: true, execution: written, data: { execution_started: false } },
    { execution: preview, data: { execution: { outcome: 'partial', committed: false } } },
  ])('checks conflicting receipts across response layers %j', payload => {
    expect(readChatExecution(payload)).toMatchObject({ effect: 'unknown', outcome: 'unknown' })
  })

  it('keeps a matching repeated preview confirmable', () => {
    expect(readChatExecution({ execution: preview, data: { execution: { ...preview } } })).toMatchObject(preview)
  })
})

describe('conflicting preview identity and confirmation evidence (#2975)', () => {
  const preview = {
    committed: false, effect: 'preview', confirmable: true, idempotency_key: 'turn-a',
    tenant_id: 'demo', intent: 'bulk_destructive', customer_count: 2, product_count: 3,
  }

  it.each([
    { confirmable: false },
    { idempotencyKey: 'turn-b' },
    { tenantId: 'other' },
    { intent: 'business_read' },
    { customerCount: 0 },
    { product_count: 4 },
    { effect: 'none' },
  ])('requires reconciliation for contradictory inner evidence %j', other => {
    const record = readChatExecution({ execution: preview, data: { execution: other } })
    expect(record).toMatchObject({ effect: 'unknown', outcome: 'unknown' })
    expect(chatFailureRecoveryText(record)).toContain('不要重复提交')
  })

  it.each([
    { execution: preview, data: { data: { execution: { tenant_id: 'other' } } } },
    { execution: { committed: false, effect: 'preview', confirmable: true },
      data: { execution: { tenant_id: 'a' }, data: { execution: { tenantId: 'b' } } } },
    { execution: { ...preview, tenantId: 'other' }, data: { execution: { effect: 'preview' } } },
  ])('does not ignore deeper or alias conflicts %j', payload => {
    expect(readChatExecution(payload)).toMatchObject({ effect: 'unknown', outcome: 'unknown' })
  })

  it.each([
    { execution: { ...preview, idempotencyKey: 'turn-b' } },
    { execution: { ...preview, tenantId: 'other' } },
    { execution: { ...preview, customerCount: 0 } },
    { execution: { ...preview, productCount: 4 } },
    { data: { execution: { ...preview, tenantId: 'other' } } },
    { data: { data: { execution: { ...preview, productCount: 4 } } } },
  ])('checks contradictory aliases even in a sole execution record %j', payload => {
    const record = readChatExecution(payload)
    expect(record).toMatchObject({ effect: 'unknown', outcome: 'unknown' })
    expect(chatFailureRecoveryText(record)).toContain('不要重复提交')
  })

  it.each([
    { execution: preview, data: { execution: { outcome: 'succeeded' } } },
    { execution: preview, data: { data: { execution: { outcome: 'succeeded' } } } },
    { execution: preview, data: { execution: { outcome: 'failed' } } },
    { execution: preview, data: { execution: { outcome: [] } } },
  ])('does not retain a preview over an incompatible nested outcome %j', payload => {
    const record = readChatExecution(payload)
    expect(record).toMatchObject({ effect: 'unknown', outcome: 'unknown' })
    expect(chatFailureRecoveryText(record)).toContain('不要重复提交')
  })

  it.each([
    { confirmable: 'false' }, { confirmable: 0 }, { confirmable: [] },
    { committed: 'true' }, { committed: 1 }, { committed: {} },
    { effect: 0 }, { effect: [] }, { effect: {} },
  ])('rejects malformed explicit inner preview fields %j', other => {
    for (const data of [{ execution: other }, { data: { execution: other } }]) {
      const record = readChatExecution({ execution: preview, data })
      expect(record).toMatchObject({ effect: 'unknown', outcome: 'unknown' })
      expect(chatFailureRecoveryText(record)).toContain('不要重复提交')
    }
  })

  it.each([
    { execution: preview, data: { execution: { confirmable: null, committed: null, effect: null } } },
    { execution: preview, data: { execution: { outcome: null } } },
    { execution: preview, data: { execution: { outcome: '' } } },
    { execution: preview, data: { execution: { outcome: 'none' } } },
    { execution: preview, data: { execution: { outcome: 'not_executed' } } },
    { execution: preview },
    { execution: { ...preview, idempotencyKey: 'turn-a', tenantId: 'demo', customerCount: 2, productCount: 3 } },
    { execution: { ...preview, customerCount: null, tenantId: null } },
    { execution: { ...preview, customer_count: 0, customerCount: 0 } },
    { execution: preview, data: { execution: { ...preview } } },
    { execution: preview, data: { execution: {
      idempotencyKey: 'turn-a', tenantId: 'demo', customerCount: 2, productCount: 3, intent: 'bulk_destructive',
    } } },
    { execution: preview, data: { execution: { effect: 'preview', tenantId: null, customerCount: null } } },
    { execution: preview, data: { execution: { effect: 'preview' }, data: { execution: { tenantId: 'demo' } } } },
    { execution: { ...preview, customer_count: 0 }, data: { execution: { customerCount: 0 } } },
  ])('keeps compatible or missing evidence confirmable %j', payload => {
    expect(readChatExecution(payload)).toMatchObject({ effect: 'preview', confirmable: true })
  })
})
