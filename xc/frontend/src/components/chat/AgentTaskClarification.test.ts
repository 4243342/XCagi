import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, expect, it, vi } from 'vitest'
import agentRunsApi, { type AgentRunResponse } from '@/api/agentRuns'
import AgentTaskRuntimePanel from './AgentTaskRuntimePanel.vue'

const question = { step_id: 's1', question: '请提供客户', fields: [{ key: 'unit_name', label: '客户单位', type: 'string' }] }
const step = { step_id: 's1', tool_id: 'clarify', action: 'ask', status: 'waiting_user' }
const task = (rawRunStatus = 'waiting_user') => ({
  id: 'agent_task_t1', type: 'agent_task', title: '核对客户', source: 'agent' as const,
  status: rawRunStatus === 'paused' ? 'paused' as const : 'blocked' as const, startedAt: 1, updatedAt: 2,
  payload: { activeRunId: 'r1', rawRunStatus, steps: [step], finalOutput: { clarification: question } },
})
function panel() {
  return mount(AgentTaskRuntimePanel, {
    props: { task: task() },
    global: { mocks: { $t: (key: string) => key } },
  })
}
function response(status: string, steps: unknown[]) {
  return { success: true, data: { run_id: 'r1', status, steps, final_output: { clarification: question } } } as AgentRunResponse
}
const completed = { ...step, status: 'completed', output: { answer_confirmed: true } }
afterEach(() => vi.restoreAllMocks())

it('keeps a draft through pause and blocks submission while the original task is stale', async () => {
  const post = vi.spyOn(agentRunsApi, 'answerClarification').mockResolvedValue(response('queued', [completed]))
  const view = panel()
  await view.get('input').setValue('甲')
  for (const props of [
    { task: task('paused') }, { task: task('unknown') },
    { task: task(), controlState: { needsVerification: true } },
    { task: task(), controlState: { pending: 'pause' as const } },
  ]) {
    await view.setProps(props)
    expect(view.get('button[type=submit]').attributes('disabled')).toBeDefined()
    await view.get('form').trigger('submit')
    expect(post).not.toHaveBeenCalled()
  }
  await view.setProps({ task: task(), controlState: undefined })
  expect(view.get('input').element.value).toBe('甲')
  await view.get('form').trigger('submit')
  await flushPromises()
  expect(post).toHaveBeenCalledOnce()
  expect(view.emitted('refresh')).toHaveLength(1)
  view.unmount()
})

it.each(['paused', 'cancelled', 'expired'])('refreshes the parent on %s readback without replay', async status => {
  const post = vi.spyOn(agentRunsApi, 'answerClarification').mockRejectedValue(new Error('offline'))
  const result = response(status === 'expired' ? 'blocked' : status, [step])
  if (status === 'expired') result.data!.final_output = { clarification: { ...question, input_status: 'input_expired' } }
  vi.spyOn(agentRunsApi, 'getRun').mockResolvedValue(result)
  const view = panel()
  await view.get('input').setValue('甲')
  await view.get('form').trigger('submit')
  await flushPromises()
  await view.get('form button[type=button]').trigger('click')
  await flushPromises()
  expect(view.emitted('refresh')).toHaveLength(1)
  expect(view.get('[role=alert]').text()).toContain({ paused: '已暂停', cancelled: '已取消', expired: '已到期' }[status]!)
  await view.get('form').trigger('submit')
  expect(post).toHaveBeenCalledOnce()
  view.unmount()
})

it('rejects conflicting step receipts and refreshes only after a unique answer is confirmed', async () => {
  const post = vi.spyOn(agentRunsApi, 'answerClarification').mockResolvedValue(response('queued', [completed, step]))
  vi.spyOn(agentRunsApi, 'getRun').mockResolvedValue(response('queued', [completed]))
  const view = panel()
  await view.get('input').setValue('甲')
  await view.get('form').trigger('submit')
  await flushPromises()
  expect(view.text()).not.toContain('已提交补答')
  expect(view.emitted('refresh')).toBeUndefined()
  await view.get('form button[type=button]').trigger('click')
  await flushPromises()
  expect(view.emitted('refresh')).toHaveLength(1)
  expect(post).toHaveBeenCalledOnce()
  view.unmount()
})

it.each([undefined, [null], [question.fields[0], question.fields[0]]])('keeps a damaged question readable without submitting %j', fields => {
  const original = task()
  const view = mount(AgentTaskRuntimePanel, {
    props: { task: { ...original, payload: { ...original.payload, finalOutput: { clarification: { ...question, fields } } } } },
    global: { mocks: { $t: (key: string) => key } },
  })
  expect(view.text()).toContain('请打开任务对话查看')
  expect(view.find('button[type=submit]').exists()).toBe(false)
  view.unmount()
})

it('keeps a draft locked when the deadline binding changed despite identical visible fields', async () => {
  const post = vi.spyOn(agentRunsApi, 'answerClarification').mockRejectedValue(new Error('offline'))
  const original = task()
  const due = { at: '2099-01-01T00:00:00Z', wait_event: 'event-1', binding: 'original' }
  const view = mount(AgentTaskRuntimePanel, {
    props: { task: { ...original, payload: { ...original.payload, finalOutput: { clarification: { ...question, input_deadline: due } } } } },
    global: { mocks: { $t: (key: string) => key } },
  })
  const result = response('waiting_user', [step])
  result.data!.final_output = { clarification: { ...question, input_deadline: { ...due, binding: 'changed' } } }
  vi.spyOn(agentRunsApi, 'getRun').mockResolvedValue(result)
  await view.get('input').setValue('甲')
  await view.get('form').trigger('submit')
  await flushPromises()
  await view.get('form button[type=button]').trigger('click')
  await flushPromises()
  expect(view.get('button[type=submit]').attributes('disabled')).toBeDefined()
  expect(view.get('input').element.value).toBe('甲')
  expect(post).toHaveBeenCalledOnce()
  view.unmount()
})
