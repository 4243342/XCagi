import { effectScope, ref } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'
import { useDutyRosterState } from '../../../admin-console/src/components/workflow/dutyRoster/useDutyRosterState'
import { useDutyRun } from '../../../admin-console/src/components/workflow/dutyRoster/useDutyRun'
import { useDutyAllHands } from '../../../admin-console/src/components/workflow/dutyRoster/useDutyAllHands'
import { productReadAccountEpoch } from '@/utils/productReadAccountScope'

const { post, confirm } = vi.hoisted(() => ({ post: vi.fn(), confirm: vi.fn() }))
vi.mock('@/api/core', () => ({ default: { post } }))
vi.mock('@/utils/appDialog', () => ({ appConfirm: confirm }))

const reply = { conversation_id: 21, text: '已分析订单' }
let scope: ReturnType<typeof effectScope>
function start() {
  const state = useDutyRosterState({ query: {} } as never)
  state.selectedEmp.value = { id: 'xc-digital-butler', name: '管家' } as never
  state.taskBrief.value = '检查最新订单'
  state.allHandsReport.value = { employees: [{ employee_id: 'emp-A', name: '订单员', report_markdown: '已汇报订单' }] } as never
  const row = state.allHandsReport.value!.employees[0]
  const run = useDutyRun(state, {} as never, {} as never, { selectedCapability: ref(null) } as never)
  const meeting = useDutyAllHands(state, {} as never, { focusEmployee: vi.fn() })
  return { state, run, meeting, row }
}

describe('duty roster to desktop butler', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    scope = effectScope()
    vi.resetAllMocks()
    confirm.mockResolvedValue(true)
    post.mockResolvedValue(reply)
  })
  afterEach(() => scope.stop())

  it('routes the virtual employee to a single confirmed request and shows its real reply', async () => {
    const { state, run } = scope.run(start)!
    const pending = run.dispatchTask()
    expect(state.taskRunning.value).toBe(true)
    expect(state.taskResult.value).toBeNull()
    await run.publishTaskToButler()
    await pending
    expect(post).toHaveBeenCalledOnce()
    expect(state.taskResult.value).toContain('#21')
    expect(state.taskResult.value).toContain(reply.text)
    expect(state.taskRunning.value).toBe(false)
  })

  it.each(['employee', 'account', 'dispose'])('does not publish after %s changes during confirmation', async kind => {
    const { state, run } = scope.run(start)!
    const pending = run.publishTaskToButler()
    if (kind === 'employee') state.selectedEmp.value = { id: 'B' } as never
    if (kind === 'account') productReadAccountEpoch.value++
    if (kind === 'dispose') scope.stop()
    await pending
    expect(post).not.toHaveBeenCalled()
    expect(state.taskRunning.value).toBe(false)
    expect(state.taskResult.value).toBeNull()
  })

  it('keeps the follow-up with the original row and clears it for a new report', async () => {
    const { meeting, state, row } = scope.run(start)!
    const pending = meeting.publishFollowUpToButler(row)
    await meeting.publishFollowUpToButler(row)
    await pending
    expect(post).toHaveBeenCalledOnce()
    expect(post.mock.calls[0][1].messages[0].content).toContain(row.report_markdown)
    expect(meeting.followUpAnswer.value).toMatchObject({ employeeId: 'emp-A', text: expect.stringContaining('#21') })
    state.allHandsReport.value = null
    expect(meeting.followUpAnswer.value).toBeNull()
    await meeting.publishFollowUpToButler(row)
    expect(post).toHaveBeenCalledOnce()
  })
})
