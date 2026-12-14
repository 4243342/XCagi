import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import Panel from '../../../admin-console/src/components/admin/MaintenanceExecutionPanel.vue'
import api from '@/api/core'
import { productReadAccountEpoch } from '@/utils/productReadAccountScope'
import { appConfirm } from '@/utils/appDialog'
vi.mock('@/api/core', () => ({ default: { get: vi.fn(), post: vi.fn() } }))
vi.mock('@/utils/appDialog', () => ({ appConfirm: vi.fn(async () => true) }))
const snapshot = { ok: true, connected: true, environment: '隔离验收', tasks: [{ action: 'restart_service', label: '重启服务' }], executions: [{ id: '1', label: '重启服务', action: 'restart_service', status: 'running', recovery: 'unverified' }], pending: [] }
beforeEach(() => { vi.clearAllMocks(); vi.useFakeTimers(); vi.mocked(api.get).mockResolvedValue(snapshot); vi.mocked(api.post).mockResolvedValue({ ok: true, state: 'cancel_requested' }) })
afterEach(() => vi.useRealTimers())
it('shows real states and cancels through the existing admin API', async () => {
 const wrapper = mount(Panel); await flushPromises()
 expect(wrapper.text()).toContain('隔离验收'); expect(wrapper.text()).toContain('尚未核实')
 await wrapper.findAll('button').find(b => b.text() === '取消任务')!.trigger('click'); await flushPromises()
 expect(api.post).toHaveBeenCalledWith('/api/xcmax/admin/autonomy/maintenance/1/cancel', {}, expect.objectContaining({ retry: false, authRetried: true }))
 expect(wrapper.text()).toContain('最终状态以任务记录为准'); wrapper.unmount()
})
it('clears old task data and disables execution when connection fails', async () => {
 const wrapper = mount(Panel); await flushPromises()
 vi.mocked(api.get).mockRejectedValueOnce(new Error('offline'))
 await wrapper.findAll('button').find(b => b.text() === '刷新状态')!.trigger('click'); await flushPromises()
 expect(wrapper.text()).toContain('offline'); expect(wrapper.text()).not.toContain('编号 1')
 expect(wrapper.findAll('button').some(b => b.text() === '申请重启服务')).toBe(false); wrapper.unmount()
})
it('keeps cancellation available during a running request', async () => {
 const wrapper = mount(Panel); await flushPromises()
 vi.mocked(api.post).mockReturnValueOnce(new Promise(() => {}))
 await wrapper.findAll('button').find(b => b.text() === '申请重启服务')!.trigger('click'); await flushPromises()
 expect(wrapper.findAll('button').find(b => b.text() === '取消任务')!.attributes('disabled')).toBeUndefined(); wrapper.unmount()
})
it('distinguishes an unreadable snapshot from an unconfigured executor and recovers on refresh', async () => {
  const wrapper = mount(Panel)
  await flushPromises()
  const refresh = () => wrapper.findAll('button').find(button => button.text() === '刷新状态')!.trigger('click')
  vi.mocked(api.get).mockResolvedValueOnce({ ...snapshot, connected: 'false' })
  await refresh()
  await flushPromises()
  expect(wrapper.text()).toContain('维护执行服务连接状态尚未核实')
  expect(wrapper.text()).not.toContain('隔离验收')
  expect(wrapper.text()).not.toContain('暂无可用维护任务')
  expect(wrapper.text()).not.toContain('申请重启服务')
  vi.mocked(api.get).mockResolvedValueOnce({ ...snapshot, connected: false, tasks: [], executions: [] })
  await refresh()
  await flushPromises()
  expect(wrapper.text()).toContain('尚未配置维护任务')
  vi.mocked(api.get).mockResolvedValueOnce(snapshot)
  await refresh()
  await flushPromises()
  expect(wrapper.text()).toContain('执行服务已连接')
  expect(wrapper.text()).toContain('编号 1')
  wrapper.unmount()
})

it('ends a stalled snapshot and ignores its late result after a successful refresh', async () => {
  let finish!: (data: unknown) => void
  vi.mocked(api.get).mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
  const wrapper = mount(Panel)
  await vi.advanceTimersByTimeAsync(25_000)
  await flushPromises()
  expect(wrapper.text()).toContain('维护状态读取超时')
  expect(wrapper.find('button').attributes('disabled')).toBeUndefined()
  await wrapper.find('button').trigger('click')
  await flushPromises()
  finish({ ...snapshot, environment: '过期环境' })
  await flushPromises()
  expect(wrapper.text()).toContain('隔离验收')
  expect(wrapper.text()).not.toContain('过期环境')
  wrapper.unmount()
})

it('bounds evidence reads and rejects a different execution after reopening', async () => {
  const wrapper = mount(Panel, { global: { stubs: { ElDrawer: { template: '<div><slot /></div>' } } } })
  await flushPromises()
  const logs = () => wrapper.findAll('button').find(button => button.text() === '执行日志')!.trigger('click')
  vi.mocked(api.get).mockReturnValueOnce(new Promise(() => {}))
  await logs()
  await vi.advanceTimersByTimeAsync(25_000)
  await flushPromises()
  expect(wrapper.text()).toContain('执行日志读取超时')
  vi.mocked(api.get).mockResolvedValueOnce({ ok: true, id: '2', status: 'succeeded', entries: [{ log: '其他执行' }] })
  await logs()
  await flushPromises()
  expect(wrapper.text()).toContain('执行日志返回不完整')
  expect(wrapper.text()).not.toContain('其他执行')
  vi.mocked(api.get).mockResolvedValueOnce({ ok: true, id: '1', status: 'running', entries: [{ log: '原执行' }] })
  await logs()
  await flushPromises()
  expect(wrapper.text()).toContain('原执行')
  wrapper.unmount()
})

it('retires evidence reads and pending confirmations on account changes', async () => {
  const wrapper = mount(Panel, { global: { stubs: { ElDrawer: { template: '<div><slot /></div>' } } } })
  await flushPromises()
  let confirm!: (answer: boolean) => void
  vi.mocked(appConfirm).mockReturnValueOnce(new Promise(resolve => { confirm = resolve }))
  await wrapper.findAll('button').find(button => button.text() === '取消任务')!.trigger('click')
  vi.mocked(api.get).mockReturnValueOnce(new Promise(() => {}))
  await wrapper.findAll('button').find(button => button.text() === '执行日志')!.trigger('click')
  const signal = vi.mocked(api.get).mock.calls.at(-1)?.[2]?.signal
  productReadAccountEpoch.value++
  confirm(true)
  await flushPromises()
  expect(signal?.aborted).toBe(true)
  expect(api.post).not.toHaveBeenCalled()
  expect(wrapper.text()).not.toContain('隔离验收')
  expect(wrapper.text()).not.toContain('编号 1')
  wrapper.unmount()
})

it('does not accept malformed execution rows as a live snapshot', async () => {
  vi.mocked(api.get).mockResolvedValueOnce({ ...snapshot, executions: [null] })
  const wrapper = mount(Panel)
  await flushPromises()
  expect(wrapper.text()).toContain('维护状态返回不完整')
  expect(wrapper.text()).not.toContain('申请重启服务')
  wrapper.unmount()
})

const approval = { action_id: 'maintenance:old', label: '重启服务' }
const withApproval = { ...snapshot, pending: [approval], tasks: [...snapshot.tasks, { action: 'clear_logs', label: '清理过期日志' }] }

it.each(['申请重启服务', '批准并执行', '拒绝', '取消任务'])('bounds %s and keeps its original reference after polling', async label => {
  vi.mocked(api.get).mockResolvedValue(withApproval)
  let finish!: (receipt: unknown) => void
  vi.mocked(api.post).mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
  const wrapper = mount(Panel)
  const button = (name: string) => wrapper.findAll('button').find(b => b.text() === name)!
  try {
    await flushPromises()
    await button(label).trigger('click')
    await flushPromises()
    const [, body, options] = vi.mocked(api.post).mock.calls[0]
    const id = label === '申请重启服务' ? (body as { request_id: string }).request_id :
      label === '取消任务' ? '1' : approval.action_id
    await vi.advanceTimersByTimeAsync(200_000)
    await flushPromises()
    expect(wrapper.text()).toContain('等待超时')
    expect(wrapper.text()).toContain('编号 ' + id)
    expect(options?.signal?.aborted).toBe(true)
    expect(button(label).attributes('disabled')).toBeDefined()
    if (label === '批准并执行') expect(button('拒绝').attributes('disabled')).toBeDefined()
    expect(button('申请清理过期日志').attributes('disabled')).toBeUndefined()
    finish({ ok: true, state: 'cancel_requested' })
    await flushPromises()
    expect(wrapper.text()).not.toContain('已请求取消')
    await button('已核对原记录').trigger('click')
    await flushPromises()
    expect(button(label).attributes('disabled')).toBeUndefined()
    expect(api.post).toHaveBeenCalledTimes(1)
  } finally { wrapper.unmount() }
})

it.each(['申请重启服务', '批准并执行', '拒绝'])('does not accept a different action for %s', async label => {
  vi.mocked(api.get).mockResolvedValue(withApproval)
  vi.mocked(api.post).mockResolvedValueOnce({ ok: true, state: 'pending_approval', action_id: 'other',
    action: { action_id: 'other', state: 'executed' } })
  const wrapper = mount(Panel)
  try {
    await flushPromises()
    await wrapper.findAll('button').find(b => b.text() === label)!.trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('回执未确认')
    expect(wrapper.text()).not.toContain('已提交审批')
    await vi.advanceTimersByTimeAsync(11_000)
    expect(wrapper.text()).toContain('回执未确认')
    expect(api.post).toHaveBeenCalledTimes(1)
  } finally { wrapper.unmount() }
})

it('keeps an uncertain executor failure visible after a failed snapshot and requires an explicit check', async () => {
  const wrapper = mount(Panel)
  try {
    await flushPromises()
    vi.mocked(api.post).mockImplementationOnce(async (_, body) => ({
      ok: true, action_id: 'maintenance:' + (body as { request_id: string }).request_id,
      state: 'execution_failed', result: { ok: false, detail: 'rundeck:unconfirmed_requires_reconciliation; execution=unknown' },
    }))
    vi.mocked(api.get).mockRejectedValueOnce(new Error('offline'))
    await wrapper.findAll('button').find(b => b.text() === '申请重启服务')!.trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('offline')
    expect(wrapper.text()).toContain('请核对原记录')
    const checked = () => wrapper.findAll('button').find(b => b.text() === '已核对原记录')!
    expect(checked().attributes('disabled')).toBeDefined()
    await wrapper.find('button').trigger('click')
    await flushPromises()
    expect(checked().attributes('disabled')).toBeUndefined()
    vi.mocked(appConfirm).mockResolvedValueOnce(false)
    await checked().trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('请核对原记录')
    expect(api.post).toHaveBeenCalledTimes(1)
  } finally { wrapper.unmount() }
})

it('retires a pending write on account change without publishing its response', async () => {
  let finish!: (data: unknown) => void
  vi.mocked(api.post).mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
  const wrapper = mount(Panel)
  try {
    await flushPromises()
    await wrapper.findAll('button').find(b => b.text() === '取消任务')!.trigger('click')
    await flushPromises()
    productReadAccountEpoch.value++
    finish({ ok: true, state: 'cancel_requested' })
    await flushPromises()
    expect(vi.mocked(api.post).mock.calls[0][2]?.signal?.aborted).toBe(true)
    expect(wrapper.text()).not.toContain('已请求取消')
    expect(wrapper.text()).not.toContain('编号 1')
    expect(wrapper.text()).not.toContain('回执未确认')
  } finally { wrapper.unmount() }
})

it('supersedes a pre-approval snapshot and shows only the fresh result', async () => {
  vi.mocked(api.get).mockResolvedValueOnce(withApproval)
  const wrapper = mount(Panel)
  try {
    await flushPromises()
    let finish!: (data: unknown) => void
    vi.mocked(api.get).mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
    await wrapper.find('button').trigger('click')
    vi.mocked(api.post).mockResolvedValueOnce({ ok: true, action: { ...approval, state: 'executed' } })
    await wrapper.findAll('button').find(b => b.text() === '批准并执行')!.trigger('click')
    await flushPromises()
    expect(vi.mocked(api.get).mock.calls[1][2]?.signal?.aborted).toBe(true)
    finish(withApproval)
    await flushPromises()
    expect(wrapper.text()).not.toContain('批准并执行')
    expect(wrapper.text()).toContain('已执行，请查看')
    expect(api.post).toHaveBeenCalledTimes(1)
  } finally { wrapper.unmount() }
})

it('does not cancel a task that finished while the confirmation dialog was open', async () => {
  let finish!: (ok: boolean) => void
  vi.mocked(appConfirm).mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
  const wrapper = mount(Panel)
  try {
    await flushPromises()
    await wrapper.findAll('button').find(b => b.text() === '取消任务')!.trigger('click')
    vi.mocked(api.get).mockResolvedValueOnce({ ...snapshot, executions: [] })
    await wrapper.find('button').trigger('click')
    await flushPromises()
    finish(true)
    await flushPromises()
    expect(api.post).not.toHaveBeenCalled()
  } finally { wrapper.unmount() }
})
