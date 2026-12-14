import { useChatTaskPanelPersistence, persistTaskPanelState } from '../useChatPersistence'
import { ref } from 'vue'
import { beforeEach, expect, it, vi } from 'vitest'
import agentRunsApi, { type AgentRunResponse } from '@/api/agentRuns'
import { useCanonicalChatTaskBridge } from '../useCanonicalChatTaskBridge'
import { useChatTaskList } from '../useChatTaskList'
import type { ShipmentTask } from '../useShipmentTask'
import { useChatOrchestrationTaskExecution } from './useChatOrchestrationTaskExecution'

vi.mock('@/api/agentRuns', () => ({ default: { getRun: vi.fn(), getTask: vi.fn(), createTask: vi.fn(), continueRun: vi.fn() } }))
beforeEach(() => vi.resetAllMocks())

function setup() {
  const list = useChatTaskList()
  const currentTask = ref<ShipmentTask | null>({
    type: 'shipment_generate', customOrderNumber: 'A1', agentTaskId: 'task1', agentRunId: 'run1',
    payload: { tool_id: 'shipment_generate', params: {} },
  } as ShipmentTask)
  const lastShipmentExecution = ref(null)
  const canonicalTaskBridge = useCanonicalChatTaskBridge({
    sessionId: ref('s'), createTaskId: list.createTaskId, refreshTasks: vi.fn(),
  })
  const deps = {
    ...list, currentTask, lastShipmentExecution, canonicalTaskBridge,
    captureCurrent: () => () => true, isExecuting: ref(false), orderNumberFetching: ref(false),
    addAndSaveMessage: vi.fn(), hydrateTaskOrderNumber: vi.fn(), enrichShipmentPreviewProducts: vi.fn(),
    getLastAiMessageRef: vi.fn(), persistTaskPanelStateForSession: vi.fn(), handleAutoAction: vi.fn(),
  }
  return { ...deps, ...useChatOrchestrationTaskExecution(deps) }
}

function result(status: string, run = 'run1'): AgentRunResponse {
  return { success: true, data: { run_id: run, user_id: 'u', message: '发货', status } }
}

it('keeps the original row through queue, lost read and print handoff', async () => {
  const api = setup()
  vi.mocked(agentRunsApi.getRun).mockResolvedValueOnce(result('queued'))
    .mockRejectedValueOnce(new Error('offline')).mockResolvedValueOnce(result('completed'))
  await api.confirmTask()
  const id = api.taskList.value[0].id
  expect(api.taskList.value[0].status).toBe('queued')
  await api.confirmTask()
  expect(api.taskList.value).toMatchObject([{id, status: 'blocked'}])
  await api.confirmTask()
  expect(api.taskList.value).toMatchObject([{id, stage: '发货单已生成，待打印',
    payload: {activeRunId: 'run1', taskId: 'task1', rawRunStatus: 'completed'}}])
  expect(api.lastShipmentExecution.value).toMatchObject({taskListId: id})
  expect(agentRunsApi.createTask).not.toHaveBeenCalled()
})

it('separates attempts and reports a confirmed cancellation on its own row', async () => {
  const api = setup()
  vi.mocked(agentRunsApi.getRun).mockResolvedValueOnce(result('running'))
    .mockResolvedValueOnce(result('queued', 'run2')).mockResolvedValueOnce(result('cancelled', 'run2'))
  await api.confirmTask()
  Object.assign(api.currentTask.value!, {agentRunId: 'run2'})
  await api.confirmTask()
  await api.confirmTask()
  expect(api.taskList.value).toMatchObject([
    {status: 'running', payload: {activeRunId: 'run1'}},
    {status: 'cancelled', payload: {activeRunId: 'run2'}},
  ])
})

it('does not leave a local running placeholder after a conversation change', async () => {
  const api = setup()
  vi.mocked(agentRunsApi.getRun).mockImplementationOnce(async () => {
    api.currentTask.value = null
    return result('queued')
  })
  await api.confirmTask()
  expect(api.taskList.value).toEqual([])
})

it('links a recovered admission to its original progress without submitting again', async () => {
  const api = setup()
  api.currentTask.value = { type: 'shipment_generate', customOrderNumber: 'A1',
    payload: {tool_id: 'shipment_generate', params: {}} }
  vi.mocked(agentRunsApi.createTask).mockRejectedValueOnce(new Error('lost reply'))
  await api.confirmTask()
  const pending = api.taskList.value[0]
  expect(pending.status).toBe('blocked')
  const taskId = pending.payload?.taskId as string
  expect(taskId).toBeTruthy()
  vi.mocked(agentRunsApi.getTask).mockResolvedValueOnce({
    success: true, data: {task_id: taskId, active_run_id: 'run1'},
  } as Awaited<ReturnType<typeof agentRunsApi.getTask>>)
  vi.mocked(agentRunsApi.getRun).mockResolvedValueOnce(result('failed'))
  await api.confirmTask()
  expect(api.taskList.value).toMatchObject([{ id: pending.id, status: 'failed',
    payload: {taskId, activeRunId: 'run1', rawRunStatus: 'failed'} }])
  expect(agentRunsApi.createTask).toHaveBeenCalledOnce()
})

it.each(['queued', 'running', 'unknown', 'paused'])('checks a %s task without approving a newly available grant', async status => {
  const api = setup()
  const waiting = { ...result('waiting_user'), approval: { grant: 'fresh' } } as AgentRunResponse
  vi.mocked(agentRunsApi.getRun).mockResolvedValueOnce(result(status)).mockResolvedValue(waiting)
  vi.mocked(agentRunsApi.createTask).mockResolvedValue(waiting)
  vi.mocked(agentRunsApi.continueRun).mockResolvedValue(result('completed'))
  await api.confirmTask()
  const pending = api.currentTask.value?.agentReceiptPending
  await api.confirmTask()
  expect(agentRunsApi.createTask).not.toHaveBeenCalled()
  expect(agentRunsApi.continueRun).not.toHaveBeenCalled()
  expect(pending).toBe(true)
  expect(api.currentTask.value?.agentReceiptPending).toBeFalsy()
  await api.confirmTask()
  expect(agentRunsApi.continueRun).toHaveBeenCalledOnce()
  expect(api.currentTask.value?.completed).toBe(true)
})

it('recovers a lost admission by task ID after the local preview is gone', async () => {
  const api = setup()
  api.currentTask.value = { type: 'shipment_generate', agentTaskId: 'task1', agentReceiptPending: true } as ShipmentTask
  vi.mocked(agentRunsApi.getTask).mockResolvedValueOnce({
    success: true, data: { task_id: 'task1', active_run_id: 'run1' },
  } as Awaited<ReturnType<typeof agentRunsApi.getTask>>)
  vi.mocked(agentRunsApi.getRun).mockResolvedValueOnce(result('completed'))
  await api.confirmTask()
  expect(api.currentTask.value?.completed).toBe(true)
  expect(agentRunsApi.createTask).not.toHaveBeenCalled()
  expect(agentRunsApi.continueRun).not.toHaveBeenCalled()
})

it.each(['admission', 'approval'])('only reads the original run after reloading during %s', async phase => {
  const api = setup()
  const panel = useChatTaskPanelPersistence({ ...api, sessionId: ref('reload') })
  if (phase === 'admission') Reflect.deleteProperty(api.currentTask.value!, 'agentRunId')
  panel.persistTaskPanelStateForSession()
  api.currentTask.value = null
  panel.applyPersistedTaskPanelStateForSession()
  const waiting = { ...result('waiting_user'), approval: { grant: 'fresh' } } as AgentRunResponse
  vi.mocked(agentRunsApi.getTask).mockResolvedValueOnce({
    success: true, data: { task_id: 'task1', active_run_id: 'run1' },
  } as Awaited<ReturnType<typeof agentRunsApi.getTask>>)
  vi.mocked(agentRunsApi.getRun).mockResolvedValue(waiting)
  vi.mocked(agentRunsApi.createTask).mockResolvedValue(waiting)
  vi.mocked(agentRunsApi.continueRun).mockResolvedValue(result('completed'))
  await api.confirmTask()
  expect(agentRunsApi.createTask).not.toHaveBeenCalled()
  expect(agentRunsApi.continueRun).not.toHaveBeenCalled()
  expect(agentRunsApi.getRun).toHaveBeenCalledExactlyOnceWith('run1', expect.any(AbortSignal))
  expect(api.currentTask.value).toMatchObject({ completed: false, agentTaskId: 'task1', agentRunId: 'run1' })
  await api.confirmTask()
  expect(agentRunsApi.continueRun).toHaveBeenCalledOnce()
})

it('keeps valid progress and the current card when a neighboring cached task is corrupt', () => {
  const api = setup()
  const panel = useChatTaskPanelPersistence({ ...api, sessionId: ref('partial') })
  const valid = { id: 'valid', title: '发货', type: 'shipment', source: 'shipment', status: 'running', startedAt: 1, updatedAt: 1 }
  persistTaskPanelState('partial', {
    taskList: [null, valid, {}, 'bad'] as never, activeTaskId: 'missing', expandedTaskIds: ['missing', 'valid'],
    taskFilter: 'all', currentTask: api.currentTask.value, savedAt: 1,
  })
  api.currentTask.value = null
  panel.applyPersistedTaskPanelStateForSession()
  expect(api.taskList.value).toEqual([valid])
  expect(api.activeTaskId.value).toBe('valid')
  expect(api.expandedTaskIds.value).toEqual(['valid'])
  expect(api.currentTask.value).toMatchObject({ agentReceiptPending: true, agentRunId: 'run1' })
})
