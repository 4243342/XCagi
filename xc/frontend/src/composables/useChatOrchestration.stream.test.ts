import { describe, it, expect, vi, beforeEach, onTestFinished } from 'vitest'
import { effectScope, nextTick, ref } from 'vue'
import { setActivePinia, createPinia } from 'pinia'
import { flushPromises, mount } from '@vue/test-utils'
import type { AgentRunTraceData } from '@/utils/agentRunTraceModel'
import ChatMessageList from '@/components/chat/ChatMessageList.vue'
import { parseApprovalCardFromPayload } from '@/utils/chatApprovalCard'
import { lastChatModelRoute } from '@/utils/chatModelRoute'
import { productReadAccountEpoch } from '@/utils/productReadAccountScope'
import { readDroppedRoundOutcome } from '@/utils/droppedRoundPresentation'

vi.mock('@/components/chat/AgentRunTrace.vue', () => ({ default: { template: '<div />' } }))

const {
  applyPlainTextToMessageIndex,
  pushStreamingAiShell,
  saveMessage,
  sendChatStream,
  resumeChatStream,
  getConversation,
  reconcileTurn,
  readPlannerSseResponse,
  requestChatByModeWithTimeout,
  refreshHistorySessions,
  syncAgentRunFromPayload,
  attachApprovalCardToLastAiMessage,
  attachBusinessResultToLastAiMessage,
  attachAgentRunTraceToLastAiMessage,
  queueVoice, addMessage, addAndSaveMessage, previewMeta, searchProducts, observeTool, getRun, listTasks, listEvents, continueRun, cancelRun, streamMode, modState,
  approvalGetMyRequests, approvalApprove, loadSessionMocks,
} = vi.hoisted(() => ({
  applyPlainTextToMessageIndex: vi.fn(),
  pushStreamingAiShell: vi.fn(() => 0),
  saveMessage: vi.fn().mockResolvedValue(undefined),
  sendChatStream: vi.fn(),
  resumeChatStream: vi.fn(),
  getConversation: vi.fn(),
  reconcileTurn: vi.fn(),
  readPlannerSseResponse: vi.fn(),
  requestChatByModeWithTimeout: vi.fn(),
  refreshHistorySessions: vi.fn().mockResolvedValue(undefined),
  syncAgentRunFromPayload: vi.fn().mockResolvedValue(undefined),
  attachApprovalCardToLastAiMessage: vi.fn(),
  attachBusinessResultToLastAiMessage: vi.fn(),
  attachAgentRunTraceToLastAiMessage: vi.fn(),
  queueVoice: vi.fn(), addMessage: vi.fn(), addAndSaveMessage: vi.fn().mockResolvedValue(undefined), previewMeta: vi.fn(), searchProducts: vi.fn(), observeTool: vi.fn(),
  streamMode: { enabled: true, realShipment: false }, modState: { activeModId: '', mods: [], modsForUi: [], setActiveModId: vi.fn() },
  getRun: vi.fn(), listTasks: vi.fn(), listEvents: vi.fn(), continueRun: vi.fn(), cancelRun: vi.fn(),
  approvalGetMyRequests: vi.fn(), approvalApprove: vi.fn(), loadSessionMocks: [] as Array<ReturnType<typeof vi.fn>>,
}))

vi.mock('./useChatMessages', async importOriginal => {
  const { ref } = await import('vue')
  const { chatMessageExtrasFromServerRow } = await importOriginal<typeof import('./useChatMessages')>()
  return {
    chatMessageExtrasFromServerRow,
    useChatMessages: () => ({
      messages: ref([]),
      addMessage,
      addAndSaveMessage,
      saveMessage,
      pushStreamingAiShell,
      applyPlainTextToMessageIndex,
      clearMessages: vi.fn(),
      flushMessagesCache: vi.fn(),
      loadMessages: vi.fn(),
      syncFromServer: vi.fn().mockResolvedValue(undefined),
      queueVoice,
      clearVoiceQueue: vi.fn(),
    }),
  }
})
vi.mock('./useChatTaskList', () => ({
  useChatTaskList: () => ({
    taskList: ref([]),
    activeTaskId: ref(''),
    expandedTaskIds: ref([]),
    taskFilter: ref('all'),
    activeTask: ref(null),
    filteredTaskList: ref([]),
    createTaskId: (p: string) => `${p}-1`,
    sortTaskList: vi.fn(),
    upsertTask: vi.fn(),
    finishTask: vi.fn(),
    failTask: vi.fn(),
    cancelTask: vi.fn(),
    retryTask: vi.fn(),
    toggleTaskExpanded: vi.fn(),
    setTaskFilter: vi.fn(),
    clearTaskHistory: vi.fn(),
    jumpToTaskMessage: vi.fn(),
  }),
}))
vi.mock('./useChatPersistence', () => ({
  readPersistedExcelAnalysisContext: vi.fn(() => null),
  persistExcelAnalysisContext: vi.fn(),
  resolveExcelFilePathFromAnalysis: vi.fn(),
  resolveExcelSheetOptionsFromContext: vi.fn(() => []),
  extractLikelyProductQueryKeyword: vi.fn(() => null),
  clearPersistedTaskPanelState: vi.fn(),
  useChatHistoryPersistence: () => ({
    toPlainText: (s: string) => s,
    isWelcomeMessage: () => false,
  }),
  useChatTaskPanelPersistence: () => ({
    persistTaskPanelStateForSession: vi.fn(),
    applyPersistedTaskPanelStateForSession: vi.fn(),
  }),
}))
vi.mock('./useShipmentTask', async importOriginal => {
  const actual = await importOriginal<typeof import('./useShipmentTask')>()
  const { ref } = await import('vue')
  return {
    useShipmentTask: (...args: Parameters<typeof actual.useShipmentTask>) => streamMode.realShipment ? actual.useShipmentTask(...args) : ({
      lastShipmentExecution: ref(null),
      handleModifyCommand: vi.fn(),
      hydrateTaskOrderNumber: vi.fn(),
      enrichShipmentPreviewProducts: vi.fn(),
      getTaskTableColumns: vi.fn(() => []),
      getTaskTableItems: vi.fn(() => []),
      getTaskOrderNumber: vi.fn(() => ''),
      showTaskConfirm: vi.fn(),
      confirmTask: vi.fn(),
      cancelTask: vi.fn(),
      refetchTaskOrderNumber: vi.fn(),
      handleShipmentDownloadClick: vi.fn(),
      startPrintFromTaskCard: vi.fn(),
      handleAutoAction: vi.fn(),
    }),
  }
})
vi.mock('./usePrintService', async () => {
  const { ref } = await import('vue')
  return {
    usePrintService: () => ({
      isPrinting: ref(false),
      executePrintTask: vi.fn(),
      buildPrintSummaryMessage: vi.fn(),
    }),
  }
})
vi.mock('./useChatWorkflowPanel', () => ({
  useChatWorkflowPanel: () => ({
    registerWorkflowPanelWatchers: vi.fn(),
    mountWorkflowPanel: vi.fn(),
    unmountWorkflowPanel: vi.fn(),
  }),
}))
vi.mock('./useChatExcelContext', () => ({
  useChatExcelContext: () => ({
    bindExcelSheetToChat: vi.fn(),
    bindAllExcelSheetsToChat: vi.fn(),
    resolveExcelAnalysisContextForRequest: vi.fn(() => null),
    lastExcelAnalysisContext: ref(null),
    linkedExcelSheet: ref(''),
    linkedExcelAllSheets: ref(false),
    multimodalStaging: ref([]),
    multimodalPendingCount: ref(0),
    excelSheetOptions: ref([]),
    injectExcelContextPayload: vi.fn((p: unknown) => p),
    consumeMultimodalIntoPlannerContext: vi.fn(),
    onMultimodalFileChange: vi.fn(),
  }),
}))
vi.mock('./useChatRequest', () => ({
  useChatRequest: () => ({
    loadingProgressText: ref(''),
    chatBatchQueue: ref([]),
    enqueueChatBatchMessage: vi.fn(),
    cancelPendingChatBatch: vi.fn(),
    buildPlannerChatRequestPayload: vi.fn(() => ({ body: { message: 'hello' }, completeArtifacts: vi.fn() })),
    requestChatByMode: vi.fn(),
    requestChatByModeBatch: vi.fn(),
    getChatBatchDebounceMs: () => 0,
    setLoadingProgress: vi.fn().mockReturnValue(true),
    startWaitProgressTimer: vi.fn(),
    stopLoadingProgress: vi.fn(),
    requestChatByModeWithTimeout,
    requestChatByModeBatchWithTimeout: vi.fn(),
    resolveChatTimeoutMs: () => 90_000,
  }),
}))
vi.mock('./useChatResponseAttach', () => ({
  useChatResponseAttach: () => ({
    getLastAiMessageRef: vi.fn(),
    attachThinkingStepsToLastAiMessage: vi.fn(),
    attachTodoStepsToLastAiMessage: vi.fn(),
    attachWorkflowTraceToLastAiMessage: vi.fn(),
    attachApprovalCardToLastAiMessage,
    attachBusinessResultToLastAiMessage,
    attachAgentRunTraceToLastAiMessage,
    attachContextSummaryToLastAiMessage: vi.fn(),
    syncTaskFromChatResponse: vi.fn(),
  }),
}))
vi.mock('./useAgentRunEvents', async importOriginal => ({
  ...await importOriginal<typeof import('./useAgentRunEvents')>(),
  useAgentRunEventSync: () => ({ syncAgentRunFromPayload }),
}))
vi.mock('./useChatSessionHistory', () => ({
  useChatSessionHistory: () => {
    const loadSession = vi.fn()
    loadSessionMocks.push(loadSession)
    return {
    showHistory: ref(false),
    historySessions: ref([]),
    historyLoading: ref(false),
    historyError: ref(''),
    refreshHistorySessions,
    showHistoryPanel: vi.fn(),
    loadSession,
    clearHistorySessions: vi.fn(),
    newConversation: vi.fn(),
    registerHistoryModWatch: vi.fn(),
    generateSessionId: () => 'gen-sid',
  }
  },
}))
vi.mock('@/stores/tutorial', () => ({ useTutorialStore: () => ({}) }))
vi.mock('@/stores/mods', () => ({
  useModsStore: () => modState,
}))
vi.mock('@/api/chat', () => ({
  default: { sendChatStream, resumeChatStream, getConversation, reconcileTurn },
  parseChatStreamErrorResponse: vi.fn().mockResolvedValue('流式接口错误'),
}))
vi.mock('@/api/shipment', () => ({ shipmentApi: { getProductMetaForPreview: previewMeta, fetchNextOrderNumber: vi.fn() } }))
vi.mock('@/api/products', () => ({ default: { searchProducts } }))
vi.mock('@/api/agentRuns', () => ({ default: { observeTool, getRun, listTasks, listEvents, continueRun, cancelRun } }))
vi.mock('@/api/approval', () => ({
  approvalApi: { getMyRequests: approvalGetMyRequests, approve: approvalApprove },
}))
vi.mock('@/utils/chatSseStream', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/utils/chatSseStream')>()
  return {
    ...actual,
    isChatStreamEnabled: () => streamMode.enabled,
    readPlannerSseResponse,
  }
})
vi.mock('@/utils/shipmentMgmtPostPrint', () => ({
  fetchShipmentRecordsForUnit: vi.fn(),
  summarizeShipmentRecordsForAudit: vi.fn(),
}))
vi.mock('@/workflow/coreWorkflowDispatcher', () => ({ dispatchCoreWorkflowModRun: vi.fn() }))
vi.mock('@/constants/coreWorkflowMod', () => ({ isCoreWorkflowModInstalled: () => false }))

import { useChatOrchestration } from './useChatOrchestration'
import { setRuntimeTenantStorageScopeInput } from '@/utils/tenantStorageScopeRuntime'
import { extractLikelyProductQueryKeyword } from './useChatPersistence'
import { authApi } from '@/api/auth'
import { useApprovalMode } from './useApprovalMode'

describe('useChatOrchestration stream', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    localStorage.clear()
    vi.clearAllMocks()
    getRun.mockReset()
    listTasks.mockReset().mockResolvedValue({ success: true, data: [] })
    applyPlainTextToMessageIndex.mockReset()
    productReadAccountEpoch.value++
    streamMode.enabled = true
    streamMode.realShipment = false
    modState.activeModId = ''
    setRuntimeTenantStorageScopeInput({ tenantId: 1, localUserId: 1 })
    vi.mocked(extractLikelyProductQueryKeyword).mockReturnValue(null)
    syncAgentRunFromPayload.mockResolvedValue(undefined)
    pushStreamingAiShell.mockReturnValue(0)
    sendChatStream.mockResolvedValue({ ok: true, body: {} })
    resumeChatStream.mockReset().mockResolvedValue({ ok: false, status: 404, body: {} })
    getConversation.mockReset().mockResolvedValue({ success: true, messages: [] })
    readPlannerSseResponse.mockReset().mockImplementation(async (_res, onEvent) => {
      onEvent({ type: 'token', text: '你' })
      onEvent({ type: 'done', result: { success: true, response: '你好' } })
    })
  })

  function approvalSession(selectedMode: 'full' | 'auto' = 'full') {
    const mode = useApprovalMode()
    const original = { ...mode.state }
    const scope = effectScope()
    onTestFinished(() => {
      scope.stop()
      Object.assign(mode.state, original)
    })
    Object.assign(mode.state, { enabled: true, mode: selectedMode })
    const sessionId = ref('original-chat')
    const api = scope.run(() => useChatOrchestration({ sessionId }))!
    continueRun.mockReset().mockResolvedValue({ success: true, data: { run_id: 'child', status: 'queued' } })
    return { api, sessionId, mode }
  }

  describe('ordinary automatic workflow approval', () => {
    it.each([false, true])('confirms the named plan without fetching a step credential when there is an outer run ID: %s', async includeRun => {
      const { api } = approvalSession('auto')
      const envelope = { action: 'workflow_confirmation_required', data: {
        approval_card: { plan_id: 'plan-A', approval_required: false },
      } }
      api.messages.value = [{ role: 'ai', content: '确认此计划', time: '', approvalCard: parseApprovalCardFromPayload({
        ...(includeRun ? { run_id: 'envelope-run' } : {}), data: envelope,
      })! }]
      requestChatByModeWithTimeout.mockResolvedValue({ success: true, data: { action: 'workflow_done', data: { plan_id: 'plan-A' } } })
      await flushPromises()
      expect(requestChatByModeWithTimeout).toHaveBeenCalledExactlyOnceWith('确认', 90_000, { expectedWorkflowPlanId: 'plan-A' },
        expect.objectContaining({ sessionId: 'original-chat' }))
      expect(api.messages.value[0].approvalCard?.status).toBe('confirmed')
      expect(getRun).not.toHaveBeenCalled()
      expect(continueRun).not.toHaveBeenCalled()
    })

    it('keeps the explicit guarded child run pending in ordinary automatic mode', async () => {
      const { api } = approvalSession('auto')
      api.messages.value = [{ role: 'ai', content: '等待审批', time: '', approvalCard: parseApprovalCardFromPayload({
        run_id: 'parent', data: { action: 'approval_pending', data: { approval_card: {
          run_id: 'child', plan_id: 'plan-A', approval_required: true, approval_nodes: [{ step_id: 'prepare' }],
        } } },
      })! }]
      await flushPromises()
      expect(api.messages.value[0].approvalCard?.status).toBe('pending')
      expect(requestChatByModeWithTimeout).not.toHaveBeenCalled()
      expect(getRun).not.toHaveBeenCalled()
      expect(continueRun).not.toHaveBeenCalled()
    })
  })

  describe('full-mode step approval', () => {
    function waiting(stepId?: string): AgentRunTraceData {
      return { run_id: 'child', intent: '处理订单', status: 'waiting', phases: [], terminal: false,
        ...(stepId ? { pending_approval: { stepId, eventId: `wait-${stepId}` } } : {}) }
    }

    function snapshot(stepId: string) {
      return { success: true, data: { run_id: 'child', status: 'waiting_user',
        events: [{ run_id: 'child', event_id: `wait-${stepId}`, event_type: 'step.waiting_user', data: { step_id: stepId } }] },
        capabilities: { approve: true }, approval: { run_id: 'child', step_id: stepId, grant: `grant-${stepId}` } }
    }

    it('expires full mode before a new conversation can submit a waiting step', async () => {
      const { api, sessionId, mode } = approvalSession()
      sessionId.value = 'another-chat'
      expect(mode.state).toEqual({ enabled: false, mode: 'manual' })
      api.messages.value = [{ role: 'ai', content: '', time: '', agentRunTrace: waiting('prepare') }]
      await flushPromises()
      expect(continueRun).not.toHaveBeenCalled()
    })

    it('confirms the child card and consumes its bound step just once across both views', async () => {
      const { api } = approvalSession()
      getRun.mockResolvedValue(snapshot('prepare'))
      api.messages.value = [
        { role: 'ai', content: '审批待确认', time: '', agentRunTrace: waiting('prepare'),
          runtimeContinuation: { runId: 'parent', status: 'waiting_approval', sessionId: 'original-chat' },
          approvalCard: { id: 'card', kind: 'approval_pending', run_id: 'child', status: 'pending' } },
        { role: 'ai', content: '任务进度', time: '', agentRunTrace: waiting('prepare') },
      ]
      await flushPromises()
      expect(getRun.mock.calls).toEqual([['child']])
      expect(continueRun).toHaveBeenCalledExactlyOnceWith('child', expect.objectContaining({ approval_grant: 'grant-prepare' }))
      expect(api.messages.value[0].approvalCard?.status).toBe('confirmed')
      expect(requestChatByModeWithTimeout).not.toHaveBeenCalled()
    })

    it.each(['child', 'other'])('requires a bound child receipt when the visible trace belongs to its parent: %s', async receiptId => {
      const { api } = approvalSession()
      getRun.mockResolvedValue(snapshot('prepare'))
      continueRun.mockResolvedValue({ success: true, data: { run_id: receiptId, status: 'queued' } })
      api.messages.value = [{ role: 'ai', content: '等待子任务审批', time: '',
        runtimeContinuation: { runId: 'parent', status: 'waiting_approval', sessionId: 'original-chat' },
        agentRunTrace: { ...waiting(), run_id: 'parent' },
        approvalCard: parseApprovalCardFromPayload({ runtime: 'xiaox', run_id: 'parent',
          data: { action: 'approval_pending', data: { approval_card: { run_id: 'child', approval_required: true,
            approval_nodes: [{ step_id: 'prepare', tool_id: 'export_workbook' }] } } },
        })!,
      }]
      await flushPromises()
      expect(getRun.mock.calls).toEqual([['child']])
      expect(continueRun).toHaveBeenCalledExactlyOnceWith('child', expect.objectContaining({ approval_grant: 'grant-prepare' }))
      expect(api.messages.value[0].approvalCard?.status).toBe(receiptId === 'child' ? 'confirmed' : 'pending')
      expect(requestChatByModeWithTimeout).not.toHaveBeenCalled()
    })

    it('does not request another credential when the child trace arrives after its card receipt', async () => {
      const { api } = approvalSession()
      getRun.mockResolvedValueOnce(snapshot('prepare')).mockResolvedValue({ success: true,
        data: { run_id: 'child', status: 'queued' }, capabilities: { approve: false } })
      api.messages.value = [{ role: 'ai', content: '审批申请', time: '',
        approvalCard: { id: 'card', run_id: 'child', status: 'pending', approval_nodes: [{ step_id: 'prepare' }] } }]
      await flushPromises()
      expect(api.messages.value[0].approvalCard?.status).toBe('confirmed')
      api.messages.value.push({ role: 'ai', content: '同一次审批的进度', time: '', agentRunTrace: waiting('prepare') })
      await flushPromises()
      expect(getRun).toHaveBeenCalledOnce()
      expect(continueRun).toHaveBeenCalledOnce()
    })

    it('continues two different steps in one run with fresh credentials for each', async () => {
      const { api } = approvalSession()
      getRun.mockResolvedValueOnce(snapshot('prepare')).mockResolvedValueOnce(snapshot('export'))
      api.messages.value = [{ role: 'ai', content: '', time: '', agentRunTrace: waiting('prepare') }]
      await flushPromises()
      expect(api.messages.value[0].agentRunTrace?.pending_approval).toBeUndefined()
      api.messages.value[0].content = '第一步已提交'
      await flushPromises()
      api.messages.value[0].agentRunTrace = waiting('export')
      await flushPromises()
      expect(continueRun.mock.calls.map(([id, body]) => [id, body.approval_grant])).toEqual([
        ['child', 'grant-prepare'], ['child', 'grant-export'],
      ])
      expect(getRun).toHaveBeenCalledTimes(2)
    })

    it('uses the child continuation receipt to find its next step while the card is attached to the parent trace', async () => {
      const { api } = approvalSession()
      const prepare = snapshot('prepare')
      const exportStep = snapshot('export')
      getRun.mockResolvedValueOnce(prepare).mockResolvedValueOnce(exportStep)
      continueRun.mockResolvedValueOnce({ success: true, data: { run_id: 'child', status: 'waiting_user', events: [
        ...prepare.data.events, { event_id: 'approved-prepare', run_id: 'child', event_type: 'step.approved', data: { step_id: 'prepare' } },
        ...exportStep.data.events,
      ] } })
      addAndSaveMessage.mockImplementationOnce(async (content, role, extras) => {
        api.messages.value.push({ content, role, time: '', ...extras })
      })
      api.messages.value = [{ role: 'ai', content: '子任务待审批', time: '',
        runtimeContinuation: { runId: 'parent', status: 'waiting_approval', sessionId: 'original-chat' },
        agentRunTrace: { ...waiting(), run_id: 'parent' },
        approvalCard: parseApprovalCardFromPayload({ runtime: 'xiaox', run_id: 'parent', data: {
          action: 'approval_pending', data: { approval_card: { run_id: 'child', approval_nodes: [{ step_id: 'prepare' }] } },
        } })!,
      }]
      await flushPromises()
      expect(getRun.mock.calls).toEqual([['child'], ['child']])
      expect(continueRun.mock.calls.map(([id, body]) => [id, body.approval_grant])).toEqual([
        ['child', 'grant-prepare'], ['child', 'grant-export'],
      ])
      expect(api.messages.value[0].approvalCard?.status).toBe('confirmed')
      expect(api.messages.value[0].agentRunTrace?.run_id).toBe('parent')
    })

    it('does not fetch a credential for a generic waiting trace without an approval step', async () => {
      const { api } = approvalSession()
      getRun.mockResolvedValue(snapshot('other-step'))
      api.messages.value = [{ role: 'ai', content: '请补充客户名称', time: '', agentRunTrace: waiting() }]
      await flushPromises()
      expect(getRun).not.toHaveBeenCalled()
      expect(continueRun).not.toHaveBeenCalled()
    })

    it.each(['step', 'session', 'mode'])('discards a credential after the %s changes during lookup', async change => {
      const { api, sessionId, mode } = approvalSession()
      let resolve!: (value: unknown) => void
      getRun.mockReturnValue(new Promise(done => { resolve = done }))
      api.messages.value = [{ role: 'ai', content: '', time: '', agentRunTrace: waiting('prepare') }]
      await nextTick()
      expect(getRun).toHaveBeenCalledOnce()
      if (change === 'session') sessionId.value = 'other-chat'
      if (change === 'mode') mode.state.mode = 'manual'
      resolve(snapshot(change === 'step' ? 'different-step' : 'prepare'))
      await flushPromises()
      expect(continueRun).not.toHaveBeenCalled()
    })
  })

  it('sendMessage uses SSE stream when enabled', async () => {
    const api = useChatOrchestration({ sessionId: ref('s') })
    await api.sendMessage('hello')
    expect(sendChatStream).toHaveBeenCalled()
    expect(readPlannerSseResponse).toHaveBeenCalled()
    expect(applyPlainTextToMessageIndex).toHaveBeenCalled()
    expect(refreshHistorySessions).toHaveBeenCalledOnce()
    expect(saveMessage).not.toHaveBeenCalled()
    expect(requestChatByModeWithTimeout).not.toHaveBeenCalled()
  })

  it.each(['ready', 'offline', 'pending', 'offline-then-pending'])('follows the original queued run through a %s receipt and renders only its persisted reply', async state => {
    vi.useFakeTimers()
    readPlannerSseResponse.mockImplementationOnce(async (_response, onEvent) => {
      onEvent({ type: 'done', result: { success: false, response: '等待后台执行', runtime: 'xiaox',
        run_id: 'queued-original', execution_state: 'queued' } })
    })
    const api = useChatOrchestration({ sessionId: ref('queued-session') })
    api.messages.value = [{ role: 'ai', content: '', time: '', streamingShell: true }]
    if (state.startsWith('offline')) getConversation.mockRejectedValueOnce(new TypeError('Failed to fetch'))
    if (state.endsWith('pending')) getConversation.mockResolvedValueOnce({ success: true, durable: true, messages: [] })
    getConversation.mockImplementation((_sid, params) => Promise.resolve({ success: true, durable: true,
      turn_receipt: { turn_id: params.turn_id, run_id: 'queued-original', message_id: 7,
        status: 'completed', durable: true, receipt_kind: 'run' },
      messages: [{ id: 7, role: 'assistant', content: '任务已完成并保存回执' }],
    }))
    applyPlainTextToMessageIndex.mockImplementation((index, text, extras) => {
      Object.assign(api.messages.value[index], { content: text }, extras)
    })
    try {
      await api.sendMessage('整理订单')
      await vi.advanceTimersByTimeAsync(15_000)
      await api.refreshTasks()
      await nextTick()
      expect(applyPlainTextToMessageIndex).toHaveBeenLastCalledWith(0, '任务已完成并保存回执', expect.objectContaining({
        workflowAction: 'completed', serverMessageId: 7, persistence: { id: 'server:7', status: 'saved', durable: true },
      }))
      expect(applyPlainTextToMessageIndex.mock.calls.filter(([, text]) => text === '任务已完成并保存回执')).toHaveLength(1)
      expect(getConversation).toHaveBeenCalledTimes(state === 'ready' ? 1 : state === 'offline-then-pending' ? 3 : 2)
      expect(getRun).not.toHaveBeenCalled()
      expect(resumeChatStream).not.toHaveBeenCalled()
      expect(saveMessage).not.toHaveBeenCalled()
      expect(sendChatStream).toHaveBeenCalledOnce()
      expect(continueRun).not.toHaveBeenCalled()
      expect(requestChatByModeWithTimeout).not.toHaveBeenCalled()
    } finally { api.stopReply(); vi.useRealTimers() }
  })

  it('finishes a queued turn from its durable persisted reply when turn_receipt is missing', async () => {
    vi.useFakeTimers()
    readPlannerSseResponse.mockImplementationOnce(async (_response, onEvent) => {
      onEvent({ type: 'done', result: { success: false, response: '等待后台执行', runtime: 'xiaox',
        run_id: 'queued-original', execution_state: 'queued' } })
    })
    const api = useChatOrchestration({ sessionId: ref('durable-fallback') })
    api.messages.value = [{ role: 'ai', content: '', time: '', streamingShell: true }]
    getConversation.mockImplementation((_sid, params) => Promise.resolve({ success: true, durable: true,
      messages: [
        { id: 1, role: 'user', content: '整理订单' },
        { id: 2, role: 'assistant', content: '已写入会话的最终回复', metadata: JSON.stringify({
          summary: { turn_id: params.turn_id, run_id: 'queued-original', status: 'completed', success: true },
          business_harness: { queued_reply: true, recall_bound: true, turn_id: params.turn_id, run_id: 'queued-original' },
          ui: { workflowAction: 'runtime_reply' },
        }) },
      ],
    }))
    applyPlainTextToMessageIndex.mockImplementation((index, text, extras) => {
      Object.assign(api.messages.value[index], { content: text }, extras)
    })
    try {
      await api.sendMessage('整理订单')
      await vi.advanceTimersByTimeAsync(15_000)
      await api.refreshTasks()
      await nextTick()
      expect(applyPlainTextToMessageIndex).toHaveBeenLastCalledWith(0, '已写入会话的最终回复',
        expect.objectContaining({ workflowAction: 'completed', serverMessageId: 2 }))
      expect(api.messages.value[0].workflowAction).toBe('completed')
      expect(api.messages.value[0].content).toBe('已写入会话的最终回复')
    } finally { api.stopReply(); vi.useRealTimers() }
  })

  it('does not publish a queued reply that returns after the account switches', async () => {
    getConversation.mockImplementationOnce(async (_sid, params) => {
      productReadAccountEpoch.value++
      return { success: true, durable: true,
        turn_receipt: { turn_id: params.turn_id, run_id: 'old-run', status: 'completed', message_id: 8 },
        messages: [{ id: 8, role: 'assistant', content: '旧账号结果' }],
      }
    })
    readPlannerSseResponse.mockImplementationOnce(async (_response, onEvent) => {
      onEvent({ type: 'done', result: { success: false, response: '等待后台执行', runtime: 'xiaox',
        run_id: 'old-run', execution_state: 'queued' } })
    })
    const api = useChatOrchestration({ sessionId: ref('old-session') })
    api.messages.value = [{ role: 'ai', content: '', time: '', streamingShell: true }]
    await api.sendMessage('整理订单')
    await vi.waitFor(() => expect(getConversation).toHaveBeenCalledOnce())
    await nextTick()
    expect(saveMessage).not.toHaveBeenCalled()
    expect(addMessage.mock.calls.some(([text]) => text === '旧账号结果')).toBe(false)
    expect(continueRun).not.toHaveBeenCalled()
  })

  it.each(['offline', 'forbidden'])('bounds receipt retries and stops showing queued after %s delivery reads', async mode => {
    vi.useFakeTimers()
    readPlannerSseResponse.mockImplementationOnce(async (_response, onEvent) => {
      onEvent({ type: 'done', result: { success: false, response: '等待后台执行', runtime: 'xiaox', run_id: 'original', execution_state: 'queued' } })
    })
    getConversation.mockRejectedValue(Object.assign(new Error('unavailable'), { status: mode === 'forbidden' ? 403 : 0 }))
    const api = useChatOrchestration({ sessionId: ref('receipt-session') })
    api.messages.value = [{ role: 'ai', content: '', time: '', streamingShell: true }]
    applyPlainTextToMessageIndex.mockImplementation((index, text, extras) => Object.assign(api.messages.value[index], { content: text }, extras))
    try {
      await api.sendMessage('整理订单')
      await vi.advanceTimersByTimeAsync(2_000)
      await api.refreshTasks()
      await vi.advanceTimersByTimeAsync(30_000)
      await api.refreshTasks()
      await nextTick()
      expect(getConversation).toHaveBeenCalledTimes(mode === 'forbidden' ? 1 : 3)
      expect(api.messages.value[0].workflowAction).toBe(mode === 'forbidden' ? 'waiting_auth' : 'unknown')
      expect(api.messages.value[0].content).not.toContain('等待后台执行')
      expect(saveMessage).not.toHaveBeenCalled()
      expect(sendChatStream).toHaveBeenCalledOnce()
      expect(continueRun).not.toHaveBeenCalled()
    } finally { api.stopReply(); vi.useRealTimers() }
  })

  it.each(['owner', 'session', 'stop'])('discards a persisted queued reply after a %s change during receipt lookup', async change => {
    readPlannerSseResponse.mockImplementationOnce(async (_response, onEvent) => {
      onEvent({ type: 'done', result: { success: false, response: '等待后台执行', runtime: 'xiaox', run_id: 'original', execution_state: 'queued' } })
    })
    let resolveReceipt!: (value: unknown) => void
    getConversation.mockImplementationOnce(() => new Promise(resolve => { resolveReceipt = resolve }))
    const sessionId = ref('receipt-session')
    const api = useChatOrchestration({ sessionId })
    api.messages.value = [{ role: 'ai', content: '', time: '', streamingShell: true }]
    await api.sendMessage('整理订单')
    await vi.waitFor(() => expect(getConversation).toHaveBeenCalledOnce())
    const turnId = api.messages.value[0].turnId
    if (change === 'owner') productReadAccountEpoch.value++
    else if (change === 'session') sessionId.value = 'other-session'
    else api.stopReply()
    resolveReceipt({ success: true, durable: true,
      turn_receipt: { turn_id: turnId, run_id: 'original', status: 'completed', message_id: 8, durable: true, receipt_kind: 'run' },
      messages: [{ id: 8, role: 'assistant', content: '迟到的交付结果' }],
    })
    await nextTick()
    expect(applyPlainTextToMessageIndex.mock.calls.some(([, text]) => text === '迟到的交付结果')).toBe(false)
    expect(saveMessage).not.toHaveBeenCalled()
    expect(continueRun).not.toHaveBeenCalled()
  })

  it('renders a Xiaox input wait as waiting despite success=false and keeps its continuation', async () => {
    readPlannerSseResponse.mockImplementationOnce(async (_response, onEvent) => {
      onEvent({ type: 'done', result: { success: false, response: '请补充客户名称', runtime: 'xiaox',
        execution_state: 'waiting_user', needs_user_input: true,
        runtime_context_update: { agent_runtime_run_id: 'parent', conversation_id: 's' } } })
    })
    const api = useChatOrchestration({ sessionId: ref('s') })
    api.messages.value = [{ role: 'ai', content: '', time: '', streamingShell: true }]
    await api.sendMessage('处理订单')
    expect(applyPlainTextToMessageIndex).toHaveBeenLastCalledWith(0, '请补充客户名称', expect.objectContaining({
      workflowAction: 'waiting_user', runtimeContinuation: { runId: 'parent', status: 'waiting_user', sessionId: 's' },
    }))
    expect(api.isLoading.value).toBe(false)
  })

  it('sends an answer to a waiting runtime without taking the product fast path', async () => {
    vi.mocked(extractLikelyProductQueryKeyword).mockReturnValue('customer-supplied-model')
    const api = useChatOrchestration({ sessionId: ref('s') })
    api.messages.value = [{ role: 'ai', content: '请补充型号', time: '',
      runtimeContinuation: { runId: 'parent', status: 'waiting_user', sessionId: 's' } }]
    await api.sendMessage('查询 customer-supplied-model')
    expect(searchProducts).not.toHaveBeenCalled()
    expect(sendChatStream).toHaveBeenCalledOnce()
  })

  it('does not implicitly approve a runtime child when legacy automatic mode is enabled', async () => {
    const approval = useApprovalMode()
    const original = { ...approval.state }
    approval.state.enabled = true
    approval.state.mode = 'auto'
    try {
      const api = useChatOrchestration({ sessionId: ref('s') })
      api.messages.value = [{ role: 'ai', content: '等待审批', time: '',
        runtimeContinuation: { runId: 'parent', status: 'waiting_approval', sessionId: 's' },
        approvalCard: { kind: 'approval_pending', run_id: 'child', status: 'pending' } }]
      await nextTick()
      expect(getRun).not.toHaveBeenCalled()
      expect(continueRun).not.toHaveBeenCalled()
    } finally { Object.assign(approval.state, original) }
  })

  it('checks the official session immediately after an SSE 401', async () => {
    const validate = vi.spyOn(authApi, 'validateSession').mockResolvedValueOnce({ valid: false })
    const events = vi.spyOn(window, 'dispatchEvent')
    try {
      sendChatStream.mockResolvedValueOnce({ ok: false, status: 401, body: {} })
      await useChatOrchestration({ sessionId: ref('expired-session') }).sendMessage('hello')
      await vi.waitFor(() => expect(validate).toHaveBeenCalledOnce())
      expect(events).toHaveBeenCalledWith(expect.objectContaining({ type: 'xcagi:enterprise-session-invalid' }))
    } finally { validate.mockRestore(); events.mockRestore() }
  })

  it.each([
    [{ success: true }, 'completed', '已保存的最终答复'],
    [{ success: false, status: 'completed' }, 'failed', '已保存的最终答复'],
    [{}, 'unknown', '未标记为成功'],
  ])('reconciles a dropped stream using its persisted turn outcome', async (summary, status, text) => {
    const api = useChatOrchestration({ sessionId: ref('dropped-session') })
    api.messages.value = [{ role: 'ai', content: '', time: '', streamingShell: true }]
    sendChatStream.mockRejectedValueOnce(new TypeError('Failed to fetch'))
    getConversation.mockImplementationOnce(async () => ({ success: true, messages: [{
      role: 'assistant', content: '已保存的最终答复', metadata: JSON.stringify({
        summary: { ...summary, turn_id: api.messages.value[0].turnId },
      }),
    }] }))
    await api.sendMessage('hello')
    const turnId = api.messages.value[0].turnId
    expect(turnId).toMatch(/^turn_/)
    expect(getConversation).toHaveBeenCalledWith('dropped-session', { turn_id: turnId }, expect.any(AbortSignal))
    expect(applyPlainTextToMessageIndex).toHaveBeenLastCalledWith(0, expect.stringContaining(text))
    expect(api.messages.value[0].workflowAction).toBe(status)
  })

  it('keeps a terminal planning failure when the connection closes after the receipt', async () => {
    const error = '规划请求超过上下文预算。本次没有执行任何业务操作。'
    readPlannerSseResponse.mockImplementationOnce(async (_response, onEvent) => {
      onEvent({ type: 'done', result: { success: false, response: error } })
      throw new TypeError('Failed to fetch')
    })
    const api = useChatOrchestration({ sessionId: ref('planning-failure') })
    api.messages.value = [{ role: 'ai', content: '', time: '', streamingShell: true }]
    await api.sendMessage('hello')
    expect(applyPlainTextToMessageIndex).toHaveBeenLastCalledWith(0, error, { workflowAction: 'failed' })
    expect(api.messages.value[0].workflowAction).toBe('failed')
    expect(getConversation).not.toHaveBeenCalled()
  })

  it('keeps a replayed terminal failure when that connection also closes after the receipt', async () => {
    const error = '规划请求超过上下文预算。本次没有执行任何业务操作。'
    resumeChatStream.mockResolvedValueOnce({ ok: true, body: {} })
    readPlannerSseResponse.mockImplementationOnce(async (_response, onEvent) => {
      onEvent({ type: 'tool_progress', run_id: 'run-budget' })
      throw new TypeError('Failed to fetch')
    }).mockImplementationOnce(async (_response, onEvent) => {
      onEvent({ type: 'done', result: { success: false, response: error } })
      throw new TypeError('Failed to fetch')
    })
    const api = useChatOrchestration({ sessionId: ref('planning-failure') })
    api.messages.value = [{ role: 'ai', content: '', time: '', streamingShell: true }]
    await api.sendMessage('hello')
    expect(applyPlainTextToMessageIndex).toHaveBeenLastCalledWith(0, error, { workflowAction: 'failed' })
    expect(api.messages.value[0].workflowAction).toBe('failed')
    expect(getConversation).not.toHaveBeenCalled()
    expect(getRun).not.toHaveBeenCalled()
  })

  it.each([true, false])('bounds unresponsive history and checks only a still-current run (current=%s)', async current => {
    vi.useFakeTimers()
    try {
      getConversation.mockReturnValueOnce(new Promise(() => {}))
      getRun.mockReturnValueOnce(new Promise(() => {}))
      const pending = readDroppedRoundOutcome('original', 'turn', 'run', () => current)
      await vi.advanceTimersByTimeAsync(8_000)
      expect(getConversation.mock.calls[0][2].aborted).toBe(true)
      expect(getRun).toHaveBeenCalledTimes(current ? 1 : 0)
      await vi.advanceTimersByTimeAsync(8_000)
      if (current) expect(getRun.mock.calls[0][1].aborted).toBe(true)
      expect((await pending).status).toBe('unknown')
      expect(sendChatStream).not.toHaveBeenCalled()
      expect(continueRun).not.toHaveBeenCalled()
    } finally { vi.useRealTimers() }
  })

  it.each(['session', 'run'])('ignores a completed receipt from another %s after a disconnect', async mismatch => {
    getConversation.mockResolvedValueOnce({ success: true, id: mismatch === 'session' ? 'other' : 'original',
      turn_receipt: { turn_id: 'turn', run_id: mismatch === 'run' ? 'other' : 'run', status: 'completed', message: '旧回复' },
    })
    const result = await readDroppedRoundOutcome('original', 'turn', 'run', () => true)
    expect(result.status).toBe('unknown')
    expect(result.text).not.toContain('旧回复')
    expect(getRun).not.toHaveBeenCalled()
    expect(sendChatStream).not.toHaveBeenCalled()
  })

  it('preserves a blocked active turn before consulting an older run failure', async () => {
    getConversation.mockResolvedValueOnce({ active_turn: {
      turn_id: 'turn-blocked', run_id: 'run-blocked', status: 'blocked', message: '请先核对原任务的回执。',
    } })
    const presentation = await readDroppedRoundOutcome('session-blocked', 'turn-blocked', 'run-blocked', () => true)
    expect(presentation).toMatchObject({
      status: 'unknown', workflowAction: 'blocked', activeTurn: { turnId: 'turn-blocked', status: 'blocked' },
    })
    expect(getRun).not.toHaveBeenCalled()
  })

  it.each(['turn', 'run', 'output'])('keeps an uncertain %s receipt after a disconnect', async source => {
    if (source === 'turn') getConversation.mockResolvedValueOnce({ turn_receipt: {
      turn_id: 'turn', run_id: 'run', status: 'unknown', requires_reconciliation: true,
    } })
    getRun.mockResolvedValueOnce({ success: true, data: {
      run_id: 'run', status: 'failed', error: '连接关闭',
      ...(source === 'run' ? { metadata: { recovery: { state: 'manual_reconciliation_required' } } } : {}),
      ...(source === 'output' ? { final_output: { outcome_unknown: true } } : {}),
    } })
    const result = await readDroppedRoundOutcome('original', 'turn', 'run', () => true)
    expect(result.status).toBe('unknown')
    expect(getRun).toHaveBeenCalledTimes(source === 'turn' ? 0 : 1)
    expect(sendChatStream).not.toHaveBeenCalled()
    expect(continueRun).not.toHaveBeenCalled()
  })

  it('reads the original run failure when the stream and history lack a receipt', async () => {
    const error = '系统指令和工具定义超过模型的上下文预算。'
    resumeChatStream.mockResolvedValueOnce({ ok: true, body: {} })
    const api = useChatOrchestration({ sessionId: ref('planning-failure') })
    api.messages.value = [{ role: 'ai', content: '', time: '', streamingShell: true }]
    readPlannerSseResponse.mockImplementationOnce(async (_response, onEvent) => {
      onEvent({ type: 'tool_progress', run_id: 'run-budget' })
      throw new TypeError('Failed to fetch')
    }).mockRejectedValueOnce(new TypeError('Failed to fetch'))
    getRun.mockResolvedValueOnce({ success: true, data: { run_id: 'run-budget', status: 'failed', error } })
    await api.sendMessage('hello')
    expect(getRun).toHaveBeenCalledWith('run-budget', expect.any(AbortSignal))
    expect(applyPlainTextToMessageIndex).toHaveBeenLastCalledWith(0, error)
    expect(api.messages.value[0].workflowAction).toBe('failed')
  })

  it.each(['completed', 'failed', 'switched', 'pending', 'wrong_session'])('recovers a durable text turn after disconnect: %s', async outcome => {
    vi.useFakeTimers()
    try {
      const sessionId = ref('original')
      const api = useChatOrchestration({ sessionId })
      api.messages.value = [{ role: 'ai', content: '', time: '', streamingShell: true }]
      sendChatStream.mockRejectedValueOnce(new TypeError('Failed to fetch'))
      const processing = async (_id: string, params: { turn_id: string }) => ({ success: true, active_turn: {
        receipt_kind: 'turn', durable: true, turn_id: params.turn_id, run_id: '', status: 'running',
        requires_reconciliation: true, message: '原任务仍在执行，请继续查看回执。',
      } })
      if (outcome === 'pending') getConversation.mockImplementation(processing)
      else getConversation.mockImplementationOnce(processing).mockImplementationOnce(processing)
        .mockImplementationOnce(async (_id, params) => ({ success: true, id: outcome === 'wrong_session' ? 'other' : 'original', turn_receipt: {
          receipt_kind: 'turn', durable: true, turn_id: params.turn_id, status: outcome === 'failed' ? 'failed' : 'completed',
          message: outcome === 'failed' ? '原任务执行失败' : '市场查询结果',
        } }))
      await api.sendMessage('查市场商品数量和客户交付中心统计')
      expect(applyPlainTextToMessageIndex.mock.calls.at(-1)?.[1]).toContain('原任务仍在执行')
      await vi.advanceTimersByTimeAsync(1500)
      if (outcome === 'switched') sessionId.value = 'another'
      await vi.advanceTimersByTimeAsync(3000)
      if (outcome === 'pending') {
        await vi.advanceTimersByTimeAsync(60_000)
        expect(getConversation).toHaveBeenCalledTimes(6)
        expect(api.messages.value[0].workflowAction).toBe('unknown')
        expect(applyPlainTextToMessageIndex.mock.calls.at(-1)?.[1]).toContain('仍待核对')
      } else if (outcome === 'wrong_session') {
        expect(getConversation).toHaveBeenCalledTimes(3)
        expect(api.messages.value[0].workflowAction).toBe('unknown')
        expect(applyPlainTextToMessageIndex.mock.calls.at(-1)?.[1]).toContain('仍待核对')
      } else if (outcome === 'switched') {
        expect(getConversation).toHaveBeenCalledTimes(2)
      } else {
        expect(getConversation).toHaveBeenCalledTimes(3)
        expect(api.messages.value[0].workflowAction).toBe(outcome)
        expect(applyPlainTextToMessageIndex.mock.calls.at(-1)?.[1]).toBe(outcome === 'failed' ? '原任务执行失败' : '市场查询结果')
      }
      expect(sendChatStream).toHaveBeenCalledOnce()
      expect(getRun).not.toHaveBeenCalled()
      expect(continueRun).not.toHaveBeenCalled()
    } finally { vi.useRealTimers() }
  })

  it('reads the original durable result when legacy replay lacks an authorization scope', async () => {
    readPlannerSseResponse.mockImplementationOnce(async (_res, onEvent) => {
      onEvent({ type: 'error', code: 'REPLAY_SCOPE_UNAVAILABLE', message: '原回放范围不可用' })
    })
    const api = useChatOrchestration({ sessionId: ref('legacy-scope') })
    api.messages.value = [{ role: 'ai', content: '', time: '', streamingShell: true }]
    getConversation.mockImplementationOnce(async (_sid, params) => ({ success: true,
      turn_receipt: { turn_id: params.turn_id, run_id: 'original', status: 'completed', message: '服务端保存的原任务结果' },
    }))
    await api.sendMessage('核对订单')
    expect(api.messages.value[0].workflowAction).toBe('completed')
    expect(applyPlainTextToMessageIndex).toHaveBeenLastCalledWith(0, '服务端保存的原任务结果')
    expect(sendChatStream).toHaveBeenCalledOnce()
    expect(continueRun).not.toHaveBeenCalled()
    expect(saveMessage).not.toHaveBeenCalled()
  })

  it.each(['owner', 'conversation', 'stop'])('discards dropped-stream history after a %s change', async action => {
    const sessionId = ref('dropped-session')
    const api = useChatOrchestration({ sessionId })
    api.messages.value = [{ role: 'ai', content: '', time: '', streamingShell: true }]
    sendChatStream.mockRejectedValueOnce(new TypeError('Failed to fetch'))
    let finish!: (value: unknown) => void
    getConversation.mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
    const pending = api.sendMessage('hello')
    await vi.waitFor(() => expect(getConversation).toHaveBeenCalledOnce())
    const turnId = api.messages.value[0].turnId
    if (action === 'owner') productReadAccountEpoch.value += 1
    else if (action === 'conversation') sessionId.value = 'another-session'
    else api.stopReply()
    applyPlainTextToMessageIndex.mockClear()
    finish({ success: true, messages: [{ role: 'assistant', content: '旧账号结果', metadata: {
      summary: { turn_id: turnId, success: true },
    } }] })
    await pending
    expect(applyPlainTextToMessageIndex).not.toHaveBeenCalled()
  })

  it.each([
    { workflowAction: 'unknown' },
    { execution: { idempotencyKey: 'workflow', intent: 'import', committed: false, effect: 'unknown' } },
    { execution: { idempotencyKey: 'workflow', intent: 'import', committed: true, effect: 'committed', outcome: 'partial' } },
  ])('preserves recorded workflow effects if a legacy lookup has no matching receipt %#', async recorded => {
    const api = useChatOrchestration({ sessionId: ref('import-session') })
    const message = { role: 'ai' as const, content: '请核对原任务', time: '', turnId: 'turn_import', ...recorded }
    api.messages.value = [message]
    reconcileTurn.mockResolvedValueOnce({ success: true, execution: { idempotency_key: 'turn_import', committed: false, effect: 'none', records: 0 } })

    expect(await api.reconcileTurnMessage(0)).toEqual({ ok: false, message: '本轮幂等记录不足以确认业务结果，请在原任务中核对。' })
    expect(reconcileTurn).toHaveBeenCalledWith('turn_import', expect.any(AbortSignal))
    expect(api.messages.value[0]).toEqual(message)
  })

  it.each([
    { success: 'false' },
    { effect: 'committed', committed: false },
    { effect: 'none', committed: true },
    { effect: 'partial', committed: false },
    { effect: 'partial', records: 1 },
    { effect: 'committed', in_flight: 1 },
    { effect: 'committed', unknown: 1 },
    { effect: 'committed', failed: 1 },
    { effect: 'other' },
    { committed: 'true' },
    { records: 0 },
    { records: '2' },
    { records: -1 },
    { records: 1.5 },
    { records: undefined },
    { unknown: -1 },
    { unknown: null },
    { effect: 'unknown', in_flight: 0, unknown: 0 },
    { effect: 'unknown', records: 2, in_flight: 1, unknown: 1 },
    { effect: 'partial', failed: 0 },
    { effect: 'none', committed: false, in_flight: 1 },
    { effect: 'none', committed: false, failed: 3 },
    { intent: 'another_intent' },
  ])('keeps the original reply when a reconciliation receipt is inconsistent (%j)', async patch => {
    const api = useChatOrchestration({ sessionId: ref('receipt') })
    api.messages.value = [{ role: 'ai', content: '待核对', time: '', turnId: 'turn_a' }]
    const original = api.messages.value[0]
    reconcileTurn.mockResolvedValueOnce({
      success: 'success' in patch ? patch.success : true,
      execution: { idempotency_key: 'turn_a', intent: 'chat_turn', committed: true, effect: 'committed', records: 2, ...patch },
    })
    expect(await api.reconcileTurnMessage(0)).toMatchObject({ ok: false })
    expect(api.messages.value[0]).toBe(original)
  })

  it('does not erase a confirmed write when the later ledger has only reads', async () => {
    const api = useChatOrchestration({ sessionId: ref('confirmed') })
    api.messages.value = [{ role: 'ai', content: '已确认', time: '', turnId: 'turn_a',
      execution: { idempotencyKey: 'turn_a', intent: 'chat_turn', committed: true, effect: 'committed' } }]
    reconcileTurn.mockResolvedValueOnce({ success: true, execution: {
      idempotency_key: 'turn_a', committed: false, effect: 'none', records: 1,
    } })
    expect(await api.reconcileTurnMessage(0)).toMatchObject({ ok: false })
    expect(api.messages.value[0].execution?.committed).toBe(true)
  })

  it.each([
    { effect: 'committed', committed: true, records: 1, failed: 0, in_flight: 0, unknown: 0 },
    { effect: 'partial', committed: true, records: 2, failed: 1, in_flight: 0, unknown: 0 },
    { effect: 'unknown', committed: true, records: 2, failed: 0, in_flight: 1, unknown: 0 },
    { effect: 'unknown', committed: false, records: 1, failed: 0, in_flight: 0, unknown: 1 },
  ])('keeps the original ledger outcome for %j', async receipt => {
    const api = useChatOrchestration({ sessionId: ref('ledger') })
    api.messages.value = [{ role: 'ai', content: '待核对', time: '', turnId: 'turn_a' }]
    reconcileTurn.mockResolvedValueOnce({ success: true, execution: { idempotency_key: 'turn_a', ...receipt } })
    expect(await api.reconcileTurnMessage(0)).toEqual({ ok: true })
    expect(api.messages.value[0].execution).toMatchObject({ committed: receipt.committed, effect: receipt.effect })
  })

  it('bounds manual reconciliation and ignores a late success', async () => {
    vi.useFakeTimers()
    try {
      const api = useChatOrchestration({ sessionId: ref('stalled-reconcile') })
      api.messages.value = [{ role: 'ai', content: '待核对', time: '', turnId: 'turn_a' }]
      let finish!: (value: unknown) => void
      reconcileTurn.mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
      const pending = api.reconcileTurnMessage(0)
      await vi.advanceTimersByTimeAsync(8_000)
      expect(reconcileTurn.mock.calls.at(-1)?.[1]?.aborted).toBe(true)
      expect(await pending).toMatchObject({ ok: false })
      finish({ success: true, execution: { idempotency_key: 'turn_a', committed: true, effect: 'committed', records: 1 } })
      await vi.advanceTimersByTimeAsync(0)
      expect(api.messages.value[0].execution).toBeUndefined()
    } finally {
      vi.useRealTimers()
    }
  })

  it('does not attach another turn’s write receipt to a failed reply', async () => {
    const api = useChatOrchestration({ sessionId: ref('wrong-reconcile') })
    api.messages.value = [{ role: 'ai', content: '待核对', time: '', turnId: 'turn_a' }]
    reconcileTurn.mockResolvedValueOnce({ success: true, execution: {
      idempotency_key: 'turn_b', committed: true, effect: 'committed', records: 1,
    } })
    expect(await api.reconcileTurnMessage(0)).toMatchObject({ ok: false })
    expect(api.messages.value[0].execution).toBeUndefined()
  })

  it('can confirm no writes on a failed turn without a recorded uncertain workflow effect', async () => {
    const api = useChatOrchestration({ sessionId: ref('failed-session') })
    api.messages.value = [{ role: 'ai', content: '请求失败', time: '', turnId: 'turn_failed', workflowAction: 'failed' }]
    reconcileTurn.mockResolvedValueOnce({ success: true, execution: { idempotency_key: 'turn_failed', committed: false, effect: 'none', records: 1 } })

    expect(await api.reconcileTurnMessage(0)).toEqual({ ok: true })
    expect(api.messages.value[0].execution).toMatchObject({ committed: false, effect: 'none' })
  })

  it('never speaks typed progress or split legacy tool markers, but speaks the full answer once', async () => {
    readPlannerSseResponse.mockImplementation(async (_res, onEvent) => {
      onEvent({ type: 'tool_progress', phase: 'running', text: '[正在调用工具: 搜索]' })
      onEvent({ type: 'token', text: '第一句。\n[正在' })
      onEvent({ type: 'token', text: '调用工具: 搜索]\n（正在生成 Word 文档（.docx），请稍候。）\n' })
      onEvent({ type: 'token', text: '[工具已返回结果，正在生成下一条回复…]\n第二句。' })
      onEvent({ type: 'done', result: { success: true, response: '第一句。\n第二句。' } })
    })
    const api = useChatOrchestration({ sessionId: ref('s') })
    api.ttsEnabled.value = true
    await api.sendMessage('hello')
    expect(queueVoice).toHaveBeenCalledExactlyOnceWith('第一句。\n第二句。')
  })

  it('filters legacy markers from a final-only reply before speaking', async () => {
    readPlannerSseResponse.mockImplementation(async (_res, onEvent) => {
      onEvent({ type: 'done', result: { success: true, response: '[正在调用工具: 搜索]\n最终答案。' } })
    })
    const api = useChatOrchestration({ sessionId: ref('s') })
    api.ttsEnabled.value = true
    await api.sendMessage('hello')
    expect(queueVoice).toHaveBeenCalledWith('最终答案。')
  })

  it('does not speak a legacy waiting hint split inside nested parentheses', async () => {
    readPlannerSseResponse.mockImplementation(async (_res, onEvent) => {
      onEvent({ type: 'token', text: '（正在生成 Word 文档（.docx）' })
      onEvent({ type: 'token', text: '，通常需数分钟。' })
      onEvent({ type: 'token', text: '请稍候。）\n最终答案。' })
      onEvent({ type: 'done', result: { success: true, response: '最终答案。' } })
    })
    const api = useChatOrchestration({ sessionId: ref('s') })
    api.ttsEnabled.value = true
    await api.sendMessage('hello')
    expect(queueVoice.mock.calls.map(call => call[0]).join('')).toBe('最终答案。')
  })

  it('speaks the remaining final answer when a legacy marker is incomplete', async () => {
    readPlannerSseResponse.mockImplementation(async (_res, onEvent) => {
      onEvent({ type: 'token', text: '第一句。\n[正在调用工具: 搜索' })
      onEvent({ type: 'done', result: { success: true, response: '第一句。\n第二句。' } })
    })
    const api = useChatOrchestration({ sessionId: ref('s') })
    api.ttsEnabled.value = true
    await api.sendMessage('hello')
    expect(queueVoice).toHaveBeenCalledExactlyOnceWith('第一句。\n第二句。')
  })

  it('speaks the revised final answer when streamed text is replaced', async () => {
    readPlannerSseResponse.mockImplementation(async (_res, onEvent) => {
      onEvent({ type: 'token', text: '初稿答案。' })
      expect(queueVoice).not.toHaveBeenCalled()
      onEvent({ type: 'done', result: { success: true, response: '修订后的最终答案。' } })
    })
    const api = useChatOrchestration({ sessionId: ref('s') })
    api.ttsEnabled.value = true
    await api.sendMessage('hello')
    expect(queueVoice).toHaveBeenCalledTimes(1)
    expect(queueVoice).toHaveBeenCalledWith('修订后的最终答案。')
  })

  it('does not speak partial output when the stream fails', async () => {
    readPlannerSseResponse.mockImplementation(async (_res, onEvent) => {
      onEvent({ type: 'token', text: '未完成初稿。' })
      onEvent({ type: 'error', message: '连接失败' })
    })
    const api = useChatOrchestration({ sessionId: ref('s') })
    api.ttsEnabled.value = true
    await api.sendMessage('hello')
    expect(queueVoice).not.toHaveBeenCalled()
  })

  it.each(['eof', 'authorization', 'failed receipt'])('does not speak a draft after %s', async outcome => {
    readPlannerSseResponse.mockImplementation(async (_res, onEvent) => {
      onEvent({ type: 'token', text: '未完成初稿。' })
      if (outcome === 'authorization') onEvent({ type: 'requires_token', token_name: 'DB_WRITE' })
      if (outcome === 'failed receipt') onEvent({ type: 'done', result: { success: false, response: '未执行' } })
    })
    const api = useChatOrchestration({ sessionId: ref('s') })
    api.ttsEnabled.value = true
    await api.sendMessage('hello')
    expect(queueVoice).not.toHaveBeenCalled()
  })

  it('keeps the stream alive when buffered model activity arrives', async () => {
    vi.useFakeTimers()
    try {
      let aborted = true
      readPlannerSseResponse.mockImplementation(async (_res, onEvent, signal) => {
        await vi.advanceTimersByTimeAsync(30_000)
        onEvent({ type: 'model_activity' })
        await vi.advanceTimersByTimeAsync(20_000)
        aborted = Boolean(signal?.aborted)
        onEvent({ type: 'done', result: { success: true, response: '完成' } })
      })
      await useChatOrchestration({ sessionId: ref('s') }).sendMessage('hello')
      expect(aborted).toBe(false)
    } finally { vi.useRealTimers() }
  })

  it('shows tool progress after answer text has removed the streaming shell', async () => {
    const api = useChatOrchestration({ sessionId: ref('s') })
    let visible = ''
    pushStreamingAiShell.mockImplementation(() => {
      api.messages.value.push({ role: 'ai', content: '', time: '', streamingShell: true })
      return api.messages.value.length - 1
    })
    applyPlainTextToMessageIndex.mockImplementation((index, text) => {
      api.messages.value[index].content = text
      delete api.messages.value[index].streamingShell
    })
    readPlannerSseResponse.mockImplementation(async (_res, onEvent) => {
      onEvent({ type: 'token', text: '已开始。' })
      onEvent({ type: 'tool_progress', phase: 'running', text: '正在搜索资料' })
      const wrapper = mount(ChatMessageList, { props: {
        messages: api.messages.value, isLoading: true, isStreamingReply: true, loadingProgressText: '',
        messageHeights: new Map(), latestAiMessageIndex: api.messages.value.length - 1, playingMsgIdx: -1,
        isMessageCollapsed: () => false, canSpeakMessage: () => false,
      } })
      try { visible = wrapper.text() } finally { wrapper.unmount() }
      onEvent({ type: 'done', result: { success: true, response: '完成。' } })
    })
    await api.sendMessage('hello')
    expect(visible).toContain('正在搜索资料')
  })

  it.each(['stream', 'json'])('records only server route receipts for a %s response', async mode => {
    const route = { provider: 'xiaomi', model: 'flash', route_source: 'platform_configuration', key_source: 'platform', config_revision: 'revision-a', route_state: 'completed' }
    streamMode.enabled = mode === 'stream'
    requestChatByModeWithTimeout.mockResolvedValue({ success: true, response: '完成', route_metadata: route })
    readPlannerSseResponse.mockImplementation(async (_res, onEvent) => {
      onEvent({ type: 'route_metadata', route_metadata: { ...route, route_state: 'selected', route_token: 'synthetic-private-token', api_key: 'synthetic-never-render' } })
      onEvent({ type: 'done', result: { success: true, response: '完成', route_metadata: route } })
    })
    await useChatOrchestration({ sessionId: ref('route-receipt') }).sendMessage('hello')
    expect(lastChatModelRoute('route-receipt')).toEqual(route)
  })

  it('keeps the selected model unconfirmed and shows stop on the original turn', async () => {
    const selected = { provider: 'xiaomi', model: 'request-model', route_source: 'platform_configuration', key_source: 'platform', config_revision: 'a', route_state: 'selected' }
    let finish!: () => void
    readPlannerSseResponse.mockImplementation(async (_res, onEvent) => {
      onEvent({ type: 'route_metadata', route_metadata: selected })
      await new Promise<void>(resolve => { finish = resolve })
    })
    const api = useChatOrchestration({ sessionId: ref('selected-stop') })
    const pending = api.sendMessage('hello')
    await vi.waitFor(() => expect(lastChatModelRoute('selected-stop')).toEqual(selected))
    api.stopReply()
    expect(api.stoppedTurnId.value).toBe(addMessage.mock.calls[0][2].turnId)
    expect(addMessage.mock.calls.every(call => call[1] === 'user')).toBe(true)
    finish(); await pending
    expect(lastChatModelRoute('selected-stop')).toEqual(selected)
  })

  it.each(['upstream', 'timeout'])('keeps %s failure distinguishable from an actual model return', async kind => {
    const selected = { provider: 'xiaomi', model: 'request-model', route_source: 'platform_configuration', key_source: 'platform', config_revision: 'a', route_state: 'selected' }
    readPlannerSseResponse.mockImplementation(async (_res, onEvent) => {
      onEvent({ type: 'route_metadata', route_metadata: selected })
      if (kind === 'upstream') onEvent({ type: 'error', message: '上游401', route_metadata: { ...selected, route_state: 'failed' } })
      else throw new DOMException('timeout', 'AbortError')
    })
    await useChatOrchestration({ sessionId: ref('failed-receipt') }).sendMessage('hello')
    expect(lastChatModelRoute('failed-receipt')?.route_state).toBe(kind === 'upstream' ? 'failed' : 'selected')
  })

  it('retains the failed model identity on a synchronous HTTP error without treating it as a model return', async () => {
    streamMode.enabled = false
    const route = { provider: 'xiaomi', model: 'failed-model', route_source: 'platform_configuration', key_source: 'platform', config_revision: 'a', route_state: 'failed' }
    requestChatByModeWithTimeout.mockRejectedValue({ status: 401, message: '上游授权失败', data: { detail: { route_metadata: route } } })
    await useChatOrchestration({ sessionId: ref('sync-failed-receipt') }).sendMessage('hello')
    expect(lastChatModelRoute('sync-failed-receipt')).toEqual(route)
    expect(addMessage.mock.calls.find(call => String(call[0]).includes('处理失败'))?.[2]).toMatchObject({ workflowAction: 'failed', routeMetadata: route })
  })

  it('sendMessage stream handles requires_token event', async () => {
    readPlannerSseResponse.mockImplementation(async (_res, onEvent) => {
      onEvent({
        type: 'requires_token',
        token_name: 'PAYMENT_TOKEN',
        token_description: '支付授权',
      })
      onEvent({ type: 'done', result: { success: true, response: '' } })
    })
    const api = useChatOrchestration({ sessionId: ref('s') })
    await api.sendMessage('发起支付')
    expect(applyPlainTextToMessageIndex).toHaveBeenLastCalledWith(0, '\n[需要授权：支付授权]\n')
    expect(attachBusinessResultToLastAiMessage).not.toHaveBeenCalled()
    expect(continueRun).not.toHaveBeenCalled()
  })

  it('keeps the stream open while execution progress continues', async () => {
    vi.useFakeTimers()
    try {
      readPlannerSseResponse.mockImplementation(async (_res, onEvent) => {
        await vi.advanceTimersByTimeAsync(20_000)
        onEvent({ type: 'tool_progress', label: '正在执行' })
        await vi.advanceTimersByTimeAsync(20_000)
        expect(sendChatStream.mock.calls[0][1].signal.aborted).toBe(false)
        onEvent({ type: 'done', result: { success: true, response: '完成' } })
      })
      await useChatOrchestration({ sessionId: ref('s') }).sendMessage('EXPORT INVENTORY')
    } finally { vi.useRealTimers() }
  })

  it('keeps an accepted task distinguishable from failure after a stream timeout', async () => {
    readPlannerSseResponse.mockImplementation(async (_res, onEvent) => {
      onEvent({ type: 'tool_progress', run_id: 'run_export', label: '正在处理任务' })
      throw new DOMException('timeout', 'AbortError')
    })
    await useChatOrchestration({ sessionId: ref('s') }).sendMessage('EXPORT INVENTORY')
    expect(applyPlainTextToMessageIndex).toHaveBeenCalledWith(0, expect.stringContaining('请到任务工作区核对结果'))
    expect(requestChatByModeWithTimeout).not.toHaveBeenCalled()
  })

  it('keeps partial text and marks an abnormal real SSE EOF as incomplete', async () => {
    const actual = await vi.importActual<typeof import('@/utils/chatSseStream')>('@/utils/chatSseStream')
    readPlannerSseResponse.mockImplementation(actual.readPlannerSseResponse)
    sendChatStream.mockResolvedValue(new Response(new ReadableStream({ start(controller) {
      controller.enqueue(new TextEncoder().encode('data: {"type":"tool_progress","run_id":"unfinished-run"}\n\ndata: {"type":"token","text":"已收到部分内容"}\n\n'))
      controller.close()
    } })))
    const api = useChatOrchestration({ sessionId: ref('s') })
    await api.sendMessage('查看任务进度')
    expect(applyPlainTextToMessageIndex).toHaveBeenLastCalledWith(0, expect.stringContaining('已收到部分内容\n\n[回复未完成]'))
    expect(attachApprovalCardToLastAiMessage).not.toHaveBeenCalled()
    expect(attachBusinessResultToLastAiMessage).not.toHaveBeenCalled()
    expect(syncAgentRunFromPayload).toHaveBeenCalledWith({ run_id: 'unfinished-run' }, '查看任务进度', expect.any(Function))
    expect(api.isLoading.value).toBe(false)
    expect(api.isStreamingReply.value).toBe(false)
  })

  it('retains a real authorization pause without reporting success or truncated transport', async () => {
    const actual = await vi.importActual<typeof import('@/utils/chatSseStream')>('@/utils/chatSseStream')
    readPlannerSseResponse.mockImplementation(actual.readPlannerSseResponse)
    sendChatStream.mockResolvedValue(new Response(new ReadableStream({ start(controller) {
      controller.enqueue(new TextEncoder().encode('data: {"type":"requires_token","token_name":"DB_WRITE","token_description":"写入授权","run_id":"waiting-run"}\n\n'))
      controller.close()
    } })))
    const api = useChatOrchestration({ sessionId: ref('s') })
    await api.sendMessage('等待写入授权')
    expect(continueRun).not.toHaveBeenCalled()
    expect(applyPlainTextToMessageIndex).toHaveBeenLastCalledWith(0, '\n[需要授权：写入授权]\n')
    expect(attachApprovalCardToLastAiMessage).not.toHaveBeenCalled()
    expect(attachBusinessResultToLastAiMessage).not.toHaveBeenCalled()
    expect(syncAgentRunFromPayload).toHaveBeenCalledWith({ run_id: 'waiting-run' }, '等待写入授权', expect.any(Function))
    expect(api.isLoading.value).toBe(false)
  })

  function approvalHost(run = true) {
    const sessionId = ref('s')
    const scope = effectScope()
    onTestFinished(() => scope.stop())
    const api = scope.run(() => useChatOrchestration({ sessionId }))!
    api.messages.value = ['A', 'B'].map(id => ({ role: 'ai', content: `计划 ${id}`, time: '12:00',
      approvalCard: { id: `card-${id}`, plan_id: `plan-${id}`, ...(run ? { run_id: `run-${id}` } : {}), status: 'pending' },
    }))
    const wrapper = mount(ChatMessageList, { props: {
      messages: api.messages.value, isLoading: false, isStreamingReply: false, loadingProgressText: '',
      messageHeights: new Map(), latestAiMessageIndex: 1, playingMsgIdx: -1,
      isMessageCollapsed: () => false, canSpeakMessage: () => false,
    } })
    return { api, sessionId, wrapper, first: api.messages.value[0].approvalCard!, second: api.messages.value[1].approvalCard! }
  }

  it('a real earlier approval button targets its own run and waits for the receipt', async () => {
    let resolve!: (value: unknown) => void
    getRun.mockResolvedValue({ success: true, approval: { grant: 'grant-A' } })
    continueRun.mockReturnValue(new Promise(r => { resolve = r }))
    const test = approvalHost()
    try {
      await test.wrapper.findAll('.approval-btn--primary')[0].trigger('click')
      expect(test.wrapper.emitted('approval-confirm')).toEqual([['card-A']])
      const operation = test.api.confirmWorkflowFromCard('card-A')
      await vi.waitFor(() => expect(continueRun).toHaveBeenCalledOnce())
      expect(getRun).toHaveBeenCalledWith('run-A')
      expect(continueRun).toHaveBeenCalledWith('run-A', expect.objectContaining({ approval_grant: 'grant-A' }))
      expect(test.first.status).toBe('pending')
      expect(test.first.submitting).toBe(true)
      await test.api.confirmWorkflowFromCard('card-A')
      expect(continueRun).toHaveBeenCalledOnce()
      resolve({ success: true, data: { run_id: 'run-A', status: 'queued' } })
      await operation
      expect(test.first.status).toBe('confirmed')
      expect(test.second.status).toBe('pending')
      expect(requestChatByModeWithTimeout).not.toHaveBeenCalled()
    } finally { test.wrapper.unmount() }
  })

  it('keeps the runtime parent on a child approval receipt for an explicit later continuation', async () => {
    getRun.mockResolvedValue({ success: true, approval: { grant: 'child-grant' } })
    continueRun.mockResolvedValue({ success: true, data: { run_id: 'run-A', status: 'queued' } })
    const test = approvalHost()
    const continuation = { runId: 'parent', status: 'waiting_approval', sessionId: 's' }
    test.api.messages.value[0].runtimeContinuation = continuation
    try {
      addAndSaveMessage.mockClear()
      await test.api.confirmWorkflowFromCard('card-A')
      expect(continueRun).toHaveBeenCalledWith('run-A', expect.objectContaining({ approval_grant: 'child-grant' }))
      expect(addAndSaveMessage).not.toHaveBeenCalled()
      expect(requestChatByModeWithTimeout).not.toHaveBeenCalled()
    } finally { test.wrapper.unmount() }
  })

  it('refreshes conversation after confirm when server updates reply in place without adding messages', async () => {
    vi.useFakeTimers()
    getRun.mockReset().mockResolvedValue({ success: true, approval: { grant: 'grant-A' } })
    continueRun.mockReset().mockResolvedValue({ success: true, data: { run_id: 'run-A', status: 'queued' } })
    const test = approvalHost()
    const loadHistoryMock = () => loadSessionMocks.at(-1)!
    let serverText = '任务已进入审批，请通过审批入口处理。'
    getConversation.mockReset().mockImplementation(async () => ({
      success: true,
      messages: [{ role: 'assistant', content: serverText, time: '2026-12-24 23:57:18' }],
    }))
    try {
      addAndSaveMessage.mockClear()
      await test.api.confirmWorkflowFromCard('card-A')
      expect(addAndSaveMessage).not.toHaveBeenCalled()
      expect(loadHistoryMock()).toHaveBeenCalledTimes(0)

      await vi.advanceTimersByTimeAsync(1600)
      expect(loadHistoryMock()).toHaveBeenCalledTimes(1)

      serverText = 'XC智能会计的回答：小规模纳税人增值税征收率一般是 3%，10000 元对应 300 元。'
      await vi.advanceTimersByTimeAsync(2000)
      expect(loadHistoryMock()).toHaveBeenCalledTimes(2)

      await vi.advanceTimersByTimeAsync(2000)
      expect(loadHistoryMock()).toHaveBeenCalledTimes(2)

      test.sessionId.value = 'other-session'
      await vi.advanceTimersByTimeAsync(6000)
      expect(loadHistoryMock()).toHaveBeenCalledTimes(2)
    } finally {
      test.wrapper.unmount()
      vi.useRealTimers()
    }
  })

  it('still records the cancellation message when approval is cancelled', async () => {
    cancelRun.mockReset().mockResolvedValue({ success: true, data: { run_id: 'run-A', status: 'cancelled' } })
    const test = approvalHost()
    try {
      addAndSaveMessage.mockClear()
      await test.api.cancelWorkflowFromCard('card-A')
      expect(cancelRun).toHaveBeenCalledWith('run-A')
      expect(addAndSaveMessage).toHaveBeenCalledWith(
        expect.stringContaining('任务已取消'),
        'ai',
        undefined,
        expect.objectContaining({ sessionId: 's' }),
      )
    } finally { test.wrapper.unmount() }
  })

  it('rejects a stale approval card that points to a runtime parent', async () => {
    const test = approvalHost()
    test.api.messages.value[0].runtimeContinuation = { runId: 'run-A', status: 'waiting_approval', sessionId: 's' }
    try {
      await test.api.confirmWorkflowFromCard('card-A')
      expect(getRun).not.toHaveBeenCalled()
      expect(continueRun).not.toHaveBeenCalled()
      expect(test.first.error).toContain('业务子任务')
      expect(test.first.status).toBe('pending')
    } finally { test.wrapper.unmount() }
  })

  it('failed approval remains visible and can be retried with a fresh grant', async () => {
    getRun.mockResolvedValue({ success: true, approval: { grant: 'fresh' } })
    continueRun.mockRejectedValueOnce(new Error('网络失败')).mockResolvedValue({ success: true, data: { run_id: 'run-A', status: 'queued' } })
    const test = approvalHost()
    try {
      await test.api.confirmWorkflowFromCard('card-A')
      expect(test.first.status).toBe('pending')
      expect(test.first.submitting).toBe(false)
      expect(test.wrapper.find('[role="alert"]').text()).toContain('网络失败')
      expect(test.wrapper.findAll('.approval-btn--primary')[0].attributes('disabled')).toBeUndefined()
      await test.api.confirmWorkflowFromCard('card-A')
      expect(getRun).toHaveBeenCalledTimes(2)
      expect(test.first.status).toBe('confirmed')
    } finally { test.wrapper.unmount() }
  })

  it('plan-only approval includes its selected plan and rejects a stale or wrong receipt', async () => {
    requestChatByModeWithTimeout.mockResolvedValueOnce({ success: false, response: '此确认卡对应的计划已失效', data: { action: 'workflow_confirmation_stale', data: { plan_id: 'plan-A' } } })
      .mockResolvedValueOnce({ success: true, response: 'wrong plan', data: { action: 'workflow_done', data: { plan_id: 'plan-B' } } })
      .mockResolvedValue({ success: true, response: '完成', data: { action: 'workflow_done', data: { plan_id: 'plan-A' } } })
    const test = approvalHost(false)
    try {
      await test.api.confirmWorkflowFromCard('card-A')
      expect(requestChatByModeWithTimeout).toHaveBeenCalledWith('确认', 90_000, { expectedWorkflowPlanId: 'plan-A' }, expect.objectContaining({ sessionId: 's' }))
      expect(test.first.status).toBe('pending')
      expect(test.first.error).toContain('失效')
      await test.api.confirmWorkflowFromCard('card-A')
      expect(test.first.status).toBe('pending')
      await test.api.confirmWorkflowFromCard('card-A')
      expect(test.first.status).toBe('confirmed')
      expect(test.second.status).toBe('pending')
    } finally { test.wrapper.unmount() }
  })

  it('falls back to plan confirmation when a plan-level card has no approval grant', async () => {
    getRun.mockResolvedValue({ success: true, data: { run_id: 'run-A', status: 'waiting_user' } })
    requestChatByModeWithTimeout.mockResolvedValue({ success: true, response: '完成', data: { action: 'workflow_done', data: { plan_id: 'plan-A' } } })
    const test = approvalHost()
    try {
      await test.api.confirmWorkflowFromCard('card-A')
      expect(getRun).toHaveBeenCalledWith('run-A')
      expect(requestChatByModeWithTimeout).toHaveBeenCalledWith('确认', 90_000, { expectedWorkflowPlanId: 'plan-A' }, expect.objectContaining({ sessionId: 's' }))
      expect(test.first.status).toBe('confirmed')
    } finally { test.wrapper.unmount() }
  })

  it.each(['list', 'decision', 'mismatch', 'rejected', 'mode'])('releases chat and stops subsequent approvals after %s', async phase => {
    const mode = useApprovalMode()
    mode.setEnabled(true)
    mode.setMode('auto')
    const test = approvalHost()
    const rows = [41, 42].map(id => ({ id, request_no: 'req-' + id, status: 'pending', applicant_id: 1, business_type: 'workflow_tool' }))
    const list = { success: true, data: { requests: rows } }
    const receipt = { success: true, data: { id: 41, request_no: 'req-41', status: 'approved' } }
    requestChatByModeWithTimeout.mockResolvedValue({ success: true, response: '已提交审批请求', data: {
      action: 'approval_pending', data: { plan_id: 'plan-A', approval_request_ids: rows.map(row => row.request_no) },
    } })
    getRun.mockResolvedValue({ success: true, data: { run_id: 'run-A', status: 'waiting_user' } })
    let finish!: (value: unknown) => void
    const delayed = new Promise(resolve => { finish = resolve })
    const reading = phase === 'list' || phase === 'mode'
    approvalGetMyRequests.mockResolvedValue(reading ? delayed : list)
    approvalApprove.mockResolvedValue(phase === 'decision' ? delayed : phase === 'rejected' ? { success: false }
      : { ...receipt, data: { ...receipt.data, request_no: 'other' } })
    vi.useFakeTimers()
    try {
      const pending = test.api.confirmWorkflowFromCard('card-A')
      await vi.advanceTimersByTimeAsync(0)
      expect(approvalGetMyRequests).toHaveBeenCalledOnce()
      if (phase === 'mode') {
        mode.setMode('manual')
        mode.setMode('auto')
        finish(list)
      }
      await vi.advanceTimersByTimeAsync(30_000)
      expect(test.api.isLoading.value).toBe(false)
      expect(test.first.submitting).toBe(false)
      expect(test.first.status).toBe('confirmed')
      await pending
      if (phase !== 'mode') expect(test.wrapper.get('[role="alert"]').text()).toContain('审批')
      if (phase === 'list' || phase === 'decision') expect(approvalGetMyRequests.mock.calls[0][4].aborted).toBe(true)
      finish(reading ? list : receipt)
      await vi.advanceTimersByTimeAsync(0)
      expect(approvalApprove).toHaveBeenCalledTimes(reading ? 0 : 1)
      expect(requestChatByModeWithTimeout.mock.calls.map(call => call[2]?.expectedWorkflowPlanId)).toEqual(['plan-A'])
      expect(test.second.status).toBe('pending')
    } finally {
      mode.setEnabled(false)
      mode.setMode('manual')
      finish(undefined)
      vi.useRealTimers()
      test.wrapper.unmount()
    }
  })

  it('releases the chat after the original cancellation receipt even if the task list stalls', async () => {
    const test = approvalHost()
    cancelRun.mockResolvedValueOnce({ success: true, data: { run_id: 'run-A', status: 'cancelled' } })
    let finish!: (value: unknown) => void
    listTasks.mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
    vi.useFakeTimers()
    try {
      const pending = test.api.cancelWorkflowFromCard('card-A')
      await vi.advanceTimersByTimeAsync(0)
      expect(listTasks).toHaveBeenCalled()
      expect(test.first.status).toBe('cancelled')
      expect(test.first.submitting).toBe(false)
      expect(test.api.isLoading.value).toBe(false)
      await pending
    } finally {
      finish?.({ success: true, data: [] })
      await vi.advanceTimersByTimeAsync(0)
      vi.useRealTimers()
      test.wrapper.unmount()
    }
  })

  it('auto mode approves the created workflow request after plan confirmation', async () => {
    const { useApprovalMode } = await import('./useApprovalMode')
    const mode = useApprovalMode()
    mode.setEnabled(true)
    mode.setMode('auto')
    getRun.mockResolvedValue({ success: true, data: { run_id: 'run-A', status: 'waiting_user' } })
    requestChatByModeWithTimeout.mockResolvedValue({ success: true, response: '已提交审批请求', data: { action: 'approval_pending', data: { plan_id: 'plan-A', approval_request_ids: ['req-1'] } } })
    approvalGetMyRequests.mockResolvedValue({ success: true, data: { requests: [{ id: 41, request_no: 'req-1', status: 'pending', applicant_id: 1, business_type: 'workflow_tool' }] } })
    approvalApprove.mockResolvedValue({ success: true, data: { id: 41, request_no: 'req-1', status: 'approved' } })
    const test = approvalHost()
    try {
      await test.api.confirmWorkflowFromCard('card-A')
      expect(approvalGetMyRequests).toHaveBeenCalledWith(1, 1, 500, undefined, expect.any(AbortSignal))
      expect(approvalApprove).toHaveBeenCalledWith(41, 1, expect.stringContaining('自动审批模式'), expect.any(AbortSignal))
    } finally {
      mode.setEnabled(false)
      mode.setMode('manual')
      test.wrapper.unmount()
    }
  })

  it('cancellation is bound to the clicked card and waits for cancelled status', async () => {
    cancelRun.mockResolvedValueOnce({ success: true, data: { run_id: 'run-A', status: 'running' } })
      .mockResolvedValue({ success: true, data: { run_id: 'run-A', status: 'cancelled' } })
    const test = approvalHost()
    try {
      await test.wrapper.findAll('.approval-btn--ghost')[0].trigger('click')
      expect(test.wrapper.emitted('approval-cancel')).toEqual([['card-A']])
      await test.api.cancelWorkflowFromCard('card-A')
      expect(test.first.status).toBe('pending')
      expect(test.first.error).toContain('尚未确认取消')
      await test.api.cancelWorkflowFromCard('card-A')
      expect(cancelRun).toHaveBeenLastCalledWith('run-A')
      expect(test.first.status).toBe('cancelled')
      expect(test.second.status).toBe('pending')
    } finally { test.wrapper.unmount() }
  })

  it.each(['session', 'stop', 'withdrawn', 'routed', 'step', 'restored'])('releases an obsolete card before a stalled grant returns (%s)', async change => {
    let resolve!: (value: unknown) => void
    getRun.mockReturnValueOnce(new Promise(r => { resolve = r }))
    const test = approvalHost()
    try {
      const operation = test.api.confirmWorkflowFromCard('card-A')
      expect(getRun).toHaveBeenCalledWith('run-A')
      if (change === 'session') {
        test.sessionId.value = 'other'
        test.sessionId.value = 's'
      } else if (change === 'stop') test.api.stopReply()
      else if (change === 'withdrawn') test.first.status = 'cancelled'
      else if (change === 'routed') test.first.approval_request_ids = ['external']
      else {
        test.first.run_id = 'run-B'
        if (change === 'restored') test.first.run_id = 'run-A'
      }
      await flushPromises()
      const busy = test.api.isLoading.value || test.first.submitting
      resolve({ success: true, approval: { grant: 'old-grant' } })
      await operation
      expect(continueRun).not.toHaveBeenCalled()
      expect(busy).toBe(false)
      expect(test.first.status).toBe(change === 'withdrawn' ? 'cancelled' : 'pending')
      expect(test.first.error).toBeFalsy()
      expect(test.second.status).toBe('pending')
    } finally { test.wrapper.unmount() }
  })

  it('does not release an already submitted approval when navigating away', async () => {
    getRun.mockResolvedValueOnce({ success: true, approval: { grant: 'grant-A' } })
    let finish!: (value: unknown) => void
    continueRun.mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
    const test = approvalHost()
    try {
      const operation = test.api.confirmWorkflowFromCard('card-A')
      await flushPromises()
      expect(continueRun).toHaveBeenCalledOnce()
      test.sessionId.value = 'other'
      await flushPromises()
      expect(test.first.submitting).toBe(true)
      expect(test.api.isLoading.value).toBe(false)
      finish({ success: true, data: { run_id: 'run-A', status: 'queued' } })
      await operation
      expect(test.first.submitting).toBe(false)
      expect(test.second.status).toBe('pending')
    } finally { test.wrapper.unmount() }
  })

  it.each(['http', 'sse'])('surfaces %s errors, unlocks sending and permits retry', async (kind) => {
    sendChatStream.mockResolvedValue({ ok: kind !== 'http', status: 502, body: {} })
    readPlannerSseResponse.mockImplementation(async (_res, onEvent) => onEvent({ type: 'error', message: '模型不可用' }))
    const api = useChatOrchestration({ sessionId: ref('s') })
    await api.sendMessage('hello')
    expect(applyPlainTextToMessageIndex).toHaveBeenCalledWith(0, expect.stringContaining(kind === 'http' ? '未标记为成功' : '处理失败'))
    expect(api.isLoading.value).toBe(false)
    expect(api.isStreamingReply.value).toBe(false)
    sendChatStream.mockResolvedValue({ ok: true, body: {} })
    readPlannerSseResponse.mockImplementation(async (_res, onEvent) => onEvent({ type: 'done', result: { success: true, response: '恢复成功' } }))
    await api.sendMessage('hello')
    expect(sendChatStream).toHaveBeenCalledTimes(2)
    expect(applyPlainTextToMessageIndex).toHaveBeenLastCalledWith(0, '恢复成功')
  })

  it.each(['pending', 'rejected'])('unlocks a real SSE iteration failure while run tracking is %s', async state => {
    syncAgentRunFromPayload.mockImplementation(() => state === 'pending' ? new Promise<void>(() => {}) : Promise.reject(new Error('tracking unavailable')))
    syncAgentRunFromPayload.mockResolvedValueOnce(undefined)
    readPlannerSseResponse.mockImplementation(async (_res, onEvent) => {
      onEvent({ type: 'tool_progress', run_id: 'run_iterations' })
      onEvent({ type: 'error', message: '对话达到最大迭代次数，未完成。' })
    })
    const api = useChatOrchestration({ sessionId: ref('s') })
    let sendError: unknown
    const sending = api.sendMessage('先聊聊每日摘要').catch(error => { sendError = error })
    await vi.waitFor(() => {
      expect(applyPlainTextToMessageIndex).toHaveBeenCalledWith(0, '处理失败：对话达到最大迭代次数，未完成。')
      expect(api.isLoading.value).toBe(false)
      expect(api.isStreamingReply.value).toBe(false)
    }, { timeout: 1000 })
    await sending
    expect(sendError).toBeUndefined()
    expect(syncAgentRunFromPayload).toHaveBeenCalledWith({ run_id: 'run_iterations' }, '先聊聊每日摘要', expect.any(Function))
  })

  it.each([false, true])('shows approval before tracking resolves and guards a later reply: %s', async laterReply => {
    let finishTracking!: () => void
    syncAgentRunFromPayload.mockImplementation(() => new Promise<void>(resolve => { finishTracking = resolve }))
    const payload = { run_id: 'approval-run', response: '等待确认', data: { action: 'approval_pending', data: { approval_request_ids: ['approval-1'] } } }
    readPlannerSseResponse.mockImplementation(async (_res, onEvent) => onEvent({ type: 'done', result: payload }))
    const api = useChatOrchestration({ sessionId: ref('s') })
    const sending = api.sendMessage('读取已登记应用')
    await vi.waitFor(() => {
      expect(attachApprovalCardToLastAiMessage).toHaveBeenCalledWith(payload)
      expect(attachBusinessResultToLastAiMessage).toHaveBeenCalledWith(payload)
      expect(api.isLoading.value).toBe(false)
    }, { timeout: 1000 })
    await sending
    if (laterReply) api.messages.value.push({ role: 'ai', content: '下一轮回复', time: 'later' })
    finishTracking()
    await Promise.resolve()
    expect(attachAgentRunTraceToLastAiMessage).toHaveBeenCalledTimes(laterReply ? 0 : 1)
    expect(syncAgentRunFromPayload).toHaveBeenCalledWith(payload, '读取已登记应用', expect.any(Function))
  })

  it('retains the run id carried only by a terminal error', async () => {
    readPlannerSseResponse.mockImplementation(async (_res, onEvent) => onEvent({ type: 'error', run_id: 'run_terminal', message: '未完成' }))
    await useChatOrchestration({ sessionId: ref('s') }).sendMessage('先聊聊每日摘要')
    expect(syncAgentRunFromPayload).toHaveBeenCalledWith({ run_id: 'run_terminal' }, '先聊聊每日摘要', expect.any(Function))
  })

  const switchIdentity = (kind: string) => {
    if (kind === 'owner') setRuntimeTenantStorageScopeInput({ tenantId: 1, localUserId: 2 })
    else modState.activeModId = 'another-mod'
  }

  it.each(['owner', 'mod'])('discards stream callbacks and tail speech after a %s switch', async kind => {
    readPlannerSseResponse.mockImplementation(async (_res, onEvent) => {
      switchIdentity(kind)
      onEvent({ type: 'token', text: 'private answer' })
      onEvent({ type: 'requires_token', token_name: 'DB_WRITE', token_description: '写入' })
      onEvent({ type: 'tool_progress', run_id: 'old-run' })
      onEvent({ type: 'done', result: { success: true, response: 'private answer' } })
    })
    await useChatOrchestration({ sessionId: ref('s') }).sendMessage('hello')
    expect(applyPlainTextToMessageIndex).not.toHaveBeenCalled()
    expect(queueVoice).not.toHaveBeenCalled()
    expect(syncAgentRunFromPayload).not.toHaveBeenCalled()
    expect(sendChatStream.mock.calls[0][1].signal.aborted).toBe(true)
  })

  it('does not start an old request after its asynchronous prehandlers switch owner', async () => {
    const sending = useChatOrchestration({ sessionId: ref('s') }).sendMessage('hello')
    switchIdentity('owner')
    await sending
    expect(sendChatStream).not.toHaveBeenCalled()
  })

  it.each(['owner', 'mod', 'conversation'])('handles a detached JSON result after a %s switch', async kind => {
    streamMode.enabled = false
    const sid = ref('original')
    requestChatByModeWithTimeout.mockImplementation(async () => {
      if (kind === 'conversation') sid.value = 'new-session'
      else switchIdentity(kind)
      return { success: true, response: 'original private answer' }
    })
    await useChatOrchestration({ sessionId: sid }).sendMessage('hello')
    if (kind === 'conversation') {
      expect(saveMessage).toHaveBeenCalledWith('ai', 'original private answer', 'original')
    } else expect(saveMessage).not.toHaveBeenCalled()
    expect(addMessage).toHaveBeenCalledTimes(1)
    expect(syncAgentRunFromPayload).not.toHaveBeenCalled()
  })

  it.each(['owner', 'mod'])('does not record or save an old product query under the next %s', async kind => {
    vi.mocked(extractLikelyProductQueryKeyword).mockReturnValue('synthetic')
    searchProducts.mockImplementation(async () => {
      switchIdentity(kind)
      return { success: true, data: [{ id: 1, name: 'private result' }] }
    })
    await useChatOrchestration({ sessionId: ref('s') }).sendMessage('query synthetic')
    expect(observeTool).not.toHaveBeenCalled()
    expect(saveMessage).not.toHaveBeenCalled()
    expect(sendChatStream).not.toHaveBeenCalled()
  })

  it.each(['owner', 'mod'])('does not attach a late JSON task trace after a %s switch', async kind => {
    streamMode.enabled = false
    requestChatByModeWithTimeout.mockResolvedValue({ success: true, response: 'pending' })
    syncAgentRunFromPayload.mockImplementation(async () => switchIdentity(kind))
    await useChatOrchestration({ sessionId: ref('s') }).sendMessage('hello')
    expect(attachAgentRunTraceToLastAiMessage).not.toHaveBeenCalled()
  })

  it.each(['stop', 'correct'])('fences late tokens, authorization, results and cleanup after %s', async action => {
    const callbacks: Array<(event: unknown) => void> = []
    const finishes: Array<() => void> = []
    readPlannerSseResponse.mockImplementation((_res, onEvent) => {
      callbacks.push(onEvent)
      return new Promise<void>(resolve => finishes.push(resolve))
    })
    const api = useChatOrchestration({ sessionId: ref('same-session') })
    const old = api.sendMessage('old synthetic request')
    await vi.waitFor(() => expect(callbacks).toHaveLength(1))
    const oldSignal = sendChatStream.mock.calls[0][1].signal
    let current: Promise<void> | undefined
    if (action === 'stop') api.stopReply()
    else {
      current = api.sendMessage('corrected synthetic request')
      await vi.waitFor(() => expect(callbacks).toHaveLength(2))
    }
    expect(oldSignal.aborted).toBe(true)
    expect(Boolean(api.stoppedTurnId.value)).toBe(action === 'stop')
    if (action === 'stop') expect(api.stoppedTurnId.value).toBe(addMessage.mock.calls[0][2].turnId)
    callbacks[0]({ type: 'route_metadata', route_metadata: { provider: 'old', model: 'stale', route_source: 'preference', key_source: 'user_override', config_revision: 'old' } })
    callbacks[0]({ type: 'token', text: 'late old answer' })
    callbacks[0]({ type: 'requires_token', token_name: 'DB_WRITE' })
    callbacks[0]({ type: 'done', result: { success: true, response: 'late old answer' } })
    finishes[0]()
    await old
    expect(applyPlainTextToMessageIndex).not.toHaveBeenCalled()
    expect(queueVoice).not.toHaveBeenCalled()
    expect(api.isLoading.value).toBe(action === 'correct')
    expect(lastChatModelRoute('same-session')).toBeNull()
    if (current) {
      callbacks[1]({ type: 'done', result: { success: true, response: 'correct answer' } })
      finishes[1]()
      await current
      expect(applyPlainTextToMessageIndex).toHaveBeenCalledWith(0, 'correct answer')
    }
    expect(api.isLoading.value).toBe(false)
  })

  it('a follow-up send supersedes the in-flight stream without a stop banner', async () => {
    const finishes: Array<() => void> = []
    readPlannerSseResponse.mockImplementation((_res, onEvent) => new Promise<void>((resolve) => {
      finishes.push(() => {
        onEvent({ type: 'done', result: { success: true, response: 'late' } })
        resolve()
      })
    }))
    const api = useChatOrchestration({ sessionId: ref('rapid') })
    const first = api.sendMessage('查今天的订单')
    await vi.waitFor(() => expect(sendChatStream).toHaveBeenCalledTimes(1))
    const second = api.sendMessage('再查库存')
    await vi.waitFor(() => expect(sendChatStream).toHaveBeenCalledTimes(2))
    expect(sendChatStream.mock.calls[0][1].signal.aborted).toBe(true)
    expect(addMessage.mock.calls.some(call => String(call[0]).includes('已停止接收'))).toBe(false)
    expect(api.isLoading.value).toBe(true)
    finishes.forEach(finish => finish())
    await first
    await second
    expect(api.isLoading.value).toBe(false)
    expect(applyPlainTextToMessageIndex).toHaveBeenCalledWith(0, 'late')
  })

  it.each(['headers', 'reader', 'replay'])('recovers the original turn when %s ignores abort', async phase => {
    vi.useFakeTimers()
    try {
      let late: (() => void) | undefined
      if (phase === 'headers') {
        sendChatStream.mockReturnValueOnce(new Promise(resolve => { late = () => resolve({ ok: true, body: {} }) }))
      } else if (phase === 'reader') {
        readPlannerSseResponse.mockImplementationOnce((_res, onEvent) => new Promise<void>(resolve => {
          late = () => {
            onEvent({ type: 'done', result: { success: true, response: '过期结果' } })
            resolve()
          }
        }))
      } else {
        sendChatStream.mockRejectedValueOnce(new TypeError('Failed to fetch'))
        resumeChatStream.mockReturnValueOnce(new Promise(resolve => { late = () => resolve({ ok: true, body: {} }) }))
      }
      getConversation.mockImplementationOnce(async (_sid, params) => ({ success: true, id: 'original',
        turn_receipt: { turn_id: params.turn_id, receipt_kind: 'turn', durable: true, status: 'completed', message: '原轮次回执' },
      }))
      const api = useChatOrchestration({ sessionId: ref('original') })
      api.messages.value = [{ role: 'ai', content: '', time: '', streamingShell: true }]
      const pending = api.sendMessage('核对原始进度')
      await flushPromises()
      await vi.advanceTimersByTimeAsync(phase === 'replay' ? 20_001 : 40_001)
      await flushPromises()
      expect(api.isLoading.value).toBe(false)
      expect(api.isStreamingReply.value).toBe(false)
      await pending
      late!()
      await flushPromises()
      expect(sendChatStream).toHaveBeenCalledTimes(1)
      expect(resumeChatStream).toHaveBeenCalledTimes(1)
      expect(getConversation).toHaveBeenCalledTimes(1)
      expect(applyPlainTextToMessageIndex).toHaveBeenLastCalledWith(0, '原轮次回执')
      expect(continueRun).not.toHaveBeenCalled()
    } finally { vi.useRealTimers() }
  })

  it('turns a silent thinking stream into a recoverable timeout', async () => {
    vi.useFakeTimers()
    try {
      readPlannerSseResponse.mockImplementation(async (_res, onEvent, signal) => {
        onEvent({ type: 'tool_progress', phase: 'started', label: '正在处理任务' })
        onEvent({ type: 'tool_progress', phase: 'accepted', label: '模型服务', text: '模型服务已接收任务，正在思考…' })
        onEvent({ type: 'token', text: '\n（仍在处理中，已等待 12 秒，请稍候…）\n', ephemeral: true })
        await vi.advanceTimersByTimeAsync(41_000)
        if (signal?.aborted) throw new DOMException('stall', 'AbortError')
      })
      const api = useChatOrchestration({ sessionId: ref('stall') })
      await api.sendMessage('今天发了多少货')
      expect(applyPlainTextToMessageIndex).toHaveBeenCalledWith(0, expect.stringContaining('请求超时（>40s）'))
      expect(applyPlainTextToMessageIndex.mock.calls.some(call => String(call[1]).includes('仍在处理中'))).toBe(false)
      expect(api.isLoading.value).toBe(false)
      expect(api.isStreamingReply.value).toBe(false)
      readPlannerSseResponse.mockImplementation(async (_res, onEvent) => {
        onEvent({ type: 'done', result: { success: true, response: '可以重试' } })
      })
      await api.sendMessage('今天发了多少货')
      expect(applyPlainTextToMessageIndex).toHaveBeenLastCalledWith(0, '可以重试')
    } finally { vi.useRealTimers() }
  })

  it.each(['complete', 'deadline'])('preserves the reply budget during a silent tool execution: %s', async outcome => {
    vi.useFakeTimers()
    try {
      readPlannerSseResponse.mockImplementation(async (_res, onEvent, signal) => {
        onEvent({ type: 'tool_progress', phase: 'started', run_id: 'tool-run' })
        onEvent({ type: 'token', text: '\n[正在调用工具: Excel 导入]\n' })
        await vi.advanceTimersByTimeAsync(50_000)
        onEvent({ type: 'token', text: '仍在执行工具…', ephemeral: true })
        expect(signal?.aborted).toBe(false)
        if (outcome === 'deadline') {
          await vi.advanceTimersByTimeAsync(41_000)
          expect(signal?.aborted).toBe(true)
          throw new DOMException('deadline', 'AbortError')
        }
        onEvent({ type: 'done', result: { success: true, response: '导入完成' } })
      })
      const api = useChatOrchestration({ sessionId: ref('long-tool') })
      await api.sendMessage('导入 Excel')
      expect(applyPlainTextToMessageIndex).toHaveBeenLastCalledWith(0,
        outcome === 'complete' ? '导入完成' : expect.stringContaining('任务可能仍在执行'))
      expect(api.isLoading.value).toBe(false)
      expect(api.isStreamingReply.value).toBe(false)
    } finally { vi.useRealTimers() }
  })

  it('discards a stopped non-stream response even if transport ignores abort', async () => {
    streamMode.enabled = false
    let finish!: (value: unknown) => void
    requestChatByModeWithTimeout.mockImplementation(() => new Promise(resolve => { finish = resolve }))
    const api = useChatOrchestration({ sessionId: ref('s') })
    const sending = api.sendMessage('synthetic request')
    await vi.waitFor(() => expect(requestChatByModeWithTimeout).toHaveBeenCalled())
    api.stopReply()
    finish({ success: true, response: 'late answer', requires_token: true, token_name: 'DB_WRITE' })
    await sending
    expect(addMessage.mock.calls.some(call => call[0] === 'late answer')).toBe(false)
    expect(syncAgentRunFromPayload).not.toHaveBeenCalled()
  })

  it.each(['correct', 'stop', 'session', 'return-session', 'owner', 'mod'])('fences the real local shipment helper after %s', async change => {
    streamMode.realShipment = true
    const sid = ref('original')
    const api = useChatOrchestration({ sessionId: sid })
    api.currentTask.value = { type: 'shipment_generate', payload: { params: { products: [] } } }
    const originalTask = api.currentTask.value
    let finish!: (value: unknown) => void
    previewMeta.mockImplementationOnce(() => new Promise(resolve => { finish = resolve }))
    previewMeta.mockResolvedValue({ success: true, data: [{ model_number: 'B002', name: 'B' }] })
    const old = api.sendMessage('再加 1桶 A001 规格10')
    await vi.waitFor(() => expect(finish).toBeTypeOf('function'))
    if (change === 'correct') await api.sendMessage('再加 1桶 B002 规格10')
    else if (change === 'stop') api.stopReply()
    else if (change.includes('session')) { sid.value = 'other'; if (change === 'return-session') sid.value = 'original' }
    else switchIdentity(change)
    finish({ success: true, data: [{ model_number: 'A001', name: 'A' }] })
    await old
    expect(originalTask.payload?.params?.products?.map(product => product.model_number)).toEqual(change === 'correct' ? ['B002'] : [])
    expect(addAndSaveMessage.mock.calls.some(call => String(call[0]).includes('A001'))).toBe(false)
    expect(sendChatStream).not.toHaveBeenCalled()
  })

})
