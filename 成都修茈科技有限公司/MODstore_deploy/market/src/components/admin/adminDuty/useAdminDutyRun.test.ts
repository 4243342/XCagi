import { mount } from '@vue/test-utils'
import AdminDutyRunPanel from './AdminDutyRunPanel.vue'
import { effectScope, ref } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'
import { useAuthStore } from '../../../stores/auth'
import { useAdminDutyRun } from './useAdminDutyRun'
import { useAdminDutyState } from './useAdminDutyState'

const calls = vi.hoisted(() => ({
  adminDutyGraphRunDetail: vi.fn(), adminDutyGraphRunStart: vi.fn(), executeEmployeeTask: vi.fn(),
}))
vi.mock('../../../api', () => ({ api: calls }))

const run = (id: number, status = 'completed', target = 'A') => ({
  id, status, target_employee_id: target, nodes: [{ employee_id: target, status: 'success' }],
})
function delayed() {
  let finish!: (value: unknown) => void
  const pending = new Promise(resolve => { finish = resolve })
  return { pending, finish }
}
function setup() {
  const state = useAdminDutyState()
  state.runTargetId.value = 'A'
  state.runTaskBrief.value = 'test'
  state.taskBrief.value = 'test'
  state.selectedEmp.value = { id: 'A' } as never
  const refresh = vi.fn()
  const scope = effectScope()
  const actions = scope.run(() => useAdminDutyRun(state,
    { loadPhase2: refresh, loadCapabilities: refresh } as never, { selectedCapability: ref(null) } as never,
    { fetchExecMetrics: refresh } as never))!
  return { ...actions, ...state, refresh, scope }
}

describe('employee run ownership and waiting', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.useFakeTimers()
    vi.resetAllMocks()
  })
  afterEach(() => { vi.clearAllTimers(); vi.useRealTimers() })

  it.each(['start', 'dispatch'])('releases a stalled %s without a second submission', async kind => {
    const vm = setup()
    const stalled = delayed()
    const submit = kind === 'start' ? calls.adminDutyGraphRunStart : calls.executeEmployeeTask
    submit.mockReturnValue(stalled.pending)
    const result = kind === 'start' ? vm.startGraphRun() : vm.dispatchTask()
    await vi.advanceTimersByTimeAsync(900_000)
    expect(vm.runBusy.value || vm.taskRunning.value).toBe(false)
    expect(vm.runError.value || vm.taskError.value).toContain('勿重复')
    stalled.finish(kind === 'start' ? run(1) : { summary: 'late' })
    await result
    expect(vm.taskResult.value).toBeNull()
    expect(vm.latestRun.value).toBeNull()
    expect(submit).toHaveBeenCalledOnce()
  })

  it('does not overwrite a newer run with an older pending read', async () => {
    const vm = setup()
    const old = delayed()
    calls.adminDutyGraphRunDetail.mockReturnValue(old.pending)
    calls.adminDutyGraphRunStart.mockResolvedValue(run(2))
    const pending = vm.pollRunDetail(1)
    await vm.startGraphRun()
    old.finish(run(1, 'running'))
    await pending
    await vi.advanceTimersByTimeAsync(3000)
    expect(vm.latestRun.value?.id).toBe(2)
    expect(calls.adminDutyGraphRunDetail).toHaveBeenCalledOnce()
  })

  it.each([run(2), run(1, 'completed', 'B'), run(1, 'unknown')])('keeps original run on incompatible detail %j', async bad => {
    const vm = setup()
    vm.latestRun.value = run(1, 'running') as never
    calls.adminDutyGraphRunDetail.mockResolvedValue(bad)
    await vm.pollRunDetail(1)
    expect(vm.latestRun.value).toMatchObject(run(1, 'running'))
    expect(vm.runError.value).toContain('核对')
  })

  it('allows reading the same run after a stalled detail without reissuing the command', async () => {
    const vm = setup()
    const old = delayed()
    calls.adminDutyGraphRunStart.mockResolvedValue(run(1, 'running'))
    calls.adminDutyGraphRunDetail.mockReturnValueOnce(old.pending).mockResolvedValueOnce(run(1))
    await vm.startGraphRun()
    await vi.advanceTimersByTimeAsync(12_000)
    expect(vm.runError.value).toContain('超时')
    await vm.pollRunDetail(1)
    old.finish(run(1, 'failed'))
    await vi.advanceTimersByTimeAsync(0)
    expect(vm.latestRun.value?.status).toBe('completed')
    expect(vm.runError.value).toBe('')
    expect(calls.adminDutyGraphRunStart).toHaveBeenCalledOnce()
  })

  it('offers only a read of the original run from the recovery button', async () => {
    const check = vi.fn()
    const start = vi.fn()
    const wrapper = mount(AdminDutyRunPanel, { props: {
      showRunPanel: true, runTargetId: 'B', runTaskBrief: 'other', runMaxConcurrency: 2, runInputJson: '',
      runIncludeDependencies: false, runAllowHighRisk: false, runBusy: false, employees: [],
      runError: '读取超时', latestRun: run(7, 'running') as never, pollRunDetail: check, startGraphRun: start,
    } })
    await wrapper.findAll('button').find(btn => btn.text().includes('核对原任务 #7'))!.trigger('click')
    expect(check).toHaveBeenCalledWith(7)
    expect(start).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('stops observing a continuously running job after the foreground budget', async () => {
    const vm = setup()
    calls.adminDutyGraphRunDetail.mockResolvedValue(run(1, 'running'))
    await vm.pollRunDetail(1)
    await vi.advanceTimersByTimeAsync(900_000)
    expect(vm.runError.value).toContain('超时')
    const count = calls.adminDutyGraphRunDetail.mock.calls.length
    await vi.advanceTimersByTimeAsync(5000)
    expect(calls.adminDutyGraphRunDetail).toHaveBeenCalledTimes(count)
    expect(calls.adminDutyGraphRunStart).not.toHaveBeenCalled()
  })

  it('releases a pending start on account switch and discards the old receipt', async () => {
    const vm = setup()
    const old = delayed()
    calls.adminDutyGraphRunStart.mockReturnValueOnce(old.pending)
    const pending = vm.startGraphRun()
    useAuthStore().user = { id: 21 } as never
    await pending
    expect(vm.runBusy.value).toBe(false)
    old.finish(run(1))
    await vi.advanceTimersByTimeAsync(2000)
    expect(vm.latestRun.value).toBeNull()
    expect(vm.refresh).not.toHaveBeenCalled()
  })

  it.each(['employee', 'account', 'unmount'])('ignores a late direct result after %s changes', async kind => {
    const vm = setup()
    const old = delayed()
    calls.executeEmployeeTask.mockReturnValue(old.pending)
    const pending = vm.dispatchTask()
    if (kind === 'employee') vm.selectedEmp.value = { id: 'B' } as never
    if (kind === 'account') useAuthStore().user = { id: 12 } as never
    if (kind === 'unmount') vm.scope.stop()
    old.finish({ summary: 'A result' })
    await pending
    await vi.advanceTimersByTimeAsync(2000)
    expect(vm.taskResult.value).toBeNull()
    expect(vm.refresh).not.toHaveBeenCalled()
  })
})
