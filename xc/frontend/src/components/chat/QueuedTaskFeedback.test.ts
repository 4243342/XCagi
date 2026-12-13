import { afterEach, describe, expect, it, vi } from 'vitest'
import { enableAutoUnmount, flushPromises, mount } from '@vue/test-utils'
import { api } from '@/api/core'
import agentRunsApi, { type AgentRun } from '@/api/agentRuns'
import { invalidateEnterpriseSessionCache } from '@/utils/authSessionCache'
import QueuedTaskFeedback from './QueuedTaskFeedback.vue'

enableAutoUnmount(afterEach)
const props = { sessionId: 'room', runId: 'parent', turnId: 'original-turn', scopeKey: 'account-a:room' }
const run = (status: string) => ({ run_id: props.runId, status }) as AgentRun
const originalTarget = { session_id: props.sessionId, turn_id: props.turnId }
const activeRun = (status = 'running') => ({ success: true, data: run(status), feedback_target: originalTarget })
function receipt(requestId: string) {
  return { success: true, data: run('queued'), feedback_receipt: { request_id: requestId, event_id: 'evt1' } }
}
async function form() {
  const wrapper = mount(QueuedTaskFeedback, { props })
  await wrapper.get('button').trigger('click')
  await wrapper.get('textarea').setValue('改用中文')
  return wrapper
}
afterEach(() => {
  vi.restoreAllMocks()
  sessionStorage.clear()
})

describe('explicit feedback for the original queued turn', () => {
  it('requires a matching receipt and rereads the original run after a 202', async () => {
    const send = vi.spyOn(agentRunsApi, 'sendQueuedFeedback').mockImplementation(async (_run, _turn, _message, id) => receipt(id))
    const read = vi.spyOn(agentRunsApi, 'getRun').mockResolvedValue(activeRun())
    const wrapper = await form()
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(send).toHaveBeenCalledExactlyOnceWith('parent', 'original-turn', '改用中文', expect.stringMatching(/^feedback_/), undefined, expect.any(AbortSignal))
    expect(read).toHaveBeenCalledExactlyOnceWith('parent', expect.any(AbortSignal))
    expect(wrapper.text()).toContain('原任务已收到补充')
    expect(wrapper.find('form').exists()).toBe(false)
    expect(wrapper.get('button').text()).toBe('补充原任务')
  })

  it('uses the host code-point limit without truncating pasted feedback', async () => {
    const send = vi.spyOn(agentRunsApi, 'sendQueuedFeedback').mockImplementation(async (_run, _turn, _message, id) => receipt(id))
    vi.spyOn(agentRunsApi, 'getRun').mockResolvedValue(activeRun())
    const wrapper = await form()
    const input = wrapper.get('textarea')
    const boundary = '𠮷'.repeat(15_999) + '好'
    expect(input.attributes('maxlength')).toBeUndefined()
    await input.setValue(boundary + '字')
    expect(wrapper.get('[role="alert"]').text()).toContain('16000')
    expect(wrapper.get('button[type="submit"]').element).toHaveProperty('disabled', true)
    await wrapper.get('form').trigger('submit')
    expect(send).not.toHaveBeenCalled()
    expect(sessionStorage.length).toBe(0)

    await input.setValue(boundary)
    expect(wrapper.find('[role="alert"]').exists()).toBe(false)
    expect(wrapper.get('button[type="submit"]').element).toHaveProperty('disabled', false)
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(send).toHaveBeenCalledExactlyOnceWith('parent', 'original-turn', boundary, expect.stringMatching(/^feedback_/), undefined, expect.any(AbortSignal))
  })

  it('shows a 409 without starting another turn, then rereads the current state', async () => {
    const send = vi.spyOn(agentRunsApi, 'sendQueuedFeedback').mockRejectedValue({ status: 409 })
    const read = vi.spyOn(agentRunsApi, 'getRun').mockResolvedValue({ success: true, data: run('paused') })
    const wrapper = await form()
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(read).toHaveBeenCalledExactlyOnceWith('parent', expect.any(AbortSignal))
    expect(send).toHaveBeenCalledTimes(1)
    expect(wrapper.text()).toContain('未取得反馈回执')
    expect(wrapper.text()).not.toContain('已收到')
    expect(wrapper.find('form').exists()).toBe(false)
  })

  it('can recheck a lost status after a conflict without sending feedback again', async () => {
    const send = vi.spyOn(agentRunsApi, 'sendQueuedFeedback').mockRejectedValueOnce({ status: 409 })
      .mockImplementationOnce(async (_run, _turn, _text, id) => receipt(id))
    const read = vi.spyOn(agentRunsApi, 'getRun').mockRejectedValueOnce(new Error('offline'))
      .mockResolvedValueOnce({ success: true, data: { ...run('running'), run_id: 'other' } })
      .mockResolvedValue(activeRun())
    const wrapper = await form()
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(wrapper.text()).toContain('重新核对原任务')
    await wrapper.get('button').trigger('click')
    await flushPromises()
    expect(wrapper.find('form').exists()).toBe(false)
    await wrapper.get('button').trigger('click')
    await flushPromises()
    expect(read).toHaveBeenCalledTimes(3)
    expect(send).toHaveBeenCalledOnce()
    expect(wrapper.get('textarea').element.value).toBe('改用中文')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(send.mock.calls[1].slice(0, 5)).toEqual(send.mock.calls[0].slice(0, 5))
    expect(wrapper.text()).toContain('原任务已收到补充')
  })

  it('stops rechecking a conflict if the status read loses access', async () => {
    vi.spyOn(agentRunsApi, 'sendQueuedFeedback').mockRejectedValueOnce({ status: 409 })
    vi.spyOn(agentRunsApi, 'getRun').mockResolvedValueOnce({ success: true, data: run('unknown') })
      .mockRejectedValueOnce({ status: 403 })
    const wrapper = await form()
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    await wrapper.get('button').trigger('click')
    await flushPromises()
    expect(wrapper.find('button').exists()).toBe(false)
  })

  it('drops the read-only conflict check when the original session expires', async () => {
    vi.spyOn(agentRunsApi, 'sendQueuedFeedback').mockRejectedValueOnce({ status: 409 })
    const read = vi.spyOn(agentRunsApi, 'getRun').mockRejectedValueOnce(new Error('offline'))
    const wrapper = await form()
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(wrapper.text()).toContain('重新核对原任务')
    invalidateEnterpriseSessionCache()
    await flushPromises()
    expect(wrapper.find('button').exists()).toBe(false)
    expect(read).toHaveBeenCalledOnce()
  })

  it.each([401, 403, 404])('does not offer a conflict recheck after %i', async status => {
    vi.spyOn(agentRunsApi, 'sendQueuedFeedback').mockRejectedValueOnce({ status })
    vi.spyOn(agentRunsApi, 'getRun').mockRejectedValueOnce(new Error('offline'))
    const wrapper = await form()
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(wrapper.find('button').exists()).toBe(false)
  })

  it.each(['timeout', 'unmount', 'account'])('blocks delayed feedback dispatch after %s and retains its retry ID', async change => {
    vi.useFakeTimers()
    let release!: () => void
    const ready = new Promise<void>(resolve => { release = resolve })
    const dispatch = vi.fn()
    const post = vi.spyOn(api, 'post').mockImplementation(async (_url, _body, options) => {
      await ready
      options?.signal?.throwIfAborted()
      dispatch()
      throw new Error('offline')
    })
    const read = vi.spyOn(agentRunsApi, 'getRun').mockResolvedValue(activeRun())
    try {
      const wrapper = await form()
      await wrapper.get('form').trigger('submit')
      expect(post).toHaveBeenCalledOnce()
      const requestId = (post.mock.calls[0][1] as { request_id: string }).request_id
      if (change === 'timeout') await vi.advanceTimersByTimeAsync(15_000)
      else if (change === 'unmount') wrapper.unmount()
      else invalidateEnterpriseSessionCache()
      release()
      await vi.advanceTimersByTimeAsync(0)
      expect(dispatch).not.toHaveBeenCalled()
      expect(read).toHaveBeenCalledTimes(change === 'timeout' ? 1 : 0)
      expect(Object.values(sessionStorage)).toContain(requestId)
      expect(post).toHaveBeenCalledOnce()
    } finally {
      release()
      vi.useRealTimers()
    }
  })

  it('releases a stalled submission and keeps its identity even when the receipt arrives late', async () => {
    vi.useFakeTimers()
    try {
      let finish!: (value: ReturnType<typeof receipt>) => void
      const send = vi.spyOn(agentRunsApi, 'sendQueuedFeedback')
        .mockImplementationOnce(() => new Promise(resolve => { finish = resolve }))
        .mockImplementationOnce(async (_run, _turn, _text, id) => receipt(id))
      vi.spyOn(agentRunsApi, 'getRun').mockResolvedValue(activeRun())
      const wrapper = await form()
      await wrapper.get('form').trigger('submit')
      await vi.advanceTimersByTimeAsync(15_000)
      expect(wrapper.get('button[type="submit"]').element).toHaveProperty('disabled', false)
      expect(send).toHaveBeenCalledOnce()
      const id = send.mock.calls[0][3]
      finish(receipt(id))
      await vi.advanceTimersByTimeAsync(0)
      expect(wrapper.text()).toContain('未读到反馈回执')
      expect(wrapper.text()).not.toContain('已收到')
      expect(Object.values(sessionStorage)).toContain(id)
      await wrapper.get('form').trigger('submit')
      await vi.advanceTimersByTimeAsync(0)
      expect(send.mock.calls[1].slice(0, 5)).toEqual(send.mock.calls[0].slice(0, 5))
      expect(send.mock.calls[0][5]?.aborted).toBe(true)
      expect(send.mock.calls[1][5]?.aborted).toBe(false)
      expect(wrapper.text()).toContain('原任务已收到补充')
      expect(sessionStorage.length).toBe(0)
    } finally {
      vi.useRealTimers()
    }
  })

  it('keeps a blank event ID unconfirmed even when the run and request match', async () => {
    const send = vi.spyOn(agentRunsApi, 'sendQueuedFeedback').mockImplementation(async (_run, _turn, _text, id) => ({
      ...receipt(id), feedback_receipt: { request_id: id, event_id: '   ' },
    }))
    vi.spyOn(agentRunsApi, 'getRun').mockResolvedValue(activeRun())
    const wrapper = await form()
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(wrapper.text()).toContain('未读到反馈回执')
    expect(Object.values(sessionStorage)).toContain(send.mock.calls[0][3])
  })

  it('restores the same retry ID after remount without storing the submitted text', async () => {
    const send = vi.spyOn(agentRunsApi, 'sendQueuedFeedback')
      .mockRejectedValueOnce(new TypeError('connection lost'))
      .mockImplementation(async (_run, _turn, _message, id) => receipt(id))
    vi.spyOn(agentRunsApi, 'getRun').mockResolvedValue(activeRun('queued'))
    const first = await form()
    await first.get('form').trigger('submit')
    await flushPromises()
    expect(first.text()).toContain('可用原内容重试')
    expect(Object.values(sessionStorage)).not.toContain('改用中文')
    first.unmount()
    const retry = await form()
    await retry.get('form').trigger('submit')
    await flushPromises()
    expect(send.mock.calls[1].slice(0, 5)).toEqual(send.mock.calls[0].slice(0, 5))
    expect(retry.text()).toContain('原任务已收到补充')
    expect(sessionStorage.length).toBe(0)
  })

  it('treats a generic success or a mismatched receipt as unconfirmed', async () => {
    vi.spyOn(agentRunsApi, 'sendQueuedFeedback').mockResolvedValue(receipt('another-request'))
    vi.spyOn(agentRunsApi, 'getRun').mockRejectedValue(new Error('offline'))
    const wrapper = await form()
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(wrapper.text()).toContain('未读到反馈回执')
    expect(wrapper.text()).toContain('暂时无法读取')
    expect(wrapper.text()).not.toContain('已收到')
  })
})

it('retries the same version and accepts only a receipt for that exact file', async () => {
  const version = { run_id: 'child', artifact_id: 'file', sha256: 'a'.repeat(64) }
  const send = vi.spyOn(agentRunsApi, 'sendQueuedFeedback')
    .mockImplementationOnce(async (_run, _turn, _text, id) => ({
      ...receipt(id), feedback_receipt: { ...receipt(id).feedback_receipt, artifact_version: { ...version, sha256: 'b'.repeat(64) } },
    }))
    .mockImplementationOnce(async (_run, _turn, _text, id) => ({
      ...receipt(id), feedback_receipt: { ...receipt(id).feedback_receipt, artifact_version: version },
    }))
  vi.spyOn(agentRunsApi, 'getRun').mockResolvedValue(activeRun())
  for (let attempt = 0; attempt < 2; attempt++) {
    const wrapper = mount(QueuedTaskFeedback, { props: { ...props, artifactVersion: version } })
    await wrapper.get('button').trigger('click')
    await wrapper.get('textarea').setValue('只修改这份表')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(wrapper.text()).toContain(attempt === 0 ? '未读到反馈回执' : '原任务已收到补充')
    wrapper.unmount()
  }
  expect(send.mock.calls[0]).toEqual(['parent', 'original-turn', '只修改这份表', expect.any(String), version, expect.any(AbortSignal)])
  expect(send.mock.calls[1].slice(0, 5)).toEqual(send.mock.calls[0].slice(0, 5))
})

it('releases a stalled status read without replaying feedback or accepting late status', async () => {
  vi.useFakeTimers()
  try {
    const send = vi.spyOn(agentRunsApi, 'sendQueuedFeedback').mockRejectedValue(new Error('offline'))
    let finish!: (response: { success: boolean; data: AgentRun }) => void
    const read = vi.spyOn(agentRunsApi, 'getRun').mockReturnValue(new Promise<{ success: boolean; data: AgentRun }>(resolve => { finish = resolve }))
    const wrapper = await form()
    await wrapper.get('form').trigger('submit')
    await vi.advanceTimersByTimeAsync(12_000)
    expect(wrapper.get('button[type="submit"]').element).toHaveProperty('disabled', false)
    expect(read.mock.calls[0][1]?.aborted).toBe(true)
    expect(wrapper.text()).toContain('暂时无法读取')
    finish({ success: true, data: run('completed') })
    await vi.advanceTimersByTimeAsync(0)
    expect(wrapper.text()).not.toContain('当前状态')
    expect(send).toHaveBeenCalledTimes(1)
    expect(Object.values(sessionStorage)).toContain(send.mock.calls[0][3])
  } finally {
    vi.useRealTimers()
  }
})

it('allows correcting retyped feedback after an explicit content conflict without changing its ID', async () => {
  const send = vi.spyOn(agentRunsApi, 'sendQueuedFeedback')
    .mockRejectedValueOnce(new Error('offline'))
    .mockRejectedValueOnce({ status: 409, data: { error_code: 'feedback_content_conflict' } })
    .mockImplementationOnce(async (_run, _turn, _text, id) => receipt(id))
  vi.spyOn(agentRunsApi, 'getRun').mockResolvedValue(activeRun())
  const first = await form()
  await first.get('form').trigger('submit')
  await flushPromises()
  first.unmount()
  const retry = await form()
  await retry.get('textarea').setValue('重填内容不同')
  await retry.get('form').trigger('submit')
  await flushPromises()
  expect(retry.get('textarea').element.readOnly).toBe(false)
  expect(retry.text()).toContain('原文')
  expect(send).toHaveBeenCalledTimes(2)
  expect(Object.values(sessionStorage)).toEqual([send.mock.calls[0][3]])
  await retry.get('textarea').setValue('改用中文')
  await retry.get('form').trigger('submit')
  await flushPromises()
  expect(send.mock.calls[2].slice(0, 5)).toEqual(send.mock.calls[0].slice(0, 5))
  expect(retry.text()).toContain('已收到补充')
  expect(sessionStorage.length).toBe(0)
})

it.each(['offline', 'unknown', 'wrong-run'])('keeps a confirmed receipt while rechecking %s without another post', async failure => {
  const send = vi.spyOn(agentRunsApi, 'sendQueuedFeedback').mockImplementation(async (_run, _turn, _msg, id) => receipt(id))
  const read = vi.spyOn(agentRunsApi, 'getRun').mockImplementationOnce(async () => {
    if (failure === 'offline') throw new Error('offline')
    return { success: true, data: failure === 'wrong-run' ? { ...run('completed'), run_id: 'other' } : run('unknown') }
  }).mockResolvedValue({ success: true, data: run('completed') })
  const wrapper = await form()
  await wrapper.get('form').trigger('submit')
  await flushPromises()
  expect(wrapper.text()).toContain('已收到补充')
  expect(wrapper.text()).toContain('重新核对原任务')
  expect(wrapper.text()).not.toContain('已完成')
  expect(wrapper.text()).not.toContain('重试此次补充')
  await wrapper.get('button').trigger('click')
  await flushPromises()
  expect(wrapper.text()).toContain('已收到补充')
  expect(wrapper.text()).toContain('已完成')
  expect(wrapper.text()).not.toContain('未取得反馈回执')
  expect(wrapper.find('button').exists()).toBe(false)
  expect(send).toHaveBeenCalledOnce()
  expect(read).toHaveBeenCalledTimes(2)
  expect(sessionStorage.length).toBe(0)
})

it('does not unlock the submitted text for a transient conflict on a running task', async () => {
  const send = vi.spyOn(agentRunsApi, 'sendQueuedFeedback').mockRejectedValue({ status: 409, data: { error_code: 'binding_conflict' } })
  vi.spyOn(agentRunsApi, 'getRun').mockResolvedValue(activeRun())
  const wrapper = await form()
  await wrapper.get('form').trigger('submit')
  await flushPromises()
  expect(wrapper.get('textarea').element.readOnly).toBe(true)
  expect(Object.values(sessionStorage)).toContain(send.mock.calls[0][3])
})

it('preserves the acknowledgement after a timeout and ignores late status after a successful recheck', async () => {
  vi.useFakeTimers()
  try {
    const send = vi.spyOn(agentRunsApi, 'sendQueuedFeedback').mockImplementation(async (_run, _turn, _msg, id) => receipt(id))
    let finish!: (response: { success: boolean; data: AgentRun }) => void
    const read = vi.spyOn(agentRunsApi, 'getRun')
      .mockReturnValueOnce(new Promise<{ success: boolean; data: AgentRun }>(resolve => { finish = resolve }))
      .mockResolvedValueOnce(activeRun())
    const wrapper = await form()
    await wrapper.get('form').trigger('submit')
    await vi.advanceTimersByTimeAsync(12_000)
    expect(read.mock.calls[0][1]?.aborted).toBe(true)
    expect(wrapper.get('button').text()).toBe('重新核对原任务')
    await wrapper.get('button').trigger('click')
    await vi.advanceTimersByTimeAsync(0)
    finish({ success: true, data: run('completed') })
    await vi.advanceTimersByTimeAsync(0)
    expect(wrapper.text()).toContain('原任务已收到补充')
    expect(wrapper.text()).toContain('执行中')
    expect(wrapper.text()).not.toContain('已完成')
    expect(wrapper.get('button').text()).toBe('补充原任务')
    expect(send).toHaveBeenCalledOnce()
  } finally {
    vi.useRealTimers()
  }
})

it('checks a lost feedback receipt without replay or mistaking an active run for acknowledgement', async () => {
  const send = vi.spyOn(agentRunsApi, 'sendQueuedFeedback').mockRejectedValueOnce(new Error('offline'))
    .mockImplementationOnce(async (_run, _turn, _text, id) => receipt(id))
  const read = vi.spyOn(agentRunsApi, 'getRun').mockRejectedValueOnce(new Error('offline'))
    .mockResolvedValue(activeRun())
  const wrapper = await form()
  await wrapper.get('form').trigger('submit')
  await flushPromises()
  expect(wrapper.text()).toContain('重新核对原任务')
  await wrapper.get('button[type="button"]:not(form button)').trigger('click')
  await flushPromises()
  expect(read).toHaveBeenCalledTimes(2)
  expect(send).toHaveBeenCalledOnce()
  expect(wrapper.text()).toContain('未读到反馈回执')
  expect(wrapper.text()).not.toContain('原任务已收到补充')
  expect(Object.values(sessionStorage)).toContain(send.mock.calls[0][3])
  await wrapper.get('form').trigger('submit')
  await flushPromises()
  expect(send.mock.calls[1].slice(0, 5)).toEqual(send.mock.calls[0].slice(0, 5))
  expect(wrapper.text()).toContain('已收到补充')
})

it.each([401, 403, 404])('retires an uncertain submission after status read returns %i', async status => {
  const send = vi.spyOn(agentRunsApi, 'sendQueuedFeedback').mockRejectedValue(new Error('offline'))
  vi.spyOn(agentRunsApi, 'getRun').mockRejectedValue({ status })
  const wrapper = await form()
  await wrapper.get('form').trigger('submit')
  await flushPromises()
  expect(wrapper.find('button').exists()).toBe(false)
  expect(wrapper.text()).not.toContain('可用原内容重试')
  expect(Object.values(sessionStorage)).toContain(send.mock.calls[0][3])
})

it('does not acknowledge a version-specific receipt for plain feedback', async () => {
  const send = vi.spyOn(agentRunsApi, 'sendQueuedFeedback').mockImplementation(async (_run, _turn, _text, id) => ({
    ...receipt(id),
    feedback_receipt: {
      ...receipt(id).feedback_receipt,
      artifact_version: { run_id: 'other', artifact_id: 'file', sha256: 'a'.repeat(64) },
    },
  }))
  vi.spyOn(agentRunsApi, 'getRun').mockResolvedValue(activeRun())
  const wrapper = await form()
  await wrapper.get('form').trigger('submit')
  await flushPromises()
  expect(wrapper.text()).toContain('未读到反馈回执')
  expect(Object.values(sessionStorage)).toContain(send.mock.calls[0][3])
})

it('keeps an uncertain retry out of the next account while a status read is pending', async () => {
  const send = vi.spyOn(agentRunsApi, 'sendQueuedFeedback').mockRejectedValue(new Error('offline'))
  const read = vi.spyOn(agentRunsApi, 'getRun').mockReturnValue(new Promise(() => {}))
  const wrapper = await form()
  await wrapper.get('form').trigger('submit')
  await flushPromises()
  expect(wrapper.text()).not.toContain('提交中')
  invalidateEnterpriseSessionCache()
  await flushPromises()
  expect(read.mock.calls[0][1]?.aborted).toBe(true)
  expect(wrapper.find('form').exists()).toBe(false)
  expect(wrapper.find('button').exists()).toBe(false)
  expect(send).toHaveBeenCalledOnce()
})

it('keeps a completed task closed without inventing a feedback receipt', async () => {
  const send = vi.spyOn(agentRunsApi, 'sendQueuedFeedback').mockRejectedValue(new Error('offline'))
  vi.spyOn(agentRunsApi, 'getRun').mockResolvedValue({ success: true, data: run('completed') })
  const wrapper = await form()
  await wrapper.get('form').trigger('submit')
  await flushPromises()
  expect(wrapper.text()).toContain('已完成')
  expect(wrapper.text()).toContain('未读到反馈回执')
  expect(wrapper.find('button').exists()).toBe(false)
  expect(Object.values(sessionStorage)).toContain(send.mock.calls[0][3])
})

it('waits for an active run before unlocking a retry after a paused or unavailable status', async () => {
  const send = vi.spyOn(agentRunsApi, 'sendQueuedFeedback').mockRejectedValue(new Error('offline'))
  vi.spyOn(agentRunsApi, 'getRun')
    .mockResolvedValueOnce({ success: true, data: run('paused') })
    .mockRejectedValueOnce(new Error('offline'))
    .mockResolvedValueOnce(activeRun())
  const wrapper = await form()
  await wrapper.get('form').trigger('submit')
  await flushPromises()
  for (let attempt = 0; attempt < 2; attempt++) {
    expect(wrapper.find('form').exists()).toBe(false)
    expect(wrapper.get('button').text()).toBe('重新核对原任务')
    await wrapper.get('button').trigger('click')
    await flushPromises()
  }
  expect(wrapper.get('textarea').element.value).toBe('改用中文')
  expect(send).toHaveBeenCalledOnce()
})

it.each([
  ['reconciliation_required', '勿重复提交'],
  ['request_limit', '上限'],
  ['artifact_version_unavailable', '文件版本'],
  ['owner_changed', '账号'],
  ['run_inactive', '已结束'],
])('does not reoffer a refused correction after an active status for %s', async (error_code, hint) => {
  const send = vi.spyOn(agentRunsApi, 'sendQueuedFeedback').mockRejectedValue({
    status: 409, data: { error_code, message: 'private server detail' },
  })
  vi.spyOn(agentRunsApi, 'getRun').mockResolvedValue(activeRun())
  const wrapper = await form()
  await wrapper.get('form').trigger('submit')
  await flushPromises()
  expect(wrapper.text()).toContain(hint)
  expect(wrapper.text()).not.toContain('private server detail')
  expect(wrapper.text()).not.toContain('已收到补充')
  expect(wrapper.find('button').exists()).toBe(false)
  expect(Object.values(sessionStorage)).toContain(send.mock.calls[0][3])
  expect(send).toHaveBeenCalledOnce()
})


it.each([
  { ...originalTarget, turn_id: 'next-turn' },
  { ...originalTarget, session_id: 'other' },
  undefined,
])('keeps retries read-only until the original target returns after %j', async feedback_target => {
  const send = vi.spyOn(agentRunsApi, 'sendQueuedFeedback').mockRejectedValueOnce({ status: 409 })
    .mockImplementation(async (_run, _turn, _message, id) => receipt(id))
  vi.spyOn(agentRunsApi, 'getRun')
    .mockResolvedValueOnce({ ...activeRun(), feedback_target })
    .mockRejectedValueOnce(new Error('offline'))
    .mockResolvedValueOnce({ success: true, data: run('queued') })
    .mockResolvedValue(activeRun())
  const wrapper = await form()
  await wrapper.get('form').trigger('submit')
  await flushPromises()
  for (let i = 0; i < 3; i++) {
    expect(wrapper.find('form').exists()).toBe(false)
    expect(wrapper.get('button').text()).toBe('重新核对原任务')
    await wrapper.get('button').trigger('click')
    await flushPromises()
  }
  expect(send).toHaveBeenCalledTimes(1)
  expect(wrapper.get('textarea').element.value).toBe('改用中文')
  await wrapper.get('form').trigger('submit')
  await flushPromises()
  expect(send.mock.calls[1].slice(0, 4)).toEqual(send.mock.calls[0].slice(0, 4))
  expect(wrapper.text()).toContain('原任务已收到补充')
})

it.each(['offline', 'paused', 'other-turn', 'other-room', 'missing', 'other-run', 'completed', 'denied'])(
  'checks the original task before resubmitting a restored ID after %s', async mode => {
    const send = vi.spyOn(agentRunsApi, 'sendQueuedFeedback').mockRejectedValueOnce(new Error('lost'))
      .mockImplementation(async (_run, _turn, _message, id) => receipt(id))
    const read = vi.spyOn(agentRunsApi, 'getRun').mockResolvedValue(activeRun())
    const first = await form()
    await first.get('form').trigger('submit')
    await flushPromises()
    first.unmount()
    if (mode === 'offline' || mode === 'denied') read.mockRejectedValueOnce({ status: mode === 'denied' ? 403 : 503 })
    else read.mockResolvedValueOnce({
      success: true,
      data: { ...run(['paused', 'completed'].includes(mode) ? mode : 'running'), run_id: mode === 'other-run' ? 'another' : props.runId },
      feedback_target: mode === 'missing' ? undefined : {
        turn_id: mode === 'other-turn' ? 'changed' : props.turnId,
        session_id: mode === 'other-room' ? 'changed' : props.sessionId,
      },
    })
    const restored = await form()
    await restored.get('form').trigger('submit')
    await flushPromises()
    expect(send).toHaveBeenCalledOnce()
    expect(Object.values(sessionStorage)).toEqual([send.mock.calls[0][3]])
    expect(restored.find('form').exists()).toBe(false)
    if (['completed', 'denied'].includes(mode)) {
      expect(restored.find('button').exists()).toBe(false)
      return
    }
    await restored.get('button').trigger('click')
    await flushPromises()
    expect(send).toHaveBeenCalledOnce()
    expect(restored.get('textarea').element.value).toBe('改用中文')
    await restored.get('form').trigger('submit')
    await flushPromises()
    expect(send.mock.calls[1].slice(0, 5)).toEqual(send.mock.calls[0].slice(0, 5))
    expect(restored.text()).toContain('原任务已收到补充')
  },
)

it.each(['unmount', 'account', 'timeout'])('never posts after a restored target read is retired by %s', async mode => {
  vi.useFakeTimers()
  try {
    const send = vi.spyOn(agentRunsApi, 'sendQueuedFeedback').mockRejectedValue(new Error('lost'))
    const read = vi.spyOn(agentRunsApi, 'getRun').mockResolvedValue(activeRun())
    const first = await form()
    await first.get('form').trigger('submit')
    await flushPromises()
    first.unmount()
    let finish!: (value: ReturnType<typeof activeRun>) => void
    read.mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
    const restored = await form()
    await restored.get('form').trigger('submit')
    await restored.get('form').trigger('submit')
    if (mode === 'account') invalidateEnterpriseSessionCache()
    else if (mode === 'unmount') restored.unmount()
    else await vi.advanceTimersByTimeAsync(12_000)
    expect(read.mock.calls[1][1]?.aborted).toBe(true)
    finish(activeRun())
    await flushPromises()
    expect(send).toHaveBeenCalledOnce()
    expect(read).toHaveBeenCalledTimes(2)
    expect(Object.values(sessionStorage)).toEqual([send.mock.calls[0][3]])
  } finally {
    vi.useRealTimers()
  }
})

it('lets a returning user check status before retyping and checks again if the turn changes', async () => {
  const send = vi.spyOn(agentRunsApi, 'sendQueuedFeedback').mockRejectedValue(new Error('lost'))
  const read = vi.spyOn(agentRunsApi, 'getRun').mockResolvedValue(activeRun())
  const first = await form()
  await first.get('form').trigger('submit')
  await flushPromises()
  first.unmount()
  const restored = mount(QueuedTaskFeedback, { props })
  expect(read).toHaveBeenCalledOnce()
  await restored.findAll('button').find(b => b.text() === '重新核对原任务')!.trigger('click')
  await flushPromises()
  expect(read).toHaveBeenCalledTimes(2)
  expect(restored.text()).not.toContain('已收到补充')
  expect(restored.find('textarea').exists()).toBe(false)
  await restored.get('button').trigger('click')
  await restored.get('textarea').setValue('改用中文')
  read.mockResolvedValueOnce({ ...activeRun(), feedback_target: { ...originalTarget, turn_id: 'later' } })
  await restored.get('form').trigger('submit')
  await flushPromises()
  expect(send).toHaveBeenCalledOnce()
  expect(restored.text()).toContain('暂时无法确认原会话和轮次')
})

it.each(['lost', 'recheck', 'retyped'])('recovers the exact durable feedback receipt after %s without a second POST', async mode => {
  const send = vi.spyOn(agentRunsApi, 'sendQueuedFeedback').mockRejectedValue(new Error('lost'))
  const read = vi.spyOn(agentRunsApi, 'getRun').mockImplementation(async (_run, _signal, id) => ({
    ...activeRun(), feedback_receipt: receipt(id || 'missing').feedback_receipt,
  }))
  if (mode !== 'lost') read.mockRejectedValueOnce(new Error('offline'))
  let wrapper = await form()
  await wrapper.get('form').trigger('submit')
  await flushPromises()
  if (mode !== 'lost') {
    wrapper.unmount()
    if (mode === 'recheck') {
      wrapper = mount(QueuedTaskFeedback, { props })
      await wrapper.findAll('button').find(b => b.text() === '重新核对原任务')!.trigger('click')
    } else {
      wrapper = await form()
      await wrapper.get('textarea').setValue('different draft')
      await wrapper.get('form').trigger('submit')
    }
    await flushPromises()
  }
  expect(send).toHaveBeenCalledOnce()
  expect(read).toHaveBeenLastCalledWith('parent', expect.any(AbortSignal), send.mock.calls[0][3])
  expect(wrapper.text()).toContain('原编号的补充已收到')
  expect(wrapper.find('form').exists()).toBe(false)
  expect(sessionStorage.length).toBe(0)
  if (mode === 'retyped') {
    await wrapper.get('button').trigger('click')
    expect(wrapper.get('textarea').element.value).toBe('different draft')
    expect(wrapper.get('textarea').element.readOnly).toBe(false)
  }
})

it.each(['wrong-id', 'blank-event', 'wrong-version', 'foreign-turn'])('does not confirm a %s status receipt', async mode => {
  const send = vi.spyOn(agentRunsApi, 'sendQueuedFeedback').mockRejectedValue(new Error('lost'))
  vi.spyOn(agentRunsApi, 'getRun').mockImplementation(async (_run, _signal, id) => ({
    ...activeRun(),
    feedback_target: mode === 'foreign-turn' ? { ...originalTarget, turn_id: 'foreign' } : originalTarget,
    feedback_receipt: {
      request_id: mode === 'wrong-id' ? 'other' : id || '',
      event_id: mode === 'blank-event' ? ' ' : 'evt',
      artifact_version: mode === 'wrong-version' ? { run_id: 'child', artifact_id: 'file', sha256: 'b'.repeat(64) } : undefined,
    },
  }))
  const wrapper = await form()
  await wrapper.get('form').trigger('submit')
  await flushPromises()
  expect(wrapper.text()).not.toContain('已收到')
  expect(Object.values(sessionStorage)).toEqual([send.mock.calls[0][3]])
})

it.each(['match', 'sha256', 'artifact_id', 'run_id', 'missing'])('only recovers the requested file version on GET (%s)', async mode => {
  const version = { run_id: 'child', artifact_id: 'report', sha256: 'a'.repeat(64) }
  const send = vi.spyOn(agentRunsApi, 'sendQueuedFeedback').mockRejectedValue(new Error('lost'))
  vi.spyOn(agentRunsApi, 'getRun').mockImplementation(async (_run, _signal, id) => ({
    ...activeRun(),
    feedback_receipt: {
      request_id: id || '', event_id: 'event',
      artifact_version: mode === 'missing' ? undefined : mode === 'match' ? version : { ...version, [mode]: 'b'.repeat(64) },
    },
  }))
  const wrapper = mount(QueuedTaskFeedback, { props: { ...props, artifactVersion: version } })
  await wrapper.get('button').trigger('click')
  await wrapper.get('textarea').setValue('只修改这份表')
  await wrapper.get('form').trigger('submit')
  await flushPromises()
  expect(send).toHaveBeenCalledOnce()
  expect(wrapper.text().includes('原编号的补充已收到')).toBe(mode === 'match')
  expect(sessionStorage.length).toBe(mode === 'match' ? 0 : 1)
})

it.each(['received', 'paused', 'completed', 'turn', 'session', 'offline', 'denied', 'event', 'version', 'id', 'damaged', 'contradictory'])(
  'checks an in-page retry against the latest original receipt and target (%s)', async mode => {
    const send = vi.spyOn(agentRunsApi, 'sendQueuedFeedback').mockRejectedValue(new Error('offline'))
    const read = vi.spyOn(agentRunsApi, 'getRun').mockResolvedValueOnce(activeRun()).mockResolvedValue(activeRun())
    const wrapper = await form()
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    const id = send.mock.calls[0][3]
    if (mode === 'offline' || mode === 'denied') read.mockRejectedValueOnce({ status: mode === 'offline' ? 503 : 403 })
    else read.mockResolvedValueOnce({
      ...activeRun(['paused', 'completed'].includes(mode) ? mode : 'running'),
      feedback_target: mode === 'damaged' ? undefined : {
        turn_id: mode === 'turn' ? 'other' : props.turnId,
        session_id: mode === 'session' ? 'other' : props.sessionId,
      },
      feedback_reconciliation_required: ['damaged', 'contradictory'].includes(mode),
      feedback_receipt: ['received', 'event', 'version', 'id', 'contradictory'].includes(mode) ? {
        request_id: mode === 'id' ? 'other' : id,
        event_id: mode === 'event' ? '  ' : 'evt',
        artifact_version: mode === 'version' ? { run_id: 'child', artifact_id: 'report', sha256: 'b'.repeat(64) } : undefined,
      } : undefined,
    })
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(send).toHaveBeenCalledOnce()
    expect(read).toHaveBeenLastCalledWith(props.runId, expect.any(AbortSignal), id)
    expect(wrapper.find('form').exists()).toBe(false)
    expect(wrapper.text().includes('原编号的补充已收到')).toBe(mode === 'received')
    if (mode === 'received') {
      expect(sessionStorage.length).toBe(0)
      await wrapper.get('button').trigger('click')
      expect(wrapper.get('textarea').element.value).toBe('')
      return
    }
    expect(Object.values(sessionStorage)).toEqual([id])
    if (['denied', 'completed'].includes(mode)) {
      expect(wrapper.find('button').exists()).toBe(false)
      return
    }
    expect(wrapper.get('button').text()).toBe('重新核对原任务')
    await wrapper.get('button').trigger('click')
    await flushPromises()
    expect(send).toHaveBeenCalledOnce()
    expect(wrapper.get('textarea').element.value).toBe('改用中文')
    expect(wrapper.get('textarea').element.readOnly).toBe(true)
  },
)
