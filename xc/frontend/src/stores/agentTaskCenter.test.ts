vi.mock('@/utils/authenticatedEventStream', () => ({
  AuthenticatedEventStream: class {
    constructor(url: string) {
      return new EventSource(url)
    }
  },
}))
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'

const apiMock = vi.hoisted(() => ({
  listTasks: vi.fn(),
  getTaskRuntime: vi.fn(),
  getTask: vi.fn(),
  getRun: vi.fn(),
  continueRun: vi.fn(),
  pauseRun: vi.fn(),
  cancelRun: vi.fn(),
  resumeRun: vi.fn(),
  retryRun: vi.fn(),
  archiveTask: vi.fn(),
  markTaskRead: vi.fn(),
  taskEventStreamPath: vi.fn(() => '/api/agent/tasks/events/stream'),
}))

vi.mock('@/api/agentRuns', () => ({ default: apiMock }))
vi.mock('@/api/core', () => ({ buildFullApiUrl: (path: string) => path }))

import { useAgentTaskCenterStore } from './agentTaskCenter'
import { resolveWorkspaceTaskMessageSource } from '@/composables/useRoutedTaskWorkspace'
import { APPROVAL_GRANT_MISSING_MESSAGE } from '@/api/agentRunApproval'
import type { AgentTaskProgress } from '@/api/agentRuns'

const task = {
  task_id: 'task-1',
  user_id: 'owner',
  title: '并发库存核对',
  source: 'agent',
  task_type: 'agent',
  status: 'waiting_user',
  attempt: 1,
  run_count: 1,
  active_run_id: 'run-1',
  capabilities: {
    approve: true,
    pause: true,
    cancel: true,
    retry: true,
    resume: true,
    evidence: true,
  },
  active_run: { run_id: 'run-1', user_id: 'owner', message: '核对库存', status: 'waiting_user' },
}

const fileProgress: AgentTaskProgress = {
  basis: 'files',
  percent: 62,
  completed_units: 13,
  settled_units: 13,
  total_units: 21,
  current_unit: 14,
  stage: '结果待核对',
  detail: '13/21 份已完成 · 已确认写入 141 行',
  status: 'blocked',
  attempt: 1,
  indeterminate: false,
  updated_at: '2026-11-19T12:00:00Z',
}
const stepProgress: AgentTaskProgress = { ...fileProgress, basis: 'steps', percent: 99, stage: '已阻断' }

const queuedConflict = {
  status: 409,
  data: {
    success: false, error_code: 'binding_conflict',
    data: { run_id: 'run-1', status: 'queued' },
    execution: { run_id: 'run-1', state: 'queued', task_id: 'task-1' },
    runtime_result: { ok: false, run_id: 'run-1', error_code: 'binding_conflict' },
  },
}

describe('agent task center store', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
    apiMock.getTask.mockReset()
    apiMock.retryRun.mockReset()
    apiMock.listTasks.mockResolvedValue({ success: true, data: [task] })
    apiMock.getTaskRuntime.mockResolvedValue({
      success: true,
      data: { running: true, max_workers: 4, active_count: 2 },
    })
    apiMock.getTask.mockResolvedValue({ success: true, data: task })
    apiMock.getRun.mockResolvedValue({
      success: true,
      data: task.active_run,
      approval: { grant: 'grant-1' },
    })
    apiMock.continueRun.mockResolvedValue({
      success: true,
      data: { ...task.active_run, status: 'queued' },
    })
    apiMock.pauseRun.mockResolvedValue({ success: true, data: task.active_run })
    apiMock.cancelRun.mockResolvedValue({ success: true, data: task.active_run })
    apiMock.resumeRun.mockResolvedValue({ success: true, data: task.active_run })
    apiMock.retryRun.mockResolvedValue({ success: true, data: task.active_run })
    apiMock.archiveTask.mockResolvedValue({ success: true, data: task })
    apiMock.markTaskRead.mockResolvedValue({
      success: true,
      data: { ...task, attention_state: '', unread_count: 0 },
    })
  })

  afterEach(() => {
    vi.unstubAllGlobals()
  })

  it('retains existing tasks when the server returns an unsuccessful envelope', async () => {
    const store = useAgentTaskCenterStore()
    await store.refresh()
    apiMock.listTasks.mockResolvedValueOnce({ success: false, data: [] })
    await store.refresh()
    expect(store.tasks).toHaveLength(1)
    expect(store.error).toContain('任务状态读取失败')
    await store.refresh()
    expect(store.error).toBe('')
  })

  it.each(['timeout', 'scope'])('releases a stalled control preflight on %s without dispatching late', async reason => {
    vi.useFakeTimers()
    try {
      const store = useAgentTaskCenterStore()
      let reply!: (value: unknown) => void
      apiMock.getTask.mockReturnValueOnce(new Promise(resolve => { reply = resolve }))
      const pending = store.controlTask(task.task_id, 'retry')
      expect(store.actionPending).toBe('retry')
      if (reason === 'scope') store.restartForScope()
      else await vi.advanceTimersByTimeAsync(12_000)
      expect(store.actionPending).toBe('')
      expect(apiMock.getTask.mock.calls[0][2].aborted).toBe(true)
      await pending
      expect(store.error).toBe(reason === 'scope' ? '' : '操作前任务详情读取超时，请重试')
      reply({ success: true, data: task })
      await vi.advanceTimersByTimeAsync(0)
      expect(apiMock.retryRun).not.toHaveBeenCalled()
      expect(apiMock.listTasks).not.toHaveBeenCalled()
    } finally {
      vi.useRealTimers()
    }
  })

  it('counts metadata-only uncertain receipts as attention without changing their stored status', async () => {
    const summary = { ...task, status: 'completed', active_run: undefined, metadata: { reconciliation_required: true } }
    apiMock.listTasks.mockResolvedValueOnce({ success: true, data: [summary] })
    const store = useAgentTaskCenterStore()
    await store.refresh()
    expect(store.tasks[0].status).toBe('completed')
    expect(store.attentionCount).toBe(1)
    expect(store.approvalCount).toBe(0)
  })

  it('requires verification if the target changed during approval', async () => {
    const store = useAgentTaskCenterStore()
    await store.openTask('task-1')
    apiMock.getRun.mockResolvedValueOnce({ data: { run_id: 'other' } })
    await store.control('approve')
    expect(apiMock.continueRun).not.toHaveBeenCalled()
    expect(store.error).toContain('审批')
    expect(store.stale).toBe(true)
    expect(store.actionPending).toBe('')
  })

  it('loads independent task state and approves through the durable run contract', async () => {
    apiMock.listTasks.mockResolvedValueOnce({ success: true, data: [{ ...task, approval_status: 'pending' }] })
    const store = useAgentTaskCenterStore()
    await store.refresh()

    expect(store.tasks).toHaveLength(1)
    expect(store.attentionCount).toBe(1)
    expect(store.approvalCount).toBe(1)
    expect(store.unreadCount).toBe(0)
    expect(store.runtime).toEqual({ running: true, max_workers: 4, active_count: 2 })

    await store.openTask('task-1')
    store.showTaskList()
    expect(store.selectedTaskId).toBe('')
    expect(store.selectedTask).toBeNull()

    await store.openTask('task-1')
    await store.control('approve')

    expect(apiMock.getRun).toHaveBeenCalledWith('run-1')
    expect(apiMock.continueRun).toHaveBeenCalledWith('run-1', { approval_grant: 'grant-1' })
    expect(apiMock.listTasks).toHaveBeenCalledTimes(2)
    expect(apiMock.getTask).toHaveBeenCalledTimes(4)
  })

  it('counts actual approvals separately from input, verification and delivery waits', async () => {
    apiMock.listTasks.mockResolvedValueOnce({ success: true, data: [
      { ...task, task_id: 'approval', approval_status: 'pending' },
      { ...task, task_id: 'input', attention_state: 'input_required', approval_status: 'not_required' },
      { ...task, task_id: 'legacy', approval_status: undefined },
      { ...task, task_id: 'auth', status: 'waiting_auth' },
      { ...task, task_id: 'verification', status: 'blocked', execution_status: 'completed', verification_status: 'pending' },
      { ...task, task_id: 'delivery', status: 'completed', execution_status: 'completed', verification_status: 'passed', delivery_status: 'failed' },
    ] })
    const store = useAgentTaskCenterStore()
    await store.refresh()
    expect(store.approvalCount).toBe(1)
    expect(store.attentionCount).toBe(6)
    expect(store.tasks.find(item => item.task_id === 'delivery')?.execution_status).toBe('completed')
  })

  it.each(['blocked', 'unknown'])('preserves verified file progress across coarse %s snapshots for the same run only', async (status) => {
    class FakeEventSource {
      static instances: FakeEventSource[] = []
      listeners = new Map<string, (event: MessageEvent) => void>()
      onerror: (() => void) | null = null
      closed = false

      constructor(public url: string) {
        FakeEventSource.instances.push(this)
      }

      addEventListener(type: string, listener: (event: MessageEvent) => void): void {
        this.listeners.set(type, listener)
      }

      emit(type: string, data: unknown): void {
        this.listeners.get(type)?.(new MessageEvent(type, { data: JSON.stringify(data) }))
      }

      close(): void {
        this.closed = true
      }
    }
    vi.stubGlobal('EventSource', FakeEventSource)
    const store = useAgentTaskCenterStore()
    apiMock.listTasks.mockResolvedValueOnce({ success: true, data: [{ ...task, progress: fileProgress }] })

    store.start()
    await vi.waitFor(() => expect(FakeEventSource.instances).toHaveLength(1))
    await vi.waitFor(() => expect(store.tasks[0]?.progress).toEqual(fileProgress))
    const connection = FakeEventSource.instances[0]
    connection.emit('task.snapshot', [{ ...task, status, progress: stepProgress }])
    expect(store.tasks[0]).toMatchObject({ status, progress: fileProgress })
    expect(store.attentionCount).toBe(1)
    expect(store.approvalCount).toBe(0)

    const laterProgress = { ...fileProgress, percent: 67, updated_at: '2026-11-19T12:00:01Z' }
    connection.emit('task.snapshot', [{ ...task, status, progress: laterProgress }])
    connection.emit('task.snapshot', [{ ...task, status, progress: fileProgress }])
    expect(store.tasks[0].progress).toEqual(laterProgress)

    connection.emit('task.snapshot', [
      { ...task, active_run_id: 'run-2', status: 'completed', attention_state: 'result_unread', progress: stepProgress },
    ])

    expect(connection.url).toBe('/api/agent/tasks/events/stream')
    expect(store.connected).toBe(true)
    expect(store.tasks[0].status).toBe('completed')
    expect(store.tasks[0].progress).toEqual(stepProgress)
    expect(store.attentionCount).toBe(0)
    expect(store.approvalCount).toBe(0)
    expect(store.unreadCount).toBe(1)
    store.stop()
    expect(FakeEventSource.instances[0].closed).toBe(true)
  })

  it('drops the previous tenant snapshot and reconnects after a scope change', async () => {
    class FakeEventSource {
      static instances: FakeEventSource[] = []
      listeners = new Map<string, (event: MessageEvent) => void>()
      onerror: (() => void) | null = null
      closed = false

      constructor(public url: string) {
        FakeEventSource.instances.push(this)
      }

      addEventListener(type: string, listener: (event: MessageEvent) => void): void {
        this.listeners.set(type, listener)
      }

      close(): void {
        this.closed = true
      }
    }
    vi.stubGlobal('EventSource', FakeEventSource)
    const store = useAgentTaskCenterStore()
    store.start()
    await vi.waitFor(() => expect(FakeEventSource.instances).toHaveLength(1))
    await vi.waitFor(() => expect(store.tasks).toHaveLength(1))
    expect(store.tasks).toHaveLength(1)
    const priorRefreshCount = apiMock.listTasks.mock.calls.length

    apiMock.listTasks.mockResolvedValueOnce({ success: true, data: [] })
    store.restartForScope()

    expect(FakeEventSource.instances[0].closed).toBe(true)
    expect(store.tasks).toEqual([])
    await vi.waitFor(() => expect(FakeEventSource.instances).toHaveLength(2))
    await vi.waitFor(() => expect(apiMock.listTasks).toHaveBeenCalledTimes(priorRefreshCount + 1))
    store.stop()
  })

  it('persists result read state and updates the workspace list snapshot', async () => {
    const store = useAgentTaskCenterStore()
    apiMock.listTasks.mockResolvedValueOnce({
      success: true,
      data: [{ ...task, status: 'completed', attention_state: 'result_unread', unread_count: 1, progress: fileProgress }],
    })
    apiMock.markTaskRead.mockResolvedValueOnce({
      success: true,
      data: { ...task, result_read_version: 'observed-1', attention_state: '', unread_count: 0, progress: stepProgress },
    })
    await store.refresh()
    await store.openTask('task-1')
    expect(store.unreadCount).toBe(1)

    await store.markTaskRead('task-1', 'observed-1')

    expect(apiMock.markTaskRead).toHaveBeenCalledWith('task-1', 'observed-1')
    expect(store.tasks[0].attention_state).toBe('')
    expect(store.tasks[0].progress).toEqual(fileProgress)
    expect(store.selectedTask?.progress).toEqual(fileProgress)
    expect(store.unreadCount).toBe(0)
  })

  it('stops the workspace after an unauthorized list or stream and stays stopped', async () => {
    class FakeEventSource {
      static instances: FakeEventSource[] = []
      listeners = new Map<string, () => void>()
      onerror: (() => void) | null = null
      closed = false
      constructor(public url: string) {
        FakeEventSource.instances.push(this)
      }
      addEventListener(type: string, listener: () => void): void {
        this.listeners.set(type, listener)
      }
      emit(type: string): void {
        this.listeners.get(type)?.()
      }
      close(): void {
        this.closed = true
      }
    }
    vi.stubGlobal('EventSource', FakeEventSource)
    const store = useAgentTaskCenterStore()
    apiMock.listTasks.mockRejectedValueOnce(Object.assign(new Error('unauthorized'), { status: 401 }))
    await store.refresh()
    expect(store.tasks).toEqual([])
    expect(store.error).toBe('')
    apiMock.listTasks.mockRejectedValueOnce(Object.assign(new Error('unauthorized'), { status: 403 }))
    await store.refresh()
    expect(apiMock.listTasks).toHaveBeenCalledTimes(2)

    store.resumeAfterLogin()
    await vi.waitFor(() => expect(FakeEventSource.instances.length).toBeGreaterThan(0))
    const stream = FakeEventSource.instances.at(-1)!
    stream.emit('stream.unauthorized')
    stream.emit('stream.unauthorized')
    expect(stream.closed).toBe(true)
    expect(store.tasks).toEqual([])
    store.start()
    expect(FakeEventSource.instances.at(-1)).toBe(stream)
    store.resumeAfterLogin()
    store.stop()
  })

  it('handles refresh and detail failures without losing durable state', async () => {
    const store = useAgentTaskCenterStore()
    apiMock.listTasks.mockRejectedValueOnce(new Error('任务加载失败'))
    await store.refresh()
    expect(store.error).toBe('任务加载失败')
    expect(store.loading).toBe(false)

    await store.refreshDetail()
    expect(apiMock.getTask).not.toHaveBeenCalled()
    store.selectedTaskId = 'missing-task'
    apiMock.getTask.mockRejectedValueOnce('offline')
    await store.refreshDetail()
    expect(store.error).toBe('工作区列表暂时不可用')
  })

  it('keeps detail failure separate from a successful list refresh and allows read-only recovery', async () => {
    const store = useAgentTaskCenterStore()
    await store.refresh()
    apiMock.getTask.mockRejectedValueOnce(new Error('详情读取超时'))
    await store.openTask(task.task_id)
    expect(store.selectedDetailRead).toEqual({ taskId: task.task_id, status: 'failed', message: '详情读取超时' })
    await store.refresh()
    expect(store.error).toBe('')
    expect(store.selectedDetailRead.status).toBe('failed')
    expect(store.tasks).toHaveLength(1)
    await store.refreshDetail()
    expect(store.selectedDetailRead.status).toBe('ready')
    expect(apiMock.retryRun).not.toHaveBeenCalled()
  })

  it('keeps an original detail request when a limited list omits the selected task', async () => {
    const store = useAgentTaskCenterStore()
    apiMock.listTasks.mockResolvedValue({ success: true, data: [] })
    let failRead!: (error: Error) => void
    apiMock.getTask.mockImplementationOnce(() => new Promise((_resolve, reject) => { failRead = reject }))
    const pending = store.openTask(task.task_id)

    await store.refresh()
    expect(store.selectedDetailRead.status).toBe('loading')
    failRead(new Error('详情读取超时'))
    await pending
    await store.refresh()
    expect(store.selectedDetailRead).toEqual({ taskId: task.task_id, status: 'failed', message: '详情读取超时' })

    await store.refreshDetail()
    expect(store.selectedTask?.task_id).toBe(task.task_id)
    expect(store.selectedDetailRead.status).toBe('ready')
    expect(apiMock.getTask.mock.calls).toEqual([
      [task.task_id, undefined, expect.any(AbortSignal)],
      [task.task_id, undefined, expect.any(AbortSignal)],
    ])
    expect(apiMock.retryRun).not.toHaveBeenCalled()
  })

  it('shares the first read deadline with a recheck after the list advances', async () => {
    vi.useFakeTimers()
    try {
      const store = useAgentTaskCenterStore()
      let release!: (value: unknown) => void
      let late!: (value: unknown) => void
      apiMock.getTask.mockReturnValueOnce(new Promise(resolve => { release = resolve }))
        .mockReturnValueOnce(new Promise(resolve => { late = resolve }))
      const pending = store.openTask(task.task_id)
      const next = { ...task, attempt: 2, active_run_id: 'run-2', active_run: { ...task.active_run, run_id: 'run-2' } }
      apiMock.listTasks.mockResolvedValueOnce({ success: true, data: [next] })
      await store.refresh()
      await vi.advanceTimersByTimeAsync(11_000)
      release({ success: true, data: task })
      await vi.advanceTimersByTimeAsync(0)
      expect(apiMock.getTask).toHaveBeenCalledTimes(2)
      expect(apiMock.getTask.mock.calls[1][2]).toBe(apiMock.getTask.mock.calls[0][2])
      await vi.advanceTimersByTimeAsync(1000)
      expect(apiMock.getTask.mock.calls[1][2].aborted).toBe(true)
      await pending
      expect(store.selectedDetailRead.status).toBe('failed')
      late({ success: true, data: next })
      await vi.advanceTimersByTimeAsync(0)
      expect(store.selectedDetailRead.status).toBe('failed')
      expect(apiMock.retryRun).not.toHaveBeenCalled()
    } finally {
      vi.useRealTimers()
    }
  })

  it('releases stalled reads even if the transport ignores cancellation, then ignores late results', async () => {
    vi.useFakeTimers()
    try {
      const store = useAgentTaskCenterStore()
      let oldList!: (value: unknown) => void
      let oldDetail!: (value: unknown) => void
      apiMock.listTasks.mockReturnValueOnce(new Promise(resolve => { oldList = resolve }))
      apiMock.getTask.mockReturnValueOnce(new Promise(resolve => { oldDetail = resolve }))
      const pending = Promise.all([store.refresh(), store.openTask(task.task_id)])
      await vi.advanceTimersByTimeAsync(30_000)
      await pending
      expect(store.loading).toBe(false)
      expect(store.stale).toBe(true)
      expect(store.selectedDetailRead).toMatchObject({ status: 'failed', message: '任务详情读取超时，请重试' })
      expect(apiMock.listTasks.mock.calls[0][1].aborted).toBe(true)
      expect(apiMock.getTask.mock.calls[0][2].aborted).toBe(true)
      await Promise.all([store.refresh(), store.refreshDetail()])
      oldList({ success: true, data: [] })
      oldDetail({ success: true, data: { ...task, title: '过期详情' } })
      await vi.advanceTimersByTimeAsync(0)
      expect(store.tasks).toHaveLength(1)
      expect(store.selectedTask?.title).toBe(task.title)
      expect(store.selectedDetailRead.status).toBe('ready')
      expect(apiMock.retryRun).not.toHaveBeenCalled()
    } finally {
      vi.useRealTimers()
    }
  })

  it('rejects mismatched detail identities and ignores late failures after selection changes', async () => {
    const store = useAgentTaskCenterStore()
    store.selectedTaskId = 'other-task'
    await store.refreshDetail()
    expect(store.selectedDetailRead.status).toBe('failed')
    expect(store.selectedTask).toBeNull()

    let rejectOld!: (error: Error) => void
    apiMock.getTask.mockImplementationOnce(() => new Promise((_resolve, reject) => { rejectOld = reject }))
    const old = store.refreshDetail()
    expect(store.selectedDetailRead.status).toBe('loading')
    store.showTaskList()
    expect(apiMock.getTask.mock.calls.at(-1)?.[2].aborted).toBe(true)
    store.selectedTaskId = task.task_id
    await store.refreshDetail()
    expect(store.selectedDetailRead.status).toBe('ready')
    rejectOld(new Error('旧任务超时'))
    await old
    expect(store.selectedDetailRead.status).toBe('ready')
    expect(store.selectedTask?.task_id).toBe(task.task_id)
    store.restartForScope()
    expect(store.selectedDetailRead.status).toBe('idle')
  })

  it.each([403, 404, 500])('settles a detail HTTP %i and recovers via GET without replay', async status => {
    const store = useAgentTaskCenterStore()
    apiMock.getTask.mockRejectedValueOnce(Object.assign(new Error(`HTTP ${status}`), { status }))
    await store.openTask(task.task_id)
    expect(store.selectedDetailRead).toEqual({ taskId: task.task_id, status: 'failed', message: `HTTP ${status}` })
    await store.refreshDetail()
    expect(store.selectedDetailRead.status).toBe('ready')
    expect(apiMock.retryRun).not.toHaveBeenCalled()
  })

  it.each([{ ...task, snapshot_only: true }, { task_id: task.task_id, status: 'running' }])(
    'rejects a snapshot or partial response for detail and control', async data => {
      const store = useAgentTaskCenterStore()
      apiMock.getTask.mockResolvedValue({ success: true, data })
      await store.openTask(task.task_id)
      expect(store.selectedDetailRead.status).toBe('failed')
      await store.controlTask(task.task_id, 'pause')
      expect(apiMock.pauseRun).not.toHaveBeenCalled()
    },
  )

  it.each([
    { runs: 'invalid' },
    { active_run_id: 'run-2' },
    { runs: [null] },
    { runs: [{ ...task.active_run, user_id: 'another' }] },
    { active_run: { ...task.active_run, steps: [null] } },
    { active_run: { ...task.active_run, events: {} } },
    { active_run: { ...task.active_run, user_id: 'another' } },
  ])('keeps malformed run data out of detail and control, then recovers via GET %#', async patch => {
    const store = useAgentTaskCenterStore()
    const response = { success: true, data: { ...task, ...patch } }
    apiMock.getTask.mockResolvedValueOnce(response).mockResolvedValueOnce(response)
    await store.openTask(task.task_id)
    expect(store.selectedDetailRead.status).toBe('failed')
    await store.controlTask(task.task_id, 'pause')
    expect(apiMock.pauseRun).not.toHaveBeenCalled()
    await store.refreshDetail()
    expect(store.selectedDetailRead.status).toBe('ready')
    expect(store.selectedTask?.active_run?.run_id).toBe('run-1')
  })

  it('requires fresh detail after a summary advances to another run', async () => {
    const store = useAgentTaskCenterStore()
    await store.openTask(task.task_id)
    const nextRun = { ...task.active_run, run_id: 'run-2' }
    const summary = { ...task, attempt: 2, active_run_id: nextRun.run_id, active_run: undefined }
    apiMock.listTasks.mockResolvedValueOnce({ success: true, data: [summary] })
    await store.refresh()
    expect(store.selectedDetailRead.status).toBe('idle')
    await store.refreshDetail()
    expect(store.selectedDetailRead.status).toBe('failed')
    apiMock.getTask.mockResolvedValueOnce({ success: true, data: { ...summary, active_run: nextRun, runs: [nextRun] } })
    await store.refreshDetail()
    expect(store.selectedDetailRead.status).toBe('ready')
    expect(store.selectedTask?.active_run?.run_id).toBe('run-2')
  })

  it('does not promote an old run into a confirmed task summary without current evidence', async () => {
    const store = useAgentTaskCenterStore()
    const run = { ...task.active_run, status: 'running', final_output: { output: 'old result' } }
    const old = { ...task, status: 'running', active_run: run, runs: [run] }
    const confirmed = { ...task, status: 'completed', active_run: undefined, runs: [] }
    apiMock.getTask.mockResolvedValueOnce({ success: true, data: confirmed })
    await store.openTask(task.task_id)
    apiMock.listTasks.mockResolvedValueOnce({ success: true, data: [old] })
    await store.refresh(true, true, store.selectedTask!)
    const current = store.tasks[0]
    expect(current.status).toBe('completed')
    expect(current.active_run).toBeUndefined()
    expect(current.runs).toEqual([])
    expect(resolveWorkspaceTaskMessageSource(current, old).run).toBeNull()
  })

  it('does not reattach a rejected active run from a replayed list after a confirmed read', async () => {
    const store = useAgentTaskCenterStore()
    const run = { ...task.active_run, final_output: { output: 'old result' } }
    const old = { ...task, active_run: run, runs: [run], updated_at: '2026-12-21T06:40:00Z' }
    const confirmed = { ...task, active_run: null, runs: [run], updated_at: old.updated_at }
    apiMock.getTask.mockResolvedValueOnce({ success: true, data: confirmed })
    await store.openTask(task.task_id)
    apiMock.listTasks.mockResolvedValueOnce({ success: true, data: [old] })
    await store.refresh(true, true, store.selectedTask!)
    expect(store.tasks[0].active_run).toBeNull()
    expect(store.tasks[0].runs).toEqual([run])
    expect(resolveWorkspaceTaskMessageSource(store.tasks[0], old).run).toBeNull()
    // Ordinary refresh also uses the confirmed snapshot, without a command token.
    apiMock.listTasks.mockResolvedValueOnce({ success: true, data: [old] })
    await store.refresh()
    expect(store.tasks[0].active_run).toBeNull()
    // A strictly newer valid snapshot can restore the original current run.
    apiMock.listTasks.mockResolvedValueOnce({ success: true, data: [{ ...old, updated_at: '2026-12-21T06:41:00Z' }] })
    await store.refresh()
    expect(store.tasks[0].active_run).toEqual(run)
  })

  it('does not retain selected run output across a newer same-run task status', async () => {
    const store = useAgentTaskCenterStore()
    const run = { ...task.active_run, status: 'running', final_output: { output: 'old result' } }
    const old = { ...task, status: 'running', active_run: run, runs: [run], updated_at: '2026-12-08T01:00:00Z' }
    const current = { ...task, status: 'completed', active_run: undefined, runs: [], updated_at: '2026-12-08T01:00:01Z' }
    apiMock.getTask.mockResolvedValueOnce({ success: true, data: old })
    await store.openTask(task.task_id)
    apiMock.listTasks.mockResolvedValueOnce({ success: true, data: [current] })
    await store.refresh()
    expect(store.selectedTask?.status).toBe('completed')
    expect(store.selectedTask?.active_run).toBeUndefined()
    expect(resolveWorkspaceTaskMessageSource(store.tasks[0], store.selectedTask).run).toBeNull()
  })

  it('retains fetched run history alongside a newer same-run summary', async () => {
    const store = useAgentTaskCenterStore()
    const detail = { ...task, updated_at: '2026-12-08T01:00:00Z', runs: [task.active_run] }
    const summary = { ...task, updated_at: '2026-12-08T01:00:01Z', active_run: undefined, runs: [] }
    apiMock.listTasks.mockResolvedValueOnce({ success: true, data: [summary] })
    await store.refresh()
    apiMock.getTask.mockResolvedValueOnce({ success: true, data: detail })
    await store.openTask(task.task_id)
    expect(store.selectedDetailRead.status).toBe('ready')
    expect(store.selectedTask?.runs).toEqual(detail.runs)
    expect(store.selectedTask?.updated_at).toBe(summary.updated_at)
  })

  it('reports malformed payloads without clearing the current selection', async () => {
    const store = useAgentTaskCenterStore()
    store.selectedTaskId = 'stale-task'
    store.selectedTask = null
    apiMock.listTasks.mockResolvedValueOnce({ success: true, data: { invalid: true } })
    apiMock.getTaskRuntime.mockResolvedValueOnce({ success: true })
    await store.refresh()

    expect(store.tasks).toEqual([])
    expect(store.selectedTaskId).toBe('stale-task')
    expect(store.error).toContain('任务状态读取失败')
    expect(store.runtime).toEqual({ running: false, max_workers: 4, active_count: 0 })

    apiMock.getTask.mockResolvedValueOnce({ success: true })
    store.selectedTaskId = 'empty-detail'
    await store.refreshDetail()
    expect(store.selectedTask).toBeNull()

    await store.openTask('not-in-list')
    expect(store.drawerOpen).toBe(true)
    store.closeDrawer()
    expect(store.drawerOpen).toBe(false)

    store.selectedTask = null
    await store.control('pause')
    store.selectedTask = {
      ...task,
      active_run_id: undefined,
      active_run: undefined,
      runs: undefined,
    }
    apiMock.getTask.mockResolvedValueOnce({ success: true, data: store.selectedTask })
    await store.control('pause')
    expect(apiMock.pauseRun).not.toHaveBeenCalled()
    expect(store.error).toBe('工作区当前没有可控制的运行')
  })

  it('dispatches every durable lifecycle command and clears pending state', async () => {
    const store = useAgentTaskCenterStore()
    store.selectedTask = task

    await store.control('pause')
    await store.control('cancel')
    await store.control('resume')
    await store.control('retry')

    expect(apiMock.pauseRun).toHaveBeenCalledWith('run-1')
    expect(apiMock.cancelRun).toHaveBeenCalledWith('run-1')
    expect(apiMock.resumeRun).toHaveBeenCalledWith('run-1')
    expect(apiMock.retryRun).toHaveBeenCalledWith('run-1')
    expect(store.actionPending).toBe('')

    apiMock.pauseRun.mockRejectedValueOnce(new Error('暂停失败'))
    await store.control('pause')
    expect(store.error).toBe('暂停失败')
    expect(store.actionPending).toBe('')
  })

  it.each(['matching', 'other task', 'lost read'] as const)('rechecks only a bound queue conflict (%s)', async mode => {
    const store = useAgentTaskCenterStore()
    await store.openTask(task.task_id)
    const conflict = structuredClone(queuedConflict)
    if (mode === 'other task') conflict.data.execution.task_id = 'other'
    apiMock.retryRun.mockRejectedValueOnce(conflict)
    apiMock.getTask.mockResolvedValueOnce({ success: true, data: task })
    if (mode === 'lost read') apiMock.getTask.mockResolvedValueOnce({ success: false })
    await store.control('retry')
    expect(apiMock.retryRun).toHaveBeenCalledOnce()
    expect(apiMock.getTask).toHaveBeenCalledTimes(mode === 'other task' ? 2 : 3)
    expect(store.stale).toBe(mode !== 'matching')
    expect(store.error).not.toContain('操作已提交')
    if (mode === 'matching') expect(store.error).toBe('')
  })

  it.each(['pause', 'resume', 'approve', 'cancel', 'retry'] as const)(
    'checks the original selected task after %s even outside the recent window', async action => {
      const store = useAgentTaskCenterStore()
      await store.openTask(task.task_id)
      const run = { ...task.active_run, status: 'queued', run_id: action === 'retry' ? 'run-2' : 'run-1' }
      const updated = { ...task, status: run.status, active_run_id: run.run_id, active_run: run,
        attempt: action === 'retry' ? 2 : 1 }
      if (action === 'retry') apiMock.retryRun.mockResolvedValueOnce({ success: true, data: { ...run, task_id: task.task_id } })
      apiMock.listTasks.mockResolvedValueOnce({ success: true, data: [] })
      apiMock.getTask.mockResolvedValueOnce({ success: true, data: task })
        .mockResolvedValueOnce({ success: true, data: updated })
      await store.control(action)
      expect(store.error).toBe('')
      expect(store.actionPending).toBe('')
      expect(store.selectedTask).toMatchObject(updated)
      expect(store.selectedDetailRead.status).toBe('ready')
      expect(apiMock.getTask).toHaveBeenCalledTimes(3)
    },
  )

  it.each(['pause', 'cancel', 'resume', 'retry'] as const)(
    'rechecks %s before sending when the same run changes during the read', async action => {
      const store = useAgentTaskCenterStore()
      const initial = { ...task, capabilities: { ...task.capabilities, [action]: true } }
      const withdrawn = { ...initial, capabilities: { ...initial.capabilities, [action]: false } }
      for (const change of ['detail', 'summary', 'uncertain']) {
        apiMock.getTask.mockResolvedValueOnce({ success: true, data: initial })
        await store.openTask(task.task_id)
        apiMock.getTask.mockImplementationOnce(async () => {
          if (change === 'summary') store.selectedTask = withdrawn
          if (change === 'uncertain') store.selectedTask = { ...initial, status: 'unknown' }
          return { success: true, data: change === 'detail' ? withdrawn : initial }
        })
        await store.control(action)
        expect(apiMock[`${action}Run`]).not.toHaveBeenCalled()
        expect(store.actionPending).toBe('')
        expect(store.error).toContain('核对')
      }
    },
  )

  it.each(['pause', 'cancel', 'resume', 'retry'] as const)(
    'honors a disabled %s even when the task is outside the current list', async action => {
      const store = useAgentTaskCenterStore()
      apiMock.getTask.mockResolvedValueOnce({ success: true, data: {
        ...task, capabilities: { ...task.capabilities, [action]: false },
      } })
      await store.controlTask(task.task_id, action)
      expect(apiMock[`${action}Run`]).not.toHaveBeenCalled()
      expect(store.error).toContain('核对')
      expect(store.actionPending).toBe('')
    },
  )

  it.each(['pause', 'cancel', 'resume'] as const)(
    'checks a pending %s from the command read or a concurrent list update without repeating it', async action => {
      const store = useAgentTaskCenterStore()
      const command = { command_id: 'cmd', task_id: task.task_id, run_id: task.active_run_id, status: 'requested' as const, action }
      const pending = { ...task, control_command: command }
      await store.refresh()
      await store.openTask(task.task_id)
      for (const source of ['detail', 'list']) {
        apiMock.getTask.mockImplementationOnce(async () => {
          if (source === 'list') store.selectedTask = pending
          return { success: true, data: source === 'detail' ? pending : task }
        })
        await store.control(action)
        expect(apiMock[`${action}Run`]).not.toHaveBeenCalled()
        expect(store.selectedTask?.control_command).toEqual(command)
        expect(store.actionPending).toBe('')
        expect(store.stale).toBe(false)
        expect(store.error).toBe('')
        await store.refreshDetail()
      }
      await store.control(action)
      expect(apiMock[`${action}Run`]).toHaveBeenCalledExactlyOnceWith(task.active_run_id)
    },
  )

  it.each(['other task', 'other run', 'rejected', 'other action'])(
    'does not block cancellation for a command with %s', async mode => {
      const store = useAgentTaskCenterStore()
      const command = { command_id: 'cmd', task_id: mode === 'other task' ? 'other' : task.task_id,
        run_id: mode === 'other run' ? 'old' : task.active_run_id, status: mode === 'rejected' ? 'rejected' : 'requested',
        action: mode === 'other action' ? 'pause' : 'cancel' }
      apiMock.getTask.mockResolvedValue({ success: true, data: { ...task, control_command: command } })
      await store.openTask(task.task_id)
      await store.control('cancel')
      expect(apiMock.cancelRun).toHaveBeenCalledExactlyOnceWith(task.active_run_id)
    },
  )

  it.each(['detail', 'grant'] as const)('drops a pending %s read when the drawer closes and reopens', async stage => {
    const store = useAgentTaskCenterStore()
    await store.openTask(task.task_id)
    let finish!: (value: unknown) => void
    const read = stage === 'detail' ? apiMock.getTask : apiMock.getRun
    read.mockClear().mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
    const approval = store.control('approve')
    await vi.waitFor(() => expect(read).toHaveBeenCalledOnce())
    store.closeDrawer()
    await store.openTask(task.task_id)
    const released = store.actionPending
    finish(stage === 'detail' ? { success: true, data: task }
      : { success: true, data: task.active_run, approval: { grant: 'old' } })
    await approval
    expect(apiMock.continueRun).not.toHaveBeenCalled()
    expect(released).toBe('')
    expect(store.error).toBe('')
    expect(store.selectedDetailRead.status).toBe('ready')
  })

  it.each(['detail', 'grant'] as const)('respects a withdrawn approval on the same run during %s', async stage => {
    const store = useAgentTaskCenterStore()
    await store.openTask(task.task_id)
    const withdrawn = { ...task, capabilities: { ...task.capabilities, approve: false } }
    if (stage === 'detail') apiMock.getTask.mockResolvedValueOnce({ success: true, data: withdrawn })
    else apiMock.getRun.mockImplementationOnce(async () => {
      store.selectedTask = withdrawn
      return { success: true, data: task.active_run, approval: { grant: 'old' } }
    })
    await store.control('approve')
    expect(apiMock.continueRun).not.toHaveBeenCalled()
    expect(store.actionPending).toBe('')
    expect(store.error).toContain('核对')
  })

  it.each(['accepted', 'refused'])('keeps a submitted approval tracked after close when %s', async outcome => {
    const store = useAgentTaskCenterStore()
    await store.openTask(task.task_id)
    let settle!: () => void
    apiMock.continueRun.mockReturnValueOnce(new Promise((resolve, reject) => {
      settle = () => outcome === 'accepted'
        ? resolve({ success: true, data: task.active_run })
        : reject(Object.assign(new Error('expired'), { status: 403 }))
    }))
    const approval = store.control('approve')
    await vi.waitFor(() => expect(apiMock.continueRun).toHaveBeenCalledOnce())
    store.closeDrawer()
    await Promise.resolve()
    expect(store.actionPending).toBe('approve')
    settle()
    await approval
    expect(apiMock.getRun).toHaveBeenCalledOnce()
    expect(apiMock.continueRun).toHaveBeenCalledOnce()
    expect(store.actionPending).toBe('')
    if (outcome === 'accepted') {
      expect(apiMock.getTask).toHaveBeenCalledTimes(3)
      expect(store.selectedDetailRead.status).toBe('ready')
      expect(store.error).toBe('')
    } else {
      expect(store.error).toContain('核对')
    }
  })

  it('does not approve the old task after the user switches while a grant is loading', async () => {
    const store = useAgentTaskCenterStore()
    await store.openTask(task.task_id)
    let finish!: (value: unknown) => void
    apiMock.getRun.mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
    const command = store.control('approve')
    await vi.waitFor(() => expect(apiMock.getRun).toHaveBeenCalledOnce())
    store.showTaskList()
    finish({ success: true, data: task.active_run, approval: { grant: 'old' } })
    await command
    expect(apiMock.continueRun).not.toHaveBeenCalled()
    expect(store.actionPending).toBe('')
    expect(store.error).toBe('')
  })

  it('does not dispatch on a selection changed during the preflight read', async () => {
    const store = useAgentTaskCenterStore()
    await store.openTask(task.task_id)
    const promise = store.control('cancel')
    store.showTaskList()
    await promise
    expect(apiMock.cancelRun).not.toHaveBeenCalled()
    expect(store.actionPending).toBe('')
  })

  it('does not confirm a retry from a different task even if the run is listed', async () => {
    const store = useAgentTaskCenterStore()
    apiMock.retryRun.mockResolvedValueOnce({ success: true, data: { ...task.active_run, task_id: 'other' } })
    await store.controlTask(task.task_id, 'retry')
    expect(store.error).toContain('核对')
    expect(store.stale).toBe(true)
  })

  it('does not reuse an in-flight detail that predates the action', async () => {
    const store = useAgentTaskCenterStore()
    await store.openTask(task.task_id)
    let finish!: (value: unknown) => void
    apiMock.getTask.mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
    const staleRead = store.refreshDetail()
    const updated = { ...task, status: 'paused', active_run: { ...task.active_run, status: 'paused' } }
    apiMock.getTask.mockResolvedValueOnce({ success: true, data: task })
      .mockResolvedValueOnce({ success: true, data: updated })
    const action = store.control('pause')
    await vi.waitFor(() => expect(apiMock.listTasks).toHaveBeenCalledOnce())
    finish({ success: true, data: task })
    await Promise.all([staleRead, action])
    expect(store.selectedTask?.status).toBe('paused')
    expect(store.actionPending).toBe('')
  })

  it('lets a selected task recover before a stalled list refresh', async () => {
    const store = useAgentTaskCenterStore()
    await store.openTask(task.task_id)
    let finish!: (value: unknown) => void
    apiMock.listTasks.mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
    const action = store.control('pause')
    await vi.waitFor(() => expect(apiMock.listTasks).toHaveBeenCalledOnce())
    expect(store.actionPending).toBe('')
    finish({ success: true, data: [] })
    await action
  })

  it('keeps a timed out post-action read distinct from a rejected command', async () => {
    vi.useFakeTimers()
    try {
      const store = useAgentTaskCenterStore()
      await store.openTask(task.task_id)
      apiMock.getTask.mockResolvedValueOnce({ success: true, data: task })
        .mockReturnValueOnce(new Promise(() => {}))
      const action = store.control('pause')
      await vi.advanceTimersByTimeAsync(12000)
      await action
      expect(store.actionPending).toBe('')
      expect(store.selectedDetailRead.status).toBe('failed')
      expect(store.error).toContain('勿重复提交')
      expect(apiMock.pauseRun).toHaveBeenCalledOnce()
    } finally { vi.useRealTimers() }
  })

  it('does not verify an acknowledged pause against an empty list', async () => {
    const store = useAgentTaskCenterStore()
    apiMock.listTasks.mockResolvedValueOnce({ success: true, data: [] })
    await store.controlTask(task.task_id, 'pause')
    expect(store.error).toContain('操作已提交')
    expect(store.stale).toBe(true)
  })

  it('blocks a duplicate retry on the old run until the receipt run is visible', async () => {
    const store = useAgentTaskCenterStore()
    const run = { ...task.active_run, run_id: 'run-2', status: 'running' }
    const next = { ...task, status: run.status, active_run: run, active_run_id: run.run_id, attempt: 2 }
    apiMock.retryRun.mockResolvedValueOnce({ success: true, data: run })
    await store.controlTask(task.task_id, 'retry')
    await store.controlTask(task.task_id, 'retry')
    expect(apiMock.retryRun).toHaveBeenCalledOnce()
    expect(store.error).toContain('勿重复提交')
    apiMock.getTask.mockResolvedValue({ success: true, data: next })
    apiMock.listTasks.mockResolvedValue({ success: true, data: [next] })
    apiMock.pauseRun.mockResolvedValueOnce({ success: true, data: run })
    await store.refresh()
    await store.controlTask(task.task_id, 'pause')
    expect(apiMock.pauseRun).toHaveBeenCalledWith('run-2')
    expect(store.error).toBe('')
  })

  it('clears unverified retry identity when the account changes', async () => {
    const store = useAgentTaskCenterStore()
    apiMock.retryRun.mockResolvedValueOnce({ success: true, data: { ...task.active_run, run_id: 'run-2' } })
    await store.controlTask(task.task_id, 'retry')
    expect(store.error).toContain('勿重复提交')
    store.restartForScope()
    await store.controlTask(task.task_id, 'pause')
    expect(apiMock.pauseRun).toHaveBeenCalledWith('run-1')
    expect(store.error).toBe('')
  })

  it('does not dispatch a retry when the latest detail requires reconciliation', async () => {
    const store = useAgentTaskCenterStore()
    apiMock.getTask.mockResolvedValueOnce({ success: true, data: { ...task, status: 'unknown' } })
    await store.controlTask(task.task_id, 'retry')
    expect(apiMock.retryRun).not.toHaveBeenCalled()
    expect(store.error).toContain('核对')
  })

  it('releases a stalled preflight and never dispatches on late detail', async () => {
    vi.useFakeTimers()
    try {
      const store = useAgentTaskCenterStore()
      let resolve!: (response: unknown) => void
      apiMock.getTask.mockReturnValueOnce(new Promise(r => { resolve = r }))
      const pending = store.controlTask(task.task_id, 'retry')
      await vi.advanceTimersByTimeAsync(12_000)
      expect(store.actionPending).toBe('')
      expect(store.error).toContain('读取超时')
      expect(apiMock.getTask.mock.calls[0][2].aborted).toBe(true)
      await store.controlTask(task.task_id, 'pause')
      expect(apiMock.pauseRun).toHaveBeenCalledOnce()
      resolve({ success: true, data: task })
      await pending
      expect(apiMock.retryRun).not.toHaveBeenCalled()
    } finally {
      vi.useRealTimers()
    }
  })

  it('cancels preflight on scope change without clearing the new command', async () => {
    const store = useAgentTaskCenterStore()
    apiMock.getTask.mockReturnValueOnce(new Promise(() => {}))
    const pending = store.controlTask(task.task_id, 'approve')
    store.restartForScope()
    expect(apiMock.getTask.mock.calls[0][2].aborted).toBe(true)
    let resolve!: (response: unknown) => void
    apiMock.getTask.mockReturnValueOnce(new Promise(r => { resolve = r }))
    const current = store.controlTask(task.task_id, 'pause')
    await pending
    expect(store.actionPending).toBe('pause')
    expect(apiMock.continueRun).not.toHaveBeenCalled()
    resolve({ success: true, data: task })
    await current
    expect(apiMock.pauseRun).toHaveBeenCalledOnce()
  })

  it('checks nested run identity when both summaries omit the top-level run ID', async () => {
    const store = useAgentTaskCenterStore()
    const original = { ...task, active_run_id: undefined }
    apiMock.listTasks.mockResolvedValueOnce({ success: true, data: [original] })
    await store.refresh()
    apiMock.getTask.mockResolvedValueOnce({
      success: true, data: { ...original, active_run: { ...task.active_run, run_id: 'replacement' } },
    })
    await store.controlTask(task.task_id, 'cancel')
    expect(apiMock.cancelRun).not.toHaveBeenCalled()
    expect(store.error).toContain('当前运行已变更')
  })

  it('controls a routed workspace from a freshly loaded canonical task detail', async () => {
    const store = useAgentTaskCenterStore()

    await store.controlTask('task-1', 'pause')

    expect(apiMock.getTask).toHaveBeenCalledWith('task-1', undefined, expect.any(AbortSignal))
    expect(apiMock.pauseRun).toHaveBeenCalledWith('run-1')
    expect(apiMock.listTasks).toHaveBeenCalledOnce()
    expect(store.actionPending).toBe('')

    apiMock.getTask.mockResolvedValueOnce({ success: true })
    await store.controlTask('missing-task', 'cancel')
    expect(store.error).toContain('工作区任务不存在')
    expect(apiMock.cancelRun).not.toHaveBeenCalled()
  })

  it.each([
    { success: true, data: { ...task, task_id: 'other-task' } },
    { data: task },
    { success: true, data: { ...task, status: '' } },
    { success: true, data: { ...task, active_run: { ...task.active_run, run_id: 'other-run' } } },
  ])('rejects unverified detail before dispatching a lifecycle command', async response => {
    const store = useAgentTaskCenterStore()
    apiMock.getTask.mockResolvedValueOnce(response)
    await store.controlTask(task.task_id, 'retry')
    expect(apiMock.retryRun).not.toHaveBeenCalled()
    expect(apiMock.listTasks).not.toHaveBeenCalled()
    expect(store.actionPending).toBe('')
    expect(store.error).toBeTruthy()
  })

  it('does not retry a new attempt on behalf of the run the operator saw', async () => {
    const store = useAgentTaskCenterStore()
    await store.refresh()
    apiMock.getTask.mockResolvedValueOnce({
      success: true, data: { ...task, attempt: 2, active_run_id: 'new', active_run: { ...task.active_run, run_id: 'new' } },
    })
    await store.controlTask(task.task_id, 'retry')
    expect(store.error).toContain('当前运行已变更')
    expect(apiMock.retryRun).not.toHaveBeenCalled()
  })

  it('does not use the last historical run as a control target', async () => {
    const store = useAgentTaskCenterStore()
    apiMock.getTask.mockResolvedValueOnce({
      success: true, data: { ...task, active_run: undefined, active_run_id: undefined, runs: [task.active_run] },
    })
    await store.controlTask(task.task_id, 'retry')
    expect(apiMock.retryRun).not.toHaveBeenCalled()
    expect(store.error).toContain('没有可控制的运行')
  })

  it('shares a pending detail read across update bursts and settles every waiter', async () => {
    const store = useAgentTaskCenterStore()
    store.selectedTaskId = task.task_id
    let reject!: (error: Error) => void
    apiMock.getTask.mockImplementation(() => new Promise((_resolve, fail) => { reject = fail }))
    const readers = [store.refreshDetail(), store.refreshDetail(), store.refreshDetail()]
    expect(apiMock.getTask).toHaveBeenCalledOnce()
    reject(new Error('详情读取超时'))
    await Promise.all(readers)
    expect(store.selectedDetailRead.status).toBe('failed')
    apiMock.getTask.mockResolvedValueOnce({ success: true, data: task })
    await store.refreshDetail()
    expect(store.selectedDetailRead.status).toBe('ready')
    expect(apiMock.retryRun).not.toHaveBeenCalled()
  })

  it('fails closed when approval has no grant and ignores missing runs', async () => {
    const store = useAgentTaskCenterStore()
    store.selectedTask = { ...task, active_run_id: undefined, active_run: undefined, runs: [] }
    apiMock.getTask.mockResolvedValueOnce({ success: true, data: store.selectedTask })
    await store.control('pause')
    expect(apiMock.pauseRun).not.toHaveBeenCalled()
    expect(store.error).toBe('工作区当前没有可控制的运行')

    store.selectedTask = { ...task, active_run: undefined, runs: [task.active_run] }
    apiMock.getRun.mockResolvedValueOnce({ success: true, data: task.active_run })
    await store.control('approve')
    expect(apiMock.continueRun).not.toHaveBeenCalled()
    expect(store.error).toBe(APPROVAL_GRANT_MISSING_MESSAGE)
  })

  it('archives only terminal tasks and reports archive failures', async () => {
    const store = useAgentTaskCenterStore()
    store.selectedTask = { ...task, status: 'running' }
    await store.archiveSelected()
    expect(apiMock.archiveTask).not.toHaveBeenCalled()

    store.selectedTask = { ...task, status: 'completed' }
    await store.archiveSelected()
    expect(apiMock.archiveTask).toHaveBeenCalledWith('task-1')
    expect(store.selectedTask).toBeNull()
    expect(store.selectedTaskId).toBe('')

    store.selectedTask = { ...task, status: 'failed' }
    apiMock.archiveTask.mockRejectedValueOnce(new Error('归档失败'))
    await store.archiveSelected()
    expect(store.error).toBe('归档失败')
    expect(store.actionPending).toBe('')
  })

  it('keeps the new selection while an earlier task archive finishes', async () => {
    const store = useAgentTaskCenterStore()
    store.selectedTask = { ...task, status: 'timed_out' }
    let finish!: () => void
    apiMock.archiveTask.mockImplementationOnce(() => new Promise<void>(resolve => { finish = resolve }))
    const pending = store.archiveSelected()
    store.selectedTask = { ...task, task_id: 'another-task' }
    store.selectedTaskId = 'another-task'
    finish()
    await pending
    expect(store.selectedTask?.task_id).toBe('another-task')
    expect(store.selectedTaskId).toBe('another-task')
  })

  it('rejects malformed snapshots and reconnects after a closed stream', async () => {
    vi.useFakeTimers()
    class FakeEventSource {
      static instances: FakeEventSource[] = []
      listeners = new Map<string, (event: MessageEvent) => void>()
      onerror: (() => void) | null = null
      closed = false

      constructor(public url: string) {
        FakeEventSource.instances.push(this)
      }

      addEventListener(type: string, listener: (event: MessageEvent) => void): void {
        this.listeners.set(type, listener)
      }

      emitRaw(type: string, data: string): void {
        this.listeners.get(type)?.(new MessageEvent(type, { data }))
      }

      close(): void {
        this.closed = true
      }
    }
    vi.stubGlobal('EventSource', FakeEventSource)
    const store = useAgentTaskCenterStore()
    store.start()
    store.start()

    expect(FakeEventSource.instances).toHaveLength(1)
    await store.openTask('task-1')
    FakeEventSource.instances[0].emitRaw('task.snapshot', JSON.stringify([task]))
    expect(apiMock.getTask).toHaveBeenCalled()
    FakeEventSource.instances[0].emitRaw('task.snapshot', '{invalid')
    expect(store.error).toBe('任务快照格式无效')

    FakeEventSource.instances[0].emitRaw('stream.closed', '{}')
    FakeEventSource.instances[0].emitRaw('stream.closed', '{}')
    expect(store.connected).toBe(false)
    await vi.advanceTimersByTimeAsync(1500)
    expect(FakeEventSource.instances).toHaveLength(2)

    FakeEventSource.instances[1].onerror?.()
    await vi.advanceTimersByTimeAsync(1500)
    // A failed reconnect without a new authoritative snapshot doubles backoff.
    expect(FakeEventSource.instances).toHaveLength(2)
    await vi.advanceTimersByTimeAsync(1500)
    expect(FakeEventSource.instances).toHaveLength(3)
    store.stop()
    vi.useRealTimers()
  })
})

it.each(['scope', 'selection'])('discards detail response after %s changes', async (change) => {
  setActivePinia(createPinia())
  let resolve!: (value: unknown) => void
  apiMock.getTask.mockReturnValueOnce(
    new Promise((r) => {
      resolve = r
    }),
  )
  const store = useAgentTaskCenterStore()
  const pending = store.openTask('old-task')
  if (change === 'scope') store.restartForScope()
  else store.showTaskList()
  resolve({ success: true, data: { ...task, task_id: 'old-task' } })
  await pending
  expect(store.selectedTask).toBeNull()
  expect(store.selectedTaskId).toBe('')
})

it('does not submit an approval fetched before a scope switch', async () => {
  setActivePinia(createPinia())
  vi.clearAllMocks()
  apiMock.getTask.mockResolvedValue({ success: true, data: task })
  let resolve!: (value: unknown) => void
  apiMock.getRun.mockReturnValueOnce(
    new Promise((r) => {
      resolve = r
    }),
  )
  const store = useAgentTaskCenterStore()
  await store.openTask('task-1')
  const pending = store.control('approve')
  store.restartForScope()
  resolve({ success: true, approval: { grant: 'old-grant' } })
  await pending
  expect(apiMock.continueRun).not.toHaveBeenCalled()
  expect(store.actionPending).toBe('')
})

it.each(['scope', 'run'])('does not apply an old read receipt after the %s changes', async (change) => {
  setActivePinia(createPinia())
  let resolve!: (value: unknown) => void
  apiMock.markTaskRead.mockReturnValueOnce(
    new Promise((r) => {
      resolve = r
    }),
  )
  const store = useAgentTaskCenterStore()
  const pending = store.markTaskRead('task-1', 'observed-1')
  if (change === 'scope') store.restartForScope()
  store.tasks = [
    { ...task, ...(change === 'run' ? { active_run_id: 'run-2' } : {}), title: 'new snapshot', attention_state: 'result_unread' },
  ]
  resolve({ success: true, data: { ...task, title: 'old scope', attention_state: '' } })
  await pending
  expect(store.tasks[0].title).toBe('new snapshot')
  expect(store.tasks[0].attention_state).toBe('result_unread')
})

it.each(['same-time', 'later', 'run', 'attempt', 'matching'])('checks the selected detail before applying a read receipt: %s', async (change) => {
  setActivePinia(createPinia())
  const store = useAgentTaskCenterStore()
  const observed = { ...task, updated_at: '2026-12-09T00:00:00Z', result_read_version: 'A', attention_state: 'result_unread', unread_count: 1 }
  store.tasks = [observed]
  store.selectedTaskId = task.task_id
  store.selectedTask = observed
  let resolve!: (value: unknown) => void
  apiMock.markTaskRead.mockReturnValueOnce(new Promise((r) => { resolve = r }))
  const pending = store.markTaskRead(task.task_id, 'A')
  const detail = {
    ...observed,
    result_read_version: ['same-time', 'later'].includes(change) ? 'B' : 'A',
    updated_at: change === 'later' ? '2026-12-09T00:01:00Z' : observed.updated_at,
    active_run_id: change === 'run' ? 'run-2' : observed.active_run_id,
    attempt: change === 'attempt' ? 2 : observed.attempt,
  }
  store.selectedTask = detail
  const receipt = { ...observed, attention_state: '', unread_count: 0 }
  resolve({ success: true, data: receipt })
  const result = await pending
  if (change === 'matching') {
    expect(result).toEqual(receipt)
    expect(store.unreadCount).toBe(0)
  } else {
    expect(result).toBeUndefined()
    expect(store.selectedTask).toEqual(detail)
    expect(store.tasks[0]).toEqual(observed)
    expect(store.unreadCount).toBe(1)
  }
})

describe('shared office stream consistency', () => {
  class Stream {
    static current: Stream
    listeners = new Map<string, (event: MessageEvent) => void>()
    onerror: (() => void) | null = null
    closed = false
    constructor() {
      Stream.current = this
    }
    addEventListener(type: string, listener: (event: MessageEvent) => void) {
      this.listeners.set(type, listener)
    }
    emit(value: unknown) {
      this.listeners.get('task.snapshot')?.(new MessageEvent('task.snapshot', { data: JSON.stringify(value) }))
    }
    close() { this.closed = true }
  }
  let store: ReturnType<typeof useAgentTaskCenterStore>
  beforeEach(() => {
    vi.clearAllMocks()
    setActivePinia(createPinia())
    vi.stubGlobal('EventSource', Stream)
    apiMock.listTasks.mockResolvedValue({ success: true, data: [task] })
    apiMock.getTaskRuntime.mockResolvedValue({ success: true, data: { running: true, max_workers: 4, active_count: 1 } })
    apiMock.getTask.mockReset().mockResolvedValue({ success: true, data: task })
    store = useAgentTaskCenterStore()
  })
  afterEach(() => {
    store.stop()
    vi.unstubAllGlobals()
  })

  it.each(['completed', 'succeeded', 'failed', 'timed_out', 'cancelled', 'rejected'])(
    'preserves %s when a same-tick progress snapshot arrives after reconnect', async status => {
      const updated_at = '2026-12-13T01:00:00.123Z'
      const terminal = { ...task, updated_at, status, active_run: { ...task.active_run, status },
        capabilities: { ...task.capabilities, pause: false, cancel: false } }
      const delayed = { ...task, updated_at, status: 'running', active_run: { ...task.active_run, status: 'running' } }
      store.start()
      await store.refresh()
      store.selectedTaskId = task.task_id
      Stream.current.emit([terminal])
      Stream.current.emit([delayed])
      expect(store.tasks[0]).toMatchObject(terminal)
      expect(store.selectedTask).toMatchObject(terminal)
      expect(apiMock.pauseRun).not.toHaveBeenCalled()
      Stream.current.emit([{ ...delayed, attempt: 2, active_run_id: 'run-2',
        active_run: { ...delayed.active_run, run_id: 'run-2' } }])
      expect(store.selectedTask).toMatchObject({ status: 'running', attempt: 2, active_run_id: 'run-2' })
    },
  )

  it.each(['uncertain', 'newer', 'different-run'])('accepts a %s update after a terminal snapshot', async mode => {
    const updated_at = '2026-12-13T01:00:00Z'
    const completed = { ...task, updated_at, status: 'completed', active_run: { ...task.active_run, status: 'completed' } }
    const runId = mode === 'different-run' ? 'run-2' : task.active_run_id
    const next = { ...task, status: 'running', active_run_id: runId,
      active_run: { ...task.active_run, run_id: runId, status: 'running' },
      updated_at: mode === 'newer' ? '2026-12-13T01:00:01Z' : updated_at,
      metadata: { reconciliation_required: mode === 'uncertain' } }
    store.start()
    await store.refresh()
    Stream.current.emit([completed])
    Stream.current.emit([next])
    expect(store.tasks[0]).toMatchObject(next)
  })

  it('keeps the verified detail when the task reappears in a same-tick HTTP list', async () => {
    const updated_at = '2026-12-13T01:00:00Z'
    const completed = { ...task, updated_at, status: 'completed', active_run: { ...task.active_run, status: 'completed' } }
    apiMock.getTask.mockResolvedValueOnce({ success: true, data: completed })
    await store.openTask(task.task_id)
    apiMock.listTasks.mockResolvedValueOnce({ success: true, data: [{ ...task, updated_at }] })
    await store.refresh()
    expect(store.selectedTask).toMatchObject(completed)
    expect(store.tasks[0]).toMatchObject(completed)
    expect(store.selectedDetailRead.status).toBe('ready')
  })

  it.each(['drawer', 'workspace'])('replaces an obsolete first %s detail read on a new attempt', async view => {
    store.start()
    await store.refresh()
    let reply!: (value: unknown) => void
    const next = { ...task, attempt: 2, active_run_id: 'run-2',
      active_run: { ...task.active_run, run_id: 'run-2' } }
    apiMock.getTask.mockReturnValueOnce(new Promise(resolve => { reply = resolve }))
      .mockResolvedValueOnce({ success: true, data: { ...next, title: '新运行详情' } })
    store.selectedTaskId = task.task_id
    const pending = view === 'drawer' ? store.openTask(task.task_id) : store.refreshDetail()
    const originalSignal = apiMock.getTask.mock.calls[0][2]
    Stream.current.emit([task])
    expect(originalSignal.aborted).toBe(false)
    Stream.current.emit([next])
    expect(originalSignal.aborted).toBe(true)
    await store.refreshDetail()
    reply({ success: true, data: task })
    await pending
    expect(store.selectedDetailRead.status).toBe('ready')
    expect(store.selectedTask).toMatchObject({ title: '新运行详情', attempt: 2, active_run_id: 'run-2' })
    expect(apiMock.getTask).toHaveBeenCalledTimes(2)
    expect(apiMock.retryRun).not.toHaveBeenCalled()
    expect(apiMock.continueRun).not.toHaveBeenCalled()
  })

  it('does not let an earlier submission read replace a revisited selection', async () => {
    await store.openTask(task.task_id)
    let reply!: (value: unknown) => void
    apiMock.getTask.mockReturnValueOnce(new Promise(resolve => { reply = resolve }))
    const pending = store.recoverSubmittedTask('submission', new AbortController(), () => true)
    store.showTaskList()
    await store.openTask(task.task_id)
    reply({ success: true, data: { ...task, task_id: 'submission' } })
    expect(await pending).toBe(false)
    expect(store.selectedTaskId).toBe(task.task_id)
    expect(store.selectedDetailRead.status).toBe('ready')
  })

  it('suspends background reconnects, refreshes the selected task on foreground and removes timers on stop', async () => {
    vi.useFakeTimers()
    const visibility = vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('visible')
    try {
      store.start()
      await store.refresh()
      await store.openTask('task-1')
      const original = Stream.current
      original.emit([task])
      expect(store.connected).toBe(true)
      original.onerror?.()
      expect(original.closed).toBe(true)
      visibility.mockReturnValue('hidden')
      document.dispatchEvent(new Event('visibilitychange'))
      expect(store.connected).toBe(false)
      expect(store.stale).toBe(true)
      expect(store.tasks[0].task_id).toBe('task-1')
      const lists = apiMock.listTasks.mock.calls.length
      const details = apiMock.getTask.mock.calls.length
      await vi.advanceTimersByTimeAsync(20_000)
      expect(apiMock.listTasks).toHaveBeenCalledTimes(lists)
      expect(Stream.current).toBe(original)
      visibility.mockReturnValue('visible')
      document.dispatchEvent(new Event('visibilitychange'))
      await store.refresh()
      expect(apiMock.listTasks).toHaveBeenCalledTimes(lists + 1)
      expect(apiMock.getTask).toHaveBeenCalledTimes(details + 1)
      expect(Stream.current).not.toBe(original)
      expect(store.connected).toBe(false)
      original.emit([{ ...task, title: 'stale connection' }])
      expect(store.tasks[0].title).toBe(task.title)
      const current = Stream.current
      current.emit([task])
      expect(store.connected).toBe(true)
      window.dispatchEvent(new Event('focus'))
      await store.refresh()
      expect(Stream.current).toBe(current)
      expect(apiMock.listTasks).toHaveBeenCalledTimes(lists + 2)
      expect(apiMock.getTask).toHaveBeenCalledTimes(details + 2)
      store.stop()
      expect(current.closed).toBe(true)
      document.dispatchEvent(new Event('visibilitychange'))
      window.dispatchEvent(new Event('focus'))
      await vi.advanceTimersByTimeAsync(30_000)
      expect(apiMock.listTasks).toHaveBeenCalledTimes(lists + 2)
      expect(apiMock.getTask).toHaveBeenCalledTimes(details + 2)
      expect(Stream.current).toBe(current)
    } finally {
      store.stop()
      visibility.mockRestore()
      vi.useRealTimers()
    }
  })

  it('uses live snapshots without polling receipts while keeping runtime sampling', async () => {
    vi.useFakeTimers()
    try {
      store.start()
      await store.refresh()
      Stream.current.emit([task])
      const reads = apiMock.listTasks.mock.calls.length
      const runtimeReads = apiMock.getTaskRuntime.mock.calls.length
      const detailHeartbeat = store.compactDetailHeartbeat
      apiMock.getTaskRuntime.mockResolvedValue({ success: true, data: { running: false, max_workers: 4, active_count: 0 } })
      await vi.advanceTimersByTimeAsync(30_000)
      expect(apiMock.listTasks).toHaveBeenCalledTimes(reads)
      expect(apiMock.getTaskRuntime).toHaveBeenCalledTimes(runtimeReads + 2)
      expect(store.compactDetailHeartbeat).toBe(detailHeartbeat + 2)
      expect(store.runtime).toEqual({ running: false, max_workers: 4, active_count: 0 })
      store.drawerOpen = true
      await vi.advanceTimersByTimeAsync(15_000)
      expect(apiMock.listTasks).toHaveBeenCalledTimes(reads + 1)
      expect(store.compactDetailHeartbeat).toBe(detailHeartbeat + 2)
    } finally {
      store.stop()
      vi.useRealTimers()
    }
  })

  it('keeps background startup offline and polls only after the page becomes visible', async () => {
    vi.useFakeTimers()
    const visibility = vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('hidden')
    const previous = Stream.current
    try {
      store.start()
      await store.refresh()
      expect(apiMock.listTasks).toHaveBeenCalledOnce()
      expect(Stream.current).toBe(previous)
      await vi.advanceTimersByTimeAsync(15_000)
      expect(apiMock.listTasks).toHaveBeenCalledOnce()
      visibility.mockReturnValue('visible')
      window.dispatchEvent(new Event('focus'))
      await store.refresh()
      expect(apiMock.listTasks).toHaveBeenCalledTimes(2)
      expect(Stream.current).not.toBe(previous)
      await vi.advanceTimersByTimeAsync(15_000)
      expect(apiMock.listTasks).toHaveBeenCalledTimes(3)
      expect(store.stale).toBe(false)
    } finally {
      store.stop()
      visibility.mockRestore()
      vi.useRealTimers()
    }
  })

  it('does not let slow HTTP erase newer stream tasks or regress a later attempt', async () => {
    let resolve!: (value: unknown) => void
    apiMock.listTasks.mockReturnValueOnce(
      new Promise((r) => {
        resolve = r
      }),
    )
    store.start()
    const done = { ...task, status: 'completed', updated_at: '2026-11-22T01:00:02Z', metadata: { employee_id: 'worker' } }
    Stream.current.emit([done, { ...done, task_id: 'new-task' }])
    resolve({ success: true, data: [{ ...task, updated_at: '2026-11-22T01:00:00Z' }] })
    await vi.waitFor(() => expect(store.loading).toBe(false))
    expect(store.tasks.map((row) => [row.task_id, row.status])).toEqual([
      ['task-1', 'completed'],
      ['new-task', 'completed'],
    ])
    Stream.current.emit([{ ...done, active_run_id: 'run-2', attempt: 2, status: 'running' }])
    Stream.current.emit([done])
    expect(apiMock.getTaskRuntime).toHaveBeenCalledOnce()
    expect(store.tasks[0]).toMatchObject({ attempt: 2, active_run_id: 'run-2', status: 'running' })
    expect(store.tasks[0].active_run).toBeUndefined()
  })

  it('distinguishes verified compact SSE omission from explicit current-run rejection', async () => {
    const full = { ...task, updated_at: '2026-12-21T06:40:00Z' }
    const { active_run, ...summary } = full
    const compact = { ...summary, runs: [], capabilities: {}, control_command: null }
    apiMock.listTasks.mockResolvedValue({ success: true, data: [full] })
    store.start()
    await store.refresh()
    Stream.current.emit([compact])
    expect(store.tasks[0].active_run).toBeUndefined()
    expect(resolveWorkspaceTaskMessageSource(store.tasks[0], full).run).toEqual(active_run)
    await store.refresh()
    expect(store.tasks[0].active_run).toEqual(active_run)
    expect(store.tasks[0].capabilities).toEqual(full.capabilities)

    Stream.current.emit([{ ...compact, active_run: null }])
    expect(resolveWorkspaceTaskMessageSource(store.tasks[0], full).run).toBeNull()
    await store.refresh()
    expect(store.tasks[0].active_run).toBeNull()
    expect(store.tasks[0].capabilities).toEqual({})
  })

  it('retains explicit worker identity through old lightweight snapshots and marks disconnect stale', async () => {
    apiMock.listTasks.mockResolvedValueOnce({
      success: true,
      data: [{ ...task, active_run: { ...task.active_run, steps: [{ tool_id: 'employee', params: { employee_id: 'printer' } }] } }],
    })
    store.start()
    await vi.waitFor(() => expect(store.loading).toBe(false))
    Stream.current.emit([{ ...task, active_run: null, runs: [] }])
    expect(store.tasks[0].metadata?.employee_id).toBe('printer')
    expect(store.stale).toBe(false)
    expect(store.lastVerifiedAt).toBeGreaterThan(0)
    Stream.current.onerror?.()
    expect(store.stale).toBe(true)
    expect(store.tasks).toHaveLength(1)
  })

  it.each(['stream', 'http', 'broken-copy'])('isolates duplicate task IDs in the %s list', async mode => {
    store.start()
    await store.refresh()
    const other = { ...task, task_id: 'other', title: '正常运行' }
    const duplicate = mode === 'broken-copy' ? { ...task, runs: [null] } : { ...task, status: 'completed' }
    const snapshot = [task, other, duplicate]
    if (mode === 'http') {
      apiMock.listTasks.mockResolvedValueOnce({ success: true, data: snapshot })
      await store.refresh()
    } else Stream.current.emit(snapshot)
    expect(store.tasks.map(row => row.task_id)).toEqual(['other'])
    expect(store.stale).toBe(true)
    expect(store.error).toContain('部分任务')
    Stream.current.emit([other, task])
    expect(store.tasks.map(row => row.task_id)).toEqual(['other', task.task_id])
    expect(store.stale).toBe(false)
    expect(apiMock.continueRun).not.toHaveBeenCalled()
  })

  it.each(['stream', 'http'])('isolates damaged run arrays without freezing valid %s progress', async transport => {
    store.start()
    await store.refresh()
    const broken = { ...task, task_id: 'broken', active_run: null, runs: [null] }
    const snapshot = [broken, { ...task, title: '进度更新', status: 'running' }]
    if (transport === 'stream') Stream.current.emit(snapshot)
    else {
      apiMock.listTasks.mockResolvedValueOnce({ success: true, data: snapshot })
      await store.refresh()
    }
    expect(store.tasks.map(row => row.title)).toEqual(['进度更新'])
    expect(store.stale).toBe(true)
    expect(store.error).toContain('部分任务')
    Stream.current.emit([task])
    expect(store.stale).toBe(false)
    expect(store.error).toBe('')
  })

  it('rejects a structurally invalid snapshot without clearing known tasks', async () => {
    store.start()
    await vi.waitFor(() => expect(store.loading).toBe(false))
    Stream.current.emit({ tasks: [] })
    expect(store.tasks).toHaveLength(1)
    expect(store.stale).toBe(true)
    Stream.current.emit([task])
    expect(store.stale).toBe(false)
  })

  it('checks failed control envelopes and performs a new read after an in-flight pre-action read', async () => {
    apiMock.pauseRun.mockResolvedValueOnce({ success: false, message: '暂停被拒绝' })
    await store.controlTask('task-1', 'pause')
    expect(store.error).toBe('暂停被拒绝')
    expect(apiMock.listTasks).not.toHaveBeenCalled()
    let resolve!: (value: unknown) => void
    apiMock.listTasks
      .mockReturnValueOnce(
        new Promise((r) => {
          resolve = r
        }),
      )
      .mockResolvedValueOnce({ success: true, data: [{ ...task, status: 'paused' }] })
    apiMock.pauseRun.mockResolvedValueOnce({ success: true, data: task.active_run })
    const beforeAction = store.refresh()
    const action = store.controlTask('task-1', 'pause')
    await vi.waitFor(() => expect(apiMock.pauseRun).toHaveBeenCalledTimes(2))
    resolve({ success: true, data: [task] })
    await Promise.all([beforeAction, action])
    expect(apiMock.listTasks).toHaveBeenCalledTimes(2)
    expect(store.tasks[0].status).toBe('paused')
    expect(store.stale).toBe(false)
  })

  it('does not treat command acknowledgement as a completed state transition', async () => {
    apiMock.getTask.mockResolvedValue({ success: true, data: { ...task, status: 'running' } })
    apiMock.listTasks.mockResolvedValue({ success: true, data: [{ ...task, status: 'running' }] })
    apiMock.pauseRun.mockResolvedValueOnce({ success: true, data: { ...task.active_run, status: 'paused' } })
    await store.controlTask('task-1', 'pause')
    expect(store.tasks[0].status).toBe('running')
    apiMock.getTask.mockResolvedValueOnce({ success: false, message: '状态读取失败' })
    await store.controlTask('task-1', 'pause')
    expect(apiMock.pauseRun).toHaveBeenCalledOnce()
    expect(store.stale).toBe(true)
  })

  it('discards responses from the first visit after an A to B to A account switch', async () => {
    let resolve!: (value: unknown) => void
    apiMock.listTasks.mockReturnValueOnce(
      new Promise((r) => {
        resolve = r
      }),
    )
    const oldRequest = store.refresh()
    store.restartForScope()
    store.restartForScope()
    apiMock.listTasks.mockResolvedValueOnce({ success: true, data: [] })
    await store.refresh()
    resolve({ success: true, data: [{ ...task, title: 'first A session' }] })
    await oldRequest
    expect(store.tasks).toEqual([])
    expect(store.stale).toBe(false)
  })

  it('does not downgrade a valid stream snapshot after an older HTTP request fails', async () => {
    let reject!: (error: unknown) => void
    apiMock.listTasks.mockReturnValueOnce(
      new Promise((_resolve, r) => {
        reject = r
      }),
    )
    store.start()
    Stream.current.emit([task])
    reject(new Error('old request timeout'))
    await vi.waitFor(() => expect(store.loading).toBe(false))
    expect(store.stale).toBe(false)
    expect(store.error).toBe('')
  })
})
