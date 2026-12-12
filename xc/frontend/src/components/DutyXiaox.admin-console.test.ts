import { webcrypto } from 'node:crypto'
import { effectScope, ref } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'
import { useDutyRosterState } from '../../../admin-console/src/components/workflow/dutyRoster/useDutyRosterState'
import { useDutyRun } from '../../../admin-console/src/components/workflow/dutyRoster/useDutyRun'
import { setRuntimeTenantStorageScopeInput } from '@/utils/tenantStorageScopeRuntime'
import { productReadAccountEpoch } from '@/utils/productReadAccountScope'
import { management_professions } from '../../../config/duty_roster.json'

const { get, post } = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }))
vi.mock('@/api/core', () => ({ default: { get, post } }))
vi.mock('@/utils/apiBase', () => ({ getApiBase: () => 'http://host.test' }))
let scope: ReturnType<typeof effectScope>
function setup(id = 'top-architect') {
  const s = useDutyRosterState({ query: {} } as never)
  s.selectedEmp.value = { id } as never
  s.taskBrief.value = '检查项目'
  s.taskInputJson.value = '{"order": 23}'
  const selectedCapability = ref({ risk: { high_risk: false } })
  const run = useDutyRun(s, {} as never, {} as never, { selectedCapability } as never)
  return { s, run, selectedCapability }
}
const receipt = (key: string) => ({ execution_state: 'queued', success: false,
  run_id: 'run-1', task_id: 'task-1', idempotency_key: key, verified: false })

describe('management roster submits to the original host Xiaox dispatcher', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    scope = effectScope()
    localStorage.clear()
    vi.stubGlobal('crypto', webcrypto)
    setRuntimeTenantStorageScopeInput({ accountKind: 'admin', localUserId: 17 })
    vi.resetAllMocks()
    post.mockImplementation(async (_url, body) => receipt(body.idempotency_key))
  })
  afterEach(() => {
    scope.stop()
    setRuntimeTenantStorageScopeInput(null)
    vi.unstubAllGlobals()
    localStorage.clear()
  })
  it('prepares a graph draft without copying execution approval or sending a command', async () => {
    const { s, run } = scope.run(setup)!
    s.employees.value = [{ id: 'test-qa-runner' }] as never
    s.runTargetId.value = 'test-qa-runner'
    s.runTaskBrief.value = '检查交付'
    s.runInputJson.value = '{"order": 72}'
    s.dispatchConfirmHighRisk.value = s.runAllowHighRisk.value = true
    s.viewMode.value = 'client'
    await run.startGraphRun()
    expect(post).not.toHaveBeenCalled()
    expect(s.selectedEmp.value?.id).toBe('test-qa-runner')
    expect(s.taskBrief.value).toBe('检查交付')
    expect(s.taskInputJson.value).toBe(s.runInputJson.value)
    expect(s.dispatchConfirmHighRisk.value).toBe(false)
    expect(s.viewMode.value).toBe('hub')
    expect(s.showDispatch.value).toBe(true)
    await run.dispatchTask()
    expect(post).toHaveBeenCalledOnce()
    expect(post.mock.calls[0][1].input_data).toEqual({ order: 72 })
  })
  it.each(Object.values(management_professions).flat())('routes %s once with a stable key', async id => {
    const { s, run } = scope.run(() => setup(id))!
    await Promise.all([run.dispatchTask(), run.dispatchTask()])
    expect(post).toHaveBeenCalledOnce()
    expect(post).toHaveBeenCalledWith('/api/xcmax/local/employees/' + id + '/execute',
      expect.objectContaining({ task: '检查项目', input_data: { order: 23 }, idempotency_key: expect.any(String) }),
      expect.objectContaining({ retry: false, authRetried: true }))
    expect(s.taskResult.value).toContain('排队')
    expect(run.managementTaskId.value).toBe('task-1')
    expect(s.taskRunning.value).toBe(false)
  })
  it('recovers the same key by GET even after the input changed', async () => {
    const { s, run } = scope.run(setup)!
    post.mockRejectedValueOnce(new Error('lost'))
    get.mockRejectedValueOnce(new Error('offline'))
    await run.dispatchTask()
    const key = post.mock.calls[0][1].idempotency_key
    expect(s.taskError.value).toContain(key)
    s.taskBrief.value = '其他内容'
    get.mockResolvedValue({ ...receipt(key), execution_state: 'completed', success: true, verified: true })
    await run.refreshManagementTask()
    expect(post).toHaveBeenCalledOnce()
    expect(get.mock.calls[1][0]).toContain('/runs?idempotency_key=' + key)
    expect(s.taskResult.value).toContain('已核验')
    expect(run.managementRequestKey.value).toBe('')
  })
  it('keeps an unverified completion pending and clears the display on account change', async () => {
    const { s, run } = scope.run(setup)!
    await run.dispatchTask()
    get.mockResolvedValue({ ...receipt(run.managementRequestKey.value), execution_state: 'completed' })
    await run.refreshManagementTask()
    expect(s.taskError.value).toContain('核对')
    expect(s.taskResult.value).toBeNull()
    productReadAccountEpoch.value++
    expect(run.managementRequestKey.value).toBe('')
    expect(run.managementTaskId.value).toBe('')
  })
  it('keeps local validation errors actionable and permits corrected input', async () => {
    const { s, run } = scope.run(setup)!
    post.mockResolvedValueOnce({ success: false, execution_state: 'not_started',
      error_code: 'invalid_employee_dispatch', message: '技能未登记' })
    await run.dispatchTask()
    expect(s.taskError.value).toContain('技能未登记')
    expect(localStorage.length).toBe(0)
    expect(get).not.toHaveBeenCalled()
  })
  it('honors the existing high-risk confirmation and never falls back to the market', async () => {
    const { s, run, selectedCapability } = scope.run(setup)!
    selectedCapability.value.risk.high_risk = true
    await run.dispatchTask()
    expect(post).not.toHaveBeenCalled()
    s.dispatchConfirmHighRisk.value = true
    post.mockRejectedValue({ status: 403 })
    await run.dispatchTask()
    expect(post).toHaveBeenCalledOnce()
    expect(post.mock.calls[0][0]).toContain('/local/')
    expect(s.taskError.value).toContain('授权')
    expect(run.managementRequestKey.value).toBe('')
    expect(localStorage.length).toBe(0)
  })
  it('does not reserve an unsent operation when the selection changes during hashing', async () => {
    const { s, run } = scope.run(setup)!
    const pending = run.dispatchTask()
    s.selectedEmp.value = { id: 'test-qa-runner' } as never
    await pending
    expect(post).not.toHaveBeenCalled()
    expect(localStorage.length).toBe(0)
    expect(s.taskRunning.value).toBe(false)
  })
  it('preserves the original key for a completion without verification evidence', async () => {
    const { s, run } = scope.run(setup)!
    post.mockImplementationOnce(async (_url, body) => ({ ...receipt(body.idempotency_key),
      success: true, verified: undefined, execution_state: 'completed' }))
    await run.dispatchTask()
    expect(s.taskError.value).toContain('核对')
    expect(localStorage.length).toBe(1)
    const key = run.managementRequestKey.value
    get.mockResolvedValue({ ...receipt(key), execution_state: 'waiting_approval' })
    await run.dispatchTask()
    expect(s.taskResult.value).toContain('等待审批')
    expect(post).toHaveBeenCalledOnce()
  })
})
