/** AI 群聊消息气泡 UI：按 kind/status 区分讨论、分工、派工、汇报与验收（含误验收待复核）。 */

export type AiGroupMessageKindUi = {
  badge: string
  bubbleClass: string
  needsReview: boolean
}

const progressLabels = new Map([
  ['waiting_auth', '等待授权'], ['waiting_input', '等待补充信息'], ['waiting_approval', '等待审批'],
  ['paused', '已暂停'], ['cancelled', '已取消'], ['failed', '失败'], ['blocked', '受阻'],
  ['unknown', '待核对'], ['needs_review', '待复核'], ['retrying', '等待重试'],
  ['running', '执行中'], ['in_progress', '执行中'], ['queued', '排队中'],
])

function confirmedAcceptance(state: string, body: string, payload?: Record<string, unknown>): boolean {
  if (body.includes('需要复核')) return false
  // Older clients emitted only an explicit ok and a human-readable count.
  if (state === 'ok' && !payload) {
    const count = body.match(/可以验收[（(\s]*([1-9]\d*)\s*\/\s*([1-9]\d*)/)
    return !!count && count[1] === count[2]
  }
  if (state !== 'completed' || payload?.status !== 'completed') return false
  const { total, completed, task_ids: ids } = payload
  return typeof total === 'number' && Number.isSafeInteger(total) && total > 0 && total === completed
    && Array.isArray(ids) && ids.length === total && ids.every(id => typeof id === 'string' && id.trim())
    && new Set(ids.map(id => id.trim())).size === total
}

export function resolveAiGroupMessageUi(kind?: string, status?: string, body?: string,
  payload?: Record<string, unknown>): AiGroupMessageKindUi {
  const k = String(kind || 'chat')
    .trim()
    .toLowerCase()
  const bodyText = String(body || '')

  if (k === 'discussion' || k === 'super_discussion') {
    return { badge: '讨论', bubbleClass: 'is-discussion', needsReview: false }
  }
  if (k === 'routing_decision') {
    return { badge: '分工', bubbleClass: 'is-routing', needsReview: false }
  }
  if (k === 'work_order') {
    return { badge: '派单', bubbleClass: 'is-work', needsReview: false }
  }
  const state = typeof status === 'string' ? status.trim().toLowerCase() : ''
  if (['work_report', 'relay_work_report', 'work_progress', 'work_progress_summary'].includes(k)) {
    const badge = progressLabels.get(state) ?? (k.startsWith('work_progress') ? '进度' : '汇报')
    return { badge, bubbleClass: 'is-work', needsReview: state === 'needs_review' || state === 'unknown' }
  }
  if (k === 'work_acceptance') {
    const needsReview = !confirmedAcceptance(state, bodyText, payload)
    return {
      badge: needsReview ? '待复核' : '可验收',
      bubbleClass: needsReview ? 'is-acceptance-review' : 'is-acceptance',
      needsReview,
    }
  }
  return { badge: '', bubbleClass: '', needsReview: false }
}

export function groupSendingLabel(dispatchMode: boolean): string {
  return dispatchMode ? '员工正在执行并汇报…' : 'AI 成员正在讨论并回复…'
}
