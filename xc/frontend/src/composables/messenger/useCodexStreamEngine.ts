/**
 * Codex 超级员工「流式打字机 + 轮询调度」引擎。
 *
 * 从 useSuperEmployeeDispatch 中拆出的独立 composable，收敛：
 *  - codexStream*（body/messageId/requestId/createdAt/active）反应式状态
 *  - 打字机流式回复（ensureCodexTypewriter / startCodexTypewriter / stopCodexTypewriter）
 *  - 轮询调度（startCodexPolling / stopCodexPolling）
 *  - 从 dispatcher/result 消息同步流式正文（syncCodexStreamFromMessages）
 *
 * 入参为父 composable 持有的共享 ref 与消息拉取回调；返回的 ref / 函数由父组件
 * 解构后继续供模板与其余逻辑使用。所有内部计时器 / 目标字符串均封装在本引擎内。
 */
import { readWithDeadline } from '@/utils/readDeadline'
import { nextTick, ref, type Ref } from 'vue'

import { type CodexSuperEmployeeMessage } from '@/api/codexSuperEmployee'
import {
  CODEX_POLL_INTERVAL_MS,
  CODEX_POLL_MAX_ROUNDS,
  CODEX_STREAM_PLACEHOLDER_ID,
  codexReplyFromDispatcher,
  dispatchProgressState,
  dispatchNeedsConfirmation,
  isCodexDispatchStillOpen,
  isSuperEmployeeEntry,
  latestCodexDispatcherMessage,
  latestCodexResultMessage,
  sanitizeCodexReplyText,
  type SystemEmployeeEntry,
} from './useMessengerEntries'

export type CodexStreamEngineInput = {
  codexMessages: Ref<CodexSuperEmployeeMessage[]>
  codexScrollEl: Ref<HTMLElement | null>
  activeSystemEntry: Ref<SystemEmployeeEntry | null>
  fetchActiveSuperMessages: () => Promise<CodexSuperEmployeeMessage[]>
  onProgress?: (requestId: string, pending: boolean) => void
}

export function useCodexStreamEngine(input: CodexStreamEngineInput) {
  const { codexMessages, codexScrollEl, activeSystemEntry, fetchActiveSuperMessages } = input

  const codexStreamBody = ref('')
  const codexStreamMessageId = ref('')
  const codexStreamRequestId = ref('')
  const codexStreamCreatedAt = ref('')
  const codexStreamActive = ref(false)

  let codexStreamTarget = ''
  let codexStreamTimer: ReturnType<typeof setInterval> | null = null
  let codexPollTimer: ReturnType<typeof setTimeout> | null = null
  let pollRead: AbortController | undefined
  const isCodexPollingActive = ref(false)
  const progressUnconfirmed = ref(false)

  function scrollCodexToBottom(): void {
    const el = codexScrollEl.value
    if (el) el.scrollTop = el.scrollHeight
  }

  function captureScrollFollow(): () => void {
    const el = codexScrollEl.value
    const pinned = el && el.scrollHeight - el.scrollTop - el.clientHeight <= 48
    return () => { if (pinned && el === codexScrollEl.value) scrollCodexToBottom() }
  }

  function stopCodexTypewriter(clearBody = false): void {
    if (codexStreamTimer) {
      clearInterval(codexStreamTimer)
      codexStreamTimer = null
    }
    if (clearBody) {
      progressUnconfirmed.value = false
      codexStreamBody.value = ''
      codexStreamTarget = ''
      codexStreamMessageId.value = ''
      codexStreamRequestId.value = ''
      codexStreamCreatedAt.value = ''
      codexStreamActive.value = false
    }
  }

  function stopCodexPolling(): void {
    if (codexPollTimer) {
      clearTimeout(codexPollTimer)
      codexPollTimer = null
    }
    pollRead?.abort()
    pollRead = undefined
    isCodexPollingActive.value = false
  }

  function ensureCodexTypewriter(): void {
    if (codexStreamTimer) return
    codexStreamTimer = setInterval(() => {
      if (!codexStreamTarget) {
        stopCodexTypewriter()
        return
      }
      const current = codexStreamBody.value
      if (current.length >= codexStreamTarget.length) {
        stopCodexTypewriter()
        codexStreamActive.value = codexStreamMessageId.value === CODEX_STREAM_PLACEHOLDER_ID && isCodexPollingActive.value
        return
      }
      const remaining = codexStreamTarget.length - current.length
      const step = Math.max(1, Math.min(8, Math.ceil(remaining / 18)))
      const follow = captureScrollFollow()
      codexStreamBody.value = codexStreamTarget.slice(0, current.length + step)
      codexStreamActive.value = true
      void nextTick().then(follow)
    }, 34)
  }

  function startCodexTypewriter(options: {
    body: string
    messageId?: string
    requestId?: string
    createdAt?: string
    active?: boolean
    reset?: boolean
  }): void {
    progressUnconfirmed.value = false
    const target = sanitizeCodexReplyText(options.body)
    if (!target) return
    const follow = captureScrollFollow()
    const nextMessageId = options.messageId || CODEX_STREAM_PLACEHOLDER_ID
    const messageChanged = codexStreamMessageId.value !== nextMessageId
    codexStreamTarget = target
    codexStreamMessageId.value = nextMessageId
    codexStreamRequestId.value = options.requestId || codexStreamRequestId.value
    codexStreamCreatedAt.value = options.createdAt || codexStreamCreatedAt.value || new Date().toISOString()
    // A completed response is already available; animation must not delay reading/copying it.
    if (options.active === false) {
      stopCodexTypewriter()
      codexStreamBody.value = target
      codexStreamActive.value = false
      void nextTick().then(follow)
      return
    }
    if (options.reset || messageChanged || !target.startsWith(codexStreamBody.value) || codexStreamBody.value.length > target.length) {
      codexStreamBody.value = target.slice(0, Math.min(target.length, 10))
    }
    codexStreamActive.value = true
    ensureCodexTypewriter()
    void nextTick().then(follow)
  }

  function syncCodexStreamFromMessages(items: CodexSuperEmployeeMessage[], requestId = ''): boolean {
    const effectiveRequestId = requestId || String(latestCodexDispatcherMessage(items)?.dispatch_request_id || '')
    const dispatcher = latestCodexDispatcherMessage(items, effectiveRequestId)
    const result = effectiveRequestId ? latestCodexResultMessage(items, effectiveRequestId) : null
    // Individual device replies stay visible in history. Only the parent can settle the group.
    if (!dispatcher && result?.subtask_id && (typeof result.task_status !== 'string' || !result.task_status.trim())) {
      input.onProgress?.(effectiveRequestId, true)
      startCodexTypewriter({
        body: '已收到单台设备的结果，原任务状态待核对。',
        requestId: effectiveRequestId,
        active: false,
      })
      progressUnconfirmed.value = true
      return true
    }
    const parent = dispatcher ?? (result?.subtask_id && result.task_status ? result : null)
    const state = parent ? dispatchProgressState(parent) : ''
    const pending = isCodexDispatchStillOpen(parent)
    const cancelled = state === 'cancelled'
    if (!requestId && !pending && !cancelled) return false
    const partial = result?.subtask_id && parent && !['completed', 'merged'].includes(state)
    const uncertain = dispatchNeedsConfirmation(state)
    if (result && !partial && !uncertain && !cancelled) {
      input.onProgress?.(effectiveRequestId, false)
      startCodexTypewriter({
        body: result.body,
        messageId: result.id,
        requestId: String(result.dispatch_request_id || effectiveRequestId || ''),
        createdAt: result.created_at,
        active: false,
        reset: codexStreamMessageId.value !== result.id,
      })
      return false
    }
    if (!parent) return false
    input.onProgress?.(effectiveRequestId, pending)
    let body = codexReplyFromDispatcher(parent)
    if (!dispatcher && pending) body = '已收到部分设备结果，正在核对任务进度。'
    if (!dispatcher && ['failed', 'merge_conflict'].includes(state)) body = '任务未成功，请核对各设备结果。'
    startCodexTypewriter({
      body,
      messageId: CODEX_STREAM_PLACEHOLDER_ID,
      requestId: String(parent.dispatch_request_id || effectiveRequestId || ''),
      createdAt: parent.created_at,
      active: pending,
      reset: codexStreamMessageId.value !== CODEX_STREAM_PLACEHOLDER_ID,
    })
    return pending
  }

  function startCodexPolling(requestId = ''): void {
    stopCodexPolling()
    let rounds = 0
    // Include network waits in the existing polling window, allowing one last read.
    const deadline = Date.now() + CODEX_POLL_INTERVAL_MS * CODEX_POLL_MAX_ROUNDS + 30_000
    isCodexPollingActive.value = true
    function pause(body: string) {
      stopCodexPolling()
      startCodexTypewriter({ body, requestId, active: false })
      progressUnconfirmed.value = true
    }
    function schedule() {
      if (rounds >= CODEX_POLL_MAX_ROUNDS || Date.now() >= deadline) {
        pause('进度读取已暂停，任务结果待核对。请重新打开对话查看原任务，勿重复派工。')
        return
      }
      codexPollTimer = setTimeout(poll, Math.min(CODEX_POLL_INTERVAL_MS, deadline - Date.now()))
    }
    async function poll() {
      if (!isSuperEmployeeEntry(activeSystemEntry.value)) {
        stopCodexPolling()
        return
      }
      if (Date.now() >= deadline) return schedule()
      rounds++
      const controller = new AbortController()
      pollRead = controller
      try {
        const next = await readWithDeadline(
          fetchActiveSuperMessages, Math.min(30_000, deadline - Date.now()), '读取任务进度超时', controller,
        )
        if (pollRead !== controller) return
        // A partial snapshot cannot confirm completion of the requested dispatch.
        if (requestId && !latestCodexDispatcherMessage(next, requestId) && !latestCodexResultMessage(next, requestId)) {
          schedule()
          return
        }
        const follow = captureScrollFollow()
        codexMessages.value = next
        const pending = syncCodexStreamFromMessages(next, requestId)
        await nextTick()
        if (pollRead !== controller) return
        follow()
        if (pending) schedule()
        else stopCodexPolling()
      } catch (error) {
        if (pollRead !== controller) return
        const status = (error as { status?: number } | null)?.status
        if (status === 401 || status === 403) {
          pause('进度读取已暂停，请核对登录状态和访问权限后重新打开对话，勿重复派工。')
          return
        }
        schedule()
      }
    }
    schedule()
  }

  return {
    codexStreamBody,
    codexStreamMessageId,
    codexStreamRequestId,
    codexStreamCreatedAt,
    codexStreamActive,
    scrollCodexToBottom,
    stopCodexTypewriter,
    stopCodexPolling,
    startCodexTypewriter,
    syncCodexStreamFromMessages,
    startCodexPolling,
    isCodexPollingActive,
    progressUnconfirmed,
  }
}
