/** IM 会话选择与发送；客服错误保留到恢复成功。 */
import { nextTick, onScopeDispose, watch, type Ref } from 'vue'
import {
  fetchCsInboxMessages,
  fetchImMessages,
  markImRead,
  replyCsInbox,
  sendEnterpriseCsMessage,
  sendImMessage,
  type ImConversationSummary,
  type ImMessage,
} from '@/api/im'
import { readWithDeadline } from '@/utils/readDeadline'
import { productReadAccountEpoch } from '@/utils/productReadAccountScope'
import { showAppToast } from '@/composables/useAppToast'
import type { ExternalAppEntry, SystemEmployeeEntry } from '@/composables/messenger/useMessengerEntries'

type Options = {
  localUserId: Ref<number | null>
  conversations: Ref<ImConversationSummary[]>
  activeConversationId: Ref<number | null>
  activeSystemEntry: Ref<SystemEmployeeEntry | null>
  activeExternalEntry: Ref<ExternalAppEntry | null>
  activeGroupChat: Ref<boolean>
  messages: Ref<ImMessage[]>
  draft: Ref<string>
  enterpriseCsError?: Ref<string>
  enterpriseCsUnconfirmed?: Ref<boolean>
  busy: Ref<boolean>
  hasMoreHistory: Ref<boolean>
  dutyEmployeeDraft: Ref<string>
  isCustomerEnterpriseCs: (id?: number) => boolean
  refreshEnterpriseCsThread: (reset?: boolean) => Promise<void>
  startEnterpriseCsPolling: () => void
  stopEnterpriseCsPolling: () => void
  refreshCsInbox: () => Promise<void>
  startCsInboxPolling: () => void
  stopCsInboxPolling: () => void
  restoreOverlappingAssistantFloat: () => void
  stopCodexPolling: () => void
  stopCodexTypewriter: (immediate?: boolean) => void
  scrollToBottom: () => void
  loadConversations: () => Promise<void>
  playOutgoing: () => void
}

export function useImConversationActions(options: Options) {
  const {
    localUserId,
    conversations,
    activeConversationId,
    activeSystemEntry,
    activeExternalEntry,
    activeGroupChat,
    messages,
    draft,
    busy,
    hasMoreHistory,
    dutyEmployeeDraft,
    isCustomerEnterpriseCs,
    refreshEnterpriseCsThread,
    startEnterpriseCsPolling,
    stopEnterpriseCsPolling,
    refreshCsInbox,
    startCsInboxPolling,
    stopCsInboxPolling,
    restoreOverlappingAssistantFloat,
    stopCodexPolling,
    stopCodexTypewriter,
    scrollToBottom,
    loadConversations,
    playOutgoing,
  } = options

  let operation = 0
  let selectionEpoch = 0
  let activeRead: AbortController | undefined
  function retireSelection() {
    selectionEpoch++
    operation++
    activeRead?.abort()
    busy.value = false
  }
  watch([activeConversationId, productReadAccountEpoch, localUserId], () => {
    retireSelection()
    messages.value = []
    hasMoreHistory.value = false
  }, { flush: 'sync' })
  onScopeDispose(retireSelection)

  async function loadHistoryPage(prepend: (rows: ImMessage[]) => Promise<void>) {
    const id = activeConversationId.value
    const beforeId = messages.value[0]?.id
    if (busy.value || !id || !localUserId.value || !beforeId || isCustomerEnterpriseCs(id)) return
    const owner = ++operation
    const controller = new AbortController()
    activeRead = controller
    busy.value = true
    try {
      const older = await readWithDeadline(
        () => fetchImMessages(id, { limit: 50, beforeId }), 30_000, '加载历史消息超时，请重试', controller,
      )
      if (owner !== operation || messages.value[0]?.id !== beforeId) return
      hasMoreHistory.value = older.length >= 50
      if (older.length) await prepend(older)
    } catch (error) {
      if (owner === operation) showAppToast(error instanceof Error ? error.message : '加载历史失败', 'error')
    } finally {
      if (owner === operation) busy.value = false
    }
  }

  async function selectConversation(id: number): Promise<void> {
    if (!localUserId.value) return
    stopEnterpriseCsPolling()
    stopCsInboxPolling()
    restoreOverlappingAssistantFloat()
    stopCodexPolling()
    stopCodexTypewriter(true)
    dutyEmployeeDraft.value = ''
    activeExternalEntry.value = null
    activeSystemEntry.value = null
    activeGroupChat.value = false
    activeConversationId.value = id
    activeRead?.abort()
    const controller = new AbortController()
    activeRead = controller
    const owner = ++operation
    const epoch = productReadAccountEpoch.value
    const selection = selectionEpoch
    const current = () => owner === operation && epoch === productReadAccountEpoch.value && selection === selectionEpoch
    busy.value = true
    try {
      const conv = conversations.value.find((c) => c.id === id)
      const isCs = Boolean(conv?.is_cs_inbox)
      const isCustomerCs = isCustomerEnterpriseCs(id)
      if (isCustomerCs) {
        await refreshEnterpriseCsThread(false)
      } else {
        const known = new Set(messages.value.map(message => message.id))
        const loaded = await readWithDeadline(
          () => isCs ? fetchCsInboxMessages(id) : fetchImMessages(id, { limit: 50 }),
          30_000, '加载消息超时，请重新选择会话', controller,
        )
        if (!current()) return
        // The socket can deliver newer messages while the first page is in flight.
        for (const message of loaded) known.add(message.id)
        const live = messages.value.filter(message => message.conversation_id === id && !known.has(message.id))
        messages.value = [...loaded, ...live]
        hasMoreHistory.value = !isCs && loaded.length >= 50
      }
      if (!current()) return
      if (isCustomerCs) hasMoreHistory.value = false
      await nextTick()
      if (!current()) return
      scrollToBottom()
      if (!isCs && !isCustomerCs) {
        const last = messages.value[messages.value.length - 1]
        if (last) {
          await readWithDeadline(
            () => markImRead(id, last.id), 30_000, '已读状态待确认，请刷新会话', controller,
          )
          if (!current()) return
        }
      }
      if (isCustomerCs) startEnterpriseCsPolling()
      else if (isCs) startCsInboxPolling()
      else await loadConversations()
    } catch (error) {
      if (current()) showAppToast(error instanceof Error ? error.message : '加载消息失败', 'error')
    } finally {
      if (owner === operation) busy.value = false
    }
  }

  async function onSend(): Promise<void> {
    if (busy.value) return
    const epoch = productReadAccountEpoch.value
    const selection = selectionEpoch
    const originalDraft = draft.value
    const id = activeConversationId.value
    const text = draft.value.trim()
    if (!id || !text || !localUserId.value) return
    const conv = conversations.value.find((c) => c.id === id)
    const isCs = Boolean(conv?.is_cs_inbox)
    const isCustomerCs = isCustomerEnterpriseCs(id)
    if (isCustomerCs && options.enterpriseCsUnconfirmed?.value) return
    const owner = ++operation
    busy.value = true
    try {
      let msg: ImMessage
      if (isCustomerCs) {
        // Persist uncertainty before dispatch so navigation cannot lose replay protection.
        if (options.enterpriseCsUnconfirmed) options.enterpriseCsUnconfirmed.value = true
        const sent = await sendEnterpriseCsMessage(text)
        if (activeConversationId.value !== id || productReadAccountEpoch.value !== epoch || selectionEpoch !== selection) return
        msg = sent.message
        if (conv) {
          Object.assign(conv, sent.state, { remote_conversation_id: sent.conversation_id })
        }
      } else {
        msg = isCs ? await replyCsInbox(id, text) : await sendImMessage(id, text)
      }
      if (activeConversationId.value !== id || productReadAccountEpoch.value !== epoch || selectionEpoch !== selection) return
      messages.value.push(msg)
      if (draft.value === originalDraft) draft.value = ''
      if (isCustomerCs && options.enterpriseCsError) options.enterpriseCsError.value = ''
      if (isCustomerCs && options.enterpriseCsUnconfirmed) options.enterpriseCsUnconfirmed.value = false
      playOutgoing()
      await nextTick()
      scrollToBottom()
      if (isCustomerCs) await refreshEnterpriseCsThread()
      else if (isCs) await refreshCsInbox()
      else await loadConversations()
    } catch (error) {
      if (activeConversationId.value !== id || productReadAccountEpoch.value !== epoch || selectionEpoch !== selection) return
      if (isCustomerCs && options.enterpriseCsError) options.enterpriseCsError.value = error instanceof Error ? error.message : '发送失败'
      if (isCustomerCs && options.enterpriseCsUnconfirmed) options.enterpriseCsUnconfirmed.value = !(error instanceof Error && 'reconciliationRequired' in error && error.reconciliationRequired === false)
      showAppToast(error instanceof Error ? error.message : '发送失败', 'error')
    } finally {
      if (owner === operation) busy.value = false
    }
  }

  return { selectConversation, onSend, loadHistoryPage }
}
