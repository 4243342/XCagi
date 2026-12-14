vi.mock('@/utils/authenticatedEventStream', () => ({ AuthenticatedEventStream: class { constructor(url: string) { return new EventSource(url) } } }))
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { defineComponent, h, onMounted, ref } from 'vue'
import { flushPromises, mount } from '@vue/test-utils'
import type { AgentRun } from '@/api/agentRuns'
import type { TaskItem } from './useChatPersistence'
import { bindPendingFirstAiTaskRun, isFirstAiTaskPending, queueFirstAiTaskPrompt, readProductFlowCompleted } from '@/constants/productFlow'

const apiMock = vi.hoisted(() => ({
  listTasks: vi.fn(),
  listRuns: vi.fn(),
  archiveTask: vi.fn(),
  pauseRun: vi.fn(),
  resumeRun: vi.fn(),
  cancelRun: vi.fn(),
  retryRun: vi.fn(),
  getRun: vi.fn(),
  continueRun: vi.fn(),
  markTaskRead: vi.fn(),
  taskEventStreamPath: vi.fn(),
}))

vi.mock('@/api/agentRuns', () => ({ default: apiMock }))

import { useAgentTaskWorkspace } from './useAgentTaskWorkspace'

function serverRun(status = 'running'): AgentRun {
  return {
    run_id: 'run-1',
    user_id: '7',
    message: '生成月报',
    status,
    created_at: '2026-08-10T08:00:00Z',
    updated_at: '2026-08-10T08:01:00Z',
    metadata: {
      task_context: {
        task_id: 'conversation-monthly',
        title: '生成月报',
        conversation_id: 'conversation-monthly',
      },
    },
    steps: [],
    events: [],
  }
}

function serverTask(status = 'running') {
  const run = serverRun(status)
  return {
    task_id: 'conversation-monthly',
    user_id: '7',
    title: '生成月报',
    source: 'agent',
    task_type: 'agent',
    status,
    attempt: 1,
    run_count: 1,
    active_run_id: run.run_id,
    created_at: run.created_at,
    updated_at: run.updated_at,
    runs: [run],
    active_run: run,
  }
}

const queuedConflict = {
  status: 409,
  data: {
    success: false, error_code: 'binding_conflict',
    data: { run_id: 'run-1', status: 'queued' },
    execution: { run_id: 'run-1', state: 'queued', task_id: 'conversation-monthly' },
    runtime_result: { ok: false, run_id: 'run-1', error_code: 'binding_conflict' },
  },
}

describe('useAgentTaskWorkspace', () => {
  const originalEventSource = globalThis.EventSource

  beforeEach(() => {
    localStorage.clear()
    Object.values(apiMock).forEach((mock) => mock.mockReset().mockResolvedValue({ success: true }))
    apiMock.listTasks.mockResolvedValue({ success: true, data: [serverTask()] })
    apiMock.listRuns.mockResolvedValue({ success: true, data: [serverRun()] })
    apiMock.continueRun.mockResolvedValue({ success: true, data: serverRun('queued') })
    apiMock.getRun.mockResolvedValue({
      success: true,
      data: serverRun('waiting_user'),
      approval: { grant: 'bound-grant' },
    })
    apiMock.taskEventStreamPath.mockReturnValue('/api/agent/tasks/events/stream')
  })

  afterEach(() => {
    globalThis.EventSource = originalEventSource
    vi.useRealTimers()
  })

  function setup() {
    const taskList = ref<TaskItem[]>([])
    const activeTaskId = ref('')
    const expandedTaskIds = ref<string[]>([])
    const sortTaskList = vi.fn()
    const onOpenConversation = vi.fn().mockImplementation(async () => {
      expandedTaskIds.value = []
    })
    const workspace = useAgentTaskWorkspace({
      taskList,
      activeTaskId,
      expandedTaskIds,
      sortTaskList,
      onOpenConversation,
    })
    return { taskList, activeTaskId, expandedTaskIds, sortTaskList, onOpenConversation, workspace }
  }

  function historyRun(id: string, attempt: number, status: string) {
    return {
      ...serverRun(status), run_id: id,
      metadata: { task_context: { task_id: 'conversation-monthly', attempt } },
    }
  }

  it.each(['completed', 'waiting_approval', 'failed'])('shows the newest %s attempt even when the older one still reports running', async status => {
    const { workspace, taskList } = setup()
    const old = { ...historyRun('run-1', 1, 'running'), updated_at: '2026-08-11T00:00:00Z' }
    apiMock.listTasks.mockRejectedValueOnce(new Error('unavailable'))
    apiMock.listRuns.mockResolvedValueOnce({ success: true, data: [old, historyRun('run-2', 2, status)] })
    await workspace.refreshTasks()
    expect(taskList.value[0].payload).toMatchObject({ activeRunId: 'run-2', attempt: 2, rawRunStatus: status })
  })

  it.each(['older', 'ambiguous', 'invalid', 'partial'])('keeps a lost action locked on %s run history until a task snapshot arrives', async mode => {
    const { workspace, taskList } = setup()
    const run = historyRun('run-2', 2, 'running')
    const summary = { ...serverTask(), attempt: 2, active_run: run, active_run_id: run.run_id, runs: [run] }
    apiMock.listTasks.mockResolvedValue({ success: true, data: [summary] })
    await workspace.refreshTasks()
    const id = taskList.value[0].id
    apiMock.cancelRun.mockRejectedValueOnce(new Error('lost'))
    await workspace.controlTask(id, 'cancel')
    apiMock.listTasks.mockRejectedValueOnce(new Error('unavailable'))
    const rows = mode === 'older' ? [historyRun('run-1', 1, 'paused')]
      : mode === 'ambiguous' ? [run, historyRun('run-3', 2, 'paused')]
        : mode === 'invalid' ? [historyRun('run-2', 2.5, 'paused')] : [run]
    apiMock.listRuns.mockResolvedValueOnce({ success: true, data: rows })
    await workspace.refreshTasks()
    expect(taskList.value[0].payload).toMatchObject({ activeRunId: 'run-2', attempt: 2 })
    expect(workspace.taskControlStates.value[id].needsVerification).toBe(true)
    await workspace.controlTask(id, 'retry')
    expect(apiMock.retryRun).not.toHaveBeenCalled()
    await workspace.refreshTasks()
    expect(workspace.taskControlStates.value[id].needsVerification).toBe(false)
  })

  it('keeps a task missing from partial history and waits for authoritative recovery before archive or retry', async () => {
    const { workspace, taskList } = setup()
    apiMock.listTasks.mockResolvedValue({ success: true, data: [serverTask('failed')] })
    await workspace.refreshTasks()
    const id = taskList.value[0].id
    const verified = workspace.taskSyncState.value.lastVerifiedAt
    apiMock.listTasks.mockRejectedValueOnce(new Error('offline'))
    apiMock.listRuns.mockResolvedValueOnce({ success: true, data: [] })
    await workspace.refreshTasks()
    expect(taskList.value[0].id).toBe(id)
    expect(workspace.taskSyncState.value).toMatchObject({ stale: true, lastVerifiedAt: verified })
    await workspace.controlTask(id, 'retry')
    await workspace.archiveCompletedTasks()
    expect(apiMock.retryRun).not.toHaveBeenCalled()
    expect(apiMock.archiveTask).not.toHaveBeenCalled()
    await workspace.refreshTasks()
    await workspace.controlTask(id, 'retry')
    expect(apiMock.retryRun).toHaveBeenCalledExactlyOnceWith('run-1')
  })

  it('hydrates a server-backed task and restores its conversation', async () => {
    const state = setup()

    await state.workspace.refreshTasks()
    const task = state.taskList.value[0]
    await state.workspace.selectTask(task)

    expect(task.id).toBe('agent_task_conversation-monthly')
    expect(state.activeTaskId.value).toBe(task.id)
    expect(state.expandedTaskIds.value).toContain(task.id)
    expect(state.onOpenConversation).toHaveBeenCalledWith('conversation-monthly')
    expect(apiMock.markTaskRead).not.toHaveBeenCalled()
  })

  it.each(['missing', 'old'])('opens the authoritative conversation when the run context is %s', async mode => {
    const state = setup()
    const run = { ...serverRun(), metadata: { task_context: {
      task_id: 'conversation-monthly', conversation_id: mode === 'old' ? 'old-chat' : '',
    } } }
    apiMock.listTasks.mockResolvedValue({ success: true, data: [{
      ...serverTask(), conversation_id: 'original-chat', workspace_id: 'original-workspace', active_run: run, runs: [run],
    }] })
    await state.workspace.refreshTasks()
    const task = state.taskList.value[0]
    await state.workspace.selectTask(task)
    expect(state.onOpenConversation).toHaveBeenCalledExactlyOnceWith('original-chat')
    expect(task.payload?.workspaceId).toBe('original-workspace')
    expect(apiMock.continueRun).not.toHaveBeenCalled()
  })

  it.each(['empty', 'duplicate', 'bad-attempt', 'broken-step'])('recovers a separate task from %s history without unlocking controls', async mode => {
    const state = setup()
    const old = historyRun('run-1', 1, 'completed')
    const bad = mode === 'empty' ? [null] : mode === 'duplicate' ? [old, old]
      : mode === 'bad-attempt' ? [old, historyRun('bad', 2.5, 'failed')]
        : [{ ...old, steps: [null] }]
    apiMock.listTasks.mockRejectedValue(new Error('offline'))
    apiMock.listRuns.mockResolvedValue({ success: true, data: [...bad, anotherTask().active_run] })
    await state.workspace.refreshTasks()
    expect(state.taskList.value.map(row => row.id)).toEqual(['agent_task_second'])
    expect(state.workspace.taskSyncState.value.stale).toBe(true)
    await state.workspace.controlTask('agent_task_second', 'cancel')
    expect(apiMock.cancelRun).not.toHaveBeenCalled()
    await state.workspace.selectTask(state.taskList.value[0])
    expect(state.onOpenConversation).toHaveBeenCalledExactlyOnceWith('second')
  })

  it.each([true, false])('keeps the known row on cross-task run ID collisions, reverse=%s', async reverse => {
    const state = setup()
    await state.workspace.refreshTasks()
    const first = historyRun('conflict', 2, 'completed')
    const second = { ...anotherTask().active_run, run_id: 'conflict' }
    const independent = { ...serverRun(), run_id: 'run-3', metadata: { task_context: { task_id: 'third' } } }
    apiMock.listTasks.mockRejectedValueOnce(new Error('offline'))
    const data = [first, second, independent]
    apiMock.listRuns.mockResolvedValueOnce({ success: true, data: reverse ? data.reverse() : data })
    await state.workspace.refreshTasks()
    expect(state.taskList.value.map(row => row.id).sort()).toEqual(['agent_task_conversation-monthly', 'agent_task_third'])
    expect(state.taskList.value.find(row => row.id === 'agent_task_conversation-monthly')?.payload?.activeRunId).toBe('run-1')
    expect(state.workspace.taskSyncState.value.stale).toBe(true)
  })

  function anotherTask() {
    const run = { ...serverRun(), run_id: 'run-2', metadata: {
      task_context: { task_id: 'second', conversation_id: 'second' },
    } }
    return { ...serverTask(), task_id: 'second', active_run_id: run.run_id, active_run: run, runs: [run] }
  }

  it('does not reopen an earlier selection when its conversation finishes last', async () => {
    apiMock.listTasks.mockResolvedValue({ success: true, data: [serverTask(), anotherTask()] })
    const state = setup()
    await state.workspace.refreshTasks()
    expect(apiMock.listTasks).toHaveBeenCalledWith({ limit: 200, compact: true }, expect.any(AbortSignal))
    const [first, second] = state.taskList.value
    let release!: () => void
    state.onOpenConversation.mockReturnValueOnce(new Promise<void>(resolve => { release = resolve }))
    const late = state.workspace.selectTask(first)
    await state.workspace.selectTask(second)
    release()
    await late
    expect(state.activeTaskId.value).toBe(second.id)
    expect(state.expandedTaskIds.value).not.toContain(first.id)
    expect(apiMock.listTasks).toHaveBeenCalledTimes(2)
  })

  it('discards a late task conversation after manual session navigation', async () => {
    const state = setup()
    await state.workspace.refreshTasks()
    let release!: () => void
    state.onOpenConversation.mockReturnValueOnce(new Promise<void>(resolve => { release = resolve }))
    const pending = state.workspace.selectTask(state.taskList.value[0])
    state.workspace.invalidateSelection()
    state.activeTaskId.value = 'other'
    state.expandedTaskIds.value = []
    release()
    await pending
    expect(state.activeTaskId.value).toBe('other')
    expect(state.expandedTaskIds.value).toEqual([])
    expect(apiMock.listTasks).toHaveBeenCalledOnce()
  })

  it('does not restore a vanished task after opening its conversation', async () => {
    const state = setup()
    await state.workspace.refreshTasks()
    apiMock.listTasks.mockResolvedValueOnce({ success: true, data: [] })
    await state.workspace.selectTask(state.taskList.value[0])
    expect(state.activeTaskId.value).toBe('')
    expect(state.expandedTaskIds.value).toEqual([])
  })

  it.each(['selection', 'conversation', 'run', 'attempt', 'missing', 'uncertain', 'revoked', 'completed'])(
    'does not approve against an obsolete %s while awaiting the grant', async change => {
      const state = setup()
      apiMock.listTasks.mockResolvedValue({ success: true, data: [serverTask('waiting_user'), anotherTask()] })
      await state.workspace.refreshTasks()
      const [first, second] = state.taskList.value
      let release!: (value: unknown) => void
      apiMock.getRun.mockReturnValueOnce(new Promise(resolve => { release = resolve }))
      const pending = state.workspace.controlTask(first.id, 'approve')
      if (change === 'selection') await state.workspace.selectTask(second)
      else if (change === 'conversation') state.workspace.invalidateSelection()
      else {
        const updated = serverTask(change === 'uncertain' ? 'unknown' : change === 'completed' ? 'completed' : 'waiting_user')
        if (change === 'revoked') Object.assign(updated, { capabilities: { approve: false } })
        if (change === 'run') updated.active_run_id = updated.active_run.run_id = 'replacement'
        if (change === 'attempt') updated.attempt++
        apiMock.listTasks.mockResolvedValueOnce({ success: true, data: change === 'missing' ? [] : [updated] })
        await state.workspace.refreshTasks()
      }
      await flushPromises()
      const beforeRelease = state.workspace.taskControlStates.value[first.id].pending
      release({ success: true, data: serverRun('waiting_user'), approval: { grant: 'old' } })
      await pending
      expect(apiMock.continueRun).not.toHaveBeenCalled()
      expect(beforeRelease).toBeUndefined()
      expect(state.workspace.taskControlStates.value[first.id].needsVerification).toBeFalsy()
      if (change === 'selection') {
        expect(state.workspace.taskSyncState.value.stale).toBe(false)
        await state.workspace.controlTask(second.id, 'pause')
        expect(apiMock.pauseRun).toHaveBeenCalledOnce()
      }
    },
  )

  it.each(['pause', 'resume', 'cancel', 'retry'] as const)(
    'honors a withdrawn %s even when a stale control still emits the action', async action => {
      const { workspace, taskList } = setup()
      const task = serverTask(action === 'resume' ? 'paused' : action === 'retry' ? 'failed' : 'running')
      apiMock.listTasks.mockResolvedValueOnce({ success: true, data: [task] })
      await workspace.refreshTasks()
      const id = taskList.value[0].id
      const post = apiMock[`${action}Run`]
      apiMock.listTasks.mockResolvedValueOnce({ success: true, data: [{ ...task, capabilities: { [action]: false } }] })
      await workspace.refreshTasks()
      await workspace.controlTask(id, action)
      expect(post).not.toHaveBeenCalled()
      expect(workspace.taskControlStates.value[id]?.pending).toBeUndefined()
      expect(workspace.taskSyncState.value.stale).toBe(false)
      apiMock.listTasks.mockResolvedValue({ success: true, data: [{ ...task, capabilities: { [action]: true, approve: false } }] })
      await workspace.refreshTasks()
      expect(post).not.toHaveBeenCalled()
      await workspace.controlTask(id, action)
      expect(post).toHaveBeenCalledExactlyOnceWith('run-1')
    },
  )

  it.each(['pause', 'resume', 'cancel', 'retry'] as const)(
    'does not send %s while the original receipt is uncertain', async action => {
      const { workspace, taskList } = setup()
      const task = { ...serverTask(), metadata: { reconciliation_required: true }, capabilities: { [action]: true } }
      apiMock.listTasks.mockResolvedValue({ success: true, data: [task] })
      await workspace.refreshTasks()
      await workspace.controlTask(taskList.value[0].id, action)
      expect(apiMock[`${action}Run`]).not.toHaveBeenCalled()
    },
  )

  it.each(['pause', 'resume', 'cancel'] as const)(
    'waits for the worker to settle a matching %s without resubmission', async action => {
      const { workspace, taskList } = setup()
      const task = serverTask(action === 'resume' ? 'paused' : 'running')
      const command = { command_id: 'cmd', task_id: task.task_id, run_id: task.active_run_id, status: 'requested', action }
      const post = apiMock[`${action}Run`]
      apiMock.listTasks.mockResolvedValue({ success: true, data: [{ ...task, control_command: command }] })
      await workspace.refreshTasks()
      const id = taskList.value[0].id
      await workspace.controlTask(id, action)
      expect(post).not.toHaveBeenCalled()
      expect(taskList.value[0].payload?.capabilities).toMatchObject({ [action]: false })
      expect(taskList.value[0].stage).toContain('正在请求')
      apiMock.listTasks.mockResolvedValue({ success: true, data: [
        { ...task, control_command: { ...command, status: 'rejected' } },
      ] })
      await workspace.refreshTasks()
      expect(post).not.toHaveBeenCalled()
      await workspace.controlTask(id, action)
      expect(post).toHaveBeenCalledExactlyOnceWith('run-1')
    },
  )

  it.each(['task_id', 'run_id'])('ignores a pending command for a different %s', async field => {
    const { workspace, taskList } = setup()
    const task = serverTask()
    const command = { command_id: 'cmd', task_id: task.task_id, run_id: task.active_run_id,
      status: 'requested', action: 'pause', [field]: 'previous' }
    apiMock.listTasks.mockResolvedValue({ success: true, data: [{ ...task, control_command: command }] })
    await workspace.refreshTasks()
    expect(taskList.value[0].stage).not.toContain('正在请求')
    await workspace.controlTask(taskList.value[0].id, 'pause')
    expect(apiMock.pauseRun).toHaveBeenCalledExactlyOnceWith('run-1')
  })

  it.each(['run', 'attempt', 'uncertain', 'explicit'] as const)(
    'requires the original server snapshot after a local %s update', async change => {
      const { workspace, taskList } = setup()
      const task = serverTask()
      if (change === 'uncertain') Object.assign(task, { metadata: { reconciliation_required: true } })
      if (change === 'explicit') Object.assign(task.active_run, { capabilities: { pause: false } })
      apiMock.listTasks.mockResolvedValue({ success: true, data: [task] })
      await workspace.refreshTasks()
      const item = taskList.value[0]
      Object.assign(item.payload!, { rawRunStatus: 'running', capabilities: { pause: true } })
      if (change === 'run') item.payload!.activeRunId = 'other-run'
      if (change === 'attempt') item.payload!.attempt = 2
      await workspace.controlTask(item.id, 'pause')
      expect(apiMock.pauseRun).not.toHaveBeenCalled()
    },
  )

  it('keeps cancellation available while a pause on the same run is pending', async () => {
    const { workspace, taskList } = setup()
    const task = serverTask()
    const command = { command_id: 'cmd', task_id: task.task_id, run_id: task.active_run_id, status: 'requested', action: 'pause' }
    apiMock.listTasks.mockResolvedValue({ success: true, data: [{ ...task, control_command: command }] })
    await workspace.refreshTasks()
    await workspace.controlTask(taskList.value[0].id, 'cancel')
    expect(apiMock.cancelRun).toHaveBeenCalledExactlyOnceWith('run-1')
    expect(apiMock.pauseRun).not.toHaveBeenCalled()
  })

  it('keeps a submitted approval pending through navigation until readback', async () => {
    const state = setup()
    await state.workspace.refreshTasks()
    const id = state.taskList.value[0].id
    let release!: (value: unknown) => void
    apiMock.continueRun.mockReturnValueOnce(new Promise(resolve => { release = resolve }))
    const pending = state.workspace.controlTask(id, 'approve')
    await flushPromises()
    expect(apiMock.continueRun).toHaveBeenCalledOnce()
    state.workspace.invalidateSelection()
    await flushPromises()
    expect(state.workspace.taskControlStates.value[id].pending).toBe('approve')
    release({ success: true, data: serverRun() })
    await pending
    expect(apiMock.listTasks).toHaveBeenCalledTimes(2)
    expect(state.workspace.taskControlStates.value[id].message).toContain('已重新核对')
  })

  it('does not verify a lost request using a contradictory task snapshot', async () => {
    const state = setup()
    await state.workspace.refreshTasks()
    const id = state.taskList.value[0].id
    apiMock.cancelRun.mockRejectedValueOnce(new Error('lost'))
    await state.workspace.controlTask(id, 'cancel')
    const wrong = { ...serverTask('cancelled'), active_run: { ...serverRun('cancelled'), run_id: 'another' } }
    apiMock.listTasks.mockResolvedValueOnce({ success: true, data: [wrong] })
    await state.workspace.refreshTasks()
    expect(state.workspace.taskControlStates.value[id].needsVerification).toBe(true)
    expect(state.workspace.taskSyncState.value.stale).toBe(true)
    expect(state.taskList.value[0].status).toBe('running')
    expect(apiMock.listRuns).not.toHaveBeenCalled()
  })

  it.each(['resume', 'retry'] as const)('rechecks the original queue without repeating %s', async action => {
    const state = setup()
    await state.workspace.refreshTasks()
    const id = state.taskList.value[0].id
    const post = action === 'retry' ? apiMock.retryRun : apiMock.resumeRun
    post.mockRejectedValueOnce(queuedConflict)
    apiMock.listTasks.mockResolvedValueOnce({ success: true, data: [serverTask('queued')] })
    await state.workspace.controlTask(id, action)
    expect(post).toHaveBeenCalledOnce()
    expect(apiMock.listTasks).toHaveBeenCalledTimes(2)
    expect(state.workspace.taskSyncState.value.stale).toBe(false)
    expect(state.workspace.taskControlStates.value[id].message).toContain('未重复提交')
    expect(state.taskList.value[0].payload?.rawRunStatus).toBe('queued')
  })

  it('keeps missing queue readback unverified', async () => {
    const state = setup()
    await state.workspace.refreshTasks()
    const id = state.taskList.value[0].id
    apiMock.retryRun.mockRejectedValueOnce(queuedConflict)
    apiMock.listTasks.mockResolvedValueOnce({ success: true, data: [] })
    await state.workspace.controlTask(id, 'retry')
    expect(apiMock.listTasks).toHaveBeenCalledTimes(2)
    expect(state.workspace.taskControlStates.value[id].needsVerification).toBe(true)
    expect(state.workspace.taskSyncState.value.stale).toBe(true)
  })

  it('keeps conflicting retry task identity unconfirmed', async () => {
    const state = setup()
    await state.workspace.refreshTasks()
    const id = state.taskList.value[0].id
    apiMock.retryRun.mockResolvedValueOnce({ success: true, data: { ...serverRun(), task_id: 'other' } })
    await state.workspace.controlTask(id, 'retry')
    expect(state.workspace.taskControlStates.value[id].needsVerification).toBe(true)
    expect(state.workspace.taskControlStates.value[id].message).toBeUndefined()
  })

  it('controls the exact active run and refreshes the durable snapshot', async () => {
    const state = setup()
    await state.workspace.refreshTasks()

    await state.workspace.controlTask('agent_task_conversation-monthly', 'pause')
    await state.workspace.controlTask('agent_task_conversation-monthly', 'cancel')

    expect(apiMock.pauseRun).toHaveBeenCalledWith('run-1')
    expect(apiMock.cancelRun).toHaveBeenCalledWith('run-1')
    expect(apiMock.listTasks).toHaveBeenCalledTimes(3)
  })

  it.each(['completed', 'succeeded', 'timed_out', 'rejected'])('archives a %s task against the server without deleting a run', async status => {
    apiMock.listTasks
      .mockResolvedValueOnce({ success: true, data: [serverTask(status)] })
      .mockResolvedValue({ success: true, data: [] })
    const state = setup()
    await state.workspace.refreshTasks()

    await state.workspace.archiveCompletedTasks()
    await state.workspace.refreshTasks()

    expect(state.taskList.value).toHaveLength(0)
    expect(apiMock.archiveTask).toHaveBeenCalledWith('conversation-monthly')
    expect(apiMock.cancelRun).not.toHaveBeenCalled()
  })

  it('reads back partial batch archives and keeps the task whose archive failed', async () => {
    const first = serverTask('completed')
    const second = { ...serverTask('timed_out'), task_id: 'another' }
    apiMock.listTasks.mockResolvedValueOnce({ success: true, data: [first, second] })
      .mockResolvedValue({ success: true, data: [second] })
    apiMock.archiveTask.mockImplementation(async id => {
      if (id === 'another') throw new Error('归档未确认')
    })
    const state = setup()
    await state.workspace.refreshTasks()
    await expect(state.workspace.archiveCompletedTasks()).rejects.toThrow('归档未确认')
    expect(state.taskList.value.map(row => row.payload?.taskId)).toEqual(['another'])
  })

  it.each(['changed', 'wrong-receipt', 'empty'])('never announces a submitted approval for %s', async mode => {
    const state = setup()
    await state.workspace.refreshTasks()
    const id = state.taskList.value[0].id
    if (mode === 'changed') apiMock.getRun.mockResolvedValueOnce({ data: { run_id: 'other' } })
    else apiMock.continueRun.mockResolvedValueOnce(mode === 'empty' ? undefined : { success: true, data: { run_id: 'other' } })
    await state.workspace.controlTask(id, 'approve')
    const control = state.workspace.taskControlStates.value[id]
    expect(control.message).toBeUndefined()
    expect(control.needsVerification).toBe(true)
    expect(control.pending).toBeUndefined()
    expect(apiMock.continueRun).toHaveBeenCalledTimes(mode === 'changed' ? 0 : 1)
  })

  it('approves through a fresh action-bound grant and refreshes evidence', async () => {
    apiMock.listTasks.mockResolvedValue({ success: true, data: [serverTask('waiting_user')] })
    const state = setup()
    await state.workspace.refreshTasks()

    await state.workspace.controlTask('agent_task_conversation-monthly', 'approve')

    expect(apiMock.getRun).toHaveBeenCalledWith('run-1')
    expect(apiMock.continueRun).toHaveBeenCalledWith('run-1', {
      approval_grant: 'bound-grant',
    })
    expect(apiMock.listTasks).toHaveBeenCalledTimes(2)
  })

  it('uses the refreshed durable task snapshot to close the bound first-order onboarding', async () => {
    queueFirstAiTaskPrompt('这是我的新手第一单，请创建演示出货单')
    bindPendingFirstAiTaskRun('run-1', '这是我的新手第一单，请创建演示出货单')
    const completedRun = serverRun('completed')
    completedRun.intent = 'onboarding_first_order'
    completedRun.steps = [
      {
        step_id: 's1',
        node_id: 'n1',
        tool_id: 'business_db',
        action: 'read',
        status: 'completed',
        params: { entity: 'customers' },
        output: { success: true },
      },
      {
        step_id: 's2',
        node_id: 'n2',
        tool_id: 'business_db',
        action: 'read',
        status: 'completed',
        params: { entity: 'products' },
        output: { success: true },
      },
      {
        step_id: 's3',
        node_id: 'n3',
        tool_id: 'business_db',
        action: 'write',
        status: 'completed',
        params: { entity: 'shipment_records' },
        output: { success: true },
      },
    ]
    const task = serverTask('completed')
    task.runs = [completedRun]
    task.active_run = completedRun
    apiMock.listTasks.mockResolvedValue({ success: true, data: [task] })

    await setup().workspace.refreshTasks()

    expect(readProductFlowCompleted()).toBe(true)
    expect(isFirstAiTaskPending()).toBe(false)
  })

  it.each(['older-attempt', 'older-update', 'other-run', 'invalid-attempt'])(
    'does not let a late %s stream snapshot unlock a lost action or cancel its fresh read',
    async mode => {
      vi.useFakeTimers()
      const streams: EventTarget[] = []
      globalThis.EventSource = class extends EventTarget {
        constructor() { super(); streams.push(this) }
        close() {}
      } as unknown as typeof EventSource
      const latest = { ...serverTask(), attempt: 2, updated_at: '2026-08-10T08:08:00Z' }
      apiMock.listTasks.mockResolvedValueOnce({ success: true, data: [latest] })
      const { workspace, taskList } = setup()
      workspace.start()
      await vi.advanceTimersByTimeAsync(0)
      const id = taskList.value[0].id
      apiMock.cancelRun.mockRejectedValueOnce(new Error('lost'))
      await workspace.controlTask(id, 'cancel')
      let finish!: (value: unknown) => void
      apiMock.listTasks.mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
      const read = workspace.refreshTasks()
      const signal = apiMock.listTasks.mock.calls.at(-1)?.[1]
      const run = historyRun(mode === 'other-run' ? 'different' : 'run-1', 2, 'paused')
      const delayed = {
        ...serverTask('paused'), active_run_id: run.run_id, active_run: run, runs: [run],
        attempt: mode === 'older-attempt' ? 1 : mode === 'invalid-attempt' ? 2.5 : 2,
        updated_at: mode === 'older-update' ? '2026-08-10T08:07:00Z' : '2026-08-10T08:09:00Z',
      }
      streams[0].dispatchEvent(new MessageEvent('task.snapshot', { data: JSON.stringify([delayed]) }))
      expect(taskList.value[0].status).toBe('running')
      expect(workspace.taskControlStates.value[id].needsVerification).toBe(true)
      expect(signal.aborted).toBe(false)
      finish({ success: true, data: [{ ...latest, status: 'cancelled', updated_at: '2026-08-10T08:10:00Z' }] })
      await read
      expect(taskList.value[0].status).toBe('cancelled')
      expect(workspace.taskControlStates.value[id].needsVerification).toBe(false)
      workspace.stop()
    },
  )

  it.each(['duplicate', 'attempt', 'run', 'history', 'active', 'missing'])('keeps other tasks visible during a damaged %s snapshot', async mode => {
    vi.useFakeTimers()
    const streams: EventTarget[] = []
    globalThis.EventSource = class extends EventTarget {
      constructor() { super(); streams.push(this) }
      close() {}
    } as unknown as typeof EventSource
    const original = serverTask()
    const other = anotherTask()
    apiMock.listTasks.mockResolvedValueOnce({ success: true, data: [original, other] })
    const { workspace, taskList } = setup()
    workspace.start()
    await vi.advanceTimersByTimeAsync(0)
    const id = 'agent_task_conversation-monthly'
    const bad = serverTask('cancelled')
    const rows = mode === 'duplicate' ? [bad, original]
      : mode === 'attempt' ? [{ ...bad, attempt: 1.5 }]
        : mode === 'run' ? [{ ...bad, active_run_id: 'wrong' }]
          : mode === 'history' ? [{ ...bad, runs: [null] }]
            : mode === 'active' ? [{ ...bad, active_run_id: undefined, active_run: {} }] : [null]
    const status = (key: string) => taskList.value.find(item => item.id === key)?.status
    const recent = { ...other, status: 'completed', updated_at: '2026-08-10T09:01:00Z' }
    apiMock.listTasks.mockResolvedValueOnce({ success: true, data: [...rows, recent] })
    await workspace.refreshTasks()
    expect(status('agent_task_second')).toBe('success')
    expect(status(id)).toBe('running')
    expect(workspace.taskSyncState.value.stale).toBe(true)
    await workspace.controlTask(id, 'cancel')
    expect(apiMock.cancelRun).not.toHaveBeenCalled()
    const latest = { ...other, status: 'paused', updated_at: '2026-08-10T09:02:00Z' }
    streams[0].dispatchEvent(new MessageEvent('task.snapshot', { data: JSON.stringify([latest, ...rows]) }))
    expect(taskList.value.find(item => item.id === 'agent_task_second')?.payload?.rawRunStatus).toBe('paused')
    expect(status(id)).toBe('running')
    expect(workspace.taskSyncState.value.stale).toBe(true)
    apiMock.listTasks.mockResolvedValueOnce({ success: true, data: [bad, latest] })
    await workspace.refreshTasks()
    expect(status(id)).toBe('cancelled')
    expect(workspace.taskSyncState.value.stale).toBe(false)
    workspace.stop()
  })

  it('never confirms a lost command from a damaged batch, even when its row is readable', async () => {
    const { workspace, taskList } = setup()
    await workspace.refreshTasks()
    const id = taskList.value[0].id
    apiMock.cancelRun.mockRejectedValueOnce(new Error('lost'))
    await workspace.controlTask(id, 'cancel')
    const done = serverTask('cancelled')
    apiMock.listTasks.mockResolvedValueOnce({ success: true, data: [done, null] })
    await workspace.refreshTasks()
    expect(taskList.value[0].status).toBe('cancelled')
    expect(workspace.taskControlStates.value[id].needsVerification).toBe(true)
    expect(await workspace.archiveCompletedTasks()).toBe(false)
    expect(apiMock.archiveTask).not.toHaveBeenCalled()
    apiMock.listTasks.mockResolvedValueOnce({ success: true, data: [done] })
    await workspace.refreshTasks()
    expect(workspace.taskControlStates.value[id].needsVerification).toBe(false)
    expect(apiMock.cancelRun).toHaveBeenCalledOnce()
  })

  it.each(['stream', 'poll', 'stream-before-short-poll'])('updates other tasks in a mixed-age %s without confirming the old row', async source => {
    vi.useFakeTimers()
    const streams: EventTarget[] = []
    globalThis.EventSource = class extends EventTarget {
      constructor() { super(); streams.push(this) }
      close() {}
    } as unknown as typeof EventSource
    const original = { ...serverTask(), updated_at: '2026-08-10T09:00:00Z' }
    const other = anotherTask()
    apiMock.listTasks.mockResolvedValueOnce({ success: true, data: [original, other] })
    const { workspace, taskList } = setup()
    workspace.start()
    await vi.advanceTimersByTimeAsync(0)
    const id = 'agent_task_conversation-monthly'
    apiMock.cancelRun.mockRejectedValueOnce(new Error('lost'))
    await workspace.controlTask(id, 'cancel')
    const recent = { ...other, status: 'completed', updated_at: '2026-08-10T09:01:00Z' }
    const mixed = [serverTask('paused'), recent]
    let finish!: (value: unknown) => void
    apiMock.listTasks.mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
    const pending = workspace.refreshTasks()
    if (source !== 'poll') {
      streams[0].dispatchEvent(new MessageEvent('task.snapshot', { data: JSON.stringify(mixed) }))
      expect(apiMock.listTasks.mock.calls.at(-1)?.[1].aborted).toBe(false)
    } else {
      finish({ success: true, data: mixed })
      await pending
    }
    const status = (key: string) => taskList.value.find(item => item.id === key)?.status
    expect(status('agent_task_second')).toBe('success')
    expect(status(id)).toBe('running')
    expect(workspace.taskControlStates.value[id].needsVerification).toBe(true)
    const fresh = [{ ...original, status: 'cancelled', updated_at: '2026-08-10T09:02:00Z' }, recent]
    if (source !== 'poll') {
      finish({ success: true, data: source === 'stream' ? fresh : fresh.slice(0, 1) })
      await pending
    } else {
      apiMock.listTasks.mockResolvedValueOnce({ success: true, data: fresh })
      await workspace.refreshTasks()
    }
    expect(status(id)).toBe('cancelled')
    expect(status('agent_task_second')).toBe('success')
    expect(workspace.taskControlStates.value[id].needsVerification).toBe(false)
    apiMock.listTasks.mockResolvedValueOnce({ success: true, data: fresh.slice(0, 1) })
    await workspace.refreshTasks()
    expect(status('agent_task_second')).toBeUndefined()
    expect(workspace.taskSyncState.value.stale).toBe(false)
    workspace.stop()
  })

  it('forgets the previous account snapshot when the workspace stops', async () => {
    const { workspace, taskList } = setup()
    apiMock.listTasks.mockResolvedValueOnce({ success: true, data: [{ ...serverTask('completed'), attempt: 4 }] })
    await workspace.refreshTasks()
    workspace.stop()
    taskList.value = []
    await workspace.refreshTasks()
    expect(taskList.value[0].payload?.attempt).toBe(1)
    expect(workspace.taskSyncState.value.stale).toBe(false)
  })

  it('ignores an older poll after completion but accepts a higher attempt despite clock skew', async () => {
    const { workspace, taskList } = setup()
    apiMock.listTasks.mockResolvedValueOnce({ success: true, data: [{ ...serverTask('completed'), updated_at: '2026-08-10T08:20:00Z' }] })
    await workspace.refreshTasks()
    await workspace.refreshTasks()
    expect(taskList.value[0].status).toBe('success')
    const run = historyRun('next', 2, 'queued')
    const next = { ...serverTask('queued'), attempt: 2, active_run_id: 'next', active_run: run, runs: [run] }
    apiMock.listTasks.mockResolvedValueOnce({ success: true, data: [next] })
    await workspace.refreshTasks()
    expect(taskList.value[0].payload?.activeRunId).toBe('next')
    expect(workspace.taskSyncState.value.stale).toBe(false)
  })

  it.each(['tasks', 'runs', 'failure'] as const)('keeps newer stream evidence when an earlier %s read settles and retains slow polling', async (source) => {
    class FakeEventSource {
      static instances: FakeEventSource[] = []
      readonly listeners = new Map<string, (event: MessageEvent) => void>()
      onerror: (() => void) | null = null
      closed = false

      constructor(readonly url: string) {
        FakeEventSource.instances.push(this)
      }

      addEventListener(type: string, listener: EventListenerOrEventListenerObject): void {
        this.listeners.set(type, listener as (event: MessageEvent) => void)
      }

      emit(type: string, payload: unknown): void {
        this.listeners.get(type)?.({ data: JSON.stringify(payload) } as MessageEvent)
      }

      close(): void {
        this.closed = true
      }
    }

    globalThis.EventSource = FakeEventSource as unknown as typeof EventSource
    vi.useFakeTimers()
    let settle!: () => void
    const pending = new Promise((resolve, reject) => {
      settle = source === 'failure'
        ? () => reject(new Error('late read failure'))
        : () => resolve({ success: true, data: [source === 'runs' ? serverRun() : serverTask()] })
    })
    if (source === 'runs') {
      apiMock.listTasks.mockRejectedValueOnce(new Error('task list unavailable'))
      apiMock.listRuns.mockReturnValueOnce(pending)
    } else apiMock.listTasks.mockReturnValueOnce(pending)
    const state = setup()
    state.workspace.start()
    await vi.advanceTimersByTimeAsync(0)

    expect(FakeEventSource.instances[0]?.url).toContain('/api/agent/tasks/events/stream')
    const completed = { ...serverTask('completed'), updated_at: '2026-08-10T08:02:00Z' }
    FakeEventSource.instances[0]?.emit('task.snapshot', [completed])
    expect(state.taskList.value[0]?.status).toBe('success')
    const verified = { ...state.workspace.taskSyncState.value }
    settle()
    await vi.advanceTimersByTimeAsync(0)
    expect(state.taskList.value[0]?.status).toBe('success')
    expect(state.workspace.taskSyncState.value).toEqual(verified)
    expect(apiMock.listRuns).toHaveBeenCalledTimes(source === 'runs' ? 1 : 0)

    await vi.advanceTimersByTimeAsync(14_999)
    expect(apiMock.listTasks).toHaveBeenCalledTimes(1)
    await vi.advanceTimersByTimeAsync(1)
    expect(apiMock.listTasks).toHaveBeenCalledTimes(2)

    state.workspace.stop()
    expect(FakeEventSource.instances[0]?.closed).toBe(true)
  })
  it.each(['tasks', 'runs'])('bounds a stalled %s read and ignores its late result', async source => {
    vi.useFakeTimers()
    const { workspace, taskList } = setup()
    await workspace.refreshTasks()
    let release!: (value: unknown) => void
    const stalled = new Promise(resolve => { release = resolve })
    if (source === 'tasks') apiMock.listTasks.mockReturnValueOnce(stalled)
    else {
      apiMock.listTasks.mockRejectedValueOnce(new Error('unavailable'))
      apiMock.listRuns.mockReturnValueOnce(stalled)
    }
    const pending = workspace.refreshTasks()
    await vi.advanceTimersByTimeAsync(12_000)
    await pending
    expect(workspace.taskSyncState.value).toMatchObject({ checking: false, stale: true })
    expect(taskList.value[0].status).toBe('running')
    const signal = apiMock.listTasks.mock.calls.at(-1)?.[1]
    expect(signal.aborted).toBe(true)
    if (source === 'runs') expect(apiMock.listRuns.mock.calls[0][1]).toBe(signal)
    apiMock.listTasks.mockResolvedValueOnce({ success: true, data: [serverTask('completed')] })
    await workspace.refreshTasks()
    release({ success: true, data: [source === 'tasks' ? serverTask() : serverRun()] })
    await vi.advanceTimersByTimeAsync(0)
    expect(taskList.value[0].status).toBe('success')
    expect(workspace.taskSyncState.value.stale).toBe(false)
    expect(apiMock.listRuns).toHaveBeenCalledTimes(source === 'tasks' ? 0 : 1)
    workspace.stop()
  })

  it.each([401, 403, 429])('does not fetch run history after a %i task response', async status => {
    const { workspace } = setup()
    apiMock.listTasks.mockRejectedValueOnce({ status })
    await workspace.refreshTasks()
    expect(workspace.taskSyncState.value.stale).toBe(true)
    expect(apiMock.listRuns).not.toHaveBeenCalled()
  })

  it('checks once after a stream disconnect and backs off until the next valid snapshot', async () => {
    vi.useFakeTimers()
    const streams: Array<{ onerror: (() => void) | null }> = []
    globalThis.EventSource = class extends EventTarget {
      onerror: (() => void) | null = null
      constructor() { super(); streams.push(this) }
      close() {}
    } as unknown as typeof EventSource
    const { workspace } = setup()
    workspace.start()
    await vi.advanceTimersByTimeAsync(0)
    streams[0].onerror?.()
    await vi.advanceTimersByTimeAsync(0)
    expect(apiMock.listTasks).toHaveBeenCalledTimes(2)
    expect(workspace.taskSyncState.value).toMatchObject({ stale: false, error: '' })
    await vi.advanceTimersByTimeAsync(1500)
    streams[1].onerror?.()
    await vi.advanceTimersByTimeAsync(2999)
    expect(streams).toHaveLength(2)
    expect(apiMock.listTasks).toHaveBeenCalledTimes(2)
    await vi.advanceTimersByTimeAsync(1)
    expect(streams).toHaveLength(3)
    workspace.stop()
  })

  it('discards an in-flight refresh after the workspace stops', async () => {
    let resolve!: (value: unknown) => void
    apiMock.listTasks.mockReturnValueOnce(new Promise((r) => { resolve = r }))
    const state = setup()
    const pending = state.workspace.refreshTasks()
    state.workspace.stop()
    resolve({ success: true, data: [serverTask()] })
    await pending
    expect(state.taskList.value).toEqual([])
    expect(apiMock.listRuns).not.toHaveBeenCalled()
  })

  it('does not approve an old task after the workspace is stopped', async () => {
    const state = setup()
    await state.workspace.refreshTasks()
    let resolve!: (value: unknown) => void
    apiMock.getRun.mockReturnValueOnce(new Promise((r) => { resolve = r }))
    const pending = state.workspace.controlTask(state.taskList.value[0].id, 'approve')
    state.workspace.stop()
    resolve({ success: true, approval: { grant: 'old-grant' } })
    await pending
    expect(apiMock.continueRun).not.toHaveBeenCalled()
  })

  it('rejects conflicting controls while a request is pending and unlocks after readback', async () => {
    const state = setup()
    await state.workspace.refreshTasks()
    const id = state.taskList.value[0].id
    let release!: (value: unknown) => void
    apiMock.pauseRun.mockReturnValueOnce(new Promise(resolve => { release = resolve }))
    apiMock.listTasks.mockResolvedValue({ success: true, data: [serverTask('paused')] })
    const pending = state.workspace.controlTask(id, 'pause')
    expect(state.workspace.taskControlStates.value[id].pending).toBe('pause')
    await state.workspace.controlTask(id, 'pause')
    await state.workspace.controlTask(id, 'cancel')
    expect(apiMock.pauseRun).toHaveBeenCalledTimes(1)
    expect(apiMock.cancelRun).not.toHaveBeenCalled()
    release({ success: true })
    await pending
    await flushPromises()
    expect(state.taskList.value[0].status).toBe('paused')
    expect(state.workspace.taskControlStates.value[id].pending).toBeUndefined()
  })

  it('shows uncertain control failures and blocks another mutation until a successful status check', async () => {
    const state = setup()
    await state.workspace.refreshTasks()
    const id = state.taskList.value[0].id
    apiMock.cancelRun.mockRejectedValueOnce(new Error('503'))
    await state.workspace.controlTask(id, 'cancel')
    expect(state.workspace.taskControlStates.value[id]).toMatchObject({ needsVerification: true, error: expect.stringContaining('取消未确认成功') })
    expect(state.workspace.taskSyncState.value.stale).toBe(true)
    await state.workspace.controlTask(id, 'retry')
    expect(apiMock.retryRun).not.toHaveBeenCalled()
    await state.workspace.refreshTasks()
    expect(state.workspace.taskControlStates.value[id].needsVerification).toBe(false)
    expect(state.workspace.taskControlStates.value[id].error).toBe('')
    expect(state.workspace.taskControlStates.value[id].message).toContain('已重新核对')
  })

  it('does not clear a lost cancellation with a list requested before the failure', async () => {
    const { workspace, taskList } = setup()
    await workspace.refreshTasks()
    const id = taskList.value[0].id
    let release!: (value: unknown) => void
    apiMock.listTasks.mockReturnValueOnce(new Promise(resolve => { release = resolve }))
    const oldRead = workspace.refreshTasks()
    apiMock.cancelRun.mockRejectedValueOnce(new Error('offline'))
    await workspace.controlTask(id, 'cancel')
    release({ success: true, data: [serverTask()] })
    await oldRead
    await workspace.controlTask(id, 'retry')
    expect(apiMock.retryRun).not.toHaveBeenCalled()
    expect(workspace.taskControlStates.value[id].needsVerification).toBe(true)
    await workspace.refreshTasks()
    expect(workspace.taskControlStates.value[id].needsVerification).toBe(false)
  })

  it('keeps an acknowledged pause unverified across missing and uncertain snapshots', async () => {
    const { workspace, taskList } = setup()
    await workspace.refreshTasks()
    const id = taskList.value[0].id
    apiMock.listTasks.mockResolvedValueOnce({ success: true, data: [] })
    await workspace.controlTask(id, 'pause')
    expect(workspace.taskControlStates.value[id].error).toContain('当前结果无法核实')
    apiMock.listTasks.mockResolvedValueOnce({ success: true, data: [serverTask('unknown')] })
    await workspace.refreshTasks()
    expect(workspace.taskControlStates.value[id].needsVerification).toBe(true)
    apiMock.listTasks.mockResolvedValueOnce({ success: true, data: [serverTask('paused')] })
    await workspace.refreshTasks()
    expect(workspace.taskControlStates.value[id].needsVerification).toBe(false)
  })

  it('waits for the acknowledged retry run before enabling another control', async () => {
    const { workspace, taskList } = setup()
    await workspace.refreshTasks()
    const id = taskList.value[0].id
    const run = { ...serverRun('queued'), run_id: 'run-2' }
    apiMock.retryRun.mockResolvedValueOnce({ success: true, data: run })
    await workspace.controlTask(id, 'retry')
    await workspace.refreshTasks()
    await workspace.controlTask(id, 'retry')
    expect(apiMock.retryRun).toHaveBeenCalledTimes(1)
    expect(workspace.taskControlStates.value[id].needsVerification).toBe(true)
    const next = { ...serverTask('queued'), active_run_id: run.run_id, active_run: run, runs: [run] }
    apiMock.listTasks.mockResolvedValueOnce({ success: true, data: [next] })
    await workspace.refreshTasks()
    expect(workspace.taskControlStates.value[id].needsVerification).toBe(false)
  })

  it('lets a confirmed newer attempt proceed after a lost retry response', async () => {
    const { workspace, taskList } = setup()
    await workspace.refreshTasks()
    const id = taskList.value[0].id
    apiMock.retryRun.mockRejectedValueOnce(new Error('offline'))
    await workspace.controlTask(id, 'retry')
    const run = { ...serverRun(), run_id: 'run-2' }
    const next = { ...serverTask(), active_run_id: run.run_id, active_run: run, runs: [run] }
    apiMock.listTasks.mockResolvedValueOnce({ success: true, data: [next] })
    await workspace.refreshTasks()
    expect(workspace.taskControlStates.value[id].needsVerification).toBe(true)
    apiMock.listTasks.mockResolvedValue({ success: true, data: [{ ...next, attempt: 2 }] })
    await workspace.refreshTasks()
    expect(workspace.taskControlStates.value[id].message).toContain('已切换')
    await workspace.controlTask(id, 'pause')
    expect(apiMock.pauseRun).toHaveBeenCalledWith('run-2')
  })

  it('preserves the last verified snapshot on outage and does not label acknowledged control as applied', async () => {
    const state = setup()
    await state.workspace.refreshTasks()
    const id = state.taskList.value[0].id
    const lastVerifiedAt = state.workspace.taskSyncState.value.lastVerifiedAt
    apiMock.listTasks.mockRejectedValue(new Error('503'))
    apiMock.listRuns.mockRejectedValue(new Error('offline'))
    await state.workspace.controlTask(id, 'pause')
    expect(state.taskList.value[0].status).toBe('running')
    expect(state.workspace.taskSyncState.value).toMatchObject({ stale: true, lastVerifiedAt, checking: false })
    expect(state.workspace.taskControlStates.value[id].error).toContain('请求已提交，但当前结果无法核实')
    expect(state.workspace.taskControlStates.value[id].message).toBeUndefined()
    state.workspace.stop()
    expect(state.workspace.taskControlStates.value).toEqual({})
    expect(state.workspace.taskSyncState.value.lastVerifiedAt).toBe(0)
  })

  it('stops the task poll and event stream when a cached chat page is left', async () => {
    class FakeEventSource {
      static instances: FakeEventSource[] = []
      closed = false
      onerror: (() => void) | null = null
      constructor(readonly url: string) { FakeEventSource.instances.push(this) }
      addEventListener(): void {}
      close(): void {
        if (this.closed) return
        this.closed = true
        this.onerror?.()
      }
    }
    globalThis.EventSource = FakeEventSource as unknown as typeof EventSource
    vi.useFakeTimers()
    const visible = ref(true)
    const Child = defineComponent({
      setup() {
        const workspace = useAgentTaskWorkspace({
          taskList: ref<TaskItem[]>([]),
          activeTaskId: ref(''),
          expandedTaskIds: ref<string[]>([]),
          sortTaskList: () => undefined,
        })
        onMounted(() => workspace.start())
        ;(globalThis as { __sectionDWorkspace?: { start: () => void } }).__sectionDWorkspace = workspace
        return () => h('div')
      },
    })
    const Root = defineComponent({
      setup() { return { visible } },
      components: { Child },
      template: '<keep-alive><Child v-if="visible" /></keep-alive>',
    })
    const wrapper = mount(Root)
    await vi.advanceTimersByTimeAsync(0)
    await Promise.resolve()
    expect(apiMock.listTasks).toHaveBeenCalled()
    const stream = FakeEventSource.instances[0]
    expect(stream?.closed).toBe(false)
    await vi.advanceTimersByTimeAsync(15_000)
    const whileVisible = apiMock.listTasks.mock.calls.length
    expect(whileVisible).toBeGreaterThan(1)

    visible.value = false
    await wrapper.vm.$nextTick()
    expect(stream?.closed).toBe(true)
    const whileHidden = apiMock.listTasks.mock.calls.length
    const streamsWhileHidden = FakeEventSource.instances.length
    const hiddenWorkspace = (globalThis as { __sectionDWorkspace?: { start: () => void } }).__sectionDWorkspace
    expect(hiddenWorkspace).toBeTruthy()
    hiddenWorkspace?.start()
    await vi.advanceTimersByTimeAsync(45_000)
    expect(apiMock.listTasks.mock.calls.length).toBe(whileHidden)
    expect(FakeEventSource.instances.length).toBe(streamsWhileHidden)

    visible.value = true
    await wrapper.vm.$nextTick()
    await vi.advanceTimersByTimeAsync(15_000)
    expect(apiMock.listTasks.mock.calls.length).toBeGreaterThan(whileHidden)
    wrapper.unmount()
  })

  it('stops an orphaned chat workspace poll when the visible chat page leaves', async () => {
    class FakeEventSource {
      static instances: FakeEventSource[] = []
      closed = false
      onerror: (() => void) | null = null
      constructor(readonly url: string) { FakeEventSource.instances.push(this) }
      addEventListener(): void {}
      close(): void {
        if (this.closed) return
        this.closed = true
        this.onerror?.()
      }
    }
    globalThis.EventSource = FakeEventSource as unknown as typeof EventSource
    vi.useFakeTimers()
    const visible = ref(true)
    const Child = defineComponent({
      setup() {
        const workspace = useAgentTaskWorkspace({
          taskList: ref<TaskItem[]>([]),
          activeTaskId: ref(''),
          expandedTaskIds: ref<string[]>([]),
          sortTaskList: () => undefined,
        })
        onMounted(() => workspace.start())
        return () => h('div')
      },
    })
    const Root = defineComponent({
      setup() { return { visible } },
      components: { Child },
      template: '<div><keep-alive><Child v-if="visible" /></keep-alive><Child /></div>',
    })
    const wrapper = mount(Root)
    await vi.advanceTimersByTimeAsync(0)
    await Promise.resolve()
    expect(FakeEventSource.instances).toHaveLength(2)
    visible.value = false
    await wrapper.vm.$nextTick()
    expect(FakeEventSource.instances.every((stream) => stream.closed)).toBe(true)
    const whileHidden = apiMock.listTasks.mock.calls.length
    const streamsWhileHidden = FakeEventSource.instances.length
    await vi.advanceTimersByTimeAsync(45_000)
    expect(apiMock.listTasks.mock.calls.length).toBe(whileHidden)
    expect(FakeEventSource.instances.length).toBe(streamsWhileHidden)
    wrapper.unmount()
  })

})
