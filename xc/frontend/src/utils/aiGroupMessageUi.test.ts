import { describe, expect, it } from 'vitest'
import { groupSendingLabel, resolveAiGroupMessageUi } from './aiGroupMessageUi'

describe('resolveAiGroupMessageUi', () => {
  it('marks discussion kinds', () => {
    expect(resolveAiGroupMessageUi('discussion')).toEqual({
      badge: '讨论',
      bubbleClass: 'is-discussion',
      needsReview: false,
    })
    expect(resolveAiGroupMessageUi('super_discussion').badge).toBe('讨论')
  })

  it('marks routing before owner assignment', () => {
    expect(resolveAiGroupMessageUi('routing_decision').badge).toBe('分工')
  })

  it('marks work order and reports', () => {
    expect(resolveAiGroupMessageUi('work_order').badge).toBe('派单')
    expect(resolveAiGroupMessageUi('work_report').badge).toBe('汇报')
    expect(resolveAiGroupMessageUi('relay_work_report').badge).toBe('汇报')
  })

  it.each([
    ['waiting_auth', '等待授权'], ['waiting_input', '等待补充信息'], ['waiting_approval', '等待审批'],
    ['paused', '已暂停'], ['cancelled', '已取消'], ['failed', '失败'], ['blocked', '受阻'],
    ['unknown', '待核对'], ['needs_review', '待复核'], ['running', '执行中'],
  ])('distinguishes group progress %s', (status, label) => {
    for (const kind of ['work_report', 'relay_work_report', 'work_progress', 'work_progress_summary']) {
      expect(resolveAiGroupMessageUi(kind, status).badge).toBe(label)
    }
  })

  it('flags false acceptance as needs review', () => {
    const byStatus = resolveAiGroupMessageUi('work_acceptance', 'needs_review')
    expect(byStatus.badge).toBe('待复核')
    expect(byStatus.bubbleClass).toBe('is-acceptance-review')

    const byBody = resolveAiGroupMessageUi('work_acceptance', 'ok', '【小C验收】需要复核 0/2')
    expect(byBody.needsReview).toBe(true)
  })

  it('marks clean acceptance', () => {
    expect(resolveAiGroupMessageUi('work_acceptance', 'ok', '可以验收 2/2').badge).toBe('可验收')
  })
})

describe('groupSendingLabel', () => {
  it('differs between chat and dispatch', () => {
    expect(groupSendingLabel(false)).toContain('讨论')
    expect(groupSendingLabel(true)).toContain('执行')
  })
})
