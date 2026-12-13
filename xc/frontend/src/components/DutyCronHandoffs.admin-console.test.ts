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
async function choose() {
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
    get.mockResolvedValueOnce({ kind: 'cron', records: [72] }).mockResolvedValueOnce({ original_order: order })
  })
  it('never resubmits on lost ack and reads back by the original ID', async () => {
    get.mockRejectedValueOnce({ status: 404 })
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
  it('only opens an existing original and clears the preview on operator change', async () => {
    get.mockResolvedValueOnce({ success: true })
    const w = await choose()
    expect(w.text()).toContain('已有原任务')
    expect(w.text()).not.toContain('交给小 X')
    productReadAccountEpoch.value++
    await flushPromises()
    expect(w.text()).not.toContain(order.task_id)
    w.unmount()
  })
  it('does not interpret an unreachable host as a missing task', async () => {
    get.mockRejectedValueOnce({ status: 503 })
    const w = await choose()
    expect(w.text()).not.toContain('交给小 X')
    expect(w.text()).toContain('无法确认原任务状态')
    w.unmount()
  })
})
