import { flushPromises, mount } from '@vue/test-utils'
import { expect, it, vi } from 'vitest'
import { ALL_PLANNED_YUANGON_PKG_IDS } from '@/domain/yuangonDutyRoster'
import { invalidateEnterpriseSessionCache } from '@/utils/authSessionCache'
import { setRuntimeTenantStorageScopeInput } from '@/utils/tenantStorageScopeRuntime'
import EmployeeAutonomyView from '../../../admin-console/src/views/EmployeeAutonomyView.vue'
import { xcmaxEmployeeAutonomyApi } from '../../../admin-console/src/api/xcmaxEmployeeAutonomy'

vi.mock('vue-router', () => ({ useRoute: () => ({ query: {} }) }))
vi.mock('@/utils/appDialog', () => ({ appAlert: vi.fn(), appPrompt: vi.fn() }))
vi.mock('../../../admin-console/src/api/xcmaxEmployeeAutonomy', () => ({ xcmaxEmployeeAutonomyApi: {
  localExecutionCoverage: vi.fn(),
  runtime: async () => ({ ok: false, status: 'degraded', jobs: [], summary: {}, employee_duty_details: {
    never_run_employee_ids: ['test-qa-runner'], approval_required_employee_ids: [],
  } }),
  executionCoverage: async () => ({ planned_count: 2, proven_count: 1, unproven_employee_ids: ['unknown-employee'] }),
  approveSuggestion: vi.fn(), answerQuestion: vi.fn(), batchReview: vi.fn(),
  listSuggestions: async () => ({ items: [{ id: 3, source_employee_id: 'evolution-engine',
    target_employee_ids: ['test-qa-runner', 'site-content-editor'], summary: '核对失败的页面检查', status: 'pending' }] }),
  listQuestions: async () => ({ items: ['test-qa-runner', 'future-employee', undefined]
    .map((employee_id, id) => ({ id, employee_id, question: '核对岗位' })) }),
  scorecard: async () => ({ items: [
    { employee_id: 'site-content-editor' }, { employee_id: 'future-employee', name: '不能遮盖未知ID' },
    { name: '外部审核员' }, {},
  ] }),
} }))

it('finishes the overview before opening a stalled scorecard and ignores its late response after retry', async () => {
  vi.useFakeTimers()
  let late!: (data: Record<string, unknown>) => void
  const score = vi.spyOn(xcmaxEmployeeAutonomyApi, 'scorecard')
    .mockImplementationOnce(() => new Promise(resolve => { late = resolve }))
  const wrapper = mount(EmployeeAutonomyView)
  try {
    await vi.advanceTimersByTimeAsync(0)
    expect(score).not.toHaveBeenCalled()
    expect(wrapper.findAll('.metric-card strong')[0].text()).toBe('降级')
    expect(wrapper.findAll('.metric-card strong')[2].text()).toBe('1 / 2')
    expect(wrapper.get('.page-header button').text()).toBe('刷新')
    await wrapper.findAll('.tabs button')[3].trigger('click')
    const signal = score.mock.calls[0][1]!
    expect(wrapper.text()).toContain('正在读取成绩单')
    await vi.advanceTimersByTimeAsync(12_000)
    expect(signal.aborted).toBe(true)
    expect(wrapper.get('[role="alert"]').text()).toContain('成绩单：读取超时')
    expect(wrapper.text()).not.toContain('暂无成绩单数据')
    await wrapper.get('.page-header button').trigger('click')
    await vi.advanceTimersByTimeAsync(0)
    late({ items: [{ name: '过期成绩单' }] })
    await vi.advanceTimersByTimeAsync(0)
    expect(wrapper.text()).not.toContain('过期成绩单')
    expect(wrapper.text()).toContain('外部审核员')
    expect(wrapper.find('[role="alert"]').exists()).toBe(false)
  } finally {
    wrapper.unmount()
    score.mockRestore()
    vi.useRealTimers()
  }
})

it('loads only the visible tab, cancels pending overview reads and rejects stale results', async () => {
  let late!: (data: Record<string, unknown>) => void
  const coverage = vi.spyOn(xcmaxEmployeeAutonomyApi, 'executionCoverage')
    .mockImplementationOnce(() => new Promise(resolve => { late = resolve }))
  const suggestions = vi.spyOn(xcmaxEmployeeAutonomyApi, 'listSuggestions')
  const questions = vi.spyOn(xcmaxEmployeeAutonomyApi, 'listQuestions')
  const wrapper = mount(EmployeeAutonomyView)
  try {
    await flushPromises()
    expect(suggestions).not.toHaveBeenCalled()
    expect(questions).not.toHaveBeenCalled()
    expect(wrapper.findAll('.metric-card strong')[0].text()).toBe('降级')
    expect(wrapper.findAll('.metric-card strong')[2].text()).toBe('读取中…')
    await wrapper.findAll('.tabs button')[1].trigger('click')
    await flushPromises()
    expect(coverage.mock.calls[0][1]!.aborted).toBe(true)
    expect(suggestions).toHaveBeenCalledTimes(1)
    expect(questions).not.toHaveBeenCalled()
    expect(wrapper.get('.page-header button').text()).toBe('刷新')
    await wrapper.findAll('.tabs button')[0].trigger('click')
    late({ planned_count: 41, unproven_employee_ids: [] })
    await flushPromises()
    expect(wrapper.findAll('.metric-card strong')[2].text()).toBe('1 / 2')
  } finally {
    wrapper.unmount()
    coverage.mockRestore()
    suggestions.mockRestore()
    questions.mockRestore()
  }
})

it('explains invalid metric responses without reporting a healthy empty dashboard', async () => {
  const runtime = vi.spyOn(xcmaxEmployeeAutonomyApi, 'runtime').mockResolvedValueOnce({ detail: 'invalid' })
  const coverage = vi.spyOn(xcmaxEmployeeAutonomyApi, 'executionCoverage').mockResolvedValueOnce({ data: {} })
  const wrapper = mount(EmployeeAutonomyView)
  try {
    await flushPromises()
    expect(wrapper.get('[role="alert"]').text()).toContain('未取得调度运行明细')
    expect(wrapper.get('[role="alert"]').text()).toContain('未取得员工履职统计')
    expect(wrapper.findAll('.metric-card strong').every(card => card.text() === '待核实')).toBe(true)
    expect(wrapper.get('.page-header button').text()).toBe('刷新')
  } finally {
    wrapper.unmount()
    runtime.mockRestore()
    coverage.mockRestore()
  }
})

it('releases pending reads when navigating away from employee autonomy', async () => {
  const runtime = vi.spyOn(xcmaxEmployeeAutonomyApi, 'runtime').mockImplementationOnce(() => new Promise(() => {}))
  const wrapper = mount(EmployeeAutonomyView)
  const signal = runtime.mock.calls[0][0]!
  expect(signal.aborted).toBe(false)
  wrapper.unmount()
  expect(signal.aborted).toBe(true)
  runtime.mockRestore()
})

it('uses the real suggestion source/target contract and keeps unknown employee identities', async () => {
  const wrapper = mount(EmployeeAutonomyView)
  await flushPromises()
  expect(wrapper.find('.employee-tags').text()).toContain('测试质量运行员')
  expect(wrapper.text()).toContain('unknown-employee')
  await wrapper.findAll('.tabs button')[1].trigger('click')
  await flushPromises()
  const row = wrapper.get('.data-table tbody tr')
  expect(row.text()).toContain('自进化服务')
  expect(row.text()).toContain('测试质量运行员')
  expect(row.text()).toContain('静态站内容编辑员')
  expect(row.text()).toContain('核对失败的页面检查')
  expect(row.text()).toContain('待审批')
  expect(row.text()).not.toContain('—')
  wrapper.unmount()
})

it('labels nonempty questions and scorecards while preserving unknown IDs, supplied names and missing identities', async () => {
  const wrapper = mount(EmployeeAutonomyView)
  try {
    await flushPromises()
    await wrapper.findAll('.tabs button')[2].trigger('click')
    await flushPromises()
    const identities = wrapper.findAll('.qa-meta').map(row => row.text().split(' ·')[0])
    expect(identities).toEqual(['测试质量运行员', 'future-employee', '—'])
    await wrapper.findAll('.tabs button')[3].trigger('click')
    await flushPromises()
    expect(wrapper.findAll('.data-table:not(.suggestion-table) tbody tr').map(row => row.find('td').text()))
      .toEqual(['静态站内容编辑员', 'future-employee', '外部审核员', '—'])
  } finally {
    wrapper.unmount()
  }
})

it('replaces an unavailable refresh with unknown state rather than old healthy claims', async () => {
  const wrapper = mount(EmployeeAutonomyView)
  await flushPromises()
  const runtime = vi.spyOn(xcmaxEmployeeAutonomyApi, 'runtime').mockRejectedValue(new Error('runtime unavailable'))
  const coverage = vi.spyOn(xcmaxEmployeeAutonomyApi, 'executionCoverage').mockRejectedValue(new Error('coverage unavailable'))
  await wrapper.get('.page-header button').trigger('click')
  await flushPromises()
  expect(wrapper.get('[role="alert"]').text()).toContain('runtime unavailable')
  expect(wrapper.findAll('.metric-card strong').map(item => item.text())).toEqual(['待核实', '待核实', '待核实', '待核实'])
  expect(wrapper.text()).not.toContain('没有失败或停摆任务')
  expect(wrapper.text()).not.toContain('全部员工均有有效能力回执')
  wrapper.unmount()
  runtime.mockRestore(); coverage.mockRestore()
})

it('lists current scheduler failures and stalls without relisting historical or policy-held receipts', async () => {
  const runtime = vi.spyOn(xcmaxEmployeeAutonomyApi, 'runtime').mockResolvedValue({
    ok: false, status: 'degraded', summary: { actionable_failing: 1, actionable_stale: 1 },
    jobs: [
      { job_id: 'employee_cron:analyst.report', state: 'failing', diagnostic_scope: 'historical' },
      { job_id: 'employee_cron:retired-worker', state: 'failing', diagnostic_scope: 'retired' },
      { job_id: 'employee_cron:analyst:report', state: 'healthy', diagnostic_scope: 'current' },
      { job_id: 'employee_cron:approver:payout', state: 'stale', diagnostic_scope: 'policy_held' },
      { job_id: 'employee_cron:worker:delivery', state: 'stale', diagnostic_scope: 'current' },
      { job_id: 'customer_value_reconciler', state: 'failing', diagnostic_scope: 'current' },
    ],
  })
  const wrapper = mount(EmployeeAutonomyView)
  try {
    await flushPromises()
    expect(wrapper.findAll('.issue-row').map(row => row.findAll('span')[1].text()))
      .toEqual(['employee_cron:worker:delivery', 'customer_value_reconciler'])
  } finally {
    wrapper.unmount()
    runtime.mockRestore()
  }
})

it('keeps unclassified legacy faults visible and respects the legacy approval list', async () => {
  const runtime = vi.spyOn(xcmaxEmployeeAutonomyApi, 'runtime').mockResolvedValue({
    ok: false, status: 'degraded', summary: { actionable_stale: 0 },
    employee_duty_details: { approval_required_employee_ids: ['approver'] },
    jobs: [
      { job_id: 'employee_cron:approver', state: 'failing' },
      { job_id: 'employee_cron:retired', state: 'stale' },
      { job_id: 'customer_value_reconciler', state: 'failing' },
    ],
  })
  const wrapper = mount(EmployeeAutonomyView)
  try {
    await flushPromises()
    expect(wrapper.findAll('.issue-row').map(row => row.findAll('span')[1].text())).toEqual(['customer_value_reconciler'])
  } finally {
    wrapper.unmount()
    runtime.mockRestore()
  }
})

it('shows degraded runtime and unknown job counts when the scheduler ledger could not be read', async () => {
  const runtime = vi.spyOn(xcmaxEmployeeAutonomyApi, 'runtime').mockResolvedValue({
    ok: false, status: 'degraded', jobs: [],
    summary: { error: 'runtime_status_unavailable', actionable_failing: 0, actionable_stale: 0, actionable_never_run: 0 },
    employee_duty: { registered_cron_count: 0, observed_cron_count: 0, approval_required_count: 0 },
    employee_duty_details: { never_run_employee_ids: [], approval_required_employee_ids: [] },
  })
  const wrapper = mount(EmployeeAutonomyView)
  try {
    await flushPromises()
    const cards = wrapper.findAll('.metric-card')
    expect(cards[0].get('strong').text()).toBe('降级')
    expect(cards[0].text()).toContain('调度账本未读取')
    expect(cards[0].text()).toContain('失败及停摆数量待核实')
    expect(cards[1].get('strong').text()).toBe('待核实')
    expect(cards[1].text()).not.toContain('未运行 0')
    expect(wrapper.text()).toContain('运行明细尚待核实')
    expect(wrapper.text()).toContain('定时岗位回执尚待核实')
    expect(wrapper.text()).toContain('岗位审批状态尚待核实')
    expect(cards[2].get('strong').text()).toBe('1 / 2')
    expect(wrapper.text()).toContain('unknown-employee')
  } finally {
    wrapper.unmount()
    runtime.mockRestore()
  }
})

it('distinguishes registered cron receipts from the entire workforce capability proof', async () => {
  const runtime = vi.spyOn(xcmaxEmployeeAutonomyApi, 'runtime').mockResolvedValue({
    ok: false, status: 'degraded', jobs: [], summary: { actionable_never_run: 0 },
    employee_duty: { registered_cron_count: 4, observed_cron_count: 4 },
    employee_duty_details: { never_run_employee_ids: [] },
  })
  const coverage = vi.spyOn(xcmaxEmployeeAutonomyApi, 'executionCoverage').mockResolvedValue({
    planned_count: 12, proven_count: 8, unproven_employee_ids: ['a', 'b', 'c', 'd'],
  })
  const wrapper = mount(EmployeeAutonomyView)
  try {
    await flushPromises()
    const cards = wrapper.findAll('.metric-card')
    expect(cards[1].text()).toContain('定时岗位回执')
    expect(cards[1].get('strong').text()).toBe('4 / 4')
    expect(cards[1].text()).toContain('仅统计已注册定时岗位')
    expect(cards[2].get('strong').text()).toBe('8 / 12')
    expect(wrapper.text()).toContain('定时调度回执不等于任务成功或全量员工能力证明（全部 12 岗）')
    runtime.mockResolvedValue({
      ok: true, jobs: [], summary: {}, employee_duty: { registered_cron_count: 0, observed_cron_count: 0 },
      employee_duty_details: { never_run_employee_ids: [] },
    })
    await wrapper.get('.page-header button').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('暂无已注册定时岗位')
    expect(wrapper.text()).not.toContain('所有已注册定时岗位均有运行回执')
  } finally {
    wrapper.unmount()
    runtime.mockRestore()
    coverage.mockRestore()
  }
})


it('keeps new retired-role activity visible with its effective diagnostic', async () => {
  const runtime = vi.spyOn(xcmaxEmployeeAutonomyApi, 'runtime').mockResolvedValue({
    ok: false, status: 'degraded', summary: { actionable_failing: 1, actionable_stale: 0 },
    jobs: [{ job_id: 'employee_cron_registered:retired-worker', state: 'failing',
      diagnostic_scope: 'current', last_status: 'retired',
      last_error_code: 'employee_cron_retired:responsibility_migrated',
      diagnostic_error_code: 'employee_cron_retired:unexpected_activity',
      diagnostic_reason: '退役岗位仍有活跃注册或注销后的执行回执' }],
  })
  const wrapper = mount(EmployeeAutonomyView)
  try {
    await flushPromises()
    expect(wrapper.findAll('.issue-row')).toHaveLength(1)
    expect(wrapper.get('.issue-row').text()).toContain('退役岗位仍有活跃注册或注销后的执行回执')
    expect(wrapper.get('.issue-row').text()).not.toContain('responsibility_migrated')
  } finally {
    wrapper.unmount()
    runtime.mockRestore()
  }
})

it('does not turn absent counts or a contradictory summary into healthy zeroes', async () => {
  const runtime = vi.spyOn(xcmaxEmployeeAutonomyApi, 'runtime').mockResolvedValueOnce({ ok: true, jobs: [], summary: {} })
    .mockResolvedValueOnce({ ok: true, jobs: [], summary: { actionable_failing: 2, actionable_stale: 0 } })
  const coverage = vi.spyOn(xcmaxEmployeeAutonomyApi, 'executionCoverage').mockResolvedValue({
    planned_count: 12, unproven_employee_ids: [], workforce_ready: true,
  })
  const wrapper = mount(EmployeeAutonomyView)
  try {
    await flushPromises()
    expect(wrapper.findAll('.metric-card strong').map(card => card.text())).toEqual(['待核实', '待核实', '待核实', '待核实'])
    expect(wrapper.text()).not.toContain('全部员工均有有效能力回执')
    expect(wrapper.text()).not.toContain('没有失败或停摆任务')
    await wrapper.get('.page-header button').trigger('click')
    await flushPromises()
    expect(wrapper.findAll('.metric-card strong')[0].text()).toBe('降级')
    expect(wrapper.text()).toContain('失败 2')
    expect(wrapper.text()).not.toContain('没有失败或停摆任务')
  } finally {
    wrapper.unmount()
    runtime.mockRestore()
    coverage.mockRestore()
  }
})

it('distinguishes verified zero capability from missing production data and preserves valid production alone', async () => {
  const coverage = vi.spyOn(xcmaxEmployeeAutonomyApi, 'executionCoverage').mockResolvedValueOnce({
    planned_count: 2, proven_count: 0, unproven_employee_ids: ['a', 'b'], proof_ratio: 0,
  }).mockResolvedValueOnce({
    planned_count: 2, production_proven_count: 1, production_proof_ratio: 0.5, production_workforce_ready: false,
  })
  const wrapper = mount(EmployeeAutonomyView)
  try {
    await flushPromises()
    const cards = wrapper.findAll('.metric-card')
    expect(cards[2].text()).toContain('0 / 2')
    expect(cards[2].text()).toContain('0.0%')
    expect(cards[3].get('strong').text()).toBe('待核实')
    await wrapper.get('.page-header button').trigger('click')
    await flushPromises()
    expect(cards[2].get('strong').text()).toBe('待核实')
    expect(cards[3].text()).toContain('1 / 2')
    expect(cards[3].text()).toContain('50.0%')
  } finally {
    wrapper.unmount()
    coverage.mockRestore()
  }
})

it.each([null, -1, '12', 13, 2.5, 10])('does not claim complete proof from invalid or inconsistent count %s', async proven_count => {
  const coverage = vi.spyOn(xcmaxEmployeeAutonomyApi, 'executionCoverage').mockResolvedValueOnce({
    planned_count: 12, proven_count, unproven_employee_ids: [], workforce_ready: true,
  })
  const wrapper = mount(EmployeeAutonomyView)
  try {
    await flushPromises()
    expect(wrapper.findAll('.metric-card strong')[2].text()).toBe('待核实')
    expect(wrapper.text()).not.toContain('全部员工均有有效能力回执')
  } finally {
    wrapper.unmount()
    coverage.mockRestore()
  }
})

it('holds an unconfirmed approval until a read-only refresh, including duplicate clicks and late acknowledgments', async () => {
  vi.useFakeTimers()
  let finish!: (value: Record<string, unknown>) => void
  const approve = vi.mocked(xcmaxEmployeeAutonomyApi.approveSuggestion)
  approve.mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
  const wrapper = mount(EmployeeAutonomyView)
  try {
    await wrapper.findAll('.tabs button')[1].trigger('click')
    await vi.advanceTimersByTimeAsync(0)
    const button = wrapper.get('.ops button')
    await button.trigger('click')
    await button.trigger('click')
    expect(approve).toHaveBeenCalledTimes(1)
    await vi.advanceTimersByTimeAsync(30_000)
    expect(wrapper.get('[role=alert]').text()).toContain('未确认')
    expect(button.attributes('disabled')).toBeDefined()
    finish({ ok: true, suggestion_id: 3 })
    await vi.advanceTimersByTimeAsync(0)
    expect(wrapper.get('[role=alert]').text()).toContain('未确认')
    await wrapper.get('.page-header button').trigger('click')
    await vi.advanceTimersByTimeAsync(0)
    expect(wrapper.get('.ops button').attributes('disabled')).toBeUndefined()
    expect(approve).toHaveBeenCalledTimes(1)
  } finally {
    wrapper.unmount()
    vi.useRealTimers()
  }
})

it('does not erase the current answer on a receipt for a different question', async () => {
  vi.mocked(xcmaxEmployeeAutonomyApi.answerQuestion).mockResolvedValueOnce({ ok: true, status: 'answered', question_id: 99 })
  const wrapper = mount(EmployeeAutonomyView)
  try {
    await wrapper.findAll('.tabs button')[2].trigger('click')
    await flushPromises()
    await wrapper.get('.qa-item input').setValue('继续核对原件')
    await wrapper.get('.qa-item button').trigger('click')
    await flushPromises()
    expect(wrapper.get<HTMLInputElement>('.qa-item input').element.value).toBe('继续核对原件')
    expect(wrapper.get('[role=alert]').text()).toContain('未确认')
  } finally { wrapper.unmount() }
})

it('shows a partial batch receipt without resending failed suggestions', async () => {
  const batch = vi.mocked(xcmaxEmployeeAutonomyApi.batchReview)
  batch.mockResolvedValueOnce({ ok: true, total: 1, success: 0, failed: 1, pending_count: 0, action: 'approve' })
  const wrapper = mount(EmployeeAutonomyView)
  try {
    await wrapper.findAll('.tabs button')[1].trigger('click')
    await flushPromises()
    await wrapper.get('input[type=checkbox]').setValue(true)
    await wrapper.get('.page-header .btn-primary').trigger('click')
    await flushPromises()
    expect(wrapper.get('[role=alert]').text()).toContain('失败 1')
    expect(batch).toHaveBeenCalledTimes(1)
  } finally { wrapper.unmount() }
})

it('keeps the current tab when a pending approval finishes after navigation', async () => {
  const approve = vi.mocked(xcmaxEmployeeAutonomyApi.approveSuggestion)
  approve.mockClear()
  let finish!: (receipt: Record<string, unknown>) => void
  approve.mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
  const questions = vi.spyOn(xcmaxEmployeeAutonomyApi, 'listQuestions')
  const wrapper = mount(EmployeeAutonomyView)
  try {
    await wrapper.findAll('.tabs button')[1].trigger('click')
    await flushPromises()
    await wrapper.get('.ops button').trigger('click')
    await wrapper.findAll('.tabs button')[2].trigger('click')
    await flushPromises()
    expect(approve.mock.calls[0][1]?.aborted).toBe(true)
    finish({ ok: true, suggestion_id: 3 })
    await flushPromises()
    expect(questions).toHaveBeenCalledTimes(1)
    expect(wrapper.find('[role=alert]').exists()).toBe(false)
  } finally {
    wrapper.unmount()
    questions.mockRestore()
  }
})

it('clears only the answered question after an exact successful acknowledgement', async () => {
  vi.mocked(xcmaxEmployeeAutonomyApi.answerQuestion).mockResolvedValueOnce({ ok: true, status: 'answered', question_id: '0' })
  const wrapper = mount(EmployeeAutonomyView)
  try {
    await wrapper.findAll('.tabs button')[2].trigger('click')
    await flushPromises()
    const inputs = wrapper.findAll('.qa-item input')
    await inputs[0].setValue('已核对')
    await inputs[1].setValue('保留')
    await wrapper.get('.qa-item button').trigger('click')
    await flushPromises()
    expect(wrapper.findAll<HTMLInputElement>('.qa-item input').map(input => input.element.value)).toEqual(['', '保留', ''])
    expect(wrapper.find('[role=alert]').exists()).toBe(false)
  } finally { wrapper.unmount() }
})

const planned = [...ALL_PLANNED_YUANGON_PKG_IDS]
const localReceipt = {
  success: true, source: 'management_sql', window_hours: 24, partial: false,
  planned_employee_ids: planned, verified_employee_ids: ['test-qa-runner'],
  unverified_employee_ids: planned.filter(id => id !== 'test-qa-runner'),
}

it('reads local receipts on demand and keeps the market and production totals independent', async () => {
  const local = vi.mocked(xcmaxEmployeeAutonomyApi.localExecutionCoverage)
  local.mockReset().mockResolvedValueOnce(localReceipt)
    .mockResolvedValueOnce({ ...localReceipt, partial: true })
    .mockRejectedValueOnce(new Error('private ledger error'))
  const wrapper = mount(EmployeeAutonomyView)
  try {
    await flushPromises()
    expect(local).not.toHaveBeenCalled()
    const panel = wrapper.get('.local-proof')
    const metrics = wrapper.get('.summary-grid').text()
    expect(panel.text()).toContain('当前管理会话 · 过去 24 小时')
    expect(panel.text()).toContain('不计入市场能力证明、生产履职或 L4 认证')
    expect(panel.get('button').text()).toBe('核验本机派工')
    await panel.get('button').trigger('click')
    await flushPromises()
    expect(panel.get('strong').text()).toBe('已核验 1 / 12 岗')
    expect(panel.get('.verified').text()).toContain('测试质量运行员')
    expect(panel.findAll('.policy span')).toHaveLength(11)
    expect(wrapper.get('.summary-grid').text()).toBe(metrics)
    await panel.get('button').trigger('click')
    await flushPromises()
    expect(panel.get('strong').text()).toContain('部分派工记录待核实')
    expect(panel.text()).not.toContain('1 / 12')
    await panel.get('button').trigger('click')
    await flushPromises()
    expect(panel.text()).toContain('岗位状态待核实')
    expect(panel.text()).not.toContain('private ledger error')
    expect(panel.find('.employee-tags').exists()).toBe(false)
    expect(wrapper.get('.summary-grid').text()).toBe(metrics)
  } finally { wrapper.unmount() }
})

it.each([
  { success: false }, { source: 'market' }, { window_hours: '24' }, { partial: undefined },
  { planned_employee_ids: [...planned.slice(1), planned[1]] },
  { planned_employee_ids: ['test-qa-runner'], unverified_employee_ids: [] },
  { verified_employee_ids: ['test-qa-runner', 'test-qa-runner'] },
  { verified_employee_ids: ['site-content-editor'] },
  { verified_employee_ids: ['unknown'] }, { verified_employee_ids: [1] },
  { unverified_employee_ids: undefined }, { unverified_employee_ids: [] },
])('leaves an invalid local receipt unverified %j', async invalid => {
  vi.mocked(xcmaxEmployeeAutonomyApi.localExecutionCoverage).mockReset()
    .mockResolvedValueOnce({ ...localReceipt, ...invalid })
  const wrapper = mount(EmployeeAutonomyView)
  try {
    await wrapper.get('.local-proof button').trigger('click')
    await flushPromises()
    expect(wrapper.get('.local-proof').text()).toContain('岗位状态待核实')
    expect(wrapper.find('.local-proof strong').exists()).toBe(false)
    expect(wrapper.find('.local-proof .employee-tags').exists()).toBe(false)
  } finally { wrapper.unmount() }
})

it.each(['timeout', 'account', 'session', 'refresh', 'tab', 'unmount'])('retires a pending local read after %s', async cause => {
  vi.useFakeTimers()
  let finish!: (value: Record<string, unknown>) => void
  const local = vi.mocked(xcmaxEmployeeAutonomyApi.localExecutionCoverage)
  local.mockReset().mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
    .mockResolvedValueOnce({ ...localReceipt, verified_employee_ids: [], unverified_employee_ids: planned })
  const wrapper = mount(EmployeeAutonomyView)
  try {
    await vi.advanceTimersByTimeAsync(0)
    const button = wrapper.get('.local-proof button')
    await button.trigger('click')
    await button.trigger('click')
    expect(local).toHaveBeenCalledTimes(1)
    const [signal] = local.mock.calls[0]
    if (cause === 'timeout') {
      await vi.advanceTimersByTimeAsync(12_000)
      expect(wrapper.get('.local-proof').text()).toContain('岗位状态待核实')
    } else if (cause === 'account') {
      setRuntimeTenantStorageScopeInput({ localUserId: 2 })
      setRuntimeTenantStorageScopeInput(null)
    } else if (cause === 'session') invalidateEnterpriseSessionCache()
    else if (cause === 'refresh') await wrapper.get('.page-header button').trigger('click')
    else if (cause === 'tab') {
      await wrapper.findAll('.tabs button')[1].trigger('click')
      await wrapper.findAll('.tabs button')[0].trigger('click')
    } else wrapper.unmount()
    expect(signal.aborted).toBe(true)
    await vi.advanceTimersByTimeAsync(0)
    if (cause !== 'unmount') await button.trigger('click')
    finish(localReceipt)
    await vi.advanceTimersByTimeAsync(0)
    if (cause !== 'unmount') {
      expect(wrapper.get('.local-proof strong').text()).toBe('已核验 0 / 12 岗')
      invalidateEnterpriseSessionCache()
      await vi.advanceTimersByTimeAsync(0)
      expect(wrapper.find('.local-proof strong').exists()).toBe(false)
    }
  } finally {
    if (cause !== 'unmount') wrapper.unmount()
    setRuntimeTenantStorageScopeInput(null)
    vi.useRealTimers()
  }
})
