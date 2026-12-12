import { ref } from 'vue'
import { beforeEach, expect, it, vi } from 'vitest'
import agentRunsApi, { type AgentRunResponse } from '@/api/agentRuns'
import { useCanonicalChatTaskBridge } from '../useCanonicalChatTaskBridge'
import { useChatTaskList } from '../useChatTaskList'
import type { ShipmentTask } from '../useShipmentTask'
import { useChatOrchestrationTaskExecution } from './useChatOrchestrationTaskExecution'

vi.mock('@/api/agentRuns', () => ({ default: { getRun: vi.fn(), getTask: vi.fn(), createTask: vi.fn() } }))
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
