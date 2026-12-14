/**
 * IM 信息页（ImMessengerView）「超级员工 / 值班员工」派工调度引擎。
 *
 * 收敛 Codex / Claude / Cursor 超级员工与值班员工的：
 *  - 会话状态（codexMessages / codexDraft / codexBusy / codexDispatch…
 *    / dutyEmployeeMessages / dutyEmployeeDraft / dutyEmployeeBusy）
 *  - 打字机流式回复（startCodexTypewriter / ensureCodexTypewriter / stopCodexTypewriter）
 *  - 轮询调度（startCodexPolling / stopCodexPolling）
 *  - 派工发送（onCodexSend / onDutyEmployeeSend）
 *  - 会话激活（activatePinnedEntry）与员工列表加载（loadDutyEmployees）
 *
 * 入参为父组件持有的共享 ref 与回调；返回的 ref / computed / 函数由父组件
 * 解构后继续供模板与其余 composable 使用。WebSocket / 普通会话 IO 仍由父组件负责。
 */
import { createTraceId } from '@/utils/networkStability'
import { readWithDeadline } from '@/utils/readDeadline'
import { productReadAccountEpoch } from '@/utils/productReadAccountScope'
import { watch, computed, shallowReactive, getCurrentScope, nextTick, onScopeDispose, ref, type Ref } from 'vue'
import api from '@/api'
import { showAppToast } from '@/composables/useAppToast'
import { productErrorMessage } from '@/utils/productErrorMessage'
import { fetchEmployeeSsot } from '@/utils/platformShellApi'
import { fetchEmployeeDirectory, type DirectoryEmployee } from '@/api/employeeDirectory'
import { dutyEmployeesFromEmployeeSsot, type EmployeeSsotPayload } from '@/utils/employeeSsotContacts'
import { type ImContact, type ImMessage } from '@/api/im'
import {
  fetchCodexSuperEmployeeMessages,
  sendCodexSuperEmployeeMessage,
  type CodexSuperEmployeeApiScope,
  type CodexSuperEmployeeDispatch,
  type CodexSuperEmployeeMessage,
} from '@/api/codexSuperEmployee'
import { fetchClaudeSuperEmployeeMessages, sendClaudeSuperEmployeeMessage } from '@/api/claudeSuperEmployee'
import { fetchCursorSuperEmployeeMessages, sendCursorSuperEmployeeMessage } from '@/api/cursorSuperEmployee'
import { isAdminConsoleSpa } from '@/utils/adminConsoleUrl'
import {
  CODEX_STREAM_PLACEHOLDER_ID,
  curatedDutyEmployees,
  dispatchNeedsConfirmation,
  dispatchProgressState,
  dutyEmployeeReplyFromExecution,
  fallbackDutyEmployees,
  isAiGroupChatEntry,
  isClaudeSuperEmployeeEntry,
  isCodexDispatcherMessage,
  isCodexSuperEmployeeEntry,
  isSuperEmployeeEntry,
  isCursorSuperEmployeeEntry,
  isDutyEmployeeEntry,
  isExternalAppEntry,
  latestCodexDispatcherMessage,
  latestCodexResultMessage,
  normalizeDutyEmployee,
  uniqueDutyEmployees,
  type ActiveSuperTool,
  type CodexDisplayMessage,
  type DutyEmployeeChatMessage,
  type DutyEmployeeEntry,
  type ExternalAppEntry,
  type PinnedImEntry,
  type SystemEmployeeEntry,
} from './useMessengerEntries'
import { useCodexStreamEngine } from './useCodexStreamEngine'
import { adminEmployeeMessage, adminEmployeeState, executeAdminEmployee, readPendingAdminEmployeeReceipts } from '@/utils/adminEmployeeRequest'

type MobileApiResponse<T> = {
  success?: boolean
  code?: number
  message?: string
  data?: T
}

type AdminEmployeesPayload = {
  items?: import('./useMessengerEntries').AdminEmployeeApiItem[]
  employees?: import('./useMessengerEntries').AdminEmployeeApiItem[]
  count?: number
}

export type UseSuperEmployeeDispatchParams = {
  activeSystemEntry: Ref<SystemEmployeeEntry | null>
  activeExternalEntry: Ref<ExternalAppEntry | null>
  activeConversationId: Ref<number | null>
  activeGroupChat: Ref<boolean>
  activeAiGroupId?: Ref<string | null>
  messages: Ref<ImMessage[]>
  hasMoreHistory: Ref<boolean>
  localUserId: Ref<number | null>
  isAdminCustomerServiceConsole: Ref<boolean>
  imApiReachable: Ref<boolean>
  dutyEmployees: Ref<DutyEmployeeEntry[]>
  closeContactPicker: () => void
  startChatWith: (contact: ImContact) => Promise<void>
  closeOverlappingAssistantFloat: () => void
  restoreOverlappingAssistantFloat: () => void
}

export function useSuperEmployeeDispatch(params: UseSuperEmployeeDispatchParams) {
  const {
    activeSystemEntry,
    activeExternalEntry,
    activeConversationId,
    activeGroupChat,
    messages,
    hasMoreHistory,
    localUserId,
    isAdminCustomerServiceConsole,
    imApiReachable,
    dutyEmployees,
    closeContactPicker,
    startChatWith,
    closeOverlappingAssistantFloat,
    restoreOverlappingAssistantFloat,
  } = params

  const codexMessages = ref<CodexSuperEmployeeMessage[]>([])
  const toolDrafts = ref(new Map<ActiveSuperTool, string>())
  const codexDraft = computed({
    get: () => {
      const tool = activeSuperTool(activeSystemEntry.value)
      return tool ? toolDrafts.value.get(tool) ?? '' : ''
    },
    set: (value: string) => {
      const tool = activeSuperTool(activeSystemEntry.value)
      if (!tool) return
      if (value) toolDrafts.value.set(tool, value)
      else toolDrafts.value.delete(tool)
    },
  })
  const codexBusy = ref(false)
  const codexDispatch = ref<CodexSuperEmployeeDispatch | null>(null)
  const dutyEmployeeMessages = ref<Record<string, DutyEmployeeChatMessage[]>>({})
  const dutyDrafts = ref(new Map<string, string>())
  const dutySubmissions = ref(new Set<string>())
  const dutyId = computed(() => {
    const entry = activeSystemEntry.value
    return entry && isDutyEmployeeEntry(entry) ? entry.id : ''
  })
  const dutyEmployeeDraft = computed({
    get: () => dutyDrafts.value.get(dutyId.value) ?? '',
    set: (value: string) => {
      if (value && dutyId.value) dutyDrafts.value.set(dutyId.value, value)
      else dutyDrafts.value.delete(dutyId.value)
    },
  })
  const dutyEmployeeBusy = computed({
    get: () => dutySubmissions.value.has(dutyId.value),
    set: (busy: boolean) => {
      if (busy && dutyId.value) dutySubmissions.value.add(dutyId.value)
      else dutySubmissions.value.delete(dutyId.value)
    },
  })
  let dutyOwner = 0
  let rosterStarted = false
  let rosterVersion = 0
  let rosterRead: AbortController | undefined
  let dutyReceiptTimer: ReturnType<typeof setTimeout> | null = null
  let dutyReceiptGeneration = 0
  let dutyRead: AbortController | undefined
  const employeeTransport = {
    post: (path: string, body: Record<string, unknown>, signal: AbortSignal) => api.post(path, body, { retry: false, signal }),
    get: (path: string, signal: AbortSignal) => api.get(path, {}, { retry: false, quiet: true, signal }),
  }
  const codexScrollEl = ref<HTMLElement | null>(null)
  const dutyEmployeeScrollEl = ref<HTMLElement | null>(null)
  const codexInputEl = ref<HTMLInputElement | null>(null)

  const codexApiScope = computed<CodexSuperEmployeeApiScope>(() => (isAdminConsoleSpa() ? 'admin' : 'mobile'))

  function activeSuperTool(entry: SystemEmployeeEntry | null): ActiveSuperTool | null {
    if (!entry) return null
    if (isCodexSuperEmployeeEntry(entry)) return 'codex'
    if (isClaudeSuperEmployeeEntry(entry)) return 'claude'
    if (isCursorSuperEmployeeEntry(entry)) return 'cursor'
    return null
  }

  function fetchActiveSuperMessages(): Promise<CodexSuperEmployeeMessage[]> {
    const tool = activeSuperTool(activeSystemEntry.value)
    if (tool === 'claude') {
      return fetchClaudeSuperEmployeeMessages({ scope: codexApiScope.value })
    }
    if (tool === 'cursor') {
      return fetchCursorSuperEmployeeMessages({ scope: codexApiScope.value })
    }
    return fetchCodexSuperEmployeeMessages({ scope: codexApiScope.value })
  }

  // A history page may not include the dispatch whose receipt was lost.
  // Keep the last unresolved identity for each tool, never the request body.
  const unresolved = new Map<ActiveSuperTool, string>()
  const {
    codexStreamBody,
    codexStreamMessageId,
    codexStreamRequestId,
    codexStreamCreatedAt,
    codexStreamActive,
    scrollCodexToBottom,
    stopCodexTypewriter,
    stopCodexPolling: stopStreamPolling,
    startCodexTypewriter,
    syncCodexStreamFromMessages,
    startCodexPolling,
    isCodexPollingActive,
    progressUnconfirmed,
  } = useCodexStreamEngine({
    codexMessages,
    codexScrollEl,
    activeSystemEntry,
    fetchActiveSuperMessages,
    onProgress(requestId, pending) {
      const tool = activeSuperTool(activeSystemEntry.value)
      if (!tool || !requestId) return
      if (pending) unresolved.set(tool, requestId)
      else if (unresolved.get(tool) === requestId) unresolved.delete(tool)
    },
  })

  let historyRead: AbortController | undefined
  let conversationVersion = 0
  const submitting = shallowReactive(new Map<ActiveSuperTool, AbortController>())

  function stopCodexPolling() {
    historyRead?.abort()
    historyRead = undefined
    stopStreamPolling()
  }

  function retireConversation() {
    conversationVersion++
    const tool = activeSuperTool(activeSystemEntry.value)
    codexBusy.value = tool !== null && submitting.has(tool)
    stopCodexPolling()
    stopCodexTypewriter(true)
    codexDispatch.value = null
    codexMessages.value = []
  }
  watch([activeSystemEntry, localUserId, productReadAccountEpoch, isAdminCustomerServiceConsole], retireConversation, { flush: 'sync' })
  if (getCurrentScope()) onScopeDispose(retireConversation)

  function sendActiveSuperMessage(message: string, context: Record<string, unknown>) {
    const tool = activeSuperTool(activeSystemEntry.value)
    if (tool === 'claude') {
      return sendClaudeSuperEmployeeMessage(message, context, { scope: codexApiScope.value })
    }
    if (tool === 'cursor') {
      return sendCursorSuperEmployeeMessage(message, context, { scope: codexApiScope.value })
    }
    return sendCodexSuperEmployeeMessage(message, context, { scope: codexApiScope.value })
  }

  const codexSenderLabel = computed(() => (codexApiScope.value === 'mobile' ? '手机端' : '管理端'))

  const codexContextSource = computed(() => (codexApiScope.value === 'mobile' ? 'mobile_im' : 'admin_im'))

  const codexLastStatus = computed(() => {
    if (progressUnconfirmed.value) return '待核对'
    const request = codexStreamRequestId.value || codexDispatch.value?.request_id
    const parent = request && latestCodexDispatcherMessage(codexMessages.value, request)
    const result = request && latestCodexResultMessage(codexMessages.value, request)
    const status = (parent && dispatchProgressState(parent)) ||
      (result && dispatchProgressState(result)) || String(codexDispatch.value?.status || '').trim()
    if (dispatchNeedsConfirmation(status)) return '待核对'
    if (status === 'cancelled') return '已取消'
    if (['failed', 'merge_conflict', 'dispatch_failed', 'dispatch_error'].includes(status)) return '未成功'
    if (result && !result.subtask_id && !parent) return '已回复'
    if (status === 'completed' || status === 'merged') return '已完成'
    if (status === 'running') return '执行中'
    if (!status) return '等待派工'
    if (status === 'waiting_approval') return '等待审批'
    if (status === 'accepted') return '已分发'
    if (status === 'queued') return '已入队'
    return status
  })

  const codexVisibleMessages = computed<CodexDisplayMessage[]>(() => {
    const visible = codexMessages.value
      .filter((m) => !isCodexDispatcherMessage(m))
      .map<CodexDisplayMessage>((m) => {
        const streaming = m.id === codexStreamMessageId.value && Boolean(codexStreamBody.value)
        return {
          ...m,
          body: streaming ? codexStreamBody.value : m.body,
          streaming: streaming && codexStreamActive.value,
        }
      })

    if (codexStreamBody.value && codexStreamMessageId.value === CODEX_STREAM_PLACEHOLDER_ID) {
      visible.push({
        id: CODEX_STREAM_PLACEHOLDER_ID,
        role: 'assistant',
        body: codexStreamBody.value,
        created_at: codexStreamCreatedAt.value || new Date().toISOString(),
        status: progressUnconfirmed.value ? 'unconfirmed' : codexDispatch.value?.status === 'waiting_approval' ? 'waiting_approval' : 'running',
        kind: 'codex_stream',
        dispatch_request_id: codexStreamRequestId.value,
        streaming: codexStreamActive.value,
        synthetic: true,
      })
    }
    return visible
  })

  const activeDutyEmployeeMessages = computed<DutyEmployeeChatMessage[]>(() => {
    const entry = activeSystemEntry.value
    if (!entry || !isDutyEmployeeEntry(entry)) return []
    return dutyEmployeeMessages.value[entry.id] || []
  })

  function systemEntryRuntimeStatus(entry: SystemEmployeeEntry): string {
    if (isSuperEmployeeEntry(entry)) {
      if (entry.id !== activeSystemEntry.value?.id) {
        const tool = activeSuperTool(entry)
        return tool && submitting.has(tool) ? '提交中' : '可派工'
      }
      return codexBusy.value ? '提交中' : codexStreamActive.value ? '回复中' : '可派工'
    }
    if (isDutyEmployeeEntry(entry) && entry.status === 'planned') return '未安装'
    return dutySubmissions.value.has(entry.id) ? '执行中' : '可对话'
  }

  function systemEntryLastStatus(entry: SystemEmployeeEntry): string {
    if (isSuperEmployeeEntry(entry)) return entry.id === activeSystemEntry.value?.id ? codexLastStatus.value : '等待派工'
    const last = (dutyEmployeeMessages.value[entry.id] || []).slice(-1)[0]
    if (!last) return '等待任务'
    return last.role === 'assistant' ? last.status || '已回复' : '已发送'
  }

  function appendDutyEmployeeMessage(employeeId: string, message: DutyEmployeeChatMessage): void {
    dutyEmployeeMessages.value = {
      ...dutyEmployeeMessages.value,
      [employeeId]: [...(dutyEmployeeMessages.value[employeeId] || []), message],
    }
    void nextTick(() => {
      if (dutyId.value !== employeeId) return
      const el = dutyEmployeeScrollEl.value
      if (el) el.scrollTop = el.scrollHeight
    })
  }

  function applyDutyReceipt(entry: DutyEmployeeEntry, result: Record<string, unknown>, id?: string): boolean {
    const state = adminEmployeeState(result)
    const requestKey = String(result.idempotency_key || '')
    const rows = dutyEmployeeMessages.value[entry.id] || []
    const previous = requestKey ? rows.find(row => row.role === 'assistant' && row.request_key === requestKey) : undefined
    if (previous && (previous.status === '已回复' || previous.status === '失败')) return false
    const message: DutyEmployeeChatMessage = {
      id: previous?.id || id || `duty-receipt-${requestKey}`,
      role: 'assistant',
      body: state === 'completed' ? dutyEmployeeReplyFromExecution(result, entry) : adminEmployeeMessage(result),
      created_at: previous?.created_at || new Date().toISOString(),
      status: state === 'completed' ? '已回复' : ['failed', 'cancelled', 'rejected'].includes(state) ? '失败' : '待核对',
      request_key: requestKey,
      run_id: String(result.run_id || ''),
    }
    if (previous) dutyEmployeeMessages.value = { ...dutyEmployeeMessages.value, [entry.id]: rows.map(row => row === previous ? message : row) }
    else appendDutyEmployeeMessage(entry.id, message)
    return message.status === '待核对'
  }

  async function refreshDutyEmployeeReceipts(): Promise<boolean> {
    const entry = activeSystemEntry.value
    if (!entry || !isDutyEmployeeEntry(entry)) return false
    dutyRead?.abort()
    const controller = new AbortController()
    dutyRead = controller
    let pending = false
    try {
      await readPendingAdminEmployeeReceipts(entry.id, employeeTransport, localUserId.value, undefined, {
        signal: controller.signal,
        onReceipt(result) {
          if (applyDutyReceipt(entry, result)) pending = true
        },
      })
      return !controller.signal.aborted && pending
    } finally {
      if (dutyRead === controller) dutyRead = undefined
    }
  }

  function stopDutyReceiptPolling(): void {
    dutyReceiptGeneration += 1
    dutyRead?.abort()
    dutyRead = undefined
    if (dutyReceiptTimer !== null) clearTimeout(dutyReceiptTimer)
    dutyReceiptTimer = null
  }

  function startDutyReceiptPolling(): void {
    stopDutyReceiptPolling()
    const generation = dutyReceiptGeneration
    let remaining = 20
    const poll = async () => {
      if (generation !== dutyReceiptGeneration) return
      const pending = await refreshDutyEmployeeReceipts()
      if (generation === dutyReceiptGeneration && pending && --remaining > 0) dutyReceiptTimer = setTimeout(() => { void poll() }, 3000)
    }
    dutyReceiptTimer = setTimeout(() => { void poll() }, 3000)
  }
  function retireEmployeeOwner() {
    dutyOwner++
    rosterVersion++
    rosterRead?.abort()
    rosterRead = undefined
    dutyEmployees.value = []
    for (const wait of submitting.values()) wait.abort()
    submitting.clear()
    unresolved.clear()
    codexBusy.value = false
    toolDrafts.value.clear()
    stopDutyReceiptPolling()
    dutyEmployeeMessages.value = {}
    dutyDrafts.value.clear()
    dutySubmissions.value.clear()
  }
  watch(dutyId, stopDutyReceiptPolling, { flush: 'sync' })
  watch([localUserId, productReadAccountEpoch, isAdminCustomerServiceConsole], () => {
    retireEmployeeOwner()
    if (rosterStarted && dutyId.value) activeSystemEntry.value = null
    const version = rosterVersion
    if (rosterStarted) void nextTick(() => {
      if (version === rosterVersion && localUserId.value) void loadDutyEmployees()
    })
  }, { flush: 'sync' })
  if (getCurrentScope()) onScopeDispose(retireEmployeeOwner)

  function codexMessageRoleLabel(message: CodexSuperEmployeeMessage): string {
    if (message.role === 'user') return codexSenderLabel.value
    const tool = activeSuperTool(activeSystemEntry.value)
    if (tool === 'claude') return 'Claude'
    if (tool === 'cursor') return 'Cursor'
    return 'Codex'
  }

  function focusCodexInput(): void {
    const tryFocus = () => {
      if (!isSuperEmployeeEntry(activeSystemEntry.value) || codexBusy.value) return
      try {
        const active = document.activeElement
        if (active instanceof HTMLElement && active !== codexInputEl.value) {
          active.blur()
        }
        codexInputEl.value?.focus({ preventScroll: true })
      } catch {
        codexInputEl.value?.focus()
      }
    }
    void nextTick(() => {
      tryFocus()
      window.setTimeout(tryFocus, 80)
      window.setTimeout(tryFocus, 240)
      window.setTimeout(tryFocus, 600)
    })
  }

  async function activatePinnedEntry(entry: PinnedImEntry): Promise<void> {
    stopDutyReceiptPolling()
    if (isAiGroupChatEntry(entry)) {
      closeOverlappingAssistantFloat()
      stopCodexPolling()
      stopCodexTypewriter(true)
      activeExternalEntry.value = null
      activeSystemEntry.value = null
      activeConversationId.value = null
      if (params.activeAiGroupId) params.activeAiGroupId.value = entry.group_id || null
      activeGroupChat.value = true
      messages.value = []
      hasMoreHistory.value = false
      closeContactPicker()
      return
    }
    if (isExternalAppEntry(entry)) {
      closeOverlappingAssistantFloat()
      stopCodexPolling()
      stopCodexTypewriter(true)
      activeExternalEntry.value = entry
      activeSystemEntry.value = null
      activeConversationId.value = null
      messages.value = []
      hasMoreHistory.value = false
      closeContactPicker()
      return
    }
    if (isSuperEmployeeEntry(entry)) {
      closeOverlappingAssistantFloat()
      stopCodexPolling()
      stopCodexTypewriter(true)
      activeExternalEntry.value = null
      activeSystemEntry.value = entry
      activeConversationId.value = null
      activeGroupChat.value = false
      messages.value = []
      codexMessages.value = []
      hasMoreHistory.value = false
      closeContactPicker()
      await loadCodexConversation()
      focusCodexInput()
      return
    }
    if (isDutyEmployeeEntry(entry)) {
      closeOverlappingAssistantFloat()
      stopCodexPolling()
      stopCodexTypewriter(true)
      activeExternalEntry.value = null
      activeSystemEntry.value = entry
      activeConversationId.value = null
      activeGroupChat.value = false
      messages.value = []
      hasMoreHistory.value = false
      closeContactPicker()
      if (await refreshDutyEmployeeReceipts()) startDutyReceiptPolling()
      await nextTick()
      const el = dutyEmployeeScrollEl.value
      if (el) el.scrollTop = el.scrollHeight
      return
    }
    restoreOverlappingAssistantFloat()
    stopCodexPolling()
    stopCodexTypewriter(true)
    activeExternalEntry.value = null
    activeSystemEntry.value = null
    activeGroupChat.value = false
    await startChatWith(entry)
  }

  async function loadCodexConversation(options: { syncStream?: boolean } = {}): Promise<void> {
    if (!isAdminCustomerServiceConsole.value) return
    historyRead?.abort()
    const controller = new AbortController()
    historyRead = controller
    try {
      const next = await readWithDeadline(fetchActiveSuperMessages, 30_000, '加载员工对话超时，请重新打开对话', controller)
      if (controller !== historyRead) return
      codexMessages.value = next
      if (options.syncStream !== false) {
        const tool = activeSuperTool(activeSystemEntry.value)
        const original = tool && unresolved.get(tool)
        if (original && !latestCodexDispatcherMessage(next, original) && !latestCodexResultMessage(next, original)) {
          if (!isCodexPollingActive.value) reconcileDispatch(original)
          return
        }
        const shouldContinue = syncCodexStreamFromMessages(next, original || codexStreamRequestId.value)
        if (shouldContinue && !isCodexPollingActive.value) {
          const dispatcher = latestCodexDispatcherMessage(next, codexStreamRequestId.value)
          startCodexPolling(String(dispatcher?.dispatch_request_id || codexStreamRequestId.value || ''))
        }
      }
      await nextTick()
      if (controller === historyRead) scrollCodexToBottom()
    } catch (error) {
      if (controller === historyRead) showAppToast(error instanceof Error ? error.message : '加载 Codex 对话失败', 'error')
    } finally {
      if (controller === historyRead) {
        historyRead = undefined
        focusCodexInput()
      }
    }
  }

  function directoryEmployeeToDutyEntry(row: DirectoryEmployee): DutyEmployeeEntry {
    const label = String(row.label || row.pack_id)
    const department = String(row.department || '').trim()
    return {
      id: row.pack_id,
      display_name: label,
      username: row.pack_id,
      subtitle: `${department || 'AI 员工'} · ${row.runtime_ok === true ? '可执行' : row.prompt_only ? '仅对话' : '不可执行'}`,
      description: String(row.description || ''),
      area: department,
      status: 'on_duty',
      api_base_path: `/api/admin/employees/${row.pack_id}`,
      phone_channel: 'admin-duty',
      avatar_text: label.slice(0, 1),
      is_duty_employee_entry: true,
    }
  }

  async function loadDutyEmployees(): Promise<void> {
    rosterStarted = true
    const version = ++rosterVersion
    rosterRead?.abort()
    const current = () => version === rosterVersion
    function read<T>(operation: (signal: AbortSignal) => Promise<T>) {
      rosterRead = new AbortController()
      return readWithDeadline(operation, 10_000, '员工通讯录读取超时，请稍后重试', rosterRead)
    }
    if (!isAdminCustomerServiceConsole.value) {
      // 企业端员工通讯录与智能对话/员工工作台同源：统一员工目录。
      try {
        const rows = await read(() => fetchEmployeeDirectory({ force: true }))
        if (!current()) return
        dutyEmployees.value = uniqueDutyEmployees(rows.map(directoryEmployeeToDutyEntry))
        imApiReachable.value = true
        return
      } catch (e) {
        if (!current()) return
        console.warn('[im] employee-directory failed:', e)
      }
    }
    if (!isAdminCustomerServiceConsole.value) {
      dutyEmployees.value = curatedDutyEmployees([])
    }
    if (!dutyEmployees.value.length) {
      dutyEmployees.value = uniqueDutyEmployees(fallbackDutyEmployees())
    }
    try {
      const ssot = (await read(signal => fetchEmployeeSsot(false, signal))) as EmployeeSsotPayload
      if (!current()) return
      const fromSsot = dutyEmployeesFromEmployeeSsot(ssot)
      if (fromSsot.length) {
        const normalized = uniqueDutyEmployees(fromSsot as DutyEmployeeEntry[])
        dutyEmployees.value = isAdminCustomerServiceConsole.value ? normalized : curatedDutyEmployees(normalized)
        imApiReachable.value = true
        return
      }
    } catch {
      /* fallback to mobile admin employees */
    }
    try {
      if (!current() || !isAdminCustomerServiceConsole.value) return
      const response = await read(signal => api.get<MobileApiResponse<AdminEmployeesPayload>>(
        '/api/mobile/v1/admin/employees', {}, { signal, retry: false, quiet: true },
      ))
      if (!current()) return
      imApiReachable.value = true
      const payload = response.data || {}
      const rawItems = payload.items || payload.employees || []
      const normalized = rawItems.map(normalizeDutyEmployee).filter((item): item is DutyEmployeeEntry => Boolean(item))
      if (normalized.length) {
        dutyEmployees.value = uniqueDutyEmployees(normalized)
      }
    } catch (error) {
      if (!current()) return
      showAppToast(productErrorMessage(error, '员工通讯录暂时不可用，请稍后重试'), 'warning')
    }
  }

  function reconcileDispatch(requestId: string) {
    startCodexTypewriter({
      body: `派工回执待核对，正在查询原请求 ${requestId}，请勿重复派工。`,
      requestId, active: false,
    })
    progressUnconfirmed.value = true
    startCodexPolling(requestId)
  }

  async function onCodexSend(): Promise<void> {
    const tool = activeSuperTool(activeSystemEntry.value)
    if (!tool || codexBusy.value || submitting.has(tool)) return
    const version = conversationVersion
    const text = codexDraft.value.trim()
    if (!text) return
    closeOverlappingAssistantFloat()
    const wait = new AbortController()
    submitting.set(tool, wait)
    codexBusy.value = true
    stopCodexPolling()
    codexDispatch.value = null
    const localRequestId = createTraceId()
    unresolved.set(tool, localRequestId)
    const now = new Date().toISOString()
    codexDraft.value = ''
    codexMessages.value = [
      ...codexMessages.value,
      {
        id: `local-user-${localRequestId}`,
        role: 'user',
        body: text,
        created_at: now,
        status: 'sent',
        dispatch_request_id: localRequestId,
      },
    ]
    startCodexTypewriter({
      body: 'Codex 正在接收任务，准备连接全设备执行环境。',
      requestId: localRequestId,
      createdAt: now,
      active: true,
      reset: true,
    })
    // Dispatch to the selected tool before yielding to a navigation event.
    void nextTick(() => { if (version === conversationVersion) scrollCodexToBottom() })
    try {
      const receipt = sendActiveSuperMessage(text, {
        request_id: localRequestId,
        source: codexContextSource.value,
        client_surface: codexApiScope.value === 'mobile' ? 'mobile' : 'admin_console',
        target_devices: ['all'],
      })
      // Bound only the wait for the receipt. The remote operation may already be running.
      const result = await readWithDeadline(() => receipt, 30_000, '派工回执超时', wait)
      if (version !== conversationVersion) return
      const ids = [result.message?.dispatch_request_id, result.assistant_message?.dispatch_request_id, result.dispatch?.request_id]
      if (ids.some(id => id !== undefined && id !== localRequestId)) return reconcileDispatch(localRequestId)
      const dispatch = result.dispatch
      const task = dispatch?.agent_task_id
      if (task && dispatch.request_id === localRequestId && dispatch.status === 'waiting_approval') {
        unresolved.delete(tool)
        codexDispatch.value = dispatch
        startCodexTypewriter({
          body: `任务 ${task} 等待审批，尚未执行。请在任务中心核对原任务。`,
          requestId: localRequestId, active: false,
        })
        return
      }
      const rows = result.messages
      if (!latestCodexDispatcherMessage(rows, localRequestId) && !latestCodexResultMessage(rows, localRequestId)) {
        if (dispatch?.request_id !== localRequestId || !['accepted', 'queued', 'running'].includes(dispatch.status)) {
          return reconcileDispatch(localRequestId)
        }
        codexDispatch.value = dispatch
        startCodexTypewriter({
          body: (dispatch.status === 'queued' ? '任务正在排队。' : '已收到派工回执，正在核对进度。') + (task ? `任务号 ${task}` : ''),
          requestId: localRequestId, active: true,
        })
        startCodexPolling(localRequestId)
        return
      }
      codexDispatch.value = dispatch ?? null
      codexMessages.value = rows
      if (syncCodexStreamFromMessages(rows, localRequestId)) startCodexPolling(localRequestId)
      await nextTick()
      if (version === conversationVersion) scrollCodexToBottom()
    } catch (error) {
      const status = (error as { status?: number } | null)?.status
      if (version !== conversationVersion) {
        // Only a definite refusal retires a pending ID after navigation.
        if (submitting.get(tool) !== wait || unresolved.get(tool) !== localRequestId
          || typeof status !== 'number' || status < 400 || status >= 500 || status === 408) return
        unresolved.delete(tool)
        if (activeSuperTool(activeSystemEntry.value) !== tool || codexStreamRequestId.value !== localRequestId) return
        stopStreamPolling()
        stopCodexTypewriter(true)
        showAppToast('派工请求被拒绝，请核对权限和任务内容。', 'error')
        return
      }
      if (wait.signal.aborted || error instanceof TypeError || error instanceof SyntaxError
        || status === 408 || (typeof status === 'number' && status >= 500 && status < 600)) {
        return reconcileDispatch(localRequestId)
      }
      unresolved.delete(tool)
      stopCodexTypewriter(true)
      showAppToast(error instanceof Error ? error.message : 'Codex 调用失败', 'error')
    } finally {
      if (submitting.get(tool) === wait) {
        submitting.delete(tool)
        if (activeSuperTool(activeSystemEntry.value) === tool) codexBusy.value = false
      }
      if (version === conversationVersion) focusCodexInput()
    }
  }

  async function onDutyEmployeeSend(): Promise<void> {
    const entry = activeSystemEntry.value
    if (!entry || !isDutyEmployeeEntry(entry)) return
    if (entry.status === 'planned') {
      showAppToast('该 AI 员工尚未安装，安装后才能执行任务', 'warning')
      return
    }
    if (dutyEmployeeBusy.value) return
    const text = dutyEmployeeDraft.value.trim()
    if (!text) return
    const owner = dutyOwner
    const version = conversationVersion
    const localId = `duty-${entry.id}-${Date.now()}`
    const now = new Date().toISOString()
    dutyEmployeeDraft.value = ''
    dutyEmployeeBusy.value = true
    appendDutyEmployeeMessage(entry.id, {
      id: `${localId}-user`,
      role: 'user',
      body: text,
      created_at: now,
      status: 'sent',
    })
    try {
      const result = await executeAdminEmployee(entry.id, {
        task: text,
        user_id: localUserId.value || 0,
        input_data: {
          source: isAdminCustomerServiceConsole.value ? 'admin_im' : 'enterprise_im',
          client_surface: isAdminCustomerServiceConsole.value ? 'admin_console' : 'enterprise_client',
          invoke_mode: 'interactive_chat',
          allow_medium_risk: true,
          employee_id: entry.id,
          employee_name: entry.display_name,
        },
      }, {
        ...employeeTransport,
        canSubmit: () => owner === dutyOwner && version === conversationVersion && dutyId.value === entry.id,
      }, localUserId.value)
      if (owner !== dutyOwner) return
      if (applyDutyReceipt(entry, result, `${localId}-assistant`) && dutyId.value === entry.id) startDutyReceiptPolling()
    } catch (error) {
      if (owner !== dutyOwner) return
      appendDutyEmployeeMessage(entry.id, {
        id: `${localId}-error`,
        role: 'assistant',
        body: error instanceof Error ? `调用失败：${error.message}` : '调用失败：未知错误',
        created_at: new Date().toISOString(),
        status: '失败',
      })
    } finally {
      if (owner === dutyOwner) dutySubmissions.value.delete(entry.id)
    }
  }

  return {
    codexApiScope,
    codexMessages,
    codexDraft,
    codexBusy,
    codexDispatch,
    codexStreamBody,
    codexStreamMessageId,
    codexStreamRequestId,
    codexStreamCreatedAt,
    codexStreamActive,
    codexSenderLabel,
    codexContextSource,
    codexLastStatus,
    codexVisibleMessages,
    activeDutyEmployeeMessages,
    dutyEmployeeMessages,
    dutyEmployeeDraft,
    dutyEmployeeBusy,
    codexScrollEl,
    dutyEmployeeScrollEl,
    codexInputEl,
    activatePinnedEntry,
    loadCodexConversation,
    loadDutyEmployees,
    onCodexSend,
    onDutyEmployeeSend,
    systemEntryRuntimeStatus,
    systemEntryLastStatus,
    codexMessageRoleLabel,
    appendDutyEmployeeMessage,
    focusCodexInput,
    scrollCodexToBottom,
    stopCodexPolling,
    stopCodexTypewriter,
    refreshDutyEmployeeReceipts,
    stopDutyReceiptPolling,
  }
}
