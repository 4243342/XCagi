import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import DutyCronHandoffs from '../../../admin-console/src/components/workflow/dutyRoster/DutyCronHandoffs.vue'
import { productReadAccountEpoch } from '@/utils/productReadAccountScope'

const { get, post, openTask } = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), openTask: vi.fn() }))
vi.mock('@/api/core', () => ({ default: { get, post } }))
vi.mock('@/stores/agentTaskCenter', () => ({ useAgentTaskCenterStore: () => ({ openTask }) }))
const order = { task_id: 'cron-staff-duty-99', params: { employee_id: 'staff', task: '检查存储',
  input: { management_source_ref: { job_run_id: 72, scheduled_for: '2024-02-01' } } } }
const path = '/api/xcmax/market-proxy/admin/duty-graph/handoffs'
async function choose(canAccept = true, existing = 404) {
  get.mockResolvedValueOnce({ kind: 'cron', records: [72] })
    .mockResolvedValueOnce({ original_order: order, can_accept: canAccept })
  if (canAccept && existing === 200) get.mockResolvedValueOnce({ success: true })
  else if (canAccept) get.mockRejectedValueOnce({ status: existing })
  const wrapper = mount(DutyCronHandoffs)
  expect(get).not.toHaveBeenCalled()
  await wrapper.get('button').trigger('click')
  await flushPromises()
  expect(get).toHaveBeenCalledWith(path, expect.objectContaining({ kind: 'cron' }), expect.anything())
  await wrapper.get('select').setValue('72')
  await flushPromises()
  expect(get.mock.calls[1][0]).toBe(path + '/cron/72')
  expect(post).not.toHaveBeenCalled()
  return wrapper
}

describe('scheduled handoff', () => {
  beforeEach(() => {
    vi.resetAllMocks()
  })
  it('rejects another employee returned by a stale market service', async () => {
    get.mockResolvedValueOnce({ kind: 'cron', records: [72] }).mockResolvedValueOnce({ original_order: order, can_accept: true })
    const w = mount(DutyCronHandoffs, { props: { employeeId: 'other' } })
    await w.get('button').trigger('click')
    await flushPromises()
    expect(get.mock.calls[0][1].employee_id).toBe('other')
    await w.get('select').setValue('72')
    await flushPromises()
    expect(w.text()).not.toContain('交给小 X')
    expect(post).not.toHaveBeenCalled()
    w.unmount()
  })
  it('keeps an inspection-only receipt readable without offering dispatch', async () => {
    const w = await choose(false)
    expect(w.text()).toContain(order.task_id)
    expect(w.text()).toContain('只能预览')
    expect(w.text()).not.toContain('交给小 X')
    expect(get).toHaveBeenCalledTimes(2)
    w.unmount()
  })
  it('never resubmits on lost ack and reads back by the original ID', async () => {
    post.mockRejectedValueOnce(new Error('lost'))
    const w = await choose()
    const send = w.findAll('button').find(b => b.text() === '交给小 X')!
    await Promise.all([send.trigger('click'), send.trigger('click')])
    await flushPromises()
    expect(post).toHaveBeenCalledOnce()
    expect(post).toHaveBeenCalledWith('/api/agent/tasks', order,
      expect.objectContaining({ retry: false, authRetried: true }))
    expect(w.text()).toContain('未确认受理')
    await w.findAll('button').find(b => b.text() === '核对原任务')!.trigger('click')
    expect(openTask).toHaveBeenCalledWith(order.task_id)
    expect(post).toHaveBeenCalledOnce()
    w.unmount()
  })
  it.each([401, 403, 422])('distinguishes a definite rejection (%s) from a lost response', async status => {
    post.mockRejectedValueOnce({ status })
    const w = await choose()
    await w.findAll('button').find(b => b.text() === '交给小 X')!.trigger('click')
    await flushPromises()
    expect(w.text()).not.toContain('未确认受理')
    expect(w.text()).not.toContain('核对原任务')
    expect(w.text()).not.toContain('交给小 X')
    expect(w.text()).toContain(status === 403 ? '派工权限' : status === 401 ? '登录已失效' : '格式无效')
    expect(post).toHaveBeenCalledOnce()
    w.unmount()
  })
  it('only opens an existing original and clears the preview on operator change', async () => {
    const w = await choose(true, 200)
    expect(w.text()).toContain('已有原任务')
    expect(w.text()).not.toContain('交给小 X')
    productReadAccountEpoch.value++
    await flushPromises()
    expect(w.text()).not.toContain(order.task_id)
    w.unmount()
  })
  it('does not interpret an unreachable host as a missing task', async () => {
    const w = await choose(true, 503)
    expect(w.text()).not.toContain('交给小 X')
    expect(w.text()).toContain('无法确认原任务状态')
    w.unmount()
  })
})
