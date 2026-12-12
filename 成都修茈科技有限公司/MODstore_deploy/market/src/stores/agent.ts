import { ref, computed, shallowRef, watch } from 'vue'
import { defineStore } from 'pinia'
import type { AgentMessage, ButlerMode, OrchestrationSession, PendingAction } from '../types/agent'
import { useAuthStore } from './auth'

const STORAGE_KEYS = {
  consent: 'xc_butler_consent',
  pos: 'xc_butler_pos',
  dismissed: 'xc_butler_dismissed',
}

function loadConsent(): boolean {
  try {
    return localStorage.getItem(STORAGE_KEYS.consent) === 'v1'
  } catch {
    return false
  }
}

function loadPos(): { x: number; y: number } {
  try {
    const raw = localStorage.getItem(STORAGE_KEYS.pos)
    if (raw) {
      const p = JSON.parse(raw) as Record<string, unknown>
      if (typeof p.x === 'number' && typeof p.y === 'number') {
        return { x: p.x, y: p.y }
      }
    }
  } catch {
    // ignore
  }
  return { x: Math.max(8, window.innerWidth - 152), y: Math.max(8, window.innerHeight - 118) }
}

function loadDismissed(): boolean {
  try {
    return localStorage.getItem(STORAGE_KEYS.dismissed) === '1'
  } catch {
    return false
  }
}

export const useAgentStore = defineStore('agent', () => {
  const isOpen = ref(false)
  const mode = ref<ButlerMode>('idle')
  const consentGiven = ref(loadConsent())
  // The public website may offer ordinary reception without granting workbench consent.
  const publicReceptionEnabled = ref(false)
  const canOpenPanel = computed(() => publicReceptionEnabled.value || consentGiven.value)
  const showPermissionDialog = ref(false)
  const position = ref(loadPos())
  const dismissed = ref(loadDismissed())

  const messages = ref<AgentMessage[]>([])
  const pendingAction = ref<PendingAction | null>(null)
  const isLoading = ref(false)
  const currentConversationId = ref<number | null>(null)
  const conversationGeneration = ref(0)
  const requestController = shallowRef<AbortController | null>(null)
  const orchestrationSession = ref<OrchestrationSession | null>(null)

  /** 未读消息（面板关闭时积累）*/
  const unreadCount = ref(0)
  /** 打开面板时滚动至文件收纳区（工作台顶栏溢出文件） */
  const focusFilesDrawer = ref(false)

  const isIdle = computed(() => mode.value === 'idle')

  function enablePublicReception() {
    publicReceptionEnabled.value = true
    showPermissionDialog.value = false
  }

  function openPanel(opts?: { focusFiles?: boolean }) {
    if (!canOpenPanel.value) {
      showPermissionDialog.value = true
      return
    }
    if (opts?.focusFiles) focusFilesDrawer.value = true
    isOpen.value = true
    unreadCount.value = 0
  }

  function clearFilesDrawerFocus() {
    focusFilesDrawer.value = false
  }

  function closePanel() {
    isOpen.value = false
  }

  function grantConsent() {
    consentGiven.value = true
    showPermissionDialog.value = false
    try {
      localStorage.setItem(STORAGE_KEYS.consent, 'v1')
    } catch {
      // ignore
    }
    isOpen.value = true
  }

  function dismissLater() {
    showPermissionDialog.value = false
  }

  function dismissButler() {
    dismissed.value = true
    isOpen.value = false
    try {
      localStorage.setItem(STORAGE_KEYS.dismissed, '1')
    } catch {
      // ignore
    }
  }

  function restoreButler() {
    dismissed.value = false
    try {
      localStorage.removeItem(STORAGE_KEYS.dismissed)
    } catch {
      // ignore
    }
  }

  function setMode(m: ButlerMode) {
    mode.value = m
  }

  function savePosition(x: number, y: number) {
    position.value = { x, y }
    try {
      localStorage.setItem(STORAGE_KEYS.pos, JSON.stringify({ x, y }))
    } catch {
      // ignore
    }
  }

  function addMessage(msg: AgentMessage) {
    messages.value = [...messages.value, msg]
    if (!isOpen.value && msg.role !== 'system') {
      unreadCount.value += 1
    }
  }

  function updateLastMessage(patch: Partial<AgentMessage>) {
    const arr = messages.value
    if (!arr.length) return
    messages.value = [...arr.slice(0, -1), { ...arr[arr.length - 1], ...patch }]
  }

  function updateMessage(id: string, patch: Partial<AgentMessage>) {
    messages.value = messages.value.map((message) => (message.id === id ? { ...message, ...patch } : message))
  }

  function stopRequest() {
    conversationGeneration.value += 1
    clearOrchestration()
    requestController.value?.abort()
    requestController.value = null
    pendingAction.value?.resolve(false)
    pendingAction.value = null
    messages.value = messages.value.map((message) =>
      message.isLoading ? {
        ...message,
        content: message.confirmedHostReceipt
          ? message.confirmedHostReceipt + '\n已停止等待页面操作，请核对页面结果。'
          : '已停止接收本轮回复。原请求的结果尚未确认。',
        isLoading: false,
        isError: true,
      } : message,
    )
    isLoading.value = false
    mode.value = 'idle'
  }

  function clearMessages() {
    stopRequest()
    messages.value = []
    currentConversationId.value = null
    unreadCount.value = 0
  }

  const auth = useAuthStore()
  watch(
    () => auth.user?.id,
    () => {
      clearMessages()
      orchestrationSession.value = null
      // Legacy records have no owner. Never restore or transfer them to an account.
      try {
        sessionStorage.removeItem('xc_butler_action_log')
      } catch {
        /* storage unavailable */
      }
    },
    { flush: 'sync', immediate: true },
  )

  function setPendingAction(action: PendingAction | null) {
    pendingAction.value = action
    if (action) {
      mode.value = 'awaiting_confirm'
    } else if (mode.value === 'awaiting_confirm') {
      mode.value = 'idle'
    }
  }

  function clearOrchestration() {
    orchestrationSession.value = null
    if (mode.value === 'orchestrating') {
      mode.value = 'idle'
    }
  }

  return {
    isOpen,
    mode,
    consentGiven,
    canOpenPanel,
    enablePublicReception,
    showPermissionDialog,
    position,
    dismissed,
    messages,
    pendingAction,
    isLoading,
    currentConversationId,
    conversationGeneration,
    requestController,
    orchestrationSession,
    unreadCount,
    focusFilesDrawer,
    isIdle,
    openPanel,
    clearFilesDrawerFocus,
    closePanel,
    grantConsent,
    dismissLater,
    dismissButler,
    restoreButler,
    setMode,
    savePosition,
    addMessage,
    updateLastMessage,
    updateMessage,
    stopRequest,
    clearMessages,
    setPendingAction,
    clearOrchestration,
  }
})
