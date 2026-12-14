import { describe, expect, it, vi, beforeEach } from 'vitest'

const apiMock = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  download: vi.fn(),
}))

vi.mock('./core', () => ({
  api: apiMock,
}))

import agentRunsApi from './agentRuns'
import { writeActiveExtensionModIdToStorage } from '@/utils/xcagiStorageKeys'

const controlOptions = { signal: expect.any(AbortSignal), timeoutMs: 15_000, retry: false }
const taskOptions = { ...controlOptions, timeoutMs: 30_000 }
const confirmed = { success: true, data: { run_id: 'run/1', status: 'running' } }

describe('agentRunsApi', () => {
  it('downloads artifacts through the authenticated client with encoded identities', async () => {
    await agentRunsApi.downloadArtifact('run/1', 'file/2')
    expect(apiMock.download).toHaveBeenCalledWith('/api/agent/runs/run%2F1/artifacts/file%2F2')
  })
  it('passes the download deadline through to the response body without a retry', async () => {
    const signal = new AbortController().signal
    await agentRunsApi.downloadArtifact('run/1', 'file/2', signal)
    expect(apiMock.download).toHaveBeenLastCalledWith('/api/agent/runs/run%2F1/artifacts/file%2F2', {}, {signal, retry: false})
  })
  beforeEach(() => {
    apiMock.get.mockReset().mockResolvedValue({ success: true })
    apiMock.post.mockReset().mockResolvedValue({ success: true })
    writeActiveExtensionModIdToStorage('')
  })

  it('creates an agent run', async () => {
    await agentRunsApi.createRun({
      message: '查产品',
      runtime_context: { source: 'test' },
    })

    expect(apiMock.post).toHaveBeenCalledWith('/api/agent/runs', {
      message: '查产品',
      runtime_context: { source: 'test' },
    })
  })

  it('records an observed low-risk tool run', async () => {
    const payload = {
      message: '查产品',
      tool_id: 'products',
      action: 'query',
      params: { keyword: '5003' },
      output: { success: true, data: [] },
    }
    const signal = new AbortController().signal
    await agentRunsApi.observeTool(payload, signal)
    expect(apiMock.post).toHaveBeenCalledWith('/api/agent/runs/observed-tool', payload, { signal, retry: false, timeoutMs: 15_000 })
  })

  it('continues an agent run', async () => {
    await agentRunsApi.continueRun('run/1', {
      approval_grant: 'signed-grant',
      runtime_context: { source: 'test' },
    })

    expect(apiMock.post).toHaveBeenCalledWith('/api/agent/runs/run%2F1/continue', {
      approval_grant: 'signed-grant',
      runtime_context: { source: 'test' },
    }, taskOptions)
  })

  it('keeps Mod approval and clarification bound to the original encoded run', async () => {
    const approval = { approval_grant: 'fresh-grant' }
    await agentRunsApi.continueRun('run/1', approval, 'business-mod')
    expect(apiMock.post).toHaveBeenCalledWith('/api/agent/runs/run%2F1/continue', approval, {
      ...taskOptions, headers: { 'X-XCAGI-Active-Mod-Id': 'business-mod' },
    })
    const clarification = { step_id: 'step-1', parameters: { customer: 'Acme' } }
    const denied = new Error('clarification rejected')
    apiMock.post.mockRejectedValueOnce(denied)
    await expect(agentRunsApi.answerClarification('run/1', clarification)).rejects.toBe(denied)
    expect(apiMock.post).toHaveBeenLastCalledWith('/api/agent/runs/run%2F1/clarification', clarification, controlOptions)
    expect(apiMock.post).toHaveBeenCalledTimes(2)
  })

  it('reads run detail, list, and events', async () => {
    await agentRunsApi.getRun('run/1')
    await agentRunsApi.listRuns({ limit: 10 })
    await agentRunsApi.listEvents('run/1', { after_event_id: 'evt_1' })

    expect(apiMock.get).toHaveBeenCalledWith('/api/agent/runs/run%2F1', {}, { timeoutMs: 30_000, quiet: true })
    expect(apiMock.get).toHaveBeenCalledWith('/api/agent/runs', { limit: 10 }, { timeoutMs: 30_000, quiet: true })
    expect(apiMock.get).toHaveBeenCalledWith('/api/agent/runs/run%2F1/events', {
      after_event_id: 'evt_1',
    }, { timeoutMs: 30_000, quiet: true })
    expect(agentRunsApi.eventStreamPath('run/1', 'evt/1')).toBe('/api/agent/runs/run%2F1/events/stream?after_event_id=evt%2F1')
  })

  it('reads and archives durable tasks', async () => {
    await agentRunsApi.listTasks({ limit: 25, include_archived: false })
    await agentRunsApi.getTask('task-1')
    await agentRunsApi.markTaskRead('task/1', 'observed-1')
    await agentRunsApi.getTaskRuntime()
    apiMock.post.mockResolvedValueOnce({ success: true, data: { task_id: 'task-1', archived_at: '2026-12-08T01:02:03Z' } })
    await agentRunsApi.archiveTask('task-1')

    expect(apiMock.get).toHaveBeenCalledWith('/api/agent/tasks', {
      limit: 25,
      include_archived: false,
    }, { timeoutMs: 30000, quiet: true })
    expect(apiMock.get).toHaveBeenCalledWith('/api/agent/tasks/task-1', {}, { timeoutMs: 30_000, quiet: true, retry: false })
    expect(apiMock.post).toHaveBeenCalledWith('/api/agent/tasks/task%2F1/read', { observed_version: 'observed-1' }, controlOptions)
    expect(apiMock.get).toHaveBeenCalledWith('/api/agent/task-runtime', {}, { timeoutMs: 30_000, quiet: true, retry: false })
    expect(apiMock.post).toHaveBeenCalledWith('/api/agent/tasks/task-1/archive', {}, controlOptions)
    expect(agentRunsApi.taskEventStreamPath()).toBe('/api/agent/tasks/events/stream')
  })

  it.each([
    { success: false, data: { task_id: 'task-1', archived_at: 'now' } },
    { success: true, data: { task_id: 'other', archived_at: 'now' } },
    { success: true, data: { task_id: 'task-1', archived_at: '' } },
    { success: true },
  ])('requires a confirmed archive of the requested task', async response => {
    apiMock.post.mockResolvedValueOnce(response)
    await expect(agentRunsApi.archiveTask('task-1')).rejects.toThrow('归档回执')
  })

  it('binds delivery review and explicit acceptance to one version and the current Mod', async () => {
    writeActiveExtensionModIdToStorage('customer-mod')
    const url = '/api/agent/tasks/task%2F1/delivery'
    const body = { decision: 'reject' as const, request_id: 'acceptance-1', manifest_sha256: 'a'.repeat(64), notes: '缺少库存明细' }
    await agentRunsApi.getTaskDelivery('task/1')
    await agentRunsApi.decideTaskDelivery('task/1', body)
    const options = { signal: expect.any(AbortSignal), retry: false, timeoutMs: 30_000, quiet: true, headers: { 'X-XCAGI-Active-Mod-Id': 'customer-mod' } }
    expect(apiMock.get).toHaveBeenCalledWith(url, {}, options)
    expect(apiMock.post).toHaveBeenCalledExactlyOnceWith(url, body, options)
    expect(apiMock.post.mock.calls.some(([path]) => String(path).endsWith('/read'))).toBe(false)
  })

  it('preserves empty filters and resumes without fabricating a context or stream cursor', async () => {
    await agentRunsApi.listTasks()
    await agentRunsApi.listRuns()
    await agentRunsApi.listEvents('run/1')
    apiMock.post.mockResolvedValueOnce(confirmed)
    await agentRunsApi.resumeRun('run/1')
    expect(apiMock.get).toHaveBeenCalledWith('/api/agent/tasks', {}, { timeoutMs: 30000, quiet: true })
    expect(apiMock.get).toHaveBeenCalledWith('/api/agent/runs', {}, { timeoutMs: 30000, quiet: true })
    expect(apiMock.get).toHaveBeenCalledWith('/api/agent/runs/run%2F1/events', {}, { timeoutMs: 30000, quiet: true })
    expect(apiMock.post).toHaveBeenCalledWith('/api/agent/runs/run%2F1/resume', { runtime_context: {} }, controlOptions)
    expect(agentRunsApi.eventStreamPath('run/1')).toBe('/api/agent/runs/run%2F1/events/stream')
  })

  it('forwards the workspace dispatch signal with transport retries disabled', async () => {
    const payload = { task_id: 'employee-1', title: '核对', tool_id: 'employee', action: 'execute', params: {} }
    const { signal } = new AbortController()
    await agentRunsApi.createTask(payload, signal)
    expect(apiMock.post).toHaveBeenCalledExactlyOnceWith('/api/agent/tasks', payload, { signal, retry: false })
  })

  it('preserves queued admission and rejected clarification receipts without resubmitting', async () => {
    const admission = { success: true, data: { task_id: 'task-1', status: 'queued', approval_status: 'pending' } }
    const rejected = { success: false, message: 'Original run was cancelled' }
    apiMock.post.mockResolvedValueOnce(admission).mockResolvedValueOnce(rejected)
    const payload = {
      task_id: 'task-1', title: '订单核对', tool_id: 'orders', action: 'query', params: { order_id: 'order-1' },
      runtime_context: { source: 'workspace' },
    }
    expect(await agentRunsApi.createTask(payload)).toBe(admission)
    const answer = { step_id: 'step/1', parameters: { customer_id: 'customer-1' } }
    expect(await agentRunsApi.answerClarification('run/1', answer)).toBe(rejected)
    expect(apiMock.post.mock.calls).toEqual([
      ['/api/agent/tasks', payload, taskOptions],
      ['/api/agent/runs/run%2F1/clarification', answer, controlOptions],
    ])
  })

  it('sends queued feedback with the originating turn and Mod on both submit and readback', async () => {
    writeActiveExtensionModIdToStorage('customer-mod')
    const url = '/api/agent/runs/run%2F1'
    const headers = { 'X-XCAGI-Active-Mod-Id': 'customer-mod' }
    const signal = new AbortController().signal
    await agentRunsApi.sendQueuedFeedback('run/1', 'original-turn', '补充要求', 'feedback-1', undefined, signal)
    await agentRunsApi.getRun('run/1')
    await agentRunsApi.getRun('run/1', signal, 'feedback-1')
    expect(apiMock.get).toHaveBeenCalledWith(url, { feedback_request_id: 'feedback-1' },
      { timeoutMs: 30_000, quiet: true, headers, signal })
    expect(apiMock.post).toHaveBeenCalledExactlyOnceWith(url + '/resume',
      { request_id: 'feedback-1', message: '补充要求', runtime_context: { queued_feedback_for_turn: 'original-turn' } },
      { timeoutMs: 15_000, quiet: true, retry: false, signal, headers })
    expect(apiMock.get).toHaveBeenCalledWith(url, {}, { timeoutMs: 30_000, quiet: true, headers })
  })

  it('sends the original file identity without client-supplied names, paths or scope', async () => {
    const version = { run_id: 'original-child', artifact_id: 'version-1', sha256: 'a'.repeat(64) }
    await agentRunsApi.sendQueuedFeedback('parent', 'turn', '更改列宽', 'request', version)
    expect(apiMock.post.mock.calls[0][1]).toEqual({
      request_id: 'request', message: '更改列宽',
      runtime_context: { queued_feedback_for_turn: 'turn', artifact_version: version },
    })
  })

  it.each(['pauseRun', 'cancelRun', 'retryRun', 'resumeRun', 'archiveTask'] as const)(
    'bounds %s even when the adapter ignores cancellation and never replays it', async command => {
      vi.useFakeTimers()
      try {
        let resolve!: (value: unknown) => void
        apiMock.post.mockReturnValueOnce(new Promise(r => { resolve = r }))
        const outcome = agentRunsApi[command]('run/1').catch(error => error)
        await vi.advanceTimersByTimeAsync(15_000)
        expect(apiMock.post.mock.calls[0][2]?.signal?.aborted).toBe(true)
        expect((await outcome).message).toContain('勿重复提交')
        resolve(confirmed)
        await vi.runAllTimersAsync()
        expect(apiMock.post).toHaveBeenCalledOnce()
      } finally {
        vi.useRealTimers()
      }
    },
  )

  it.each([
    { success: true },
    { data: confirmed.data },
    { success: true, data: { run_id: 'another', status: 'paused' } },
    { success: true, data: { run_id: 'run/1', status: ' ' } },
  ])('does not confirm an unrelated or incomplete receipt', async receipt => {
    apiMock.post.mockResolvedValueOnce(receipt)
    await expect(agentRunsApi.pauseRun('run/1')).rejects.toThrow('核对')
    expect(apiMock.post).toHaveBeenCalledOnce()
  })

  it('keeps explicit rejection and accepts a new run on retry', async () => {
    const rejected = { success: false, message: '任务已结束' }
    const next = { success: true, data: { run_id: 'next', status: 'queued', task_id: 'task' } }
    apiMock.post.mockResolvedValueOnce(rejected).mockResolvedValueOnce(next)
    expect(await agentRunsApi.cancelRun('run/1')).toEqual(rejected)
    expect(await agentRunsApi.retryRun('run/1')).toEqual(next)
  })

  it('controls agent run lifecycle', async () => {
    apiMock.post.mockResolvedValue(confirmed)
    await agentRunsApi.pauseRun('run/1')
    await agentRunsApi.resumeRun('run/1', { source: 'resume-test' })
    await agentRunsApi.retryRun('run/1')
    await agentRunsApi.cancelRun('run/1')

    expect(apiMock.post).toHaveBeenCalledWith('/api/agent/runs/run%2F1/pause', {}, controlOptions)
    expect(apiMock.post).toHaveBeenCalledWith('/api/agent/runs/run%2F1/resume', {
      runtime_context: { source: 'resume-test' },
    }, controlOptions)
    expect(apiMock.post).toHaveBeenCalledWith('/api/agent/runs/run%2F1/retry', {}, controlOptions)
    expect(apiMock.post).toHaveBeenCalledWith('/api/agent/runs/run%2F1/cancel', {}, controlOptions)
  })

  it('requests read-only result verification without treating transport success as acceptance', async () => {
    const response = { success: true, verification: { status: 'inconclusive', accepted: false, steps: [] } }
    apiMock.post.mockResolvedValueOnce(response)

    expect(await agentRunsApi.verifyRun('run/1')).toBe(response)
    expect(apiMock.post).toHaveBeenCalledWith('/api/agent/runs/run%2F1/verify', {}, { signal: expect.any(AbortSignal), retry: false, timeoutMs: 30_000, quiet: true, headers: {} })
    expect(apiMock.post).toHaveBeenCalledTimes(1)
  })

  it('binds a verification request to the current Mod through the existing authenticated client', async () => {
    writeActiveExtensionModIdToStorage('business-mod')
    await agentRunsApi.verifyRun('run-1')
    expect(apiMock.post).toHaveBeenCalledWith('/api/agent/runs/run-1/verify', {}, {
      signal: expect.any(AbortSignal), retry: false, timeoutMs: 30_000, quiet: true, headers: { 'X-XCAGI-Active-Mod-Id': 'business-mod' },
    })
  })

  it('covers artifact url download, task creation, read marking, and clarification submission', async () => {
    await agentRunsApi.downloadArtifactUrl('/api/agent/runs/r1/artifacts/a1')
    await agentRunsApi.createTask({ title: 't', tool_id: 'orders', action: 'create', params: {} })
    await agentRunsApi.markTaskRead('task/1', 'observed-1')
    await agentRunsApi.answerClarification('run/1', { step_id: 's1', parameters: { ok: true } })

    expect(apiMock.download).toHaveBeenCalledWith('/api/agent/runs/r1/artifacts/a1')
    expect(apiMock.post).toHaveBeenCalledWith('/api/agent/tasks', {
      title: 't', tool_id: 'orders', action: 'create', params: {},
    }, taskOptions)
    expect(apiMock.post).toHaveBeenCalledWith('/api/agent/tasks/task%2F1/read', { observed_version: 'observed-1' }, controlOptions)
    expect(apiMock.post).toHaveBeenCalledWith('/api/agent/runs/run%2F1/clarification', {
      step_id: 's1', parameters: { ok: true },
    }, controlOptions)
  })
})

describe('task result receipt deadlines', () => {
  it.each([
    ['create', () => agentRunsApi.createTask({ title: '任务', tool_id: 'orders', action: 'query', params: {} }), 30_000],
    ['continue', () => agentRunsApi.continueRun('run', { approval_grant: 'original' }), 30_000],
    ['clarification', () => agentRunsApi.answerClarification('run', { step_id: 's', parameters: {} }), 15_000],
    ['read', () => agentRunsApi.markTaskRead('task', 'version'), 15_000],
    ['delivery', () => agentRunsApi.getTaskDelivery('task'), 30_000],
    ['decision', () => agentRunsApi.decideTaskDelivery('task', {
      decision: 'accept', request_id: 'once', manifest_sha256: 'a'.repeat(64), notes: '',
    }), 30_000],
    ['verification', () => agentRunsApi.verifyRun('run'), 30_000],
  ] as const)('bounds %s even when the adapter ignores cancellation', async (name, call, limit) => {
    vi.useFakeTimers()
    try {
      apiMock.get.mockReset()
      apiMock.post.mockReset()
      const adapter = name === 'delivery' ? apiMock.get : apiMock.post
      let resolve!: (value: unknown) => void
      adapter.mockReturnValueOnce(new Promise(done => { resolve = done }))
      const success = vi.fn()
      const failure = vi.fn()
      const pending = call().then(success, failure)
      await vi.advanceTimersByTimeAsync(limit - 1)
      expect(failure).not.toHaveBeenCalled()
      await vi.advanceTimersByTimeAsync(1)
      expect(failure).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({ message: expect.stringContaining('超时') }))
      expect(adapter.mock.calls[0][2].signal.aborted).toBe(true)
      resolve({ success: true })
      await pending
      expect(success).not.toHaveBeenCalled()
      expect(apiMock.get.mock.calls.length + apiMock.post.mock.calls.length).toBe(1)
    } finally {
      vi.useRealTimers()
    }
  })
})
