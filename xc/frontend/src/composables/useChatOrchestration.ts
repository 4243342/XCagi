/**
 * useChatOrchestration：聊天编排 Façade。
 * 实现按关注点拆分至 chat-orchestration/ 子模块（自动动作 / 任务执行 / 打印链路 / Excel 分析任务 / 远程对话轮次），
 * 对外入口签名与返回对象字段与拆分前保持完全一致（行为零变更）。
 */
import { ref, computed, reactive, watch, onMounted, onBeforeUnmount, onDeactivated } from 'vue'
import { useTutorialStore } from '@/stores/tutorial'
import { useModsStore } from '@/stores/mods'
import { useProductsStore } from '@/stores/products'
import {
  readPersistedExcelAnalysisContext,
  persistExcelAnalysisContext,
  clearPersistedTaskPanelState,
  useChatTaskPanelPersistence,
} from './useChatPersistence'
import { useChatTaskList } from './useChatTaskList'
import { chatMessageExtrasFromServerRow, useChatMessages, type ChatMessage } from './useChatMessages'
import { useShipmentTask, type ShipmentTask } from './useShipmentTask'
import { usePrintService } from './usePrintService'
import { useChatWorkflowPanel } from './useChatWorkflowPanel'
import { useChatExcelContext } from './useChatExcelContext'
import { useChatRequest, type ChatTurnOrigin } from './useChatRequest'
import { useDesktopNavigationContext } from './useDesktopNavigationContext'
import { useChatSessionActivity } from './useChatSessionActivity'
import { useChatResponseAttach } from './useChatResponseAttach'
import { useChatSessionHistory } from './useChatSessionHistory'
import { useAgentRunEventSync } from './useAgentRunEvents'
import { useChatTaskRuntimeBridge } from './useChatTaskRuntimeBridge'
import { showAppToast } from './useAppToast'
import { useApprovalMode } from './useApprovalMode'
import { useCanonicalChatTaskBridge } from './useCanonicalChatTaskBridge'
import type { UseChatViewOptions } from './useChatView'
import { createBusinessHarnessId } from '@/utils/businessHarnessIds'
import { productReadAccountEpoch } from '@/utils/productReadAccountScope'
import { getAuthSessionEpoch } from '@/utils/authSessionCache'
import { resolveChatIdentity } from '@/utils/chatStorageKeys'
import { isStartPrintMessage } from '../utils/textParser'
import { generateSessionId, normalizeServerContentToHtml, type ChatLocalScope } from './chat-orchestration/chatOrchestrationShared'
import { useChatOrchestrationAutoActions } from './chat-orchestration/useChatOrchestrationAutoActions'
import { useChatOrchestrationTaskExecution } from './chat-orchestration/useChatOrchestrationTaskExecution'
import { useChatOrchestrationPrintFlow } from './chat-orchestration/useChatOrchestrationPrintFlow'
import { useChatAttachmentPicker } from './useChatAttachmentPicker'
import { useChatOrchestrationRemoteRound, type ChatTurnObservationOptions } from './chat-orchestration/useChatOrchestrationRemoteRound'
import { useOnboardingFirstOrderRun } from './useOnboardingFirstOrderRun'
import { APPROVAL_GRANT_MISSING_MESSAGE, approveRunWithFreshGrant } from '@/api/agentRunApproval'
import agentRunsApi from '@/api/agentRuns'
import type { AgentRun, AgentRunEvent } from '@/api/agentRuns'
import { buildFullApiUrl } from '@/api/core'
import { AuthenticatedEventStream } from '@/utils/authenticatedEventStream'
import { readWithDeadline } from '@/utils/readDeadline'
import { buildAgentRunTraceFromEvents, pendingTraceApproval, withAgentRunReceipt } from '@/utils/agentRunTraceModel'
import { runtimeRunChatEvents, runtimeRunFeedbackText, runtimeRunThinkingSteps } from '@/utils/runtimeRunChatEvents'
import { approvalCardId, parseApprovalCardFromPayload } from '@/utils/chatApprovalCard'
import { pendingRuntimeRunId, runtimeContinuationFromPayload } from '@/utils/chatRuntimeContinuation'
import { asArray, asRecord, asString } from '@/utils/typeGuards'
import { approvalApi } from '@/api/approval'
import chatApi from '@/api/chat'
import { ApiError } from '@/api/core'
import { getRuntimeTenantStorageScopeInput } from '@/utils/tenantStorageScopeRuntime'
import { plainTextFromChatHtml } from '@/utils/sanitizeHtml'
import { chatExecutionOutcome, readChatExecution } from '@/components/chat/chatFailureRecovery'
import { activeChatTurnMessage, activeChatTurnStatus, droppedRoundFromHistory, readActiveChatTurn, type ActiveChatTurn } from '@/utils/droppedRoundPresentation'
import { useAiSdkChatRound } from './chat-orchestration/useAiSdkChatRound'
import { stepsFromAiParts } from '@/utils/agentStepChain'
import { activeRunIdOfTask } from '@/utils/agentTaskWorkspaceModel'
import { AGENT_TERMINAL_STATES } from '@/utils/agentRunExecution'
import { readDraftArtifactDownloads, readIntermediateArtifactDownloads, readRuntimeOutputDownloads } from '@/utils/agentArtifactDownloads'
import { plannerExecutionState, requiresTurnReconciliation } from './chat-orchestration/chatOrchestrationShared'

function durableRecallMessageId(message: ChatMessage): number | undefined {
  if (message.persistence?.status !== 'saved') return undefined
  const id = message.serverMessageId ?? Number(/^server:(\d+)$/.exec(message.persistence?.id || '')?.[1])
  return Number.isSafeInteger(id) && id > 0 ? id : undefined
}

// The turn ledger counts reads as records too. Only check lower bounds on writes.
function consistentTurnReceipt(receipt: Record<string, unknown>): boolean {
  const { records, effect, committed, intent, in_flight: pending, unknown, failed } = receipt
  if (intent !== undefined && intent !== 'chat_turn') return false
  const isCount = (value: unknown): value is number =>
    typeof value === 'number' && Number.isSafeInteger(value) && value >= 0
  if (typeof committed !== 'boolean' || !isCount(records)) return false
  const running = pending === undefined ? 0 : pending
  const unresolved = unknown === undefined ? 0 : unknown
  const failures = failed === undefined ? 0 : failed
  if (!isCount(running) || !isCount(unresolved) || !isCount(failures)) return false
  const unsettled = running + unresolved
  if (unsettled + failures + Number(committed) > records) return false
  if (effect === 'unknown') {
    return unsettled > 0 || (pending === undefined && unknown === undefined && records > failures + Number(committed))
  }
  if (unsettled > 0) return false
  if (effect === 'none') return !committed
  if (effect === 'partial') return committed && records >= 2 && (failed === undefined || failures > 0)
  // Older successful receipts used "created".
  return (effect === 'committed' || effect === 'created') && committed && !failures
}

// Main chat and floating assistant can mount separate views of one account and conversation.
const recalling = reactive(new Set<string>())

export function useChatOrchestration(options: UseChatViewOptions) {
  const tutorialStore = useTutorialStore()
  const modsStore = useModsStore()
  const productsStore = useProductsStore()
  const { sessionId } = options
  const chatIdentity = () =>
    `${getAuthSessionEpoch()}:${productReadAccountEpoch.value}:${resolveChatIdentity(String(modsStore.activeModId || ''))}`
  const chatSessionActivity = useChatSessionActivity(sessionId, chatIdentity)
  const { isLoading, isStreamingReply, isSessionBusy, statuses } = chatSessionActivity
  const recallKey = computed(() => JSON.stringify([chatIdentity(), String(sessionId.value || '').trim() || 'default']))
  const isRecalling = computed(() => recalling.has(recallKey.value))
  const {
    messages,
    messagesHaveEarlier, earlierMessagesLoading, earlierMessagesError, loadEarlierMessages,
    cacheError,
    retryMessagesCache,
    retryMessageSave,
    addMessage,
    addAndSaveMessage: addAndSaveMessageRaw,
    saveMessage,
    pushStreamingAiShell,
    applyPlainTextToMessageIndex,
    retainConversationMessages,
    flushMessagesCache,
    clearMessages,
    loadMessages,
    syncFromServer,
    queueVoice,
    clearVoiceQueue,
  } = useChatMessages(sessionId, { isBusy: () => isLoading.value })
  const CHAT_TTS_ENABLED_KEY = 'xcagi_chat_tts_enabled'
  const ttsEnabled = ref(localStorage.getItem(CHAT_TTS_ENABLED_KEY) !== '0')
  function setTtsEnabled(enabled: boolean) {
    ttsEnabled.value = enabled
    localStorage.setItem(CHAT_TTS_ENABLED_KEY, enabled ? '1' : '0')
    if (!enabled) clearVoiceQueue()
  }
  async function addAndSaveMessage(
    content: string,
    role: 'user' | 'ai' | 'task' = 'ai',
    extras?: Parameters<typeof addAndSaveMessageRaw>[2],
    targetSessionId?: string,
  ): Promise<void> {
    await addAndSaveMessageRaw(content, role, extras, {
      speak: ttsEnabled.value && role === 'ai',
      sessionId: targetSessionId,
    })
  }
  const currentTask = ref<ShipmentTask | null>(null)
  const orderNumberFetching = ref(false)
  const localViewRevision = ref(0)
  watch(sessionId, () => { localViewRevision.value++ }, { flush: 'sync' })
  function captureLocalScope(): ChatLocalScope {
    const targetSessionId = String(sessionId.value || '').trim() || 'default'
    const identity = resolveChatIdentity(String(modsStore.activeModId || ''))
    const accountEpoch = productReadAccountEpoch.value, revision = localViewRevision.value
    const isGenerationCurrent = chatSessionActivity.captureGeneration(targetSessionId)
    const isOwnerCurrent = () => accountEpoch === productReadAccountEpoch.value && identity === resolveChatIdentity(String(modsStore.activeModId || ''))
    return { sessionId: targetSessionId, isOwnerCurrent, isCurrent: () => isOwnerCurrent() && revision === localViewRevision.value && targetSessionId === (String(sessionId.value || '').trim() || 'default') && isGenerationCurrent() }
  }
  const isExecuting = ref(false)
  // 工作流「步骤进度」：消费后方 state.update 事件，维护正在执行/已完成的节点列表
  const stateSteps = ref<
    Array<{
      node_id: string
      status: 'succeeded' | 'failed'
      output_summary: string
    }>
  >([])
  const latestAssistantPush = ref<{ title: string; description: string } | null>(null)
  const chatMessagesRef = ref<HTMLElement | null>(null)
  let persistTaskPanelStateForSession: (targetSessionId?: string) => void = () => {}
  const {
    taskList,
    activeTaskId,
    expandedTaskIds,
    taskFilter,
    activeTask,
    filteredTaskList,
    createTaskId,
    sortTaskList,
    upsertTask,
    removeTask,
    toggleTaskExpanded,
    setTaskFilter,
    clearTaskHistory: clearLocalTaskHistory,
    jumpToTaskMessage,
  } = useChatTaskList({
    chatMessagesRef,
    onPersist: () => persistTaskPanelStateForSession(),
  })
  const panelPersistence = useChatTaskPanelPersistence({
    sessionId,
    taskList,
    activeTaskId,
    expandedTaskIds,
    taskFilter,
    currentTask,
    sortTaskList,
  })
  persistTaskPanelStateForSession = panelPersistence.persistTaskPanelStateForSession
  const { applyPersistedTaskPanelStateForSession } = panelPersistence
  const lastRequestContextSummary = ref('')
  const excelCtx = useChatExcelContext({
    sessionId, addAndSaveMessage,
    getIdentity: () => resolveChatIdentity(String(modsStore.activeModId || '')),
    captureIsCurrent: () => captureLocalScope().isCurrent,
  })
  const {
    lastExcelAnalysisContext,
    linkedExcelSheet,
    linkedExcelAllSheets,
    multimodalPendingCount,
    multimodalStaging,
    artifactStaging,
    unsupportedStaging,
    removeArtifactFile,
    removeMultimodalFile,
    dismissUnsupportedFile,
    excelSheetOptions,
    resolveExcelAnalysisContextForRequest,
    injectExcelContextPayload,
    consumeMultimodalIntoPlannerContext,
    bindExcelSheetToChat,
    bindAllExcelSheetsToChat,
  } = excelCtx
  function stageExcelAnalysisContext(payload: Record<string, unknown>): void {
    lastExcelAnalysisContext.value = payload
    const sid = String(sessionId.value || '').trim() || 'default'
    persistExcelAnalysisContext(sid, payload)
  }
  const responseAttach = useChatResponseAttach({
    messages,
    lastRequestContextSummary,
    taskList,
    upsertTask,
    createTaskId,
  })
  const {
    getLastAiMessageRef,
    attachThinkingStepsToLastAiMessage,
    attachTodoStepsToLastAiMessage,
    attachWorkflowTraceToLastAiMessage,
    attachApprovalCardToLastAiMessage,
    attachBusinessResultToLastAiMessage,
    attachAgentRunTraceToLastAiMessage = () => undefined,
    attachContextSummaryToLastAiMessage,
    syncTaskFromChatResponse,
  } = responseAttach

  const { syncAgentRunFromPayload } = useAgentRunEventSync({
    upsertTask,
    removeTask,
    getLastAiMessageRef,
  })

  const chatRequest = useChatRequest({
    messages,
    sessionId,
    lastRequestContextSummary,
    captureArtifacts: excelCtx.captureChatArtifacts,
    getAttachmentIdentity: () => resolveChatIdentity(String(modsStore.activeModId || '')),
    readDesktopNavigation: useDesktopNavigationContext(),
    injectExcelContextPayload,
    consumeMultimodalIntoPlannerContext,
  })

  const {
    loadingProgressText,
    enqueueChatBatchMessage,
    getChatBatchDebounceMs,
  } = chatRequest

  function scrollToBottom() {
    if (chatMessagesRef.value) {
      chatMessagesRef.value.scrollTop = chatMessagesRef.value.scrollHeight
    }
  }

  const sessionHistory = useChatSessionHistory({
    sessionId,
    taskList,
    activeTaskId,
    expandedTaskIds,
    taskFilter,
    currentTask,
    lastExcelAnalysisContext,
    linkedExcelSheet,
    linkedExcelAllSheets,
    loadMessages,
    clearMessages,
    persistTaskPanelStateForSession,
    applyPersistedTaskPanelStateForSession,
    clearPersistedTaskPanelState,
    generateSessionId,
    normalizeServerContentToHtml,
    isSessionBusy,
    captureRound: chatSessionActivity.captureGeneration,
    onConversation: observeConversation,
    onIdentityChange: () => {
      chatRequest.cancelPendingChatBatch()
      clearVoiceQueue()
    },
  })
  const {
    showHistory,
    historySessions,
    historyLoading,
    historyError,
    historyHasMore,
    historyLoadingMore,
    loadMoreHistorySessions,
    refreshLocalHistorySessions,
    refreshHistorySessions,
    restoreLatestOwnedSession,
    showHistoryPanel,
    loadSession: loadSessionFromHistory,
    clearHistorySessions,
    renameSession,
    deleteSession,
    newConversation: newConversationFromHistory,
    registerHistoryModWatch,
  } = sessionHistory
  const agentTaskRuntime = useChatTaskRuntimeBridge({
    taskList,
    activeTaskId,
    expandedTaskIds,
    sortTaskList,
    persist: () => persistTaskPanelStateForSession(),
    loadConversation: loadSessionFromHistory,
    newConversation: newConversationFromHistory,
    jumpToMessage: jumpToTaskMessage,
    toggleExpanded: toggleTaskExpanded,
    clearLocalHistory: clearLocalTaskHistory,
  })
  let observedTurn: { turn: ActiveChatTurn; controller: AbortController; message: ChatMessage; checkingReceipt: boolean;
    sessionId: string; revision?: number; isCurrent: () => boolean; retryAt: number; failures: number; interimErrors: number;
    stream?: AuthenticatedEventStream; reconnectTimer?: number; receiptTimer?: number; idleTimer?: number; lastEventId?: string;
    events: AgentRunEvent[]; seenEvents: Set<string>; resyncing: boolean; feedbackStatus: string; runStarted: boolean; stageDue: boolean; terminalDue: boolean } | undefined

  const observingRun = ref(false)
  function stopTurnObservation() {
    observingRun.value = false
    observedTurn?.controller.abort()
    observedTurn?.stream?.close()
    if (observedTurn?.reconnectTimer !== undefined) window.clearTimeout(observedTurn.reconnectTimer)
    if (observedTurn?.receiptTimer !== undefined) window.clearTimeout(observedTurn.receiptTimer)
    if (observedTurn?.idleTimer !== undefined) window.clearTimeout(observedTurn.idleTimer)
    observedTurn = undefined
  }

  function observeConversation(data: unknown) {
    const body = asRecord(data), revision = typeof body.revision === 'number' ? body.revision : undefined
    const turn = readActiveChatTurn(body)
    if (turn) return observeActiveTurn(turn, { revision })
    // A terminal run can still have an undelivered queue acknowledgement.
    // Reopening that history must keep following its original bound turn.
    if (body.durable !== true || body.id !== sessionId.value || revision === undefined) return
    for (const raw of [...asArray(body.messages)].reverse()) {
      const row = asRecord(raw)
      if (row.role !== 'assistant') continue
      let metadata = asRecord(row.metadata)
      if (typeof row.metadata === 'string') {
        try { metadata = asRecord(JSON.parse(row.metadata)) } catch { continue }
      }
      if (asRecord(metadata.business_harness).queued_reply !== true) continue
      const pending = readActiveChatTurn({ active_turn: metadata.summary })
      if (pending) return observeActiveTurn(pending, { revision, resume: false })
    }
  }

  function renderObservedFeedback(observation: NonNullable<typeof observedTurn>) {
    if (observedTurn !== observation || !observation.isCurrent()) return
    const index = messages.value.indexOf(observation.message)
    if (index < 0) return
    applyPlainTextToMessageIndex(index,
      runtimeRunFeedbackText(observation.events, observation.turn.runId, observation.feedbackStatus, observation.turn.turnId))
  }

  function observeActiveTurn(turn: ActiveChatTurn, options: ChatTurnObservationOptions = {}) {
    let message = messages.value.find(row => row.role === 'ai' && row.turnId === turn.turnId)
    if (message && observedTurn?.message === message && observedTurn.turn.runId === turn.runId
      && observedTurn.revision === options.revision && observedTurn.isCurrent()) return
    stopTurnObservation()
    const text = activeChatTurnMessage(turn)
    if (!message) {
      addMessage(text, 'ai', { turnId: turn.turnId })
      message = messages.value.find(row => row.role === 'ai' && row.turnId === turn.turnId)
    }
    if (!message) return
    applyPlainTextToMessageIndex(messages.value.indexOf(message), text)
    message.workflowAction = turn.status
    message.toolProgressLabel = text
    if (turn.taskId) message.recoveryTaskId = turn.taskId
    const controller = new AbortController()
    const scope = captureLocalScope()
    const observation = { turn, controller, message, checkingReceipt: false, sessionId: scope.sessionId,
      revision: options.revision, isCurrent: () => scope.isCurrent() && options.isCurrent?.() !== false, retryAt: 0, failures: 0, interimErrors: 0,
      events: [] as AgentRunEvent[], seenEvents: new Set<string>(), feedbackStatus: text, runStarted: false, stream: undefined as AuthenticatedEventStream | undefined,
      reconnectTimer: undefined as number | undefined, idleTimer: undefined as number | undefined,
      lastEventId: undefined as string | undefined, resyncing: false, stageDue: false, terminalDue: false }
    observedTurn = observation
    observingRun.value = turn.status === 'queued' || turn.status === 'running'
    const isCurrent = () => observedTurn === observation && observation.isCurrent() && messages.value.includes(message)
    // A silent run stream plus a frozen "queued" task summary must not hide
    // an already saved answer. Only the original turn may satisfy this read.
    const checkSilentTurn = (delay = 5_000) => {
      if (!isCurrent() || observation.terminalDue) return
      window.clearTimeout(observation.idleTimer)
      observation.idleTimer = window.setTimeout(async () => {
        observation.idleTimer = undefined
        if (!isCurrent() || observation.terminalDue) return
        // The approval or input may be completed in another view while both feeds are silent.
        if (['queued', 'running', 'waiting_auth', 'waiting_input', 'waiting_approval', 'paused'].includes(message.workflowAction || ''))
          await reconcileObservedTurn(true)
        if (observation.idleTimer === undefined) checkSilentTurn(Math.min(30_000, delay * 2))
      }, delay)
    }
    const stopUnavailableRun = (status: number) => {
      delete message.intermediateArtifacts
      delete message.draftArtifacts
      if (status === 404 || status === 410) finishObservedTurn(observation, 'unknown', '原任务已不可用，无法核对执行结果。')
      else finishObservedTurn(observation, 'waiting_auth', '当前授权无法读取原任务回执，请核对授权。')
    }
    const checkRunStatus = (status: string) => {
      if (status === 'running' && !observation.terminalDue) {
        observation.runStarted = true
        if (message.workflowAction === 'queued') showObservedStatus(observation, 'running')
      }
      if (!AGENT_TERMINAL_STATES.has(status) || observation.terminalDue) return
      markTerminal(observation)
      // A stale task list may still say queued. Only a bound, durable chat
      // receipt can deliver a result, never the run status or draft output.
      void reconcileObservedTurn()
    }
    const restoreEvents = (events: AgentRunEvent[]) => {
      observation.events = events
      observation.seenEvents = new Set(events.map(event => event.event_id))
      observation.lastEventId = events.at(-1)?.event_id
      // A reconnect may resume after the worker receipt. A later real
      // requeue supersedes the old lease, even on the same turn.
      for (const event of [...events].reverse()) {
        if (asRecord(event.data?.harness).turn_id !== turn.turnId) continue
        if (event.event_type === 'runtime.queued' ||
          (event.event_type === 'run.state_changed' && event.data?.to_status === 'queued')) break
        if (event.event_type === 'runtime.worker.claimed') {
          checkRunStatus('running')
          break
        }
      }
      message.agentRunTrace = buildAgentRunTraceFromEvents(events, turn.runId)
      message.thinkingSteps = runtimeRunThinkingSteps(events, turn.turnId)
      renderObservedFeedback(observation)
    }
    // A stalled snapshot must not keep a closed event stream in resync
    // forever. The per-read timeout must not abort the original chat turn.
    const readRunSnapshot = async () => {
      const read = new AbortController()
      const cancel = () => read.abort()
      if (controller.signal.aborted) return
      controller.signal.addEventListener('abort', cancel, { once: true })
      try {
        const result = await readWithDeadline(
          signal => agentRunsApi.getRun(turn.runId, signal), 8_000, '任务进度读取超时', read,
        )
        if (result?.success === true && result.data?.run_id === turn.runId) return result
      } finally {
        controller.signal.removeEventListener('abort', cancel)
      }
    }
    let artifactReadSequence = 0
    const refreshIntermediateArtifacts = async () => {
      if (!isCurrent() || typeof agentRunsApi.getRun !== 'function') return
      const sequence = ++artifactReadSequence
      try {
        const response = await readRunSnapshot()
        if (!response) return
        const snapshot = response.data
        if (!isCurrent() || controller.signal.aborted || sequence !== artifactReadSequence
          || snapshot?.run_id !== turn.runId) return
        // A proxy can delay the event stream. Seed from the already requested
        // snapshot only before the first event, so a slow GET cannot rewind it.
        if (!observation.events.length && snapshot.events?.length && Array.isArray(snapshot.events)
          && snapshot.events.every(event => event?.run_id === turn.runId && event.event_id)) {
          restoreEvents(snapshot.events)
        }
        checkRunStatus(snapshot.status)
        if (response.feedback_target?.turn_id === turn.turnId && response.feedback_target.session_id === scope.sessionId
          && (snapshot.status === 'queued' || snapshot.status === 'running')) {
          message.runtimeContinuation = { runId: turn.runId, sessionId: scope.sessionId, status: snapshot.status }
        }
        message.intermediateArtifacts = readIntermediateArtifactDownloads(snapshot.intermediate_artifacts)
        message.draftArtifacts = readDraftArtifactDownloads(snapshot.draft_artifacts)
      } catch (error) {
        if (isCurrent() && sequence === artifactReadSequence && error instanceof ApiError
          && [401, 403, 404, 410].includes(error.status)) {
          stopUnavailableRun(error.status)
        }
      }
    }
    const connectRunEvents = () => {
      if (!isCurrent() || typeof agentRunsApi.eventStreamPath !== 'function') return
      void refreshIntermediateArtifacts()
      const url = buildFullApiUrl(agentRunsApi.eventStreamPath(turn.runId, observation.lastEventId))
      const stream = new AuthenticatedEventStream(url)
      observation.stream = stream
      const reconnect = () => {
        if (!isCurrent() || observation.stream !== stream || observation.resyncing) return
        stream.close()
        observation.stream = undefined
        if (observation.terminalDue) return
        void agentTaskRuntime.refreshTasks().catch(() => undefined)
        observation.reconnectTimer = window.setTimeout(() => {
          observation.reconnectTimer = undefined
          connectRunEvents()
        }, 1500)
      }
      const handle = (raw: Event) => {
        if (!isCurrent() || observation.stream !== stream || observation.resyncing) return
        let event: AgentRunEvent
        try { event = JSON.parse((raw as MessageEvent).data) as AgentRunEvent } catch { return }
        if (event.run_id !== turn.runId || !event.event_id || observation.seenEvents.has(event.event_id)) return
        observation.seenEvents.add(event.event_id)
        checkSilentTurn()
        observation.lastEventId = event.event_id
        observation.events.push(event)
        message.agentRunTrace = buildAgentRunTraceFromEvents(observation.events, turn.runId)
        const projectedEvents = runtimeRunChatEvents(event, turn.turnId)
        for (const projected of projectedEvents) {
          if (projected.type === 'model_activity') message.waitingHint = '模型正在分析任务…'
          if (projected.type === 'tool_call') {
            message.toolProgressLabel = projected.label
            delete message.waitingHint
          }
          if (projected.type === 'thinking') {
            message.thinkingSteps = runtimeRunThinkingSteps(observation.events, turn.turnId)
            message.toolProgressLabel = projected.delta
            delete message.waitingHint
          }
        }
        if (event.event_type === 'artifact.attached' || (event.event_type === 'runtime.xiaox.item.completed'
          && event.data?.item_type === 'mcpToolCall'))
          void refreshIntermediateArtifacts()
        if (projectedEvents.length) renderObservedFeedback(observation)
        const eventTurn = asRecord(event.data?.harness).turn_id
        if (eventTurn && eventTurn !== turn.turnId) return
        if (event.event_type === 'runtime.xiaox.started' ||
          (event.event_type === 'runtime.worker.claimed' && eventTurn === turn.turnId)) checkRunStatus('running')
        if (event.event_type === 'run.state_changed') {
          const next = asString(event.data?.to_status)
          // A replay of the initial admission has no prior state. Only an
          // explicit later transition can put an executing run back in queue.
          if (next === 'queued' && event.data?.from_status && !observation.terminalDue) {
            observation.runStarted = false
            showObservedStatus(observation, 'queued')
          }
          checkRunStatus(next)
        }
        if (event.event_type === 'run.completed' || event.event_type === 'run.failed')
          checkRunStatus(event.event_type.slice(4))
        const milestone = ['runtime.xiaox.turn.completed', 'runtime.goal.verified'].includes(event.event_type)
          || (event.event_type === 'runtime.xiaox.item.completed' && asRecord(event.data).item_type === 'mcpToolCall')
          || event.event_type === 'run.state_changed'
        if (milestone) observation.stageDue = true
        if (milestone || ['runtime.xiaox.finished', 'runtime.model.failure', 'runtime.model.reconciled'].includes(event.event_type))
          void agentTaskRuntime.refreshTasks().catch(() => undefined)
      }
      for (const name of ['runtime.queued', 'runtime.worker.claimed', 'runtime.goal.bound', 'runtime.planning_policy.bound', 'runtime.xiaox.started', 'runtime.admission.failed', 'runtime.execution.uncertain',
        'tool.started', 'tool.completed', 'tool.failed', 'run.completed', 'run.failed',
        'runtime.xiaox.turn.started', 'runtime.xiaox.turn.completed',
        'runtime.xiaox.item.started', 'runtime.xiaox.item.completed', 'runtime.model.started',
        'runtime.model.completed', 'runtime.model.failed', 'runtime.model.failure',
        'runtime.model.delta', 'runtime.model.receipt_pending', 'runtime.model.reconciled',
        'runtime.model.admission_deferred', 'runtime.model.admission_denied',
        'runtime.goal.verification.started', 'runtime.goal.verified', 'runtime.xiaox.finished',
        'run.state_changed', 'artifact.attached']) stream.addEventListener(name, handle)
      stream.addEventListener('stream.resync_required', (raw: Event) => {
        if (!isCurrent() || observation.stream !== stream || observation.resyncing) return
        let signal: Record<string, unknown>
        try { signal = asRecord(JSON.parse((raw as MessageEvent).data)) } catch { return }
        if (signal.run_id !== turn.runId || signal.resync_required !== true) return
        observation.resyncing = true
        artifactReadSequence++
        stream.close()
        void (async () => {
          try {
            const snapshot = (await readRunSnapshot())?.data
            if (!isCurrent() || controller.signal.aborted || snapshot?.run_id !== turn.runId || !Array.isArray(snapshot.events)) return
            if (snapshot.events.some(event => event.run_id !== turn.runId || !event.event_id)) return
            const baseline = asArray<AgentRunEvent>(snapshot.events).filter(event => event.run_id === turn.runId && event.event_id)
            restoreEvents(baseline)
            checkRunStatus(snapshot.status)
            observation.stageDue = true
            void agentTaskRuntime.refreshTasks().catch(() => undefined)
          } catch (error) {
            if (error instanceof ApiError && [401, 403, 404, 410].includes(error.status) && isCurrent()) stopUnavailableRun(error.status)
          } finally {
            observation.resyncing = false
            reconnect()
          }
        })()
      })
      stream.addEventListener('stream.closed', reconnect)
      stream.addEventListener('stream.unauthorized', () => {
        if (isCurrent()) stopUnavailableRun(403)
      })
      stream.onerror = reconnect
    }
    connectRunEvents()
    checkSilentTurn()
    // Both feeds can trigger a receipt read; neither resubmits the request.
    void agentTaskRuntime.refreshTasks().catch(() => undefined)
    if (options.resume === false) return {
      isCurrent,
      stop: () => { if (observedTurn === observation) stopTurnObservation() },
      bindRevision: (revision: number) => {
        if (!isCurrent()) return
        if (observation.revision !== undefined && revision !== observation.revision) {
          finishObservedTurn(observation, 'unknown', '原会话或任务回执已改变，请重新核对原对话。')
        } else observation.revision = revision
      },
    }
    if (['blocked', 'waiting_auth', 'waiting_input'].includes(turn.status)) return
    let receipt: unknown
    let awaitingAuthorization = false
    const stream = useAiSdkChatRound({
      onEvent: event => {
        if (!isCurrent()) return
        if (event.type === 'tool_progress' || event.type === 'tool_call') {
          const label = event.type === 'tool_progress' ? event.label || event.text : event.label
          if (label) message.toolProgressLabel = label
        }
        if (event.type === 'done') receipt = event.result
        if (event.type === 'requires_token') awaitingAuthorization = true
      },
      onMessage: reply => {
        if (isCurrent()) message.liveSteps = stepsFromAiParts(reply.parts)
      },
    })
    void stream.resume(turn.turnId, controller.signal).then(result => {
      if (!isCurrent()) return
      if (result.error) {
        if ([401, 403].includes(Number(asRecord(result.error).status))) {
          finishObservedTurn(observation, 'waiting_auth', '当前授权无法读取原任务回执，请核对授权。')
        }
        return
      }
      if (readActiveChatTurn(receipt)) return
      const payload = asRecord(receipt)
      if (awaitingAuthorization && !requiresTurnReconciliation(receipt)
        && parseApprovalCardFromPayload(payload)?.status !== 'pending') {
        finishObservedTurn(observation, 'waiting_auth', '原任务正在等待授权，请到任务工作区核对。')
        return
      }
      const response = asString(payload.response || payload.message || result.text).trim()
      if (!response || typeof payload.success !== 'boolean') return
      const state = plannerExecutionState(payload)
      if (['queued', 'running', 'planning', 'retrying'].includes(state)) return
      const action = state === 'unknown' ? 'unknown'
        : parseApprovalCardFromPayload(payload)?.status === 'pending' ? 'waiting_approval'
          : state || (payload.success ? 'completed' : 'failed')
      finishObservedTurn(observation, action, response, payload)
    })
  }

  function finishObservedTurn(observation: NonNullable<typeof observedTurn>, action: string, text: string, payload?: Record<string, unknown>, savedMessage?: Record<string, unknown>) {
    const { message } = observation
    const index = messages.value.indexOf(message)
    if (observedTurn !== observation || !observation.isCurrent() || index < 0) return
    const execution = payload ? readChatExecution(payload) : undefined
    const card = payload ? parseApprovalCardFromPayload(payload) : undefined
    const runtimeContinuation = payload ? runtimeContinuationFromPayload(payload) : undefined
    const files = payload ? readRuntimeOutputDownloads(payload) : []
    applyPlainTextToMessageIndex(index, text, { ...(savedMessage ? chatMessageExtrasFromServerRow(savedMessage) : {}),
      workflowAction: action, ...(execution ? { execution } : {}), ...(card ? { approvalCard: card } : {}),
      ...(runtimeContinuation ? { runtimeContinuation } : {}), ...(files.length ? { outputArtifacts: files } : {}) })
    if (message.approvalCard && !message.approvalCard.status) message.approvalCard.status = 'pending'
    if (!runtimeContinuation && !chatMessageExtrasFromServerRow(savedMessage).runtimeContinuation) delete message.runtimeContinuation
    delete message.toolProgressLabel
    delete message.waitingHint
    if (message.liveSteps?.length) message.liveSteps = message.liveSteps.filter(step => step.state !== 'running')
    if (message.agentRunTrace?.run_id === observation.turn.runId)
      message.agentRunTrace = withAgentRunReceipt(message.agentRunTrace, action)
    chatSessionActivity.forSession(observation.sessionId).setStatus(action === 'completed' ? 'ready'
      : ['failed', 'rejected'].includes(action) ? 'error'
        : ['cancelled', 'interrupted'].includes(action) ? 'stopped'
          : ['waiting_user', 'waiting_approval', 'waiting_auth', 'waiting_input', 'paused'].includes(action) ? 'waiting' : 'review')
    if (!card && (action === 'waiting_approval' || action === 'waiting_user')) {
      const target = message
      void (async () => {
        for (let attempt = 0; attempt < 2; attempt++) {
          try {
            if (attempt) await new Promise(resolve => setTimeout(resolve, 600))
            const snapshot = asRecord(await chatApi.getConversation(observation.sessionId, { turn_id: observation.turn.turnId }))
            const rows = asArray(snapshot.messages).map(asRecord)
            const saved = [...rows].reverse().find(row => {
              if (row.role !== 'assistant' && row.role !== 'ai') return false
              const extras = chatMessageExtrasFromServerRow(row)
              return extras.turnId === observation.turn.turnId && !!extras.approvalCard
            })
            if (!saved) continue
            const extras = chatMessageExtrasFromServerRow(saved)
            const idx = messages.value.indexOf(target)
            if (idx < 0 || !extras.approvalCard) return
            applyPlainTextToMessageIndex(idx, asString(saved.content), {
              ...extras, approvalCard: { ...extras.approvalCard, status: 'pending' }, workflowAction: action,
            })
            flushMessagesCache()
            return
          } catch {
            // 下轮再试，历史快照未就绪时保留当前等待文案
          }
        }
      })()
    }
    stopTurnObservation()
    flushMessagesCache()
  }

  function showObservedStatus(observation: NonNullable<typeof observedTurn>, status: ActiveChatTurn['status'], stage?: string) {
    const hint = activeChatTurnMessage({ ...observation.turn, status, message: '' })
    observation.message.toolProgressLabel = status === 'waiting_auth' || status === 'waiting_input' ? hint : stage || hint
    if (observation.message.workflowAction !== status) {
      observation.feedbackStatus = hint
      renderObservedFeedback(observation)
    }
    observation.message.workflowAction = status
    observingRun.value = status === 'queued' || status === 'running'
    const waiting = ['waiting_approval', 'waiting_auth', 'waiting_input', 'paused'].includes(status)
    chatSessionActivity.forSession(observation.sessionId).setStatus(waiting ? 'waiting' : observingRun.value ? 'processing' : 'review')
  }

  function markTerminal(observation: NonNullable<typeof observedTurn>) {
    observation.terminalDue = true
    observingRun.value = false
    window.clearTimeout(observation.idleTimer)
    observation.retryAt = 0
    observation.failures = 0
  }

  async function reconcileObservedTurn(idleCheck = false) {
    const observation = observedTurn
    if (!observation) return
    if (!observation.isCurrent() || !messages.value.includes(observation.message)) return stopTurnObservation()
    if (observation.checkingReceipt || (agentTaskRuntime.taskSyncState.value.checking && !observation.terminalDue && !idleCheck)) return
    const task = agentTaskRuntime.taskSyncState.value.stale ? undefined : taskList.value.find(item => activeRunIdOfTask(item) === observation.turn.runId)
    const fields = asRecord(task?.payload)
    const taskId = asString(fields.taskId).trim()
    if (taskId) observation.message.recoveryTaskId = taskId
    const runStatus = asString(fields.rawRunStatus)
    if (!observation.terminalDue && AGENT_TERMINAL_STATES.has(runStatus)) markTerminal(observation)
    const status = observation.terminalDue ? undefined : activeChatTurnStatus(runStatus)
    const stageRead = status === 'running' && observation.stageDue
    const interimRead = stageRead || (idleCheck && !observation.terminalDue) || (!task && !observation.terminalDue
      && ['queued', 'running'].includes(observation.message.workflowAction || ''))
    if (status && !idleCheck) {
      // List reads can finish after the original run has already started.
      if (status === 'queued' && observation.runStarted && observation.message.workflowAction === 'running') return
      showObservedStatus(observation, status, task?.stage)
      if (status !== 'blocked' && !stageRead) return
    }
    if (!stageRead && Date.now() < observation.retryAt) return
    if (stageRead) observation.stageDue = false
    observation.checkingReceipt = true
    let receiptUnavailable = false
    const read = new AbortController()
    const cancelRead = () => read.abort()
    observation.controller.signal.addEventListener('abort', cancelRead, { once: true })
    try {
      const data = asRecord(await readWithDeadline(
        signal => chatApi.getConversation(observation.sessionId, { turn_id: observation.turn.turnId }, signal),
        8_000, '原任务回执读取超时', read,
      ))
      if (observedTurn !== observation || !observation.isCurrent()) return
      observation.interimErrors = 0
      const binding = asRecord(data.turn_receipt || data.active_turn)
      if (interimRead && data.durable !== true && data.revision === undefined
        && !binding.turn_id && !binding.run_id) return
      // During admission the turn exists before its original run binding is
      // copied into dialogue history. An empty pending binding cannot deliver.
      const pendingBinding = binding.receipt_kind === 'turn' && binding.run_id === ''
        && binding.status === 'running' && binding.turn_id === observation.turn.turnId
      if ((data.id !== undefined && data.id !== observation.sessionId)
        || (data.durable === true && data.revision === null)
        || (observation.revision !== undefined && data.revision !== observation.revision)
        || (binding.turn_id !== undefined && binding.turn_id !== observation.turn.turnId)
        || (!pendingBinding && binding.run_id !== undefined && binding.run_id !== observation.turn.runId)) {
        finishObservedTurn(observation, 'unknown', '原会话或任务回执已改变，请重新核对原对话。')
        return
      }
      if (typeof data.revision === 'number') observation.revision = data.revision
      const row = asArray(data.messages).map(asRecord).find(message => typeof binding.message_id === 'number'
        && message.id === binding.message_id && message.role === 'assistant')
      const receipt = droppedRoundFromHistory(
        row ? { ...data, turn_receipt: { ...binding, message: row.content } } : data,
        observation.turn.turnId, { runId: observation.turn.runId, sessionId: observation.sessionId },
      )
      const terminalStatuses = ['completed', 'failed', 'blocked', 'cancelled', 'rejected', 'interrupted', 'unknown']
      const bindingStatus = asString(binding.status)
      const savedStatus = terminalStatuses.includes(bindingStatus) ? bindingStatus : asString(receipt.status)
      const bindingBound = binding.turn_id !== undefined || binding.run_id !== undefined
      // Durable history may already hold the verified final reply while the
      // turn_receipt projection is missing. droppedRoundFromHistory only returns
      // savedMessage after matching this exact turn/run identity in metadata.
      const unboundHistoryReceipt = !bindingBound && data.turn_receipt == null && data.active_turn == null
      if (receipt.receiptConflict && data.success === true && data.durable === true
        && binding.turn_id === observation.turn.turnId && binding.run_id === observation.turn.runId) {
        finishObservedTurn(observation, 'unknown', '原对话的回执不一致，请核对原任务，勿重复提交。')
        return
      }
      if (data.success === true && data.durable === true) {
        const approvalRow = asArray(data.messages).map(asRecord).reverse().find(message => {
          if (message.role !== 'assistant' && message.role !== 'ai') return false
          if (typeof message.id !== 'number' || !asString(message.content).trim()) return false
          const extras = chatMessageExtrasFromServerRow(message)
          if (extras.turnId !== observation.turn.turnId || !extras.approvalCard) return false
          return !['confirmed', 'cancelled'].includes(asString(extras.approvalCard.status))
        })
        if (approvalRow) {
          // 任务进入等待确认时立即用已落库的助手消息结束本轮观测，
          // 让审批卡片直接出现在当前对话里，不需要刷新或切换会话。
          finishObservedTurn(observation, 'waiting_approval', asString(approvalRow.content), undefined, approvalRow)
          return
        }
      }
      if (receipt.activeTurn) {
        if (interimRead && !observation.terminalDue && data.success === true && data.durable === true
          && data.id === observation.sessionId && typeof data.revision === 'number'
          && ['waiting_approval', 'waiting_auth', 'waiting_input', 'paused'].includes(receipt.activeTurn.status)) {
          showObservedStatus(observation, receipt.activeTurn.status)
          return
        }
        const summary = asString(binding.stage_summary).trim()
        if (interimRead && receipt.activeTurn.status === 'running' && data.durable === true
          && data.id === observation.sessionId && typeof data.revision === 'number'
          && binding.turn_id === observation.turn.turnId && binding.run_id === observation.turn.runId) {
          if (!observation.terminalDue && observation.message.workflowAction === 'queued') {
            observation.runStarted = true
            showObservedStatus(observation, 'running')
          }
          const index = messages.value.indexOf(observation.message)
          if (summary && !observation.terminalDue && index >= 0 && observation.message.workflowAction === 'running') {
            observation.turn.message = summary
            applyPlainTextToMessageIndex(index, summary)
            observation.message.workflowAction = 'running'
          }
          return
        }
        if (receipt.activeTurn.status === 'blocked') observeActiveTurn(receipt.activeTurn, { revision: observation.revision, resume: false })
      } else if (data.success === true && data.durable === true && receipt.savedMessage
        && terminalStatuses.includes(savedStatus)
        && (bindingBound
          ? binding.turn_id === observation.turn.turnId && binding.run_id === observation.turn.runId
          : unboundHistoryReceipt)
        && !['queued', 'running'].includes(asString(chatMessageExtrasFromServerRow(receipt.savedMessage).workflowAction))
        && asString(receipt.savedMessage.content).trim()) {
        const action = ['cancelled', 'rejected'].includes(savedStatus) ? savedStatus : receipt.workflowAction
        finishObservedTurn(observation, action, asString(receipt.savedMessage.content), undefined, receipt.savedMessage)
        return
      } else if (data.success === true && data.durable === true && data.id === observation.sessionId
        && typeof data.revision === 'number' && binding.receipt_kind === 'run' && binding.durable === true
        && binding.turn_id === observation.turn.turnId && binding.run_id === observation.turn.runId
        && requiresTurnReconciliation(binding) && asString(binding.message).trim()) {
        finishObservedTurn(observation, 'unknown', asString(binding.message))
        return
      }
    } catch (error) {
      receiptUnavailable = true
      const status = Number(asRecord(error).status)
      if ([401, 403, 404, 410].includes(status)) {
        finishObservedTurn(observation, [401, 403].includes(status) ? 'waiting_auth' : 'unknown',
          [401, 403].includes(status) ? '当前授权无法读取原任务回执，请核对授权。' : '原对话已不可用，已停止读取交付回执。')
        return
      }
      // A successful pending read is still progress. Only consecutive transport
      // failures count, and a new terminal event always gets its own read.
      if (interimRead && !observation.terminalDue && ++observation.interimErrors >= 3) {
        finishObservedTurn(observation, 'unknown', '暂时无法读取原任务回执，请在原对话中核对结果，勿重复提交。')
      }
    } finally {
      observation.controller.signal.removeEventListener('abort', cancelRead)
      observation.checkingReceipt = false
      if (interimRead && observation.terminalDue && observedTurn === observation) void reconcileObservedTurn()
    }
    if (observedTurn !== observation || !observation.isCurrent()) return
    // If neither feed is available, task refreshes must respect the same
    // backoff as terminal reads. A fresh task or live stage remains authoritative.
    if (interimRead && (!receiptUnavailable || task || observation.terminalDue)) return
    // When both sources are unavailable, retry once quickly, then poll at
    // the idle ceiling. The task list may never emit another change.
    const offline = !task && receiptUnavailable && !observation.terminalDue
    const failures = observation.failures++
    // One immediate read and six retries (2, 4, 8, 16, 30, 30 seconds).
    // Never apply this limit to a worker that is still running or awaiting input.
    if (observation.terminalDue && failures >= 6) {
      finishObservedTurn(observation, 'unknown', '原任务已结束，仍未取得交付回执。请核对原任务，勿重复提交。')
      return
    }
    const delay = offline && failures > 0 ? 30_000 : Math.min(2000 * 2 ** Math.min(failures, 4), 30_000)
    observation.retryAt = Date.now() + delay
    if (observation.terminalDue || !task) {
      // The run feed can close at terminal before history is written. Do not
      // depend on another task snapshot or reopen the finished worker stream.
      window.clearTimeout(observation.receiptTimer)
      observation.receiptTimer = window.setTimeout(() => {
        observation.receiptTimer = undefined
        if (observedTurn === observation) void reconcileObservedTurn()
      }, delay)
    }
    if (observation.terminalDue && failures < 3 && !receiptUnavailable
      && ['queued', 'running'].includes(observation.message.workflowAction || '')) {
      observation.feedbackStatus = '正在同步原任务的交付回执…'
      renderObservedFeedback(observation)
      chatSessionActivity.forSession(observation.sessionId).setStatus('processing')
      return
    }
    observation.feedbackStatus = '原任务交付回执正在同步。业务结果请在原任务中核对，无需重复提交。'
    observation.message.workflowAction = 'unknown'
    renderObservedFeedback(observation)
    delete observation.message.toolProgressLabel
    chatSessionActivity.forSession(observation.sessionId).setStatus('review')
  }
  watch([taskList, () => agentTaskRuntime.taskSyncState.value.checking], () => reconcileObservedTurn(), { flush: 'post' })
  watch([sessionId, chatIdentity], stopTurnObservation, { flush: 'sync' })
  onDeactivated(() => { localViewRevision.value++; stopTurnObservation() })
  onBeforeUnmount(stopTurnObservation)
  let cardRevision = 0
  watch(currentTask, () => { cardRevision++ }, { flush: 'sync' })
  function captureCard(task: ShipmentTask | null) {
    const revision = cardRevision
    const { isCurrent } = captureLocalScope()
    return () => revision === cardRevision && task === currentTask.value && isCurrent()
  }
  const canonicalTaskBridge = useCanonicalChatTaskBridge({
    // A dismissed preview may still need to cancel its pending creation.
    // Only approval requires the original card to have stayed visible.
    captureCurrent: task => task ? captureCard(task) : captureLocalScope().isCurrent,
    sessionId,
    createTaskId,
    refreshTasks: agentTaskRuntime.refreshTasks,
  })
  const onboardingFirstOrderRun = useOnboardingFirstOrderRun({
    saveMessage,
    addAndSaveMessage,
    refreshTasks: agentTaskRuntime.refreshTasks,
  })
  const {
    lastShipmentExecution,
    handleModifyCommand: handleShipmentModify,
    hydrateTaskOrderNumber,
    enrichShipmentPreviewProducts,
    getTaskTableColumns,
    getTaskTableItems,
    getTaskOrderNumber,
  } = useShipmentTask({ addAndSaveMessage }, currentTask, () => captureLocalScope().isCurrent)

  const { isPrinting, executePrintTask, buildPrintSummaryMessage } = usePrintService()

  // ── 拆分模块装配（保持与拆分前相同的创建依赖与调用时序） ──

  // 副窗推送 / AutoAction
  const autoActions = useChatOrchestrationAutoActions({ latestAssistantPush, tutorialStore })
  const {
    pushCopied,
    emitAssistantPush,
    maybeCloseAssistantFloatForShipmentTask,
    handleAutoAction,
    copyAssistantPushContent,
    openAssistantFloatFromTaskPanel,
  } = autoActions

  // 任务确认 / 执行
  const taskExecution = useChatOrchestrationTaskExecution({
    captureCurrent: () => captureCard(currentTask.value),
    currentTask,
    isExecuting,
    orderNumberFetching,
    canonicalTaskBridge,
    hydrateTaskOrderNumber,
    enrichShipmentPreviewProducts,
    lastShipmentExecution,
    addAndSaveMessage,
    createTaskId,
    upsertTask,
    taskList,
    getLastAiMessageRef,
    persistTaskPanelStateForSession,
    handleAutoAction,
  })
  const {
    showTaskConfirm,
    setCustomOrderNumber,
    refetchTaskOrderNumber,
    confirmTask,
    cancelTask,
  } = taskExecution

  const workflowPanel = useChatWorkflowPanel({
    taskList,
    activeTaskId,
    expandedTaskIds,
    taskFilter,
    currentTask,
    upsertTask,
    sortTaskList,
    createTaskId,
    persistTaskPanelStateForSession,
    showTaskConfirm,
    emitAssistantPush,
    maybeCloseAssistantFloatForShipmentTask,
  })
  const { readWorkflowEmployeeEnabledMap, upsertWorkflowEmployeeTask } = workflowPanel

  // 打印链路
  const printFlow = useChatOrchestrationPrintFlow({
    modsStore,
    captureLocalScope,
    saveMessage,
    addAndSaveMessage,
    taskList,
    createTaskId,
    upsertTask,
    getLastAiMessageRef,
    emitAssistantPush,
    readWorkflowEmployeeEnabledMap,
    upsertWorkflowEmployeeTask,
    lastShipmentExecution,
    executePrintTask,
    buildPrintSummaryMessage,
  })
  const {
    handleStartPrintCommand,
    handleShipmentDownloadClick,
    startPrintFromTaskCard,
  } = printFlow

  const { attachmentUploading, onAttachmentFileChange } = useChatAttachmentPicker(
    excelCtx, () => captureLocalScope().isCurrent,
  )

  // 远程对话轮次（快路径 / SSE 流式 / JSON 与批量）
  const remoteRound = useChatOrchestrationRemoteRound({
    sessionId,
    messages,
    addMessage,
    saveMessage,
    queueVoice,
    pushStreamingAiShell,
    applyPlainTextToMessageIndex,
    retainConversationMessages,
    flushMessagesCache,
    ttsEnabled,
    chatSessionActivity,
    chatRequest,
    resolveExcelAnalysisContextForRequest,
    multimodalPendingCount,
    stateSteps,
    currentTask,
    syncTaskFromChatResponse,
    attachThinkingStepsToLastAiMessage,
    attachTodoStepsToLastAiMessage,
    attachWorkflowTraceToLastAiMessage,
    attachApprovalCardToLastAiMessage,
    attachBusinessResultToLastAiMessage,
    attachAgentRunTraceToLastAiMessage,
    attachContextSummaryToLastAiMessage,
    syncAgentRunFromPayload,
    observeActiveTurn,
    showTaskConfirm,
    maybeCloseAssistantFloatForShipmentTask,
    emitAssistantPush,
    handleAutoAction,
  })
  const { executeRemoteChatRound } = remoteRound

  const taskTableColumns = computed(() => (currentTask.value ? getTaskTableColumns(currentTask.value) : []))
  const taskTableItems = computed(() => (currentTask.value ? getTaskTableItems(currentTask.value) : []))
  const taskOrderNumber = computed(() => getTaskOrderNumber(currentTask.value))

  // 自动审批沿用已登记的工作流入口。full 档额外自动续跑待确认的运行步骤。
  const { state: approvalModeState, invalidateFullConfirmation } = useApprovalMode()
  watch([sessionId, chatIdentity], invalidateFullConfirmation, { flush: 'sync' })
  onDeactivated(invalidateFullConfirmation)
  onBeforeUnmount(invalidateFullConfirmation)
  const autoApprovalActive = computed(
    () =>
      approvalModeState.enabled &&
      (approvalModeState.mode === 'auto' || approvalModeState.mode === 'full'),
  )
  const automaticMode = computed(() => autoApprovalActive.value ? approvalModeState.mode : 'manual')
  // An event identifies a single proposal, including later proposals for the same step.
  const attemptedCards = new Set<string>()
  type ApprovalAttempt = { started?: boolean; confirmed?: boolean }
  const stepAttempts = new Map<string, Map<string, ApprovalAttempt>>()
  const approvalReadback = ref(0)
  const approvalRevision = ref(0)
  watch([automaticMode, sessionId, chatIdentity], () => {
    approvalRevision.value++
    attemptedCards.clear()
    stepAttempts.clear()
  }, { flush: 'sync' })

  function attemptFor(runId: string, stepId: string, eventId?: string): ApprovalAttempt {
    const key = JSON.stringify([runId, stepId])
    const events = stepAttempts.get(key) || new Map<string, ApprovalAttempt>()
    stepAttempts.set(key, events)
    // A child card can arrive before or after the event for that very same step.
    if (!eventId && events.size) return [...events.values()].at(-1)!
    const attempt = events.get(eventId || '') || events.get('') || {}
    if (eventId) events.delete('')
    events.set(eventId || '', attempt)
    return attempt
  }

  watch([messages, isLoading, automaticMode, approvalReadback], ([list, loading, mode]) => {
    if (loading || isRecalling.value || mode === 'manual') return
    const revision = approvalRevision.value
    const active = () => revision === approvalRevision.value && !isRecalling.value
    const cardRuns = new Set<string>()
    const cardSteps = new Set<string>()
    for (const msg of list) {
      const card = msg.approvalCard
      if (msg.role !== 'ai' || card?.status !== 'pending') continue
      const runId = card.run_id || card.agent_run_id || ''
      const node = card.approval_nodes?.[0]
      const pending = msg.agentRunTrace?.run_id === runId ? pendingTraceApproval(msg.agentRunTrace) : undefined
      const stepId = node?.step_id || pending?.stepId
      if (!runId && !card.plan_id) continue
      if (runId && stepId) cardSteps.add(JSON.stringify([runId, stepId]))
      else if (runId) cardRuns.add(runId)
      if (card.submitting || card.error || card.approval_path || card.approval_request_ids?.length) continue
      if (mode === 'auto' && (msg.runtimeContinuation?.runId || (runId && card.approval_target !== 'plan') || card.approval_required || card.confirm_mode === 'approval')) continue
      if (mode === 'full' && runId && !stepId && !node?.node_id && card.kind !== 'workflow_confirmation_required') continue
      if (msg.runtimeContinuation?.runId && (!runId || msg.runtimeContinuation.runId === runId)) continue
      const id = approvalCardId(card)
      if (!id || (!stepId && attemptedCards.has(id))) continue
      const attempt = stepId ? attemptFor(runId, stepId, pending?.stepId === stepId ? pending.eventId : undefined) : undefined
      if (attempt?.started) {
        if (attempt.confirmed) card.status = 'confirmed'
        continue
      }
      if (attempt) attempt.started = true
      else attemptedCards.add(id)
      void controlWorkflowFromCard(id, 'confirm', active)
      return
    }
    if (mode !== 'full') return
    for (const msg of list) {
      const trace = msg.agentRunTrace
      const pending = pendingTraceApproval(trace)
      if (msg.role !== 'ai' || !trace || !pending || cardRuns.has(trace.run_id)
        || cardSteps.has(JSON.stringify([trace.run_id, pending.stepId])) || msg.runtimeContinuation?.runId === trace.run_id) continue
      const attempt = attemptFor(trace.run_id, pending.stepId, pending.eventId)
      if (attempt.started) {
        if (attempt.confirmed) delete trace.pending_approval
        continue
      }
      attempt.started = true
      const scope = captureLocalScope()
      const isCurrent = () => active() && scope.isCurrent() && messages.value.includes(msg)
        && msg.agentRunTrace?.run_id === trace.run_id
        && pendingTraceApproval(msg.agentRunTrace)?.eventId === pending.eventId
      void approveRunWithFreshGrant(trace.run_id, {
        expectedStepId: pending.stepId, expectedEventId: pending.eventId, isCurrent, runtimeContext: { source: 'chat_approval_full_auto' },
      }).then(async receipt => {
        if (!isCurrent() || !receipt) return
        if (!receipt.success || receipt.data?.run_id !== trace.run_id) throw new Error(receipt.message || '未收到原任务的审批回执')
        attempt.confirmed = true
        approvalReadback.value++
        applyApprovalReceipt(receipt.data, pending.stepId, pending.eventId)
        await syncAgentRunFromPayload({ run_id: trace.run_id }, '确认', () => active() && scope.isCurrent())
      }).catch(error => {
        if (isCurrent()) showAppToast(error instanceof Error ? error.message : '未收到原任务的审批回执', 'error')
      })
    }
  }, { deep: true })

  function applyApprovalReceipt(run: AgentRun, stepId?: string, eventId?: string) {
    const events = run.events
    const updated = events?.length && events.every(event => event.run_id === run.run_id && event.event_id)
      ? buildAgentRunTraceFromEvents(events, run.run_id) : undefined
    const waiting = run.status === 'waiting_user' || run.status === 'waiting_approval'
    let projected = false
    for (const msg of messages.value) {
      const trace = msg.agentRunTrace
      if (trace?.run_id !== run.run_id || !trace) continue
      const pending = pendingTraceApproval(trace)
      if (!pending || pending.stepId !== stepId || (eventId && pending.eventId !== eventId)) continue
      projected = true
      const next = updated || trace
      if (['queued', 'planning', 'running', 'retrying'].includes(run.status)) {
        msg.agentRunTrace = { ...next, status: 'running', terminal: false, pending_approval: undefined }
      } else if (waiting && !updated) {
        msg.agentRunTrace = { ...next, pending_approval: undefined }
      } else {
        msg.agentRunTrace = withAgentRunReceipt(next, run.status)
      }
    }
    // A child can already need a second approval while its parent owns the visible trace.
    if (!projected && waiting && pendingTraceApproval(updated)) return updated
  }

  /**
   * Cancel the in-flight round.
   * A newer send supersedes quietly: the previous stream is aborted and an empty
   * thinking shell is removed, without the manual-stop banner.
   */
  async function cancelOriginalTurn(scope: ChatLocalScope, turnId: string, bound?: ActiveChatTurn) {
    let message = '尚未确认后台停止，请在任务详情查看原任务。'
    try {
      // A stop before the first SSE event can only target this exact conversation turn.
      let turn = bound
      if (!turn) {
        const data = asRecord(await chatApi.getConversation(scope.sessionId, { turn_id: turnId }))
        if (data.id === scope.sessionId) turn = readActiveChatTurn({ active_turn: data.turn_receipt || data.active_turn })
      }
      if (!scope.isCurrent()) return
      if (turn?.turnId === turnId && ['queued', 'running'].includes(turn.status)) {
        const receipt = await agentRunsApi.cancelRun(turn.runId)
        if (receipt.success && receipt.data?.run_id === turn.runId) {
          message = receipt.data.status === 'cancelled' ? '后台已取消本轮任务，已执行的操作不会撤销。'
            : receipt.data.status === 'completed' ? '任务在取消前已完成，请查看原任务结果。'
              : '停止请求已送达，后台尚未确认取消，请查看任务详情。'
        }
      }
    } catch { /* Never resubmit a control whose receipt was lost. */ }
    if (!scope.isCurrent()) return
    addMessage(message, 'ai', bound?.taskId ? { recoveryTaskId: bound.taskId } : {})
    void agentTaskRuntime.refreshTasks().catch(() => undefined)
  }

  function stopReply(options?: { supersede?: boolean }) {
    const bound = observingRun.value && observedTurn?.isCurrent() ? observedTurn.turn : undefined
    const turnId = options?.supersede ? undefined : chatSessionActivity.pendingTurnId.value || bound?.turnId
    stopTurnObservation()
    localViewRevision.value++
    const stopped = chatSessionActivity.cancelSession(sessionId.value, { showStopNotice: !turnId && !options?.supersede })
    if (turnId) void cancelOriginalTurn(captureLocalScope(), turnId, bound?.turnId === turnId ? bound : undefined)
    chatRequest.cancelPendingChatBatch(sessionId.value)
    chatRequest.stopLoadingProgress()
    clearVoiceQueue()
    if (!stopped) return
    const kept = messages.value.filter((msg) => {
      if (!msg.streamingShell) return true
      const plain = plainTextFromChatHtml(msg.content).trim()
      delete msg.streamingShell
      delete msg.waitingHint
      return plain.length > 0
    })
    if (kept.length !== messages.value.length) messages.value = kept
  }

  async function sendMessage(
    message: string,
    turn?: { retryOf?: string; idempotencyKey?: string; destructiveConfirmed?: boolean },
    onStarted?: (turn: ChatTurnOrigin) => void,
  ) {
    if (isRecalling.value || (turn?.retryOf !== undefined && (!turn.retryOf.trim() || isLoading.value))) return
    const taskSessionId = String(sessionId.value || '').trim() || 'default'
    if (isLoading.value) stopReply({ supersede: true })
    const turnId = createBusinessHarnessId('turn')
    const generation = chatSessionActivity.beginRound(taskSessionId, turnId)
    generation.setLoading(true)
    addMessage(message, 'user', { turnId })
    refreshLocalHistorySessions?.()
    const origin = retainConversationMessages?.(taskSessionId)
    const originalMessages = origin?.messages ?? messages
    const localScope = captureLocalScope()
    // 本轮若因视图/身份已过期而没有真正发出请求，要撤回刚插入的用户消息，
    // 否则会留下一条永远没有回复、并在每次同步时被追加到末尾的“幽灵提问”。
    const rollbackUnsentUser = () => {
      if (!localScope.isOwnerCurrent()) return
      const index = originalMessages.value.findIndex(item => item.role === 'user' && item.turnId === turnId)
      if (index < 0) return
      originalMessages.value.splice(index, 1)
      origin?.persist()
      refreshLocalHistorySessions?.()
    }
    let observingQueue = false
    const requestScope = {
      onQueueObserved: () => { observingQueue = true },
      onDispatchAttempt: () => { if (localScope.isOwnerCurrent()) origin?.markDispatchAttempt?.(turnId) },
      identity: resolveChatIdentity(String(modsStore.activeModId || '')),
      signal: generation.signal,
      isCurrent: generation.isCurrent,
      sessionId: taskSessionId,
      messages: [...messages.value],
      turnId,
      taskId: createBusinessHarnessId('task'),
    }
    const allowLocalCommands = !turn?.retryOf && !pendingRuntimeRunId(requestScope.messages, taskSessionId)
    let queued = false
    try {
      onStarted?.({ turnId, sessionId: taskSessionId, isCurrent: localScope.isCurrent })
      if (allowLocalCommands && await onboardingFirstOrderRun.tryStart(message, localScope)) {
        await refreshHistorySessions()
        return
      }
      const isCurrent = localScope.isCurrent
      if (!isCurrent()) { rollbackUnsentUser(); return }
      const previewModified = allowLocalCommands && await handleShipmentModify(message, localScope.isCurrent)
      if (!isCurrent()) { rollbackUnsentUser(); return }
      if (previewModified) {
        await saveMessage('user', message, taskSessionId)
        await refreshHistorySessions()
        return
      }

      const printHandled = allowLocalCommands && await handleStartPrintCommand(message, localScope)
      if (!isCurrent()) { rollbackUnsentUser(); return }
      if (printHandled) {
        await saveMessage('user', message, taskSessionId)
        await refreshHistorySessions()
        return
      }

      // Voice and model retries must keep their own turn and never enter the batch endpoint.
      const debounceMs = onStarted || turn?.retryOf ? 0 : getChatBatchDebounceMs()
      if (debounceMs <= 0 || multimodalPendingCount.value > 0 || resolveExcelAnalysisContextForRequest()) {
        try {
          await executeRemoteChatRound([message], turn, requestScope)
        } finally {
          await refreshHistorySessions()
        }
        return
      }
      queued = true
      enqueueChatBatchMessage(message, debounceMs, (msgs) => {
        void executeRemoteChatRound(msgs, turn, requestScope).finally(async () => {
          if (!observingQueue && localScope.isCurrent()) await syncFromServer()
          await refreshHistorySessions()
        })
      }, taskSessionId)
    } finally {
      origin?.release()
      if (!queued) {
        generation.setLoading(false)
        // The bound observer reads the exact turn. A generic history page can
        // still contain an older queue acknowledgement and erase live progress.
        if (!observingQueue && localScope.isCurrent()) await syncFromServer()
      }
    }
  }

  /**
   * 自动审批档：计划确认后若后端生成了审批请求，用同一账号身份提交审批并留痕，
   * 避免「自动」只自动点了确认卡、又把人拦在审批工作台。
   */
  async function approveChatRequestIfAutomatic(payload: Record<string, unknown>, isCurrent: () => boolean) {
    if (!autoApprovalActive.value) return
    const envelope = asRecord(payload.data)
    if (asString(envelope.action).trim() !== 'approval_pending') return
    const targetNos = new Set(
      asArray(asRecord(envelope.data).approval_request_ids).map((value) => asString(value)).filter(Boolean),
    )
    if (!targetNos.size) return
    const userId = Number(getRuntimeTenantStorageScopeInput()?.localUserId)
    if (!Number.isSafeInteger(userId) || userId <= 0) return
    if (!isCurrent()) return
    const unconfirmed = '自动审批结果未确认，请到审批工作台核对原申请，勿重复提交。'
    await readWithDeadline(async signal => {
      const active = () => !signal.aborted && isCurrent() && autoApprovalActive.value
      const listed = await approvalApi.getMyRequests(userId, 1, 500, undefined, signal)
      if (!active()) return
      if (listed?.success !== true || !Array.isArray(listed.data?.requests)) throw new Error(unconfirmed)
      for (const request of listed.data.requests) {
        const requestNo = String(request.request_no || '')
        if (!targetNos.has(requestNo) || request.status !== 'pending') continue
        if (Number(request.applicant_id) !== userId || request.business_type !== 'workflow_tool') continue
        const id = Number(request.id)
        if (!Number.isSafeInteger(id) || id <= 0) throw new Error(unconfirmed)
        if (!active()) return
        targetNos.delete(requestNo)
        const receipt = asRecord(await approvalApi.approve(id, userId, '自动审批模式：确认本轮 AI 工作流写入', signal))
        if (!active()) return
        const data = asRecord(receipt.data)
        if (receipt.success !== true || data.id !== id || data.request_no !== requestNo
          || (data.status !== 'approved' && data.status !== 'in_progress')) throw new Error(unconfirmed)
      }
    }, 30_000, '自动审批等待超时，请到审批工作台核对原申请，勿重复提交。')
  }

  async function controlWorkflowFromCard(cardId: string, action: 'confirm' | 'cancel', automatic?: () => boolean) {
    if (!cardId || isLoading.value || isRecalling.value) return
    const approvalMessage = messages.value.find(msg => msg.role === 'ai' && msg.approvalCard
      && approvalCardId(msg.approvalCard) === cardId)
    const card = approvalMessage?.approvalCard
    if (!card || card.status !== 'pending' || card.submitting || card.approval_path || card.approval_request_ids?.length) return
    const round = chatSessionActivity.beginRound()
    const scope = captureLocalScope()
    const isCurrent = () => scope.isCurrent() && messages.value.some(msg => msg.approvalCard === card)
    const modeRevision = approvalRevision.value
    const canSubmit = () => isCurrent() && (!automatic || automatic())
    round.setLoading(true)
    card.submitting = true
    delete card.error
    const control = action === 'confirm' ? '确认' : '取消'
    try {
      const runId = String(card.run_id || card.agent_run_id || '').trim()
      const parent = approvalMessage?.runtimeContinuation
      if (parent?.runId && parent.runId === runId) throw new Error('审批卡缺少业务子任务标识，请到原任务核对。')
      let runHandled = false
      if (runId && card.approval_target !== 'plan') {
        const trace = approvalMessage?.agentRunTrace
        const pending = trace?.run_id === runId ? pendingTraceApproval(trace) : undefined
        const node = card.approval_nodes?.[0]
        const expectedStepId = node?.step_id || pending?.stepId
        const cardStepId = node?.step_id, cardNodeId = node?.node_id
        const sameCardTarget = () => card.status === 'pending' && !card.approval_path && !card.approval_request_ids?.length
          && card.approval_target !== 'plan' && (card.run_id || card.agent_run_id) === runId
          && card.approval_nodes?.[0]?.step_id === cardStepId && card.approval_nodes?.[0]?.node_id === cardNodeId
        const stepStillCurrent = () => canSubmit() && sameCardTarget() && (!pending || (
          approvalMessage?.agentRunTrace?.run_id === runId && pendingTraceApproval(approvalMessage.agentRunTrace)?.eventId === pending.eventId))
        let attempt: ApprovalAttempt | undefined, submittedStepId = expectedStepId, submittedEventId = pending?.eventId
        // Stop only the grant lookup. Once submitted, the original command owns its receipt.
        const lookup = action === 'confirm' ? new AbortController() : undefined
        let dismissed = false
        const stopWatching = lookup && watch(stepStillCurrent, current => {
          if (current || lookup.signal.aborted) return
          dismissed = true
          lookup.abort()
        }, { flush: 'sync' })
        try {
          const receipt = action === 'confirm'
            ? await approveRunWithFreshGrant(runId, {
                controller: lookup, isCurrent: stepStillCurrent, expectedStepId, expectedNode: node,
                expectedEventId: pending?.stepId === expectedStepId ? pending?.eventId : undefined,
                onGrant: (stepId, eventId) => {
                  stopWatching?.()
                  submittedStepId = stepId
                  submittedEventId = eventId || pending?.eventId
                  attempt = attemptFor(runId, stepId, submittedEventId)
                },
                runtimeContext: { source: automatic ? 'chat_approval_full_auto' : 'chat_approval_card' },
              })
            : await agentRunsApi.cancelRun(runId)
          if (!isCurrent() || !sameCardTarget()) return
          if (!receipt) {
            if (stepStillCurrent()) throw new Error('原审批步骤已变化，请查看任务的最新进度。')
            return
          }
          if (!receipt.success || receipt.data?.run_id !== runId) throw new Error(receipt.message || '未收到原任务的操作回执，请核对后重试')
          if (action === 'cancel' && receipt.data.status !== 'cancelled') throw new Error('取消请求已提交，任务尚未确认取消。请在原任务中核对状态。')
          if (attempt) Object.assign(attempt, { started: true, confirmed: true })
          const nextTrace = applyApprovalReceipt(receipt.data, submittedStepId, submittedEventId)
          const continuation = parent?.sessionId === scope.sessionId ? { runtimeContinuation: { ...parent } } : undefined
          card.status = action === 'confirm' ? 'confirmed' : 'cancelled'
          if (action === 'cancel') {
            await addAndSaveMessage('已收到取消回执，任务已取消。', 'ai',
              nextTrace ? { ...continuation, agentRunTrace: nextTrace } : continuation, scope.sessionId)
          }
          if (isCurrent()) await syncAgentRunFromPayload({ run_id: runId }, control, isCurrent).catch(() => undefined)
          if (action === 'confirm' && nextTrace && isCurrent() && automaticMode.value === 'full') {
            // 多步审批链：子任务回执带回下一步待审批 trace 时直接续跑，不向用户会话写提示消息。
            let childTrace: ReturnType<typeof applyApprovalReceipt> = nextTrace
            for (let step = 0; childTrace && step < 16; step++) {
              const childPending = pendingTraceApproval(childTrace)
              if (!childPending || !isCurrent() || modeRevision !== approvalRevision.value) break
              const receipt = await approveRunWithFreshGrant(childTrace.run_id, {
                expectedStepId: childPending.stepId, expectedEventId: childPending.eventId,
                isCurrent: () => isCurrent() && modeRevision === approvalRevision.value,
                runtimeContext: { source: 'chat_approval_full_auto' },
              }).catch(() => null)
              if (!receipt || !receipt.success || !receipt.data || !isCurrent()) break
              childTrace = applyApprovalReceipt(receipt.data, childPending.stepId, childPending.eventId)
            }
          }
          if (action === 'confirm' && isCurrent()) {
            // 审批通过后子任务会继续执行；后端原地更新原回复时消息条数不变，需同时比对内容签名。
            let lastSig = ''
            void (async () => {
              for (let attempt = 0; attempt < 90; attempt++) {
                await new Promise(resolve => setTimeout(resolve, attempt ? 2000 : 1500))
                if (String(sessionId.value || '').trim() !== scope.sessionId) return
                try {
                  const snap = asRecord(await chatApi.getConversation(scope.sessionId))
                  const list = asArray(snap.messages ?? asRecord(snap.data).messages)
                  const sig = list.map(m => `${String(asRecord(m).id ?? '')}:${String(asRecord(m).content || '').length}`).join(',')
                  if (!attempt || sig !== lastSig) { lastSig = sig; await loadSessionFromHistory(scope.sessionId) }
                } catch { /* 单次轮询失败继续；会话切换时下一轮退出 */ }
              }
            })()
          }
          runHandled = true
        } catch (error) {
          if (dismissed) return
          // 计划级审批的 run 没有可续跑的等待步骤，后端不会签发 approval_grant；
          // 这类卡片按 plan_id 走原计划确认，而不是停在「没有可用的审批凭证」。
          if (!(error instanceof Error) || error.message !== APPROVAL_GRANT_MISSING_MESSAGE) throw error
          if (parent?.runId || expectedStepId || node?.node_id || card.kind === 'approval_pending' || !card.plan_id) {
            throw new Error('原任务当前没有可直接确认的步骤，请在任务详情查看审批或待办事项。')
          }
        } finally {
          stopWatching?.()
        }
      }
      if (!runHandled) {
        if (!canSubmit()) return
        const planId = String(card.plan_id || '').trim()
        if (!planId) throw new Error('确认卡缺少任务标识，请返回原任务核对后重试')
        const payload = await chatRequest.requestChatByModeWithTimeout(control, chatRequest.resolveChatTimeoutMs(control), { expectedWorkflowPlanId: planId }, {
          sessionId: scope.sessionId, messages: [...messages.value], signal: round.signal, isCurrent,
        })
        if (!isCurrent()) return
        const envelope = asRecord(payload.data), inner = asRecord(envelope.data)
        const allowed = action === 'confirm' ? ['workflow_done', 'approval_pending'] : ['workflow_cancelled']
        if (!payload.success || inner.plan_id !== planId || !allowed.includes(String(envelope.action || ''))) {
          throw new Error(String(payload.response || payload.message || '未收到原计划的操作回执，请核对后重试'))
        }
        card.status = action === 'confirm' ? 'confirmed' : 'cancelled'
        const nextCard = parseApprovalCardFromPayload(payload)
        await addAndSaveMessage(payload.response || `原计划已${action === 'confirm' ? '确认' : '取消'}。`, 'ai', nextCard ? { approvalCard: nextCard } : undefined, scope.sessionId)
        if (!isCurrent()) return
        syncTaskFromChatResponse(payload, control)
        remoteRound.consumeStateUpdates(payload)
        attachThinkingStepsToLastAiMessage(payload)
        attachTodoStepsToLastAiMessage(payload)
        attachWorkflowTraceToLastAiMessage(payload)
        if (payload.task) showTaskConfirm(payload.task)
        if (payload.autoAction) handleAutoAction(payload.autoAction, control)
        await syncAgentRunFromPayload(payload, control, isCurrent).catch(() => undefined)
        if (action === 'confirm') await approveChatRequestIfAutomatic(payload, () => modeRevision === approvalRevision.value && isCurrent())
      }
      if (isCurrent()) void agentTaskRuntime.refreshTasks().catch(() => undefined)
    } catch (error) {
      if (isCurrent()) card.error = error instanceof Error ? error.message : '操作未确认，请核对原任务后重试'
    } finally {
      card.submitting = false
      round.setLoading(false)
    }
  }

  const confirmWorkflowFromCard = (cardId: string) => controlWorkflowFromCard(cardId, 'confirm')
  const cancelWorkflowFromCard = (cardId: string) => controlWorkflowFromCard(cardId, 'cancel')

  /** 撤回一条用户消息及其之后的回复，供「撤回编辑」使用。 */
  async function recallUserMessage(index: number): Promise<{ ok: boolean; text: string; message?: string }> {
    const scope = captureLocalScope()
    const message = messages.value[index]
    if (!message || message.role !== 'user') return { ok: false, text: '', message: '只能撤回自己发送的消息。' }
    if (isLoading.value || isExecuting.value || isRecalling.value) {
      return { ok: false, text: '', message: '当前对话正在处理，请稍后再撤回。' }
    }
    const text = plainTextFromChatHtml(message.content).trim()
    const messageId = durableRecallMessageId(message)
    const suffix = messages.value.slice(index)
    if (suffix.some(row => !durableRecallMessageId(row) && (
      row.turnId || row.persistence?.status === 'saved' || row.persistence?.request ||
      row.businessResult || row.execution || row.agentRunTrace || row.approvalCard || row.workflowAction || row.nodeResults?.length
    )) || (!messageId && suffix.some(durableRecallMessageId))) {
      return { ok: false, text, message: '这段对话含未同步的服务端记录，请先同步会话或核对原任务。' }
    }
    if (!messageId) {
      messages.value = messages.value.slice(0, index)
      return { ok: true, text }
    }
    const key = recallKey.value
    const identity = chatIdentity()
    const isCurrent = () => chatIdentity() === identity && scope.isCurrent()
    const origin = retainConversationMessages?.(scope.sessionId)
    const productScope = productsStore.captureProductsScope()
    recalling.add(key)
    try {
      const result = await chatApi.recallMessage(scope.sessionId, messageId)
      if (!result?.success) return isCurrent()
        ? { ok: false, text, message: result?.message || '撤回服务端消息失败。' }
        : { ok: false, text }
      const target = origin?.messages ?? messages
      if (result.rolled_back && chatIdentity() === identity) productsStore.invalidateProducts(productScope)
      if (chatIdentity() === identity && (origin || isCurrent())) {
        const position = target.value.findIndex(row => durableRecallMessageId(row) === messageId)
        if (position >= 0) {
          target.value = target.value.slice(0, position)
          origin?.persist()
        }
      }
      if (!isCurrent()) return { ok: false, text }
      let notice = result.rolled_back ? '已撤回相关业务操作。' : ''
      try { await syncFromServer({ required: true, isCurrent }) }
      catch { notice = '撤回已完成，历史同步尚未确认，请刷新会话。' }
      return isCurrent() ? { ok: true, text, ...(notice ? { message: notice } : {}) } : { ok: false, text }
    } catch (error) {
      if (!isCurrent()) return { ok: false, text }
      const detail = error instanceof ApiError && error.status > 0
        ? error.message : '撤回结果未确认，请先核对对话和业务记录。'
      return { ok: false, text, message: detail }
    } finally {
      recalling.delete(key)
      origin?.release()
    }
  }

  /** 失败卡片：按本轮幂等键向后端核对，确认这轮到底有没有写入。 */
  async function reconcileTurnMessage(index: number): Promise<{ ok: boolean; message?: string }> {
    const message = messages.value[index]
    const turnId = String(message?.turnId || '').trim()
    if (!message || !turnId) return { ok: false, message: '缺少本轮编号，无法核对。' }
    const scope = captureLocalScope()
    try {
      const result = (await readWithDeadline(
        signal => chatApi.reconcileTurn(turnId, signal), 8_000, '写入状态核对超时',
      )) as {
        success?: boolean
        message?: string
        execution?: {
          idempotency_key?: string
          intent?: string
          effect?: string
          committed?: boolean
          records?: number
        }
      } | null
      if (!scope.isCurrent() || messages.value[index] !== message) return { ok: false }
      const execution = result?.execution
      if (result?.success !== true || !execution) {
        return { ok: false, message: String(result?.message || '核对失败，请稍后重试。') }
      }
      if (execution.idempotency_key !== turnId) {
        return { ok: false, message: '回执与当前轮次不符，请在原任务中核对。' }
      }
      const recordedOutcome = message.execution && chatExecutionOutcome(message.execution)
      const wouldLoseWrite = message.execution?.committed === true && execution.committed !== true
      const uncertain = recordedOutcome === 'partial' || recordedOutcome === 'unknown'
        || ['unknown', 'blocked'].includes(message.workflowAction || '')
      if (!consistentTurnReceipt(execution) || wouldLoseWrite || (execution.effect === 'none' && uncertain)) {
        return { ok: false, message: '本轮幂等记录不足以确认业务结果，请在原任务中核对。' }
      }
      messages.value[index] = {
        ...message,
        execution: {
          idempotencyKey: turnId,
          intent: String(execution.intent || 'chat_turn'),
          committed: execution.committed === true,
          effect: String(execution.effect || 'unknown'),
        },
      }
      return { ok: true }
    } catch {
      return { ok: false, ...(scope.isCurrent() ? { message: '核对失败，请稍后重试。' } : {}) }
    }
  }

  async function syncSessionMessages(options: { required?: boolean; isCurrent?: () => boolean } = {}): Promise<void> {
    if (isLoading.value || isExecuting.value) {
      if (options.required) throw new Error('当前会话正在处理，请稍后重试')
      return
    }
    const scope = captureLocalScope()
    await syncFromServer({ ...options, onConversation: observeConversation })
    if (!scope.isCurrent() || options.isCurrent?.() === false) return
    refreshLocalHistorySessions?.()
    applyPersistedTaskPanelStateForSession(scope.sessionId)
    // Tasks have their own stale/error recovery and are not required to read the current conversation.
    // During the startup splash this list (limit 200) occupies the only worker and
    // pushes the page the user is opening past the cold-load budget.
    const shellReady = document.getElementById('app')?.dataset.startupReady === 'true'
    if (options.required) {
      if (!document.getElementById('app') || shellReady) void agentTaskRuntime.refreshTasks().catch(() => {})
    } else await agentTaskRuntime.refreshTasks()
  }

  registerHistoryModWatch(showHistoryPanel)

  workflowPanel.registerWorkflowPanelWatchers(persistTaskPanelStateForSession, currentTask)

  onMounted(() => {
    const sid = String(sessionId.value || '').trim() || 'default'
    if (!lastExcelAnalysisContext.value) {
      const restored = readPersistedExcelAnalysisContext(sid)
      if (restored) lastExcelAnalysisContext.value = restored
    }
    workflowPanel.mountWorkflowPanel()
    agentTaskRuntime.start()
  })

  onBeforeUnmount(() => {
    localViewRevision.value++
    workflowPanel.unmountWorkflowPanel()
    agentTaskRuntime.stop()
    chatSessionActivity.cancelAll()
    chatRequest.cancelPendingChatBatch()
  })

  return {
    messages,
    messagesHaveEarlier, earlierMessagesLoading, earlierMessagesError, loadEarlierMessages,
    cacheError,
    retryMessagesCache,
    retryMessageSave,
    lastMessage: computed(() => messages.value[messages.value.length - 1] ?? null),
    currentTask,
    orderNumberFetching,
    isLoading,
    isStreamingReply,
    pendingTurnId: chatSessionActivity.pendingTurnId,
    stoppedTurnId: chatSessionActivity.stoppedTurnId,
    isExecuting,
    stateSteps,
    latestAssistantPush,
    taskList,
    filteredTaskList,
    activeTask,
    activeTaskId,
    expandedTaskIds,
    taskFilter,
    showHistory,
    historySessions: computed(() => historySessions.value.map(session => ({
      ...session, activity: statuses.value[session.session_id],
    }))),
    historyLoading,
    historyError,
    historyHasMore,
    historyLoadingMore,
    loadMoreHistorySessions,
    refreshHistorySessions,
    restoreLatestOwnedSession,
    chatMessagesRef,
    pushCopied,
    loadingProgressText,
    attachmentUploading,
    multimodalPendingCount,
    multimodalStaging,
    artifactStaging,
    unsupportedStaging,
    removeArtifactFile,
    removeMultimodalFile,
    dismissUnsupportedFile,
    excelSheetOptions,
    linkedExcelSheet,
    linkedExcelAllSheets,
    isPrinting,
    taskTableColumns,
    taskTableItems,
    taskOrderNumber,
    generateSessionId,
    scrollToBottom,
    sendMessage,
    retryModelOnly: (message: string, turnId: string) => sendMessage(message, { retryOf: turnId, idempotencyKey: turnId }),
    confirmDestructive: (message: string, idempotencyKey: string) => sendMessage(message, { destructiveConfirmed: true, idempotencyKey }),
    stopReply,
    observingRun,
    isRecalling,
    recallUserMessage,
    reconcileTurnMessage,
    confirmWorkflowFromCard,
    cancelWorkflowFromCard,
    confirmTask,
    refetchTaskOrderNumber,
    setCustomOrderNumber,
    cancelTask,
    showTaskConfirm,
    onAttachmentFileChange,
    showHistoryPanel,
    clearHistorySessions,
    renameSession,
    deleteSession,
    handleShipmentDownloadClick,
    startPrintFromTaskCard,
    copyAssistantPushContent,
    openAssistantFloatFromTaskPanel,
    syncSessionMessages,
    bindExcelSheetToChat,
    bindAllExcelSheetsToChat,
    toggleTaskExpanded,
    setTaskFilter,
    removeTask,
    ...agentTaskRuntime,
    jumpToTaskMessage,
    handleAutoAction,
    isStartPrintMessage,
    ttsEnabled,
    setTtsEnabled,
    addAndSaveMessage,
    stageExcelAnalysisContext,
  }
}
