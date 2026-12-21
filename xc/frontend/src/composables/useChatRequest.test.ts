import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { defineComponent, h, ref } from 'vue'
import { mount } from '@vue/test-utils'
import { useChatRequest } from './useChatRequest'

vi.mock('@/api/chat', () => ({
  default: {
    sendChat: vi.fn().mockResolvedValue({ success: true, response: 'AI reply' }),
    sendChatBatch: vi.fn().mockResolvedValue({ success: true }),
  },
}))

vi.mock('@/utils/typeGuards', () => ({
  asRecord: vi.fn((v) => v || {}),
  asArray: vi.fn((v) => (Array.isArray(v) ? v : [])),
  asString: vi.fn((v) => String(v ?? '')),
  asBoolean: vi.fn((v) => !!v),
  asDisposable: vi.fn(),
}))

function makeDeps() {
  return {
    messages: ref([{ role: 'user', content: 'previous message', time: '10:00' }]),
    sessionId: ref('session-1'),
    lastRequestContextSummary: ref(''),
    injectExcelContextPayload: vi.fn(() => false),
    consumeMultimodalIntoPlannerContext: vi.fn(),
  }
}

describe('useChatRequest', () => {
  let request: ReturnType<typeof useChatRequest>

  beforeEach(() => {
    vi.clearAllMocks()
    request = useChatRequest(makeDeps())
  })

  it.each(['image', 'video'])('sends %s without caller history on the original turn and its retry', kind => {
    const deps = makeDeps()
    const rows = [{ kind, data_url: 'data:' + kind + '/' + (kind === 'video' ? 'mp4' : 'png') + ';base64,AA==' }]
    deps.consumeMultimodalIntoPlannerContext.mockImplementation(ctx => { ctx.multimodal_attachments = rows })
    const api = useChatRequest(deps)
    const scope = { sessionId: 'session-1', turnId: 'a' }
    const first = api.buildPlannerChatRequestPayload('请识别', undefined, scope).body.context
    expect(first).toMatchObject({ multimodal_attachments: rows })
    expect(first).not.toHaveProperty('recent_messages')
    const retry = (sessionId: string) => api.buildPlannerChatRequestPayload(
      '看视频', { retryOf: 'a' }, { sessionId, turnId: 'b' }).body.context
    expect(retry('session-1')).toMatchObject({ multimodal_attachments: rows })
    expect(retry('session-1')).not.toHaveProperty('recent_messages')
    expect(retry('other')).not.toHaveProperty('multimodal_attachments')
    expect(deps.consumeMultimodalIntoPlannerContext).toHaveBeenCalledOnce()
  })

  it('returns request API', () => {
    expect(typeof request.buildPlannerChatRequestPayload).toBe('function')
    expect(typeof request.requestChatByMode).toBe('function')
    expect(typeof request.requestChatByModeBatch).toBe('function')
    expect(typeof request.getChatBatchDebounceMs).toBe('function')
    expect(typeof request.setLoadingProgress).toBe('function')
    expect(typeof request.startWaitProgressTimer).toBe('function')
    expect(typeof request.stopLoadingProgress).toBe('function')
    expect(typeof request.requestChatByModeWithTimeout).toBe('function')
    expect(typeof request.requestChatByModeBatchWithTimeout).toBe('function')
    expect(typeof request.resolveChatTimeoutMs).toBe('function')
    expect(typeof request.enqueueChatBatchMessage).toBe('function')
  })

  it('loadingProgressText has default value', () => {
    expect(request.loadingProgressText.value).toBe('处理中...')
  })

  it('setLoadingProgress updates text', () => {
    request.setLoadingProgress('正在分析...')
    expect(request.loadingProgressText.value).toBe('正在分析...')
  })

  it('setLoadingProgress uses default for empty string', () => {
    request.setLoadingProgress('')
    expect(request.loadingProgressText.value).toBe('处理中...')
  })

  it('keeps progress isolated when another task finishes in the background', () => {
    const deps = makeDeps()
    const scoped = useChatRequest(deps)
    scoped.setLoadingProgress('任务 A', 'task-a')
    deps.sessionId.value = 'task-b'
    scoped.setLoadingProgress('任务 B', 'task-b')
    scoped.stopLoadingProgress('task-a')
    expect(scoped.loadingProgressText.value).toBe('任务 B')
  })

  it('buildPlannerChatRequestPayload builds basic mode payload', () => {
    const { body } = request.buildPlannerChatRequestPayload('hello')
    expect(body.message).toBe('hello')
    expect(body.source).toBe('normal')
    expect(body.mode).toBe('basic')
    expect(body.user_id).toBe('web_normal_session-1')
  })

  it('carries current desktop navigation in SSE, JSON and batch request context', async () => {
    const chat = (await import('@/api/chat')).default
    const desktopNavigation = [{ id: 'settings', label: '系统设置', breadcrumb: [], kind: 'page' as const }]
    const readDesktopNavigation = vi.fn(() => desktopNavigation)
    const scoped = useChatRequest({ ...makeDeps(), readDesktopNavigation })
    const scope = { sessionId: 'session-1', messages: [], turnId: 'turn-1', isCurrent: () => true }
    const payload = scoped.buildPlannerChatRequestPayload('怎么进设置', undefined, scope).body
    expect(payload).toMatchObject({ message: '怎么进设置', context: { desktop_navigation: desktopNavigation } })
    await scoped.requestChatByMode('怎么进设置', {}, undefined, scope)
    await scoped.requestChatByModeBatch(['怎么进设置'], {}, scope)
    const expected = expect.objectContaining({ context: expect.objectContaining({ desktop_navigation: desktopNavigation }) })
    expect(chat.sendChat).toHaveBeenCalledWith(expected, expect.any(Object))
    expect(chat.sendChatBatch).toHaveBeenCalledWith(expected, expect.any(Object))
    readDesktopNavigation.mockClear()
    const stale = scoped.buildPlannerChatRequestPayload('怎么进设置', undefined, { ...scope, isCurrent: () => false }).body
    expect(stale.context).not.toHaveProperty('desktop_navigation')
    expect(readDesktopNavigation).not.toHaveBeenCalled()
  })

  it('marks auto approval mode in the planner context', async () => {
    const { useApprovalMode } = await import('./useApprovalMode')
    const mode = useApprovalMode()
    mode.setEnabled(true)
    mode.setMode('auto')
    try {
      const { body } = request.buildPlannerChatRequestPayload('清理知识库 全部')
      expect((body.context as Record<string, unknown>).chat_approval_mode).toBe('auto')
    } finally {
      mode.setEnabled(false)
      mode.setMode('manual')
    }
  })

  it.each(['auto', 'full'] as const)('keeps %s across successive single and batch turns, but not stale or disabled turns', async (selected) => {
    const chat = (await import('@/api/chat')).default
    const { useApprovalMode } = await import('./useApprovalMode')
    const mode = useApprovalMode()
    mode.setMode(selected)
    mode.setEnabled(true)
    const scope = { sessionId: 'session-1', messages: [], turnId: 'turn-1', isCurrent: () => true }
    try {
      expect(request.buildPlannerChatRequestPayload('first', undefined, scope).body.context)
        .toHaveProperty('chat_approval_mode', selected)
      await request.requestChatByModeBatch(['second', 'third'], {}, { ...scope, turnId: 'turn-2' })
      expect(vi.mocked(chat.sendChatBatch).mock.calls.at(-1)?.[0].context)
        .toHaveProperty('chat_approval_mode', selected)
      const stale = { ...scope, isCurrent: () => false }
      expect(request.buildPlannerChatRequestPayload('stale', undefined, stale).body.context)
        .not.toHaveProperty('chat_approval_mode')
      await request.requestChatByModeBatch(['stale'], {}, stale)
      expect(vi.mocked(chat.sendChatBatch).mock.calls.at(-1)?.[0].context)
        .not.toHaveProperty('chat_approval_mode')
      mode.setEnabled(false)
      expect(request.buildPlannerChatRequestPayload('disabled', undefined, scope).body.context)
        .not.toHaveProperty('chat_approval_mode')
      await request.requestChatByModeBatch(['disabled'], {}, scope)
      expect(vi.mocked(chat.sendChatBatch).mock.calls.at(-1)?.[0].context)
        .not.toHaveProperty('chat_approval_mode')
    } finally {
      mode.setEnabled(false)
      mode.setMode('manual')
    }
  })

  it('does not bind a model retry to a newer waiting run', () => {
    const current = { sessionId: 'session-1', messages: [{ role: 'ai', time: '12:00', content: '等待回复',
      runtimeContinuation: { sessionId: 'session-1', runId: 'newer', status: 'waiting_user' } }] }
    expect(request.buildPlannerChatRequestPayload('重试', { retryOf: 'old' }, current).body.context)
      .not.toHaveProperty('agent_runtime_run_id')
    expect(request.buildPlannerChatRequestPayload('正常回复', undefined, current).body.context)
      .toHaveProperty('agent_runtime_run_id', 'newer')
  })

  it('does not route a new turn through a terminal approval fence retained locally', () => {
    const waiting = { sessionId: 'session-1', runId: 'parent', status: 'waiting_approval' }
    const current = { sessionId: 'session-1', messages: [{ role: 'ai', time: '12:00', content: '权威终态',
      runtimeContinuation: { ...waiting, matchedTerminalReceipt: true as const } }] }
    expect(request.buildPlannerChatRequestPayload('新请求', undefined, current).body.context)
      .not.toHaveProperty('agent_runtime_run_id')
    const explicit = { ...current, messages: [{ ...current.messages[0], runtimeContinuation: waiting }] }
    expect(request.buildPlannerChatRequestPayload('补充', undefined, explicit).body.context)
      .toHaveProperty('agent_runtime_run_id', 'parent')
  })

  it('sends a model retry and a confirmed delete as separate decisions', () => {
    const retry = request.buildPlannerChatRequestPayload('清理全部客户和产品', {
      retryOf: 'turn-a',
      idempotencyKey: 'turn-a',
    }).body.context as Record<string, unknown>
    expect(retry.retry_of).toBe('turn-a')
    expect(retry.idempotency_key).toBe('turn-a')
    expect(retry.destructive_confirmed).toBeUndefined()
    const confirm = request.buildPlannerChatRequestPayload('清理全部客户和产品', {
      destructiveConfirmed: true,
      idempotencyKey: 'turn-a',
    }, { turnId: 'turn-new' }).body.context as Record<string, unknown>
    expect(confirm.destructive_confirmed).toBe(true)
    expect(confirm.idempotency_key).toBe('turn-a')
    expect(confirm.retry_of).toBeUndefined()
  })

  it('buildPlannerChatRequestPayload includes context with recent messages', () => {
    const { body } = request.buildPlannerChatRequestPayload('hello')
    const ctx = body.context as Record<string, unknown>
    expect(Array.isArray(ctx.recent_messages)).toBe(true)
    expect((ctx.recent_messages as unknown[]).length).toBeGreaterThan(0)
  })

  it('uses an immutable task scope after the visible conversation switches', () => {
    const { body } = request.buildPlannerChatRequestPayload('continue', undefined, {
      sessionId: 'task-original',
      turnId: 'turn-original',
      taskId: 'task-original',
      messages: [{ role: 'user', content: 'original context', time: '10:00' }],
    })
    const ctx = body.context as Record<string, unknown>
    expect(ctx.task_id).toBe('task-original')
    expect(ctx.turn_id).toBe('turn-original')
    expect(ctx.conversation_id).toBe('task-original')
    expect(ctx.recent_messages).toEqual([{ role: 'user', content: 'original context' }])
  })

  it('buildPlannerChatRequestPayload strips HTML from history', () => {
    const deps = makeDeps()
    deps.messages.value = [{ role: 'user', content: '<b>bold</b> text', time: '10:00' }]
    const req = useChatRequest(deps)
    const { body } = req.buildPlannerChatRequestPayload('hello')
    const ctx = body.context as Record<string, unknown>
    const history = ctx.recent_messages as Array<{ content: string }>
    expect(history[0].content).not.toContain('<b>')
  })

  it('buildPlannerChatRequestPayload keeps forty messages and does not stop at six', () => {
    const deps = makeDeps()
    deps.messages.value = Array.from({ length: 50 }, (_, i) => ({
      role: 'user' as const,
      content: `msg ${i}`,
      time: '10:00',
    }))
    const req = useChatRequest(deps)
    const { body } = req.buildPlannerChatRequestPayload('hello')
    const ctx = body.context as Record<string, unknown>
    const history = ctx.recent_messages as Array<{ content: string }>
    expect(history).toHaveLength(40)
    expect(history[0].content).toBe('msg 10')
    expect(history.at(-1)?.content).toBe('msg 49')
  })

  it('does not restore password authorization from retired options or cached tokens', () => {
    const deps = makeDeps()
    const req = useChatRequest(deps)
    localStorage.setItem('xcagi_db_read_token', 'retired-read-secret')
    localStorage.setItem('xcagi_db_write_token', 'retired-write-secret')
    const oldOptions = { fromWriteUnlock: true, retryOf: 'original-turn', idempotencyKey: 'original-turn' }
    try {
      const { body } = req.buildPlannerChatRequestPayload('hello', oldOptions)
      const ctx = body.context as Record<string, unknown>
      expect(ctx.idempotency_key).toBe('original-turn')
      expect(ctx.chat_db_write_authorized).toBeUndefined()
      expect(ctx.db_write_stream_resume).toBeUndefined()
      expect(body.db_read_token).toBeUndefined()
      expect(body.db_write_token).toBeUndefined()
      expect(JSON.stringify(body)).not.toContain('retired-')
    } finally {
      localStorage.removeItem('xcagi_db_read_token')
      localStorage.removeItem('xcagi_db_write_token')
    }
  })

  it('buildPlannerChatRequestPayload updates lastRequestContextSummary', () => {
    const deps = makeDeps()
    const req = useChatRequest(deps)
    req.buildPlannerChatRequestPayload('hello')
    expect(deps.lastRequestContextSummary.value).toContain('已关联上下文')
  })

  it('requestChatByMode calls sendChat', async () => {
    const chatApi = (await import('@/api/chat')).default
    await request.requestChatByMode('hello')
    expect(chatApi.sendChat).toHaveBeenCalled()
  })

  it('sends a plan-only card control with the selected plan ID without consuming draft attachments', async () => {
    const chatApi = (await import('@/api/chat')).default
    const deps = makeDeps(), req = useChatRequest(deps)
    await req.requestChatByMode('确认', {}, { expectedWorkflowPlanId: 'clicked-plan' }, { sessionId: 'original', messages: [] })
    expect(chatApi.sendChat).toHaveBeenCalledWith(expect.objectContaining({
      message: '确认', user_id: 'web_normal_original',
      context: expect.objectContaining({ session_id: 'original', expected_workflow_plan_id: 'clicked-plan' }),
    }), expect.anything())
    expect(deps.consumeMultimodalIntoPlannerContext).not.toHaveBeenCalled()
    expect(deps.injectExcelContextPayload).not.toHaveBeenCalled()
  })

  it('requestChatByModeBatch calls sendChatBatch', async () => {
    const chatApi = (await import('@/api/chat')).default
    await request.requestChatByModeBatch(['msg1', 'msg2'])
    expect(chatApi.sendChatBatch).toHaveBeenCalled()
  })

  it('getChatBatchDebounceMs returns 0 by default', () => {
    expect(request.getChatBatchDebounceMs()).toBe(0)
  })

  it('startWaitProgressTimer updates loadingProgressText', () => {
    vi.useFakeTimers()
    request.startWaitProgressTimer()
    vi.advanceTimersByTime(2000)
    expect(request.loadingProgressText.value).toBe('正在等待回复（2 秒），可随时停止。')
    vi.advanceTimersByTime(8000)
    expect(request.loadingProgressText.value).toBe('正在等待回复（10 秒），可随时停止。')
    expect(request.loadingProgressText.value).not.toContain('VITE_API_BASE_URL')
    request.stopLoadingProgress()
    vi.useRealTimers()
  })

  it('stops elapsed waiting notices only for the session with observed progress', () => {
    vi.useFakeTimers()
    const deps = makeDeps()
    const scoped = useChatRequest(deps)
    try {
      scoped.startWaitProgressTimer('session-1')
      scoped.startWaitProgressTimer('session-2')
      scoped.setLoadingProgress('正在读取文件', 'session-1')
      vi.advanceTimersByTime(9000)
      expect(scoped.loadingProgressText.value).toBe('正在读取文件')
      deps.sessionId.value = 'session-2'
      expect(scoped.loadingProgressText.value).toContain('9 秒')
      scoped.stopLoadingProgress('session-1')
      scoped.startWaitProgressTimer('session-1')
      deps.sessionId.value = 'session-1'
      vi.advanceTimersByTime(1000)
      expect(scoped.loadingProgressText.value).toContain('1 秒')
    } finally {
      scoped.stopLoadingProgress('session-1')
      scoped.stopLoadingProgress('session-2')
      vi.useRealTimers()
    }
  })

  it('stopLoadingProgress resets text', () => {
    vi.useFakeTimers()
    request.startWaitProgressTimer()
    vi.advanceTimersByTime(2000)
    request.stopLoadingProgress()
    expect(request.loadingProgressText.value).toBe('处理中...')
    vi.useRealTimers()
  })

  it('resolveChatTimeoutMs returns 180000 for complex tasks', () => {
    expect(request.resolveChatTimeoutMs('导入数据库')).toBe(180000)
    expect(request.resolveChatTimeoutMs('批量excel上传')).toBe(180000)
    expect(request.resolveChatTimeoutMs('执行工作流')).toBe(180000)
    expect(request.resolveChatTimeoutMs('确认')).toBe(180000)
    expect(request.resolveChatTimeoutMs('取消')).toBe(180000)
  })

  it('resolveChatTimeoutMs returns 90000 for simple tasks', () => {
    expect(request.resolveChatTimeoutMs('你好')).toBe(90000)
    expect(request.resolveChatTimeoutMs('简单问题')).toBe(90000)
  })

  it('enqueueChatBatchMessage queues and flushes', () => {
    vi.useFakeTimers()
    const onFlush = vi.fn()
    request.enqueueChatBatchMessage('msg1', 100, onFlush)
    request.enqueueChatBatchMessage('msg2', 100, onFlush)
    expect(onFlush).not.toHaveBeenCalled()
    vi.advanceTimersByTime(150)
    expect(onFlush).toHaveBeenCalledWith(['msg1', 'msg2'])
    vi.useRealTimers()
  })

  it('enqueueChatBatchMessage resets timer on each enqueue', () => {
    vi.useFakeTimers()
    const onFlush = vi.fn()
    request.enqueueChatBatchMessage('msg1', 100, onFlush)
    vi.advanceTimersByTime(50)
    request.enqueueChatBatchMessage('msg2', 100, onFlush)
    vi.advanceTimersByTime(50)
    // Timer was reset, so not flushed yet
    expect(onFlush).not.toHaveBeenCalled()
    vi.advanceTimersByTime(60)
    expect(onFlush).toHaveBeenCalledWith(['msg1', 'msg2'])
    vi.useRealTimers()
  })

  it('requestChatByModeWithTimeout rejects on timeout', async () => {
    vi.useFakeTimers()
    const chatApi = (await import('@/api/chat')).default
    vi.mocked(chatApi.sendChat).mockImplementation(() => new Promise((resolve) => setTimeout(() => resolve({} as any), 60000)))
    const promise = request.requestChatByModeWithTimeout('hello', 100)
    vi.advanceTimersByTime(200)
    await expect(promise).rejects.toThrow('请求超时')
    vi.useRealTimers()
  })

  it('requestChatByModeBatchWithTimeout rejects on timeout', async () => {
    vi.useFakeTimers()
    const chatApi = (await import('@/api/chat')).default
    vi.mocked(chatApi.sendChatBatch).mockImplementation(() => new Promise((resolve) => setTimeout(() => resolve({} as any), 60000)))
    const promise = request.requestChatByModeBatchWithTimeout(['msg1'], 100)
    vi.advanceTimersByTime(200)
    await expect(promise).rejects.toThrow('请求超时')
    vi.useRealTimers()
  })

  it('chatBatchQueue is exposed', () => {
    expect(Array.isArray(request.chatBatchQueue)).toBe(true)
  })

  it('injectExcelContextPayload is called in buildPlannerChatRequestPayload', () => {
    const deps = makeDeps()
    const req = useChatRequest(deps)
    req.buildPlannerChatRequestPayload('hello')
    expect(deps.injectExcelContextPayload).toHaveBeenCalled()
  })

  it('consumeMultimodalIntoPlannerContext is called in buildPlannerChatRequestPayload', () => {
    const deps = makeDeps()
    const req = useChatRequest(deps)
    req.buildPlannerChatRequestPayload('hello')
    expect(deps.consumeMultimodalIntoPlannerContext).toHaveBeenCalled()
  })

  it('does not abort an office ELT import at 8s or when the chat disconnects', async () => {
    vi.useFakeTimers()
    const chatApi = (await import('@/api/chat')).default
    let release: (value: unknown) => void = () => {}
    vi.mocked(chatApi.sendChat).mockImplementation(() => new Promise((resolve) => { release = resolve }))
    const controller = new AbortController()
    const pending = request.requestChatByModeWithTimeout(
      '@uploads/宗南.xlsx导入数据库',
      8_000,
      undefined,
      { sessionId: 's', messages: [], signal: controller.signal },
    )
    controller.abort()
    await vi.advanceTimersByTimeAsync(9_000)
    const signal = vi.mocked(chatApi.sendChat).mock.calls.at(-1)?.[1]?.signal
    expect(signal?.aborted).not.toBe(true)
    release({ success: true, response: '已提交审批' })
    await expect(pending).resolves.toMatchObject({ success: true })
    vi.useRealTimers()
  })

  it.each([false, true])('bounds office receipt observation without abort or retry (batch=%s)', async batch => {
    vi.useFakeTimers()
    try {
      const chatApi = (await import('@/api/chat')).default
      const send = batch ? vi.mocked(chatApi.sendChatBatch) : vi.mocked(chatApi.sendChat)
      send.mockClear().mockReturnValueOnce(new Promise<never>(() => {}))
      const message = '导入 客户.xlsx'
      const pending = batch ? request.requestChatByModeBatchWithTimeout(['你好', message])
        : request.requestChatByModeWithTimeout(message)
      const rejected = vi.fn()
      void pending.catch(rejected)
      await vi.advanceTimersByTimeAsync(179999)
      expect(rejected).not.toHaveBeenCalled()
      await vi.advanceTimersByTimeAsync(1)
      expect(rejected).toHaveBeenCalledWith(expect.objectContaining({ message: expect.stringContaining('勿重复提交') }))
      expect(send).toHaveBeenCalledOnce()
      expect(send.mock.calls[0][1]?.signal?.aborted).not.toBe(true)
    } finally { vi.useRealTimers() }
  })

  it('batch requests contain no database password or self-reported authorization', async () => {
    const chatApi = (await import('@/api/chat')).default
    vi.mocked(chatApi.sendChatBatch).mockResolvedValueOnce({ success: true })
    await request.requestChatByModeBatch(['first', 'second'])
    const body = vi.mocked(chatApi.sendChatBatch).mock.calls.at(-1)?.[0]
    expect(body).toBeDefined()
    expect(JSON.stringify(body)).not.toMatch(/db_read_token|db_write_token|chat_db_write_authorized|db_write_stream_resume/)
  })
})

 it('aborts pending JSON transport and releases its timer when corrected', async () => {
  vi.useFakeTimers()
  const chatApi = (await import('@/api/chat')).default
  vi.mocked(chatApi.sendChat).mockImplementation(() => new Promise(() => {}))
  const request = useChatRequest(makeDeps())
  const controller = new AbortController()
  const pending = request.requestChatByModeWithTimeout('synthetic', 90_000, undefined, { sessionId: 's', messages: [], signal: controller.signal })
  const rejected = expect(pending).rejects.toMatchObject({ name: 'AbortError' })
  controller.abort()
  await rejected
  expect(vi.mocked(chatApi.sendChat).mock.calls.at(-1)?.[1]?.signal?.aborted).toBe(true)
  expect(vi.getTimerCount()).toBe(0)
  vi.useRealTimers()
 })

describe('useChatRequest page cache', () => {
  afterEach(() => { vi.useRealTimers() })

  it('preserves elapsed wait on return and retires requests finished while cached', async () => {
    vi.useFakeTimers()
    vi.setSystemTime(new Date('2026-11-06T04:00:00Z'))
    const visible = ref(true)
    let request!: ReturnType<typeof useChatRequest>
    const Child = defineComponent({
      setup() {
        request = useChatRequest({
          messages: ref([]),
          sessionId: ref('session-1'),
          lastRequestContextSummary: ref(''),
          injectExcelContextPayload: () => false,
          consumeMultimodalIntoPlannerContext: () => undefined,
        })
        request.startWaitProgressTimer()
        return () => h('div')
      },
    })
    const Root = defineComponent({
      components: { Child },
      setup() { return { visible } },
      template: '<keep-alive><Child v-if="visible" /></keep-alive>',
    })
    const wrapper = mount(Root)
    await vi.advanceTimersByTimeAsync(1000)
    const whileVisible = request.loadingProgressText.value
    expect(whileVisible).toContain('1 秒')
    visible.value = false
    await wrapper.vm.$nextTick()
    await vi.advanceTimersByTimeAsync(5000)
    expect(request.loadingProgressText.value).toBe(whileVisible)
    visible.value = true
    await wrapper.vm.$nextTick()
    expect(request.loadingProgressText.value).toContain('6 秒')
    await vi.advanceTimersByTimeAsync(2000)
    expect(request.loadingProgressText.value).toContain('8 秒')
    visible.value = false
    await wrapper.vm.$nextTick()
    request.stopLoadingProgress()
    visible.value = true
    await wrapper.vm.$nextTick()
    await vi.advanceTimersByTimeAsync(1000)
    expect(request.loadingProgressText.value).toBe('处理中...')
    wrapper.unmount()
  })
})

describe('useChatRequest bounded lifecycle', () => {
  afterEach(() => { vi.useRealTimers() })

  it('clears waiting ticker and queued debounce on unmount without late dispatch', async () => {
    vi.useFakeTimers()
    const flushed = vi.fn()
    let scoped!: ReturnType<typeof useChatRequest>
    const wrapper = mount(defineComponent({
      setup() {
        scoped = useChatRequest(makeDeps())
        return () => h('div')
      },
    }))
    scoped.startWaitProgressTimer('pending')
    scoped.enqueueChatBatchMessage('unsent', 2000, flushed, 'pending')
    expect(vi.getTimerCount()).toBeGreaterThan(0)
    wrapper.unmount()
    await vi.advanceTimersByTimeAsync(3000)
    expect(flushed).not.toHaveBeenCalled()
    expect(vi.getTimerCount()).toBe(0)
  })

  it('does not accumulate progress state for unlimited old sessions', () => {
    const deps = makeDeps()
    const scoped = useChatRequest(deps)
    for (let i = 0; i < 100; i++) scoped.setLoadingProgress('progress ' + i, 'task-' + i)
    deps.sessionId.value = 'task-0'
    expect(scoped.loadingProgressText.value).toBe('处理中...')
    deps.sessionId.value = 'task-99'
    expect(scoped.loadingProgressText.value).toBe('progress 99')
  })
})
