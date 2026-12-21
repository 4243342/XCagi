import { flushPromises, mount } from '@vue/test-utils'
import { defineComponent, h, KeepAlive, effectScope, nextTick, reactive, ref } from 'vue'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import type { AgentTaskSummary } from '@/api/agentRuns'
import { invalidateEnterpriseSessionCache } from '@/utils/authSessionCache'
import { resolveWorkspaceSessionId, resolveWorkspaceTaskMessageSource, selectConversationApprovalTask, useRoutedTaskWorkspace, useTaskApprovalFeedback, useWorkspaceTaskDetail } from './useRoutedTaskWorkspace'

const apiMock = vi.hoisted(() => ({ markTaskRead: vi.fn(), getRun: vi.fn(), continueRun: vi.fn(), getTask: vi.fn() }))
const toast = vi.hoisted(() => vi.fn())
vi.mock('./useAppToast', () => ({ showAppToast: toast }))
vi.mock('@/api/agentRuns', () => ({ default: apiMock }))

const firstTask = {
  id: 'local-1',
  type: 'agent',
  title: '客户B销售开票',
  source: 'agent' as const,
  status: 'blocked' as const,
  progress: 45,
  stage: '等待审批',
  startedAt: 1,
  updatedAt: 2,
  payload: { taskId: 'task-approval' },
}
const secondTask = {
  ...firstTask,
  id: 'local-2',
  title: '月度经营报告',
  status: 'success' as const,
  progress: 100,
  stage: '任务完成',
  payload: { taskId: 'task-result' },
}

describe('useRoutedTaskWorkspace', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    apiMock.markTaskRead.mockResolvedValue({ success: true })
  })

  it('isolates the selected task, switches its conversation and durably marks it read', async () => {
    const props = reactive({
      workspaceTaskId: 'task-approval',
      workspaceConversationId: 'chat-approval',
    })
    const currentSessionId = ref('chat-approval')
    const taskList = ref([firstTask, secondTask])
    const filteredTaskList = ref([firstTask, secondTask])
    const activeTaskId = ref('local-2')
    const loadSession = vi.fn(async (conversationId: string) => {
      currentSessionId.value = conversationId
    })
    const markTaskRead = vi.fn(async () => undefined)
    const taskSummaries = ref<AgentTaskSummary[]>([
      {
        task_id: 'task-approval',
        user_id: 'owner',
        title: '客户B销售开票（服务端）',
        source: 'agent',
        task_type: 'agent',
        status: 'waiting_user',
        attention_state: 'approval_required',
        approval_required: true,
        execution_status: 'not_started', approval_status: 'pending', verification_status: 'not_started', delivery_status: 'not_started',
        unread_count: 0,
        attempt: 2,
        run_count: 3,
        progress: {
          percent: 45,
          completed_units: 1,
          settled_units: 1,
          total_units: 2,
          current_unit: 2,
          stage: '等待审批',
          detail: '确认开票',
          status: 'waiting_user',
          attempt: 2,
          indeterminate: false,
          basis: 'steps' as const,
        },
      },
    ])
    const scope = effectScope()
    const workspace = scope.run(() =>
      useRoutedTaskWorkspace({
        props,
        currentSessionId,
        taskList,
        filteredTaskList,
        activeTaskId,
        taskSummaries,
        loadSession,
      }),
    )!
    await nextTick()

    expect(resolveWorkspaceSessionId(props)).toBe('chat-approval')
    expect(workspace.workspaceMode.value).toBe(true)
    expect(workspace.visibleTaskList.value).toEqual([firstTask])
    expect(workspace.visibleFilteredTaskList.value).toEqual([firstTask])
    expect(workspace.visibleActiveTaskId.value).toBe('local-1')
    expect(workspace.activeWorkspaceTask.value?.title).toBe('客户B销售开票')
    expect(markTaskRead).not.toHaveBeenCalled()
    expect(workspace.activeWorkspaceSummary.value?.task_id).toBe('task-approval')
    expect(workspace.workspaceHeader.value).toMatchObject({
      title: '客户B销售开票（服务端）',
      status: 'waiting_user',
      stage: '等待审批',
      progress: 45,
      approvalRequired: true,
      stateDimensions: { execution_status: 'not_started', approval_status: 'pending', verification_status: 'not_started', delivery_status: 'not_started' },
      attempt: 2,
      runCount: 3,
    })
    expect(loadSession).not.toHaveBeenCalled()

    taskSummaries.value[0].progress = {
      ...taskSummaries.value[0].progress!, basis: 'status', percent: 0, indeterminate: true, stage: '等待依赖解除',
    }
    expect(workspace.workspaceHeader.value).toMatchObject({ progress: undefined, stage: '任务已阻塞，请核对原因' })

    taskSummaries.value[0].progress = {
      ...taskSummaries.value[0].progress!, basis: 'files', percent: 62, indeterminate: false,
      stage: '结果待核对', detail: '13/21 份已完成 · 已确认写入 141 行',
    }
    expect(workspace.workspaceHeader.value).toMatchObject({
      stage: '结果待核对', progress: 62, detail: '13/21 份已完成 · 已确认写入 141 行',
    })

    const task = taskSummaries.value[0]
    task.status = 'blocked'
    task.progress = { ...task.progress!, basis: 'status', status: 'blocked', indeterminate: true,
      stage: '任务已阻塞，请核对原因', detail: '启动运行服务时，服务暂时不可用。本轮未开始执行。' }
    expect(workspace.workspaceHeader.value.detail).toBe(task.progress.detail)
    task.attempt = 3
    expect(workspace.workspaceHeader.value.detail).toBeUndefined()
    task.attempt = 2
    task.status = 'running'
    expect(workspace.workspaceHeader.value.detail).toBeUndefined()

    props.workspaceTaskId = 'task-result'
    props.workspaceConversationId = 'chat-result'
    await nextTick()

    expect(loadSession).toHaveBeenCalledWith('chat-result')
    expect(markTaskRead).not.toHaveBeenCalled()
    expect(workspace.visibleTaskList.value).toEqual([secondTask])
    expect(workspace.visibleActiveTaskId.value).toBe('local-2')
    scope.stop()
  })

  it('falls back from conversation to task id and leaves the normal chat list unchanged', () => {
    expect(resolveWorkspaceSessionId({ workspaceTaskId: 'task-only' })).toBe('task-only')

    const scope = effectScope()
    const taskList = ref([firstTask, secondTask])
    const workspace = scope.run(() =>
      useRoutedTaskWorkspace({
        props: {},
        currentSessionId: ref('normal-chat'),
        taskList,
        filteredTaskList: ref([secondTask]),
        activeTaskId: ref('local-2'),
        loadSession: vi.fn(),
      }),
    )!

    expect(workspace.workspaceMode.value).toBe(false)
    expect(workspace.visibleTaskList.value).toEqual(taskList.value)
    expect(workspace.visibleFilteredTaskList.value).toEqual([secondTask])
    expect(workspace.visibleActiveTaskId.value).toBe('local-2')
    scope.stop()
  })

  it('builds a safe workspace header when only the routed task id is available', async () => {
    const scope = effectScope()
    const loadSession = vi.fn(async () => undefined)
    const props = reactive<{ workspaceTaskId?: string }>({})
    const workspace = scope.run(() =>
      useRoutedTaskWorkspace({
        props,
        currentSessionId: ref('normal-chat'),
        taskList: ref([]),
        filteredTaskList: ref([]),
        activeTaskId: ref(''),
        taskSummaries: ref([]),
        loadSession,
      }),
    )!
    props.workspaceTaskId = 'server-only-task'
    await nextTick()

    expect(loadSession).toHaveBeenCalledWith('server-only-task')
    expect(apiMock.markTaskRead).not.toHaveBeenCalled()
    expect(workspace.activeWorkspaceTask.value).toBeNull()
    expect(workspace.activeWorkspaceSummary.value).toBeNull()
    expect(workspace.workspaceHeader.value).toEqual({
      title: 'server-only-task',
      status: '',
      stage: '未知',
      progress: undefined,
      unreadCount: 0,
      approvalRequired: false,
      stateDimensions: { execution_status: 'unknown', approval_status: 'unknown', verification_status: 'unknown', delivery_status: 'unknown' },
      attempt: 1,
      runCount: 1,
      capabilities: {},
    })
    scope.stop()
  })

  it('passes the selected original run dimensions when no task summary is available', () => {
    const phases = { execution_status: 'completed', approval_status: 'approved', verification_status: 'failed', delivery_status: 'withheld' }
    const current = { ...firstTask, payload: { ...firstTask.payload, stateDimensions: phases } }
    const scope = effectScope()
    const workspace = scope.run(() => useRoutedTaskWorkspace({
      props: { workspaceTaskId: 'task-approval' }, currentSessionId: ref('task-approval'),
      taskList: ref([current, secondTask]), filteredTaskList: ref([current, secondTask]), activeTaskId: ref('local-1'),
      taskSummaries: ref([]), loadSession: vi.fn(),
    }))!
    expect(workspace.workspaceHeader.value.stateDimensions).toEqual(phases)
    expect(workspace.workspaceHeader.value.approvalRequired).toBe(false)
    scope.stop()
  })
})

describe('workspace message source', () => {
  const current = makeTaskSummary({ task_id: 'a', active_run_id: 'r', status: 'running' })
  const detail = makeTaskSummary({
    ...current,
    active_run: { run_id: 'r', user_id: 'owner', message: 'original request', status: 'running', final_output: { output: 'old' } },
  })

  it.each(['completed', 'failed', 'cancelled', 'unknown', 'waiting_user'])(
    'keeps the current summary status %s rather than the old run', status => {
      expect(resolveWorkspaceTaskMessageSource({ ...current, status }, detail)).toMatchObject({ status, run: null })
    },
  )

  it.each([
    { active_run_id: 'other' }, { attempt: 2 }, { task_id: 'b' },
    { user_id: 'other' }, { tenant_id: 'other' },
  ])('does not use fallback evidence from a different snapshot %o', change => {
    expect(resolveWorkspaceTaskMessageSource({ ...current, ...change }, detail).run).toBeNull()
  })

  it('does not substitute historical runs for an unbound current run', () => {
    const history = { ...detail, active_run_id: undefined, active_run: undefined, runs: [detail.active_run!] }
    expect(resolveWorkspaceTaskMessageSource(history, null).run).toBeNull()
    expect(resolveWorkspaceTaskMessageSource(null, history).run).toBeNull()
    expect(resolveWorkspaceTaskMessageSource({ ...history, active_run: detail.active_run }, null).run).toBe(detail.active_run)
  })

  it('does not resurrect a history run rejected by the full detail envelope', () => {
    // The server can return null for active_run while retaining history.
    const rejected = { ...current, active_run: null, runs: [detail.active_run!] } as unknown as AgentTaskSummary
    expect(resolveWorkspaceTaskMessageSource(rejected, null).run).toBeNull()
    expect(resolveWorkspaceTaskMessageSource(rejected, detail).run).toBeNull()
    expect(resolveWorkspaceTaskMessageSource(null, rejected).run).toBeNull()
    expect(resolveWorkspaceTaskMessageSource(current, rejected).run).toBeNull()
    expect(resolveWorkspaceTaskMessageSource(detail, rejected).run).toBeNull()
    expect(resolveWorkspaceTaskMessageSource(current, detail).run).toBe(detail.active_run)
    expect(resolveWorkspaceTaskMessageSource(
      { ...detail, updated_at: '2026-12-21T06:41:00Z' },
      { ...rejected, updated_at: '2026-12-21T06:40:00Z' },
    ).run).toBe(detail.active_run)
  })

  it('preserves same-run evidence, embedded evidence and detail-only fallback', () => {
    expect(resolveWorkspaceTaskMessageSource(current, detail).run).toBe(detail.active_run)
    expect(resolveWorkspaceTaskMessageSource(current, { ...detail, active_run_id: undefined }).run).toBe(detail.active_run)
    expect(resolveWorkspaceTaskMessageSource(detail, null).run).toBe(detail.active_run)
    expect(resolveWorkspaceTaskMessageSource(null, detail).run).toBe(detail.active_run)
  })
})

describe('workspace task detail', () => {
  function setup() {
    const taskId = ref('a')
    const summary = ref<AgentTaskSummary | null>(null)
    const page = ref('owner-a')
    const scope = effectScope()
    const calls: { id: string; signal: AbortSignal; resolve: (value: unknown) => void; reject: (reason: unknown) => void }[] = []
    apiMock.getTask.mockReset().mockImplementation((id: string, _: unknown, signal: AbortSignal) =>
      new Promise((resolve, reject) => calls.push({ id, signal, resolve, reject })))
    const detail = scope.run(() => useWorkspaceTaskDetail({
      workspaceTaskId: taskId, activeWorkspaceSummary: summary, pageScopeKey: () => page.value,
    }))!
    return { taskId, summary, page, scope, calls, detail }
  }
  const response = (id: string, status: string, runId?: string) => ({
    success: true, data: makeTaskSummary({ task_id: id, status, active_run_id: runId }),
  })

  it.each([true, false])('rejects stale A→B→A reads (same tick: %s)', async sameTick => {
    const { taskId, scope, calls, detail } = setup()
    await flushPromises()
    taskId.value = 'b'
    if (!sameTick) await flushPromises()
    taskId.value = 'a'
    await flushPromises()
    expect(calls.map(call => call.id)).toEqual(sameTick ? ['a', 'a'] : ['a', 'b', 'a'])
    const latest = calls[calls.length - 1]
    latest.resolve(response('a', 'completed'))
    await flushPromises()
    for (const old of calls.slice(0, -1)) {
      expect(old.signal.aborted).toBe(true)
      old.resolve(response(old.id, 'failed'))
    }
    await flushPromises()
    expect(detail.value?.status).toBe('completed')
    scope.stop()
  })

  it('retires a detail request when the same run changes status or attempt', async () => {
    const { summary, scope, calls, detail } = setup()
    summary.value = makeTaskSummary({ task_id: 'a', active_run_id: 'r', status: 'running' })
    await flushPromises()
    summary.value = { ...summary.value!, status: 'completed' }
    await flushPromises()
    expect(calls[0].signal.aborted).toBe(true)
    calls[0].resolve(response('a', 'running', 'r'))
    await flushPromises()
    expect(detail.value).toBeNull()
    summary.value = { ...summary.value!, attempt: 2 }
    await flushPromises()
    expect(calls[1].signal.aborted).toBe(true)
    calls[1].resolve(response('a', 'failed', 'r'))
    calls[2].resolve({ success: true, data: makeTaskSummary({ task_id: 'a', active_run_id: 'r', status: 'completed', attempt: 2 }) })
    await flushPromises()
    expect(detail.value?.attempt).toBe(2)
    expect(detail.value?.status).toBe('completed')
    scope.stop()
  })

  it('rejects a changed run and preserves only the current run detail', async () => {
    const { summary, scope, calls, detail } = setup()
    summary.value = makeTaskSummary({ task_id: 'a', active_run_id: 'r1' })
    await flushPromises()
    summary.value = makeTaskSummary({ task_id: 'a', active_run_id: 'r2' })
    await flushPromises()
    expect(calls[0].signal.aborted).toBe(true)
    calls[1].resolve(response('a', 'completed', 'r1'))
    calls[0].resolve(response('a', 'failed', 'r1'))
    await flushPromises()
    expect(detail.value).toBeNull()
    summary.value = makeTaskSummary({ task_id: 'a', active_run_id: 'r3' })
    await flushPromises()
    calls[2].resolve(response('a', 'completed', 'r3'))
    await flushPromises()
    expect(detail.value?.active_run_id).toBe('r3')
    scope.stop()
  })

  it.each(['scope', 'auth'])('clears detail and retires pending reads on %s changes', async change => {
    const { page, scope, calls, detail } = setup()
    await flushPromises()
    calls[0].resolve(response('a', 'completed'))
    await flushPromises()
    expect(detail.value?.status).toBe('completed')
    page.value = 'owner-b'
    expect(detail.value).toBeNull()
    await flushPromises()
    if (change === 'scope') page.value = 'owner-a'
    else invalidateEnterpriseSessionCache()
    await flushPromises()
    expect(calls[1].signal.aborted).toBe(true)
    calls[1].resolve(response('a', 'failed'))
    calls[2].reject(new Error('read failed'))
    await flushPromises()
    expect(detail.value).toBeNull()
    scope.stop()
  })

  it('does not write a detail after its scope is disposed', async () => {
    const { scope, calls, detail } = setup()
    await flushPromises()
    scope.stop()
    expect(calls[0].signal.aborted).toBe(true)
    calls[0].resolve(response('a', 'completed'))
    await flushPromises()
    expect(detail.value).toBeNull()
  })
})

describe('task approval feedback', () => {
  it('shows task approval failure instead of silently swallowing it', async () => {
    const syncSessionMessages = vi.fn()
    const approveTask = vi.fn().mockRejectedValue(new Error('permission denied'))
    const actions = useTaskApprovalFeedback({ currentSessionId: ref('original'), approveTask, syncSessionMessages })
    await actions.approveTaskWithFeedback('task')
    expect(toast).toHaveBeenCalledWith('permission denied', 'error', { duration: 8000 })
  })

  it.each(['session', 'page', 'dispose'])('retires pending reads immediately on %s changes', async change => {
    toast.mockClear()
    apiMock.continueRun.mockClear()
    const currentSessionId = ref('original')
    const page = ref('task-a')
    const syncSessionMessages = vi.fn()
    const scope = effectScope()
    const actions = scope.run(() => useTaskApprovalFeedback({
      currentSessionId, pageScopeKey: () => page.value, approveTask: vi.fn(), syncSessionMessages,
    }))!
    let release!: (value: unknown) => void
    apiMock.getRun.mockReturnValueOnce(new Promise(resolve => { release = resolve }))
    const settled = vi.fn()
    const pending = actions.approveRunFromChat('run', 'step').then(settled)
    if (change === 'dispose') scope.stop()
    else {
      const key = change === 'session' ? currentSessionId : page
      const original = key.value
      key.value = 'away'
      key.value = original
    }
    await flushPromises()
    const retired = settled.mock.calls.length
    release({ approval: { grant: 'old', step_id: 'step' } })
    await pending
    await flushPromises()
    expect(apiMock.continueRun).not.toHaveBeenCalled()
    expect(syncSessionMessages).not.toHaveBeenCalled()
    expect(toast).not.toHaveBeenCalled()
    expect(retired).toBe(1)
    scope.stop()
  })

  it('retires a cached page on deactivation and allows a new approval after activation', async () => {
    const visible = ref(true)
    const syncSessionMessages = vi.fn()
    let actions!: ReturnType<typeof useTaskApprovalFeedback>
    const page = defineComponent({
      setup() {
        actions = useTaskApprovalFeedback({ currentSessionId: ref('a'), approveTask: vi.fn(), syncSessionMessages })
        return () => h('div')
      },
    })
    const wrapper = mount({ render: () => h(KeepAlive, null, () => visible.value ? h(page) : null) })
    let release!: (value: unknown) => void
    apiMock.getRun.mockClear().mockReturnValueOnce(new Promise(resolve => { release = resolve }))
      .mockResolvedValueOnce({ approval: { grant: 'fresh', step_id: 'step' } })
    apiMock.continueRun.mockClear().mockResolvedValue({ success: true })
    const old = actions.approveRunFromChat('run', 'step')
    visible.value = false
    await nextTick()
    await actions.approveRunFromChat('run', 'step')
    visible.value = true
    await nextTick()
    await actions.approveRunFromChat('run', 'step')
    release({ approval: { grant: 'old', step_id: 'step' } })
    await old
    await flushPromises()
    expect(apiMock.getRun).toHaveBeenCalledTimes(2)
    expect(apiMock.continueRun).toHaveBeenCalledOnce()
    expect(syncSessionMessages).toHaveBeenCalledOnce()
    const guard = syncSessionMessages.mock.calls[0][0].isCurrent
    expect(guard()).toBe(true)
    wrapper.unmount()
    expect(guard()).toBe(false)
  })

  it('holds a submitted run until it settles and ignores a late rejection after returning', async () => {
    toast.mockClear()
    const currentSessionId = ref('a')
    const syncSessionMessages = vi.fn()
    const actions = useTaskApprovalFeedback({ currentSessionId, approveTask: vi.fn(), syncSessionMessages })
    apiMock.getRun.mockClear().mockResolvedValue({ approval: { grant: 'fresh', step_id: 'step' } })
    let reject!: (reason: unknown) => void
    apiMock.continueRun.mockClear().mockReturnValueOnce(new Promise((_, fail) => { reject = fail }))
    const first = actions.approveRunFromChat('run', 'step')
    const duplicate = actions.approveRunFromChat('run', 'step')
    await flushPromises()
    currentSessionId.value = 'b'
    currentSessionId.value = 'a'
    const returned = actions.approveRunFromChat('run', 'step')
    reject({ status: 403 })
    await Promise.all([first, duplicate, returned])
    expect(apiMock.getRun).toHaveBeenCalledOnce()
    expect(apiMock.continueRun).toHaveBeenCalledOnce()
    expect(syncSessionMessages).not.toHaveBeenCalled()
    expect(toast).not.toHaveBeenCalled()
    apiMock.continueRun.mockResolvedValueOnce({ success: true })
    await actions.approveRunFromChat('run', 'step')
    expect(apiMock.continueRun).toHaveBeenCalledTimes(2)
    expect(syncSessionMessages).toHaveBeenCalledOnce()
  })

  it('does not continue an approval after switching conversation during grant retrieval', async () => {
    const currentSessionId = ref('original')
    apiMock.getRun.mockImplementation(async () => {
      currentSessionId.value = 'other'
      return { approval: { grant: 'g' } }
    })
    apiMock.continueRun.mockClear()
    const syncSessionMessages = vi.fn()
    const actions = useTaskApprovalFeedback({ currentSessionId, approveTask: vi.fn(), syncSessionMessages })
    await actions.approveRunFromChat('run')
    expect(apiMock.continueRun).not.toHaveBeenCalled()
    expect(syncSessionMessages).not.toHaveBeenCalled()
  })

  it.each(['new', undefined, 'original'])('binds chat approval to the displayed event when the latest is %s', async eventId => {
    toast.mockClear()
    apiMock.getRun.mockResolvedValue({
      approval: { grant: 'current', step_id: 'step' },
      data: { run_id: 'run', events: eventId ? [{
        event_type: 'step.waiting_user', event_id: eventId, run_id: 'run', data: { step_id: 'step' },
      }] : [] },
    })
    apiMock.continueRun.mockClear().mockResolvedValue({ success: true })
    const syncSessionMessages = vi.fn()
    const actions = useTaskApprovalFeedback({ currentSessionId: ref('a'), approveTask: vi.fn(), syncSessionMessages })
    await actions.approveRunFromChat('run', 'step', 'original')
    expect(apiMock.continueRun).toHaveBeenCalledTimes(eventId === 'original' ? 1 : 0)
    expect(toast).toHaveBeenCalledTimes(eventId === 'original' ? 0 : 1)
    expect(syncSessionMessages).toHaveBeenCalledOnce()
  })

  it('refreshes without approving when a different step is now waiting', async () => {
    apiMock.getRun.mockResolvedValue({ approval: { grant: 'other', step_id: 'step-3' } })
    apiMock.continueRun.mockClear()
    const syncSessionMessages = vi.fn()
    const actions = useTaskApprovalFeedback({ currentSessionId: ref('original'), approveTask: vi.fn(), syncSessionMessages })

    await actions.approveRunFromChat('run', 'step-2')

    expect(apiMock.continueRun).not.toHaveBeenCalled()
    expect(syncSessionMessages).toHaveBeenCalledOnce()
  })

  it('refreshes the owned conversation after a successful run approval', async () => {
    apiMock.getRun.mockResolvedValue({ approval: { grant: 'fresh', step_id: 'step-2' } })
    apiMock.continueRun.mockResolvedValue({ success: true })
    const syncSessionMessages = vi.fn()
    const actions = useTaskApprovalFeedback({ currentSessionId: ref('original'), approveTask: vi.fn(), syncSessionMessages })
    await actions.approveRunFromChat('run', 'step-2')
    expect(apiMock.continueRun).toHaveBeenCalledWith('run', {
      approval_grant: 'fresh', runtime_context: { source: 'chat_run_trace_approval' },
    })
    expect(syncSessionMessages).toHaveBeenCalledOnce()
  })
})

function makeTaskSummary(overrides: Partial<AgentTaskSummary>): AgentTaskSummary {
  return {
    task_id: 'task-default',
    user_id: 'owner',
    title: '默认任务',
    source: 'agent',
    task_type: 'agent',
    status: 'waiting_user',
    attention_state: 'approval_required',
    approval_required: true,
    attempt: 1,
    run_count: 1,
    ...overrides,
  }
}

describe('selectConversationApprovalTask', () => {
  const root = makeTaskSummary({
    task_id: 'run-root',
    root_run_id: 'run-root',
    active_run_id: 'run-root',
    conversation_id: 'chat-1',
    title: '生成经营分析报告',
  })
  const child = makeTaskSummary({
    task_id: 'codex-approval',
    root_run_id: 'run-root',
    active_run_id: 'run-child-approval',
    conversation_id: 'chat-1',
    title: 'generate_office_document.execute',
  })
  const otherConversation = makeTaskSummary({
    task_id: 'run-other',
    active_run_id: 'run-other',
    conversation_id: 'chat-2',
  })

  it('selects the actionable child run for the current conversation and root', () => {
    const selected = selectConversationApprovalTask(
      [root, child, otherConversation],
      'chat-1',
      'run-root',
    )

    expect(selected?.task_id).toBe('codex-approval')
    expect(selected?.active_run_id).toBe('run-child-approval')
  })

  it('does not leak approval tasks from another conversation', () => {
    expect(selectConversationApprovalTask([root, child, otherConversation], 'chat-missing', 'run-root')).toBeNull()
  })

  it('returns a root approval when no child approval exists', () => {
    const completed = makeTaskSummary({
      task_id: 'codex-done',
      status: 'completed',
      attention_state: 'result_unread',
      approval_required: false,
      conversation_id: 'chat-1',
    })

    expect(selectConversationApprovalTask([root, completed], 'chat-1', 'run-root')?.task_id).toBe('run-root')
  })

  it('returns null when the current conversation has no approval task', () => {
    const completed = makeTaskSummary({
      task_id: 'codex-done',
      status: 'completed',
      attention_state: 'result_unread',
      approval_required: false,
      conversation_id: 'chat-1',
    })

    expect(selectConversationApprovalTask([completed], 'chat-1', '')).toBeNull()
  })

  it('exposes the child approval in the chat header even without a taskId route', () => {
    const currentSessionId = ref('chat-1')
    const scope = effectScope()
    const workspace = scope.run(() => useRoutedTaskWorkspace({
      props: {},
      currentSessionId,
      taskList: ref([]),
      filteredTaskList: ref([]),
      activeTaskId: ref(''),
      taskSummaries: ref([root, child, otherConversation]),
      loadSession: vi.fn(),
    }))!

    expect(workspace.workspaceMode.value).toBe(false)
    expect(workspace.showContextBar.value).toBe(true)
    expect(workspace.conversationApprovalTask.value?.task_id).toBe('codex-approval')
    expect(workspace.contextHeader.value).toMatchObject({
      title: '生成经营分析报告',
      status: 'waiting_approval',
      approvalRequired: true,
      progress: 0,
    })
  })
})
