import { effectScope, ref } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'
import { useDutyRosterState } from '../../../admin-console/src/components/workflow/dutyRoster/useDutyRosterState'
import { useDutyRun } from '../../../admin-console/src/components/workflow/dutyRoster/useDutyRun'
import { productReadAccountEpoch } from '@/utils/productReadAccountScope'

const { get, post } = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }))
vi.mock('@/api/core', () => ({ default: { get, post } }))
const pending = { id: 12, status: 'running', target_employee_id: 'A', nodes: [] }
const done = { ...pending, status: 'completed' }
let scope: ReturnType<typeof effectScope>
function setup() {
  const state = useDutyRosterState({ query: {} } as never)
  state.runTargetId.value = 'A'
  state.selectedEmp.value = { id: 'A' } as never
  state.taskBrief.value = state.runTaskBrief.value = '检查订单'
  const data = { loadPhase2: vi.fn(), loadCapabilities: vi.fn() }
  const run = useDutyRun(state, data as never, { fetchExecMetrics: vi.fn() } as never,
    { selectedCapability: ref(null) } as never)
  return { state, run, data }
}

describe('desktop employee task receipts', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    scope = effectScope()
    vi.useFakeTimers()
    vi.resetAllMocks()
    post.mockResolvedValue(pending)
    get.mockResolvedValue(done)
  })
  afterEach(() => { scope.stop(); vi.useRealTimers() })

  it.each(['startGraphRun', 'dispatchTask'] as const)('bounds %s without replay', async action => {
    const { state, run } = scope.run(setup)!
    post.mockReturnValue(new Promise(() => {}))
    void run[action]()
    void run[action]()
    await vi.advanceTimersByTimeAsync(900_001)
    expect(state.runBusy.value || state.taskRunning.value).toBe(false)
    expect(state.runError.value || state.taskError.value).toContain('勿重复提交')
    expect(post).toHaveBeenCalledOnce()
    expect(post.mock.calls[0][2]).toMatchObject({ retry: false, authRetried: true })
  })

  it.each([{ id: 13 }, { target_employee_id: 'B' }, { status: 'unknown' }, { nodes: null }])('rejects mismatched progress %j', async wrong => {
    const { state, run } = scope.run(setup)!
    get.mockResolvedValueOnce({ ...done, ...wrong })
    await run.startGraphRun()
    await vi.advanceTimersByTimeAsync(0)
    expect(state.latestRun.value).toEqual(pending)
    expect(state.runError.value).toContain('#12')
    await run.pollRunDetail(12)
    expect(state.latestRun.value).toEqual(done)
    expect(post).toHaveBeenCalledOnce()
  })

  it('stops a stalled progress read and only refreshes the original id', async () => {
    const { state, run } = scope.run(setup)!
    get.mockReturnValueOnce(new Promise(() => {}))
    await run.startGraphRun()
    await vi.advanceTimersByTimeAsync(12001)
    expect(state.runError.value).toContain('超时')
    expect(get.mock.calls[0][2].signal.aborted).toBe(true)
    await run.pollRunDetail(13)
    expect(get).toHaveBeenCalledOnce()
    await run.pollRunDetail(12)
    expect(state.latestRun.value).toEqual(done)
    expect(post).toHaveBeenCalledOnce()
  })

  it('ends polling even with healthy reads of a perpetual pending state', async () => {
    const { state, run } = scope.run(setup)!
    get.mockResolvedValue(pending)
    await run.startGraphRun()
    await vi.advanceTimersByTimeAsync(900_001)
    expect(state.runError.value).toContain('超时')
    expect(vi.getTimerCount()).toBe(0)
  })

  it.each([409, 410])('preserves the original management dispatch instruction for %i', async status => {
    const { state, run } = scope.run(setup)!
    const detail = { code: 'management_dispatch_required', message: '请通过管理端小X向 A 派工' }
    post.mockRejectedValue({ status, data: { data: { detail } } })
    await run.dispatchTask()
    expect(state.taskError.value).toBe(detail.message)
    expect(post).toHaveBeenCalledOnce()
  })

  it.each([{ ok: false }, { status: 'failed' }, { employee_id: 'B' }])('does not show a misleading summary for %j', async failure => {
    const { state, run } = scope.run(setup)!
    post.mockResolvedValue({ ...failure, summary: '已完成' })
    await run.dispatchTask()
    expect(state.taskResult.value).toBeNull()
    expect(state.taskError.value).toContain('勿重复提交')
  })

  it.each(['stop', 'account', 'dispose'])('discards late responses after %s', async event => {
    const { state, run, data } = scope.run(setup)!
    const request = run.startGraphRun()
    if (event === 'stop') run.stopRunPolling()
    if (event === 'account') productReadAccountEpoch.value++
    if (event === 'dispose') scope.stop()
    await request
    await vi.advanceTimersByTimeAsync(3000)
    expect(state.latestRun.value).toBeNull()
    expect(get).not.toHaveBeenCalled()
    expect(data.loadPhase2).not.toHaveBeenCalled()
  })
})
