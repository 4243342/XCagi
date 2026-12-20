import { getCurrentScope, onScopeDispose, ref, watch, type Ref } from 'vue'
import { useModsStore } from '@/stores/mods'
import chatApi from '../api/chat'
import { readWithDeadline } from '@/utils/readDeadline'
import {
  useChatHistoryPersistence,
  type LinkedExcelSheet,
  type TaskItem,
  type TaskFilter,
} from './useChatPersistence'
import type { ShipmentTask } from './useShipmentTask'
import { chatMessageExtrasFromServerRow, isInternalAgentRunRow, type ChatMessage } from './useChatMessages'
import { isServerHistoryCopy, samePersistedMessage } from './useChatMessagePersistence'
import { isLocalAssistantPlaceholder, isSettledAssistantReply } from '@/utils/chatRuntimeContinuation'
import { asRecord, asArray, asString } from '@/utils/typeGuards'
import { formatChatMessageTime } from '@/utils/chatTaskLabels'
import { readAiSessionIdFromStorage, resolveChatStorageScope, writeAiSessionIdToStorage } from '@/utils/chatStorageKeys'
import { captureAuthSession } from '@/utils/authSessionCache'
import { isDurableChatScope } from '@/utils/chatSessionRestore'
import type { ChatConversationStatus } from './useChatSessionActivity'

function requireHistoryChange(receipt: unknown, action: string) {
  const result = asRecord(receipt)
  if (result.success === true) return
  if (result.success === false) throw new Error(asString(result.message, `${action}失败`))
  throw new Error(`${action}结果未确认，请先刷新会话并核对原记录。`)
}

export interface UseChatSessionHistoryDeps {
  sessionId: Ref<string>
  taskList: Ref<TaskItem[]>
  activeTaskId: Ref<string>
  expandedTaskIds: Ref<string[]>
  taskFilter: Ref<TaskFilter>
  currentTask: Ref<ShipmentTask | null>
  lastExcelAnalysisContext: Ref<Record<string, unknown> | null>
  linkedExcelSheet: Ref<LinkedExcelSheet | null>
  linkedExcelAllSheets: Ref<boolean>
  loadMessages: (msgs: ChatMessage[], page?: Record<string, unknown>) => void
  clearMessages: () => void
  persistTaskPanelStateForSession: (targetSessionId?: string) => void
  applyPersistedTaskPanelStateForSession: (sid: string) => void
  clearPersistedTaskPanelState: (sid: string) => void
  generateSessionId: () => string
  normalizeServerContentToHtml: (raw: unknown) => string
  onIdentityChange?: () => void
  isSessionBusy?: (sessionId: string) => boolean
  captureRound?: (sessionId: string) => () => boolean
  onConversation?: (data: unknown) => void
}

export type HistorySessionItem = {
  session_id: string
  title?: string
  message_count?: number
  last_message_at?: string
  is_local_only?: boolean
  activity?: ChatConversationStatus
}

export function useChatSessionHistory(deps: UseChatSessionHistoryDeps) {
  const modsStore = useModsStore()
  const {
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
  } = deps

  const historyPersistence = useChatHistoryPersistence({
    sessionId,
    getActiveModId: () => String(modsStore.activeModId || ''),
  })
  const { mergeHistorySessions, clearLocalHistoryCache, removeLocalSessionCache, readLocalMessagesBySession } = historyPersistence

  const showHistory = ref(false)
  const historySessions = ref<HistorySessionItem[]>([])
  const historyLoading = ref(false)
  const historyError = ref('')
  const historyHasMore = ref(false)
  const historyLoadingMore = ref(false)
  let serverHistory: unknown[] = []
  let nextHistoryOffset = 0
  let requestEpoch = 0
  let selectionEpoch = 0
  let clearingHistory = false
  let disposed = false
  let pageRead: AbortController | undefined
  let sessionRead: AbortController | undefined

  function cancelHistoryReads() {
    pageRead?.abort()
    sessionRead?.abort()
  }

  if (getCurrentScope()) onScopeDispose(() => {
    disposed = true
    requestEpoch += 1
    cancelHistoryReads()
  })

  function captureRequest(selecting = false) {
    const epoch = selecting ? ++selectionEpoch : ++requestEpoch
    if (selecting) sessionRead?.abort()
    else if (pageRead) {
      // A rename or deletion can supersede a pending page. The old finally
      // block no longer owns the loading flags once the epoch changes.
      pageRead.abort()
      historyLoadingMore.value = false
    }
    const modId = String(modsStore.activeModId || '')
    const tenant = resolveChatStorageScope()
    const isOwnerCurrent = captureAuthSession()
    return {
      epoch,
      isCurrent: () => !disposed && isOwnerCurrent() && epoch === (selecting ? selectionEpoch : requestEpoch) && modId === String(modsStore.activeModId || '')
        && tenant === resolveChatStorageScope(),
    }
  }

  function finishRequest(epoch: number) {
    if (epoch === requestEpoch) { historyLoading.value = false; historyLoadingMore.value = false }
  }

  const normalizeLocalMessages = (messages: ChatMessage[]): ChatMessage[] => messages.map((msg) => {
    const row = asRecord(msg)
    const roleRaw = asString(row.role || (msg as { role?: string }).role)
    const extras = chatMessageExtrasFromServerRow({ ui_payload: row }, 'local')
    if (extras.persistence?.status === 'saving') {
      extras.persistence.status = 'failed'
      extras.persistence.error = '上次保存未确认，请仅重试保存。'
    }
    return {
      role: roleRaw === 'user' || roleRaw === 'task' ? roleRaw : 'ai',
      // 本地缓存已可展示，不要再次 HTML 转义。
      content: asString(row.content || (msg as { content?: string }).content),
      time: formatChatMessageTime(row.time ?? row.timestamp ?? row.created_at),
      ...extras,
    }
  })

  async function fetchHistoryPage(append = false) {
    if (historyLoading.value || historyLoadingMore.value || (append && !historyHasMore.value)) return
    const request = captureRequest()
    historyLoading.value = !append
    historyLoadingMore.value = append
    historyError.value = ''
    const controller = new AbortController()
    pageRead = controller
    const params = { limit: 20, offset: append ? nextHistoryOffset : 0 }
    try {
      const data = await readWithDeadline(async signal => {
        for (let attempt = 1; ; attempt++) {
          try {
            return await chatApi.getConversations(params, signal)
          } catch (error) {
            const text = error instanceof Error ? error.message : ''
            if (signal.aborted || !request.isCurrent() || attempt >= 3
              || !/500|502|504|超时|Network|Failed to fetch|network/i.test(text)) throw error
          }
        }
      }, 12_000, '历史列表读取超时，请重试', controller)
      if (!request.isCurrent()) return
      if (!data?.success) throw new Error(String(data?.message || '加载历史失败'))
      const dataRow = asRecord(data)
      const page = asArray(dataRow.sessions ?? dataRow.data ?? dataRow.conversations)
      if (append && dataRow.next_offset === undefined) throw new Error('当前服务尚不支持历史分页，请更新服务后重新加载')
      serverHistory = append ? [...serverHistory, ...page] : page
      refreshLocalHistorySessions()
      nextHistoryOffset = Number(dataRow.next_offset ?? page.length)
      historyHasMore.value = dataRow.has_more === true || (dataRow.has_more === undefined && page.length === 20)
    } catch (e) {
      if (!request.isCurrent()) return
      if (!append) historySessions.value = mergeHistorySessions([]) as HistorySessionItem[]
      historyError.value = e instanceof Error ? e.message : '加载历史失败，请稍后重试'
    } finally {
      if (pageRead === controller) pageRead = undefined
      finishRequest(request.epoch)
    }
  }

  function refreshLocalHistorySessions() { historySessions.value = mergeHistorySessions(serverHistory) as HistorySessionItem[] }
  async function refreshHistorySessions() { await fetchHistoryPage() }
  async function loadMoreHistorySessions() { await fetchHistoryPage(true) }

  async function showHistoryPanel() {
    showHistory.value = true
    await refreshHistorySessions()
  }

  async function loadSession(targetSessionId: string, canApply = () => true) {
    const sid = String(targetSessionId || '').trim()
    if (!sid || clearingHistory || !canApply()) return
    const request = captureRequest(true)

    const previousSessionId = String(sessionId.value || '').trim()
    persistTaskPanelStateForSession(previousSessionId || 'default')
    historyError.value = ''
    sessionId.value = sid
    writeAiSessionIdToStorage(sid)
    applyPersistedTaskPanelStateForSession(sid)
    if (deps.isSessionBusy?.(sid)) {
      showHistory.value = false
      return
    }
    const isRoundCurrent = deps.captureRound?.(sid)
    const canLoad = () => request.isCurrent() && sessionId.value === sid && canApply()
      && isRoundCurrent?.() !== false && !deps.isSessionBusy?.(sid)

    const controller = new AbortController()
    sessionRead = controller
    try {
      const data = await readWithDeadline(
        signal => chatApi.getConversation(sid, {}, signal), 12_000, '历史会话读取超时，请重试', controller,
      )
      if (!canLoad()) return
      const dataRow = asRecord(data)
      if (dataRow.id !== undefined && dataRow.id !== sid) throw new Error('历史会话编号不匹配，请重试')
      const serverMessages = asArray(dataRow.messages ?? asRecord(dataRow.data).messages)
        .filter(msg => !isInternalAgentRunRow(msg))
      const ownedHistory = isDurableChatScope(resolveChatStorageScope())
      const localMessages = normalizeLocalMessages(readLocalMessagesBySession(sid)).filter(message => {
        if (data.success && ownedHistory && isServerHistoryCopy(message)) return false
        if (typeof dataRow.revision !== 'number') return true
        return message.persistence?.request ? (message.persistence.request.expected_revision ?? 0) === dataRow.revision : ownedHistory
      })
      if (dataRow.durable === true && dataRow.revision === null) {
        loadMessages(ownedHistory ? localMessages : [], dataRow)
        showHistory.value = false
        deps.onConversation?.(dataRow)
        return
      }
      if (data.success && serverMessages.length > 0) {
        const merged = [...localMessages]
        const matched = new Set<number>()
        for (const message of serverMessages.map((msg: unknown): ChatMessage => {
          const row = asRecord(msg)
          const roleRaw = asString(row.role)
          return {
            role: roleRaw === 'user' || roleRaw === 'task' ? roleRaw : 'ai',
            content: normalizeServerContentToHtml(asString(row.content)),
            time: formatChatMessageTime(row.time ?? row.timestamp ?? row.created_at ?? row.createdAt ?? row.updated_at),
            ...chatMessageExtrasFromServerRow({ ...row, durable: dataRow.durable === true }),
          }
        })) {
          const index = localMessages.findIndex((local, i) => !matched.has(i)
            && (ownedHistory && local.role === 'user' && message.role === 'user' && local.turnId && local.turnId === message.turnId
              || samePersistedMessage(local, message, historyPersistence.toPlainText)
              || (isLocalAssistantPlaceholder(local) && isSettledAssistantReply(message)
                && local.turnId === message.turnId)))
          if (index < 0) merged.push(message)
          else {
            matched.add(index)
            const previous = merged[index]
            merged[index] = isSettledAssistantReply(message) && previous.role === 'ai'
              ? { ...message, ...(previous.uiKey ? { uiKey: previous.uiKey } : {}) }
              : { ...previous, ...message }
          }
        }
        loadMessages(merged, dataRow)
      } else if (localMessages.length > 0) {
        loadMessages(localMessages)
      } else if (data.success) {
        loadMessages([
          {
            role: 'ai',
            content: '该会话暂无消息记录。',
            time: new Date().toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit' }),
          },
        ])
      } else {
        throw new Error(asString((data as { message?: unknown }).message, '加载会话失败'))
      }
      showHistory.value = false
      refreshLocalHistorySessions()
      deps.onConversation?.(dataRow)
    } catch (e) {
      if (!canLoad()) return
      const localMessages = readLocalMessagesBySession(sid)
      if (localMessages.length > 0) {
        loadMessages(
          normalizeLocalMessages(localMessages)
        )
        historyError.value = ''
        showHistory.value = false
      } else {
        historyError.value = e instanceof Error ? e.message : '加载会话失败，请稍后重试'
        sessionId.value = previousSessionId
        writeAiSessionIdToStorage(previousSessionId)
        applyPersistedTaskPanelStateForSession(previousSessionId || 'default')
        console.error('加载会话失败:', e)
      }
    } finally {
      if (sessionRead === controller) sessionRead = undefined
    }
  }

  async function clearHistorySessions() {
    if (historyLoading.value || historySessions.value.some(row => deps.isSessionBusy?.(row.session_id))) return
    const confirmed = window.confirm('确认清空所有历史对话吗？此操作不可撤销。')
    if (!confirmed) return
    const request = captureRequest()
    selectionEpoch += 1
    sessionRead?.abort()
    clearingHistory = true

    historyLoading.value = true
    historyError.value = ''
    let remoteCleared = false
    try {
      const data = await chatApi.clearConversations({ user_id: 'default' })
      if (!request.isCurrent()) return
      requireHistoryChange(data, '清空历史')
      remoteCleared = true
      clearLocalHistoryCache()
      serverHistory = []
      nextHistoryOffset = 0
      historyHasMore.value = false
      historySessions.value = mergeHistorySessions([]) as HistorySessionItem[]
    } catch (e) {
      if (!request.isCurrent()) return
      if (remoteCleared) historySessions.value = mergeHistorySessions([]) as HistorySessionItem[]
      historyError.value = remoteCleared
        ? '服务端历史已清空，本机缓存清理未完成，请重试。'
        : e instanceof Error ? e.message : '清空历史失败，本机记录已保留，请稍后重试'
      console.error('清空历史失败:', e)
    } finally {
      if (request.epoch === requestEpoch) clearingHistory = false
      finishRequest(request.epoch)
    }
  }

  async function renameSession(targetSessionId: string, title: string): Promise<boolean> {
    const sid = String(targetSessionId || '').trim()
    const next = String(title || '').trim()
    if (!sid || !next || historyLoading.value) return false
    const request = captureRequest()
    historyError.value = ''
    try {
      const data = await chatApi.renameConversation(sid, next)
      if (!request.isCurrent()) return false
      requireHistoryChange(data, '重命名')
      historySessions.value = historySessions.value.map((s) =>
        s.session_id === sid ? { ...s, title: next } : s,
      )
      return true
    } catch (e) {
      if (!request.isCurrent()) return false
      historyError.value = e instanceof Error ? e.message : '重命名失败，请稍后重试'
      console.error('重命名会话失败:', e)
      return false
    }
  }

  async function deleteSession(targetSessionId: string): Promise<boolean> {
    const sid = String(targetSessionId || '').trim()
    if (!sid || historyLoading.value || deps.isSessionBusy?.(sid)) return false
    const request = captureRequest()
    historyError.value = ''
    try {
      const data = await chatApi.deleteConversation(sid)
      if (!request.isCurrent()) return false
      requireHistoryChange(data, '删除会话')
      removeLocalSessionCache(sid)
      const beforeCount = serverHistory.length
      serverHistory = serverHistory.filter((row) => asString(asRecord(row).session_id) !== sid)
      nextHistoryOffset = Math.max(0, nextHistoryOffset - (beforeCount - serverHistory.length))
      historySessions.value = historySessions.value.filter((s) => s.session_id !== sid)
      if (sid === String(sessionId.value || '').trim()) {
        newConversation()
      }
      return true
    } catch (e) {
      if (!request.isCurrent()) return false
      historyError.value = e instanceof Error ? e.message : '删除会话失败，请稍后重试'
      console.error('删除会话失败:', e)
      return false
    }
  }

  function resetConversationView(nextSessionId = generateSessionId()) {
    lastExcelAnalysisContext.value = null
    linkedExcelSheet.value = null
    linkedExcelAllSheets.value = false
    sessionId.value = nextSessionId
    writeAiSessionIdToStorage(sessionId.value)
    taskList.value = []
    activeTaskId.value = ''
    expandedTaskIds.value = []
    taskFilter.value = 'all'
    currentTask.value = null
    clearMessages()
  }

  async function restoreLatestOwnedSession(canApply = () => true) {
    if (disposed || historyLoading.value || !canApply()) return
    const originalSession = sessionId.value
    const isOwnerCurrent = captureAuthSession()
    const pending = refreshHistorySessions()
    const epoch = requestEpoch
    await pending
    if (disposed || !isOwnerCurrent() || !canApply() || requestEpoch !== epoch || sessionId.value !== originalSession) return
    const latest = historySessions.value.find((row) => String(row.session_id || '').trim() && Number(row.message_count || 0) > 0)
    if (latest) await loadSession(latest.session_id, canApply)
  }

  function newConversation() {
    if (clearingHistory) return
    selectionEpoch += 1
    requestEpoch += 1
    cancelHistoryReads()
    historyLoading.value = false
    historyLoadingMore.value = false
    const prev = String(sessionId.value || '').trim() || 'default'
    persistTaskPanelStateForSession(prev)
    resetConversationView()
    clearPersistedTaskPanelState(sessionId.value)
    persistTaskPanelStateForSession(sessionId.value)
  }

  function registerHistoryModWatch(showHistoryPanelFn: () => Promise<void>) {
    watch(
      () => JSON.stringify([String(modsStore.activeModId || ''), resolveChatStorageScope()]),
      () => {
        selectionEpoch += 1
        requestEpoch += 1
        cancelHistoryReads()
        clearingHistory = false
        deps.onIdentityChange?.()
        historyLoading.value = false
        historyLoadingMore.value = false
        historyHasMore.value = false
        serverHistory = []
        nextHistoryOffset = 0
        historyError.value = ''
        resetConversationView((import.meta.env.VITE_XCMAX_ADMIN_CONSOLE !== '1' && readAiSessionIdFromStorage()) || generateSessionId())
        historySessions.value = mergeHistorySessions([]) as HistorySessionItem[]
        if (showHistory.value) {
          void showHistoryPanelFn()
        }
      },
      { flush: 'sync' },
    )
  }

  return {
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
    loadSession,
    clearHistorySessions,
    renameSession,
    deleteSession,
    newConversation,
    registerHistoryModWatch,
  }
}
