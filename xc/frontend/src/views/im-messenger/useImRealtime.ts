import { nextTick } from 'vue'
import type { Ref } from 'vue'
import { imWebSocketUrl, markImRead, type ImConversationSummary, type ImMessage } from '@/api/im'
import { captureMessageScroll } from '@/composables/messenger/useChatSession'
import { showAppNotification } from '@/composables/useAppToast'

/** ImMessengerView 实时通道依赖（与拆分前闭包引用一一对应） */
export interface ImRealtimeDeps {
  localUserId: Ref<number | null>
  conversations: Ref<ImConversationSummary[]>
  activeConversationId: Ref<number | null>
  messages: Ref<ImMessage[]>
  wsConnected: Ref<boolean>
  wsConnecting: Ref<boolean>
  scrollEl: Ref<HTMLElement | null>
  loadConversations: () => Promise<void>
  playIncoming: (body: string) => unknown
  /** 企业客服会话判定（来自 useEnterpriseCsBridge 返回值，拆分前为闭包引用） */
  isCustomerEnterpriseCs: (id?: number | null) => boolean
}

/** ImMessengerView 的 WebSocket / 实时消息处理逻辑 */
export function useImRealtime(deps: ImRealtimeDeps) {
  const {
    localUserId,
    conversations,
    activeConversationId,
    messages,
    wsConnected,
    wsConnecting,
    scrollEl,
    loadConversations,
    playIncoming,
    isCustomerEnterpriseCs,
  } = deps

  let ws: WebSocket | null = null
  let reconnectTimer: ReturnType<typeof setTimeout> | null = null
  let reconnectAttempt = 0
  let socketTimer: ReturnType<typeof setTimeout> | undefined

  function applyIncomingMessage(msg: ImMessage, cid: number): void {
    // 上游行为守卫（企业客服会话由 enterprise CS bridge 专管，不走通用实时路径）
    if (isCustomerEnterpriseCs(cid)) return
    if (cid === activeConversationId.value) {
      if (!messages.value.some((m) => m.id === msg.id)) {
        const restoreScroll = captureMessageScroll(scrollEl)
        messages.value.push(msg)
        void nextTick().then(() => { if (cid === activeConversationId.value) restoreScroll() })
        void markImRead(cid, msg.id)
      }
    }
    if (msg.sender_user_id !== localUserId.value) {
      void playIncoming(msg.body)
    }
    void loadConversations()
  }

  function applyReadState(conversationId: number, userId: number, lastMessageId: number): void {
    if (userId !== localUserId.value) return
    const conv = conversations.value.find((c) => c.id === conversationId)
    if (conv) {
      conv.unread_count = 0
    }
    if (conversationId === activeConversationId.value && lastMessageId > 0) {
      void markImRead(conversationId, lastMessageId).then(() => loadConversations())
    } else {
      void loadConversations()
    }
  }

  function handleWsPayload(payload: {
    type?: string
    conversation_id?: number
    user_id?: number
    last_message_id?: number
    message?: ImMessage
    title?: string
    detail?: string
    user_ids?: number[]
  }): void {
    if (payload.type === 'pong') {
      const socket = ws
      if (!socket) return
      clearTimeout(socketTimer)
      socketTimer = setTimeout(() => ping(socket), 20_000)
      if (reconnectAttempt > 0) void loadConversations()
      wsConnected.value = true
      wsConnecting.value = false
      reconnectAttempt = 0
      return
    }
    if (payload.type === 'proactive') {
      const uid = localUserId.value
      if (uid !== null && Array.isArray(payload.user_ids) && payload.user_ids.includes(uid)) {
        showAppNotification(String(payload.title || ''), String(payload.detail || ''))
      }
      return
    }
    if ((payload.type === 'im.message' || payload.type === 'message') && payload.message) {
      const cid = payload.conversation_id ?? payload.message.conversation_id
      applyIncomingMessage(payload.message, cid)
      return
    }
    if (payload.type === 'im.read') {
      const cid = Number(payload.conversation_id)
      const uid = Number(payload.user_id)
      const lastId = Number(payload.last_message_id)
      if (Number.isFinite(cid) && Number.isFinite(uid) && Number.isFinite(lastId)) {
        applyReadState(cid, uid, lastId)
      }
    }
  }

  function scheduleReconnect(): void {
    if (reconnectTimer) clearTimeout(reconnectTimer)
    const delay = Math.min(30_000, 1000 * 2 ** reconnectAttempt)
    reconnectTimer = setTimeout(() => {
      reconnectAttempt += 1
      connectWs()
    }, delay)
  }

  function recover(socket: WebSocket): void {
    if (ws !== socket) return
    // A stalled transport may never dispatch close.
    disconnectWs()
    scheduleReconnect()
  }

  function armDeadline(socket: WebSocket): void {
    clearTimeout(socketTimer)
    socketTimer = setTimeout(() => recover(socket), 10_000)
  }

  function ping(socket: WebSocket): void {
    if (ws !== socket) return
    armDeadline(socket)
    try {
      socket.send('ping')
    } catch {
      recover(socket)
    }
  }

  function connectWs(): void {
    if (!localUserId.value) return
    disconnectWs()
    try {
      wsConnecting.value = true
      const socket = new WebSocket(imWebSocketUrl())
      ws = socket
      armDeadline(socket)
      ws.onopen = () => {
        // The server accepts the transport before checking the session.
        // Its pong is emitted only after that session is authorized.
        ping(socket)
      }
      ws.onclose = (event) => {
        if (ws !== socket) return
        ws = null
        clearTimeout(socketTimer)
        wsConnected.value = false
        wsConnecting.value = false
        if (event?.code !== 4401 && event?.code !== 4403) scheduleReconnect()
      }
      ws.onerror = () => {
        if (ws !== socket) return
        wsConnected.value = false
        wsConnecting.value = false
        // Allow close to report a denial before retrying.
        armDeadline(socket)
      }
      ws.onmessage = (ev) => {
        if (ws !== socket) return
        try {
          handleWsPayload(JSON.parse(String(ev.data)))
        } catch {
          /* ignore */
        }
      }
    } catch {
      wsConnected.value = false
      wsConnecting.value = false
      scheduleReconnect()
    }
  }

  function disconnectWs(clearTimer = true): void {
    clearTimeout(socketTimer)
    if (clearTimer && reconnectTimer) {
      clearTimeout(reconnectTimer)
      reconnectTimer = null
    }
    if (ws) {
      ws.onopen = null
      ws.onclose = null
      ws.onerror = null
      ws.onmessage = null
      ws.close()
      ws = null
    }
    wsConnected.value = false
    wsConnecting.value = false
  }

  return {
    applyIncomingMessage,
    applyReadState,
    handleWsPayload,
    scheduleReconnect,
    connectWs,
    disconnectWs,
  }
}
