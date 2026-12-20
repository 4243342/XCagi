import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { defineComponent, h, ref } from 'vue'
import { createPinia, setActivePinia } from 'pinia'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { useChatOrchestration } from './useChatOrchestration'
import { resetChatMessageStores } from './useChatMessages'
import { productReadAccountEpoch } from '@/utils/productReadAccountScope'

function eventStream() {
  let controller: ReadableStreamDefaultController<Uint8Array>
  let open = true
  const body = new ReadableStream<Uint8Array>({
    start(value) { controller = value },
    cancel() { open = false },
  })
  return {
    response: new Response(body, { headers: { 'Content-Type': 'text/event-stream' } }),
    emit(event: unknown, type = '', id = '') {
      if (open) controller.enqueue(new TextEncoder().encode(`${id ? `id: ${id}\n` : ''}${type ? `event: ${type}\n` : ''}data: ${JSON.stringify(event)}\n\n`))
    },
    close() { if (open) { open = false; controller.close() } },
  }
}

function conversation(id = 'original') {
  return {
    success: true, id, durable: true, revision: 1,
    messages: [{ id: id === 'original' ? 1 : 2, role: 'user', content: `请求 ${id}`, metadata: { ui: { turnId: `${id}-turn` } } }],
    ...(id === 'original' ? {
      active_turn: { turn_id: 'original-turn', run_id: 'original-run', task_id: 'original-task', status: 'running' },
    } : {}),
  }
}

describe('persisted chat turn observation through the real SDK and task workspace', () => {
  let wrapper: VueWrapper
  let api: ReturnType<typeof useChatOrchestration>
  let sessionId: ReturnType<typeof ref<string>>
  let taskStatus: string
  let readReceipt: () => Promise<unknown>
  let receiptHttpStatus: number
  let fetchMock: ReturnType<typeof vi.fn<typeof fetch>>
  let resumed: Array<ReturnType<typeof eventStream> & { signal?: AbortSignal | null }>
  let otherStreams: Array<ReturnType<typeof eventStream>>
  let runStreams: Array<ReturnType<typeof eventStream>>
  let mountChat: () => void

  beforeEach(async () => {
    vi.useFakeTimers()
    localStorage.clear()
    localStorage.setItem('xcagi_chat_tts_enabled', '0')
    resetChatMessageStores()
    const pinia = createPinia()
    setActivePinia(pinia)
    sessionId = ref('original')
    taskStatus = 'running'
    resumed = []
    otherStreams = []
    runStreams = []
    readReceipt = async () => ({ success: true, id: 'original', durable: true, revision: 1, messages: [] })
    receiptHttpStatus = 200
    const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })
    // Only the HTTP boundary is replaced. Message storage, task projection,
    // SSE parsing and AI SDK assembly all use their production implementations.
    fetchMock = vi.fn<typeof fetch>(async (input, init) => {
      const url = new URL(input instanceof Request ? input.url : String(input), window.location.origin)
      if (url.pathname === '/api/conversations/sessions') return json({ success: true, sessions: [{ session_id: 'original', message_count: 2 }] })
      if (url.pathname.startsWith('/api/conversations/')) {
        return url.searchParams.has('turn_id') ? json(await readReceipt(), receiptHttpStatus) : json(conversation(url.pathname.split('/').at(-1)))
      }
      if (url.pathname === '/api/ai/chat/stream/resume') {
        const stream = { ...eventStream(), signal: init?.signal }
        resumed.push(stream)
        return stream.response
      }
      if (url.pathname === '/api/agent/tasks') {
        return json({ success: true, data: [{
          task_id: 'original-task', active_run_id: 'original-run', status: taskStatus,
          conversation_id: 'original', title: '核对已提交的附件',
        }] })
      }
      if (url.pathname.endsWith('/events/stream')) {
        const stream = eventStream()
        otherStreams.push(stream)
        if (url.pathname.includes('/api/agent/runs/')) runStreams.push(stream)
        init?.signal?.addEventListener('abort', () => stream.close(), { once: true })
        return stream.response
      }
      return json({ success: true, data: [] })
    })
    vi.stubGlobal('fetch', fetchMock)
    mountChat = () => {
      wrapper = mount(defineComponent({
        setup() { api = useChatOrchestration({ sessionId }); return () => h('div') },
      }), { global: { plugins: [pinia] } })
    }
    mountChat()
    await flushPromises()
    await api.syncSessionMessages({ required: true })
    await api.refreshHistorySessions()
    await flushPromises()
    expect(resumed).toHaveLength(1)
    expect(api.messages.value.filter(message => message.role === 'ai')).toHaveLength(1)
  })

  afterEach(async () => {
    wrapper?.unmount()
    for (const stream of [...resumed, ...otherStreams]) stream.close()
    await flushPromises()
    vi.unstubAllGlobals()
    vi.unstubAllEnvs()
    vi.useRealTimers()
    resetChatMessageStores()
  })

  const receiptReads = () => fetchMock.mock.calls.filter(([url]) => String(url).includes('turn_id=original-turn') && String(url).includes('/api/conversations/'))
  const originalReply = () => api.messages.value.find(message => message.role === 'ai' && message.turnId === 'original-turn')!
  const terminalHistory = (status = 'completed', id = 'original', turnId = 'original-turn') => ({
    success: true, id, durable: true, revision: 1,
    turn_receipt: { turn_id: turnId, run_id: 'original-run', status, message_id: 8 },
    messages: [{ id: 8, role: 'assistant', content: '原文件交付已恢复', metadata: {
      summary: { status, turn_id: turnId }, ui: { turnId, outputArtifacts: [{
        run_id: 'original-run', artifact_id: 'xlsx_result', artifact_type: 'file', name: '结果.xlsx',
        uri: '/api/agent/runs/original-run/artifacts/xlsx_result', metadata: { sha256: 'a'.repeat(64), size_bytes: 123 },
      }] },
    } }],
  })

  async function beginQueuedTurn(transport: 'stream' | 'json') {
    sessionId.value = 'fresh'
    await api.syncSessionMessages({ required: true })
    vi.stubEnv('VITE_CHAT_STREAM', transport === 'stream' ? 'true' : 'false')
    const originalFetch = fetchMock.getMockImplementation()!
    let turnId = ''
    taskStatus = 'queued'
    fetchMock.mockImplementation(async (input, init) => {
      const url = new URL(String(input), window.location.origin)
      if (url.pathname === '/api/conversations/fresh' && !url.searchParams.has('turn_id') && turnId) {
        return Response.json({ success: true, id: 'fresh', durable: true, revision: 1, messages: [
          ...conversation('fresh').messages,
          { id: 73, role: 'user', content: '请整理本次资料', metadata: { ui: { turnId } } },
          { id: 74, role: 'assistant', content: '等待后台执行', metadata: {
            business_harness: { queued_reply: true },
            summary: { turn_id: turnId, run_id: 'original-run', status: 'queued' },
            ui: { turnId, workflowAction: 'queued' },
          } },
        ] })
      }
      if (['/api/ai/chat/stream', '/api/ai/chat'].includes(url.pathname) && init?.method === 'POST') {
        turnId = JSON.parse(String(init.body)).context.turn_id
        const result = { success: false, runtime: 'xiaox', execution_state: 'queued',
          run_id: 'original-run', response: '等待后台执行',
          history_persistence: { status: 'saved', turn_id: turnId, revision: 1, message_ids: [73, 74] },
        }
        return transport === 'stream'
          ? new Response(`data: ${JSON.stringify({ type: 'done', result })}\n\n`, { headers: { 'Content-Type': 'text/event-stream' } })
          : Response.json(result)
      }
      return originalFetch(input, init)
    })
    await api.sendMessage('请整理本次资料')
    await api.refreshTasks()
    await flushPromises()
    const reply = api.messages.value.find(message => message.role === 'ai' && message.turnId === turnId)!
    expect(reply.workflowAction).toBe('queued')
    const publishReceipt = async (receipt: unknown) => {
      readReceipt = async () => receipt
      taskStatus = 'completed'
      await api.refreshTasks()
      await flushPromises()
    }
    return { turnId, reply, publishReceipt }
  }

  it.each(['ack', 'disconnect', 'before_receipt'])('follows the durable run with %s and preserves its verified answer', async end => {
    sessionId.value = 'fresh'
    await api.syncSessionMessages({ required: true })
    const originalFetch = fetchMock.getMockImplementation()!
    const submission = eventStream()
    otherStreams.push(submission)
    let turnId = ''
    taskStatus = 'queued'
    fetchMock.mockImplementation(async (input, init) => {
      const url = new URL(String(input), window.location.origin)
      if (url.pathname === '/api/ai/chat/stream' && init?.method === 'POST') {
        turnId = JSON.parse(String(init.body)).context.turn_id
        return submission.response
      }
      return originalFetch(input, init)
    })
    const send = api.sendMessage('请检查服务器运行状态、自治健康和待审变更申请')
    await flushPromises()
    expect(turnId).toBeTruthy()
    const marker = { type: 'tool_progress', phase: 'queued', turn_id: turnId, run_id: 'original-run', label: '任务已入队，等待执行' }
    submission.emit({ ...marker, turn_id: 'other-turn', run_id: 'other-run' })
    await flushPromises()
    expect(runStreams).toHaveLength(1)
    submission.emit(marker)
    submission.emit(marker)
    await flushPromises()
    expect(runStreams).toHaveLength(2)
    const reply = api.messages.value.find(message => message.role === 'ai' && message.turnId === turnId)!
    const emit = (type: string, data: Record<string, unknown>) =>
      runStreams[1].emit({ event_id: type, run_id: 'original-run', event_type: type, data }, type, type)
    emit('runtime.xiaox.started', {})
    emit('tool.started', { node_id: 'one', tool_id: 'health', action: 'read' })
    await flushPromises()
    expect(reply.content).toContain('后台已开始执行')
    expect(reply.workflowAction).toBe('running')
    expect(reply.agentRunTrace?.phases).toContainEqual(expect.objectContaining({ kind: 'tool', node_id: 'one', status: 'running' }))
    expect(fetchMock.mock.calls.filter(([url]) => new URL(String(url), window.location.origin).pathname === '/api/agent/runs/original-run')).toHaveLength(2)
    expect(fetchMock.mock.calls.some(([url]) => String(url).endsWith('/original-run/events'))).toBe(false)
    const ack = { type: 'done', result: {
      runtime: 'xiaox', run_id: 'original-run', execution_state: 'queued', success: false, response: '等待后台执行',
      history_persistence: { status: 'saved', turn_id: turnId, revision: 1, message_ids: [7, 8] },
    } }
    if (end === 'before_receipt') {
      submission.emit(ack)
      submission.close()
      await send
      expect(reply.content).toContain('后台已开始执行')
      expect(reply.persistence?.id).toBe('server:8')
    }
    readReceipt = async () => terminalHistory('completed', 'fresh', turnId)
    emit('run.state_changed', { to_status: 'completed' })
    await flushPromises()
    expect(reply.workflowAction).toBe('completed')
    expect(reply.content).toContain('原文件交付已恢复')
    expect(reply.streamStatus).toBe('ready')
    if (end === 'ack') submission.emit(ack)
    submission.close()
    await send
    await flushPromises()
    expect(api.messages.value.filter(message => message.role === 'ai' && message.turnId === turnId)).toEqual([reply])
    expect(reply).toMatchObject({ workflowAction: 'completed', content: '原文件交付已恢复' })
    expect(runStreams).toHaveLength(2)
    expect(resumed).toHaveLength(1)
    expect(fetchMock.mock.calls.filter(([, init]) => init?.method === 'POST')).toHaveLength(1)
  })

  it('shows a leased turn before qualification without inventing model output', async () => {
    const { reply, turnId } = await beginQueuedTurn('stream')
    const type = 'runtime.worker.claimed'
    const emit = (id: string, turn: string) => runStreams.at(-1)!.emit({
      event_id: id, run_id: 'original-run', event_type: type, data: { harness: { turn_id: turn } },
    }, type, id)
    emit('foreign', 'other-turn')
    await flushPromises()
    expect(reply.workflowAction).toBe('queued')
    emit('receipt', turnId)
    emit('receipt', turnId)
    await flushPromises()
    await api.refreshTasks()
    await flushPromises()
    expect(reply.workflowAction).toBe('running')
    expect(reply.content.match(/后台已接单/g)).toHaveLength(1)
    expect(reply.content).not.toContain('模型正在分析')
    expect(reply.toolProgressLabel).not.toContain('排队')
  })

  it('keeps the bound worker stage when a slower task list still reports queued', async () => {
    const { reply, turnId, publishReceipt } = await beginQueuedTurn('stream')
    const emit = (type: string, data: Record<string, unknown>, id: string) =>
      runStreams.at(-1)!.emit({ event_id: id, run_id: 'original-run', event_type: type, data }, type, id)
    emit('runtime.goal.bound', { harness: { turn_id: 'unrelated' } }, 'other')
    await flushPromises()
    expect(reply.content).not.toContain('已读取任务目标')
    emit('runtime.goal.bound', { harness: { turn_id: turnId } }, 'goal')
    await flushPromises()
    expect(reply.content).toContain('已读取任务目标')
    expect(reply.workflowAction).toBe('queued')
    emit('runtime.xiaox.started', {}, 'started')
    emit('run.state_changed', { to_status: 'running' }, 'running')
    await flushPromises()
    await api.refreshTasks()
    await flushPromises()
    expect(reply.workflowAction).toBe('running')
    expect(reply.toolProgressLabel).not.toContain('排队')
    expect(reply.content).toContain('后台已开始执行')
    emit('run.state_changed', { from_status: 'running', to_status: 'queued' }, 'requeued')
    await flushPromises()
    expect(reply.workflowAction).toBe('queued')
    await publishReceipt(terminalHistory('completed', 'fresh', turnId))
    expect(reply.content).toContain('原文件交付已恢复')
    expect(fetchMock.mock.calls.filter(([, init]) => init?.method === 'POST')).toHaveLength(1)
  })

  it('uses an exact running receipt when task and run feeds are silent', async () => {
    const { reply, turnId } = await beginQueuedTurn('stream')
    readReceipt = async () => ({
      success: true, id: 'fresh', revision: 1, durable: true, messages: [],
      active_turn: { turn_id: turnId, run_id: 'original-run', status: 'running', stage_summary: '已读取进度' },
    })
    await vi.advanceTimersByTimeAsync(5100)
    await flushPromises()
    expect(reply.workflowAction).toBe('running')
    expect(reply.content).toContain('已读取进度')
  })

  it.each(['queued', 'stalled'])('recovers a saved answer when the run stream is silent and the task list is %s', async state => {
    const { turnId, reply } = await beginQueuedTurn('stream')
    if (state === 'stalled') {
      const originalFetch = fetchMock.getMockImplementation()!
      fetchMock.mockImplementation(async (input, init) => {
        if (new URL(String(input), window.location.origin).pathname === '/api/agent/tasks')
          return new Promise<Response>(() => {})
        return originalFetch(input, init)
      })
      void api.refreshTasks()
    }
    readReceipt = async () => terminalHistory('completed', 'fresh', turnId)
    await vi.advanceTimersByTimeAsync(5000)
    await flushPromises()
    expect(reply).toMatchObject({ workflowAction: 'completed', content: '原文件交付已恢复' })
    await vi.advanceTimersByTimeAsync(31_000)
    expect(fetchMock.mock.calls.filter(([url]) => String(url).includes(`/conversations/fresh?turn_id=${turnId}`))).toHaveLength(1)
    expect(fetchMock.mock.calls.filter(([, init]) => init?.method === 'POST')).toHaveLength(1)
  })

  it('keeps following the original run across a failed task refresh', async () => {
    const originalFetch = fetchMock.getMockImplementation()!
    fetchMock.mockImplementation(async (input, init) => {
      if (['/api/agent/tasks', '/api/agent/runs'].includes(new URL(String(input), window.location.origin).pathname))
        return Response.json({ success: false }, { status: 503 })
      return originalFetch(input, init)
    })
    readReceipt = async () => conversation()
    await api.refreshTasks()
    await flushPromises()
    expect(originalReply().workflowAction).toBe('running')
    readReceipt = async () => terminalHistory()
    await vi.advanceTimersByTimeAsync(5000)
    await flushPromises()
    expect(originalReply()).toMatchObject({ workflowAction: 'completed', content: '原文件交付已恢复' })
  })

  it('resets consecutive read failures when the original pending turn is reachable again', async () => {
    let reads = 0
    readReceipt = async () => {
      reads++
      if (reads === 3) return conversation()
      if (reads === 5) return terminalHistory()
      throw new TypeError('offline')
    }
    await vi.advanceTimersByTimeAsync(95_000)
    await flushPromises()
    expect(reads).toBe(5)
    expect(originalReply()).toMatchObject({ workflowAction: 'completed', content: '原文件交付已恢复' })
    expect(fetchMock.mock.calls.filter(([, init]) => init?.method === 'POST')).toHaveLength(0)
  })

  it('keeps pending progress and ignores a late idle read after timeout', async () => {
    let release!: (value: unknown) => void
    readReceipt = () => new Promise(resolve => { release = resolve })
    await vi.advanceTimersByTimeAsync(13_000)
    expect(receiptReads()).toHaveLength(1)
    expect(receiptReads()[0][1]?.signal?.aborted).toBe(true)
    expect(originalReply().workflowAction).toBe('running')
    readReceipt = async () => terminalHistory()
    await vi.advanceTimersByTimeAsync(10_000)
    await flushPromises()
    expect(originalReply().workflowAction).toBe('completed')
    release(terminalHistory('failed'))
    await flushPromises()
    expect(originalReply().workflowAction).toBe('completed')
    expect(receiptReads()).toHaveLength(2)
  })

  it.each(['processing', 'not_saved', 'queued_copy'])('rechecks a terminal event while history is %s and the task feed stalls', async pending => {
    const { turnId, reply } = await beginQueuedTurn('stream')
    const originalFetch = fetchMock.getMockImplementation()!
    fetchMock.mockImplementation(async (input, init) => {
      if (new URL(String(input), window.location.origin).pathname === '/api/agent/tasks')
        return new Promise<Response>(() => {})
      return originalFetch(input, init)
    })
    const bind = { turn_id: turnId, run_id: 'original-run', status: 'completed', message_id: 74 }
    const reads = () => fetchMock.mock.calls.filter(([url]) => String(url).includes(`/conversations/fresh?turn_id=${turnId}`))
    readReceipt = async () => ({ success: true, id: 'fresh', durable: true, revision: 1, messages: [],
      ...(pending === 'processing' ? {
        active_turn: { turn_id: turnId, receipt_kind: 'turn', run_id: '', status: 'running', durable: true },
      } : pending === 'queued_copy' ? {
        turn_receipt: bind, messages: [{ id: 74, role: 'assistant', content: '旧排队回执',
          metadata: { summary: { status: 'queued', turn_id: turnId } } }],
      } : { turn_receipt: bind }),
    })
    runStreams[1].emit({ event_id: 'terminal', run_id: 'original-run',
      event_type: 'run.state_changed', data: { to_status: 'completed' } }, 'run.state_changed', 'terminal')
    await flushPromises()
    expect(reads()).toHaveLength(1)
    expect(reply.workflowAction).not.toBe('completed')
    expect(reply.content).not.toMatch(/已改变|旧排队回执/)
    readReceipt = async () => terminalHistory('completed', 'fresh', turnId)
    await vi.advanceTimersByTimeAsync(1999)
    expect(reads()).toHaveLength(1)
    await vi.advanceTimersByTimeAsync(1)
    await flushPromises()
    expect(reply).toMatchObject({ workflowAction: 'completed', content: '原文件交付已恢复' })
    await vi.advanceTimersByTimeAsync(10_000)
    expect(reads()).toHaveLength(2)
    expect(fetchMock.mock.calls.filter(([, init]) => init?.method === 'POST')).toHaveLength(1)
  })

  it.each(['stream', 'json'] as const)('replaces the original queued turn with its persisted %s reply without another send', async transport => {
    const { turnId, reply, publishReceipt } = await beginQueuedTurn(transport)
    const content = transport === 'stream' ? '本轮正式结果' : '原任务的持久化答复'
    await publishReceipt({ success: true, id: 'fresh', durable: true, revision: 1,
      turn_receipt: { turn_id: turnId, run_id: 'original-run', status: 'completed', message_id: 74 },
      messages: [{ id: 74, role: 'assistant', content }],
    })
    await flushPromises()
    expect(reply).toMatchObject({ content, serverMessageId: 74, workflowAction: 'completed',
      persistence: { id: 'server:74', status: 'saved', durable: true } })
    expect(api.messages.value.filter(message => message.role === 'ai' && message.turnId === turnId)).toEqual([reply])
    const reads = fetchMock.mock.calls.filter(([url]) => String(url).includes(`/conversations/fresh?turn_id=${turnId}`))
    expect(reads).toHaveLength(1)
    const writes = fetchMock.mock.calls.filter(([, init]) => init?.method === 'POST')
    expect(writes).toHaveLength(1)
    expect(String(writes[0][0])).toContain(transport === 'stream' ? '/api/ai/chat/stream' : '/api/ai/chat')
  })

  it('shows the bound persisted run-only reconciliation receipt in the original queued bubble', async () => {
    const { turnId, reply, publishReceipt } = await beginQueuedTurn('stream')
    await publishReceipt({ success: true, id: 'fresh', durable: true, revision: 1,
      turn_receipt: { turn_id: turnId, run_id: 'original-run', status: 'unknown', receipt_kind: 'run',
        durable: true, requires_reconciliation: true, message: '原任务结果尚待核对，请勿重复提交。' },
      messages: [{ id: 74, role: 'assistant', content: '等待后台执行' }],
    })
    await flushPromises()
    expect(reply).toMatchObject({ turnId, workflowAction: 'unknown', content: '原任务结果尚待核对，请勿重复提交。' })
    expect(api.messages.value.filter(message => message.role === 'ai' && message.turnId === turnId)).toEqual([reply])
    expect(fetchMock.mock.calls.filter(([, init]) => init?.method === 'POST')).toHaveLength(1)
  })

  it.each(['missing', 'queued', 'queued_row'])('keeps a newly queued turn observed while its original history is %s beyond 30 seconds', async pending => {
    sessionId.value = 'fresh'
    await api.syncSessionMessages({ required: true })
    const originalFetch = fetchMock.getMockImplementation()!
    let turnId = ''
    taskStatus = 'completed'
    fetchMock.mockImplementation(async (input, init) => {
      const url = new URL(String(input), window.location.origin)
      if (url.pathname === '/api/ai/chat/stream' && init?.method === 'POST') {
        turnId = JSON.parse(String(init.body)).context.turn_id
        return new Response(`data: ${JSON.stringify({ type: 'done', result: { success: false, runtime: 'xiaox',
          execution_state: 'queued', run_id: 'original-run', response: '任务已受理',
          history_persistence: { status: 'saved', turn_id: turnId, revision: 1, message_ids: [1, 8] },
        } })}\n\n`, { headers: { 'Content-Type': 'text/event-stream' } })
      }
      return originalFetch(input, init)
    })
    readReceipt = async () => ({ success: true, id: 'fresh', durable: true, revision: 1, messages: [],
      ...(pending === 'queued' ? { active_turn: { turn_id: turnId, run_id: 'original-run', status: 'queued' } } : {}),
      ...(pending === 'queued_row' ? { turn_receipt: { turn_id: turnId, run_id: 'original-run', status: 'queued', message_id: 8 },
        messages: [{ id: 8, role: 'assistant', content: '旧排队回执' }] } : {}),
    })
    await api.sendMessage('请整理本次资料')
    await vi.advanceTimersByTimeAsync(4000)
    const reply = api.messages.value.find(message => message.role === 'ai' && message.turnId === turnId)!
    expect(reply.workflowAction).not.toBe('unknown')
    await vi.advanceTimersByTimeAsync(27_000)
    expect(reply.workflowAction).toBe('unknown')
    expect(reply.toolProgressLabel).toBeUndefined()
    readReceipt = async () => terminalHistory('completed', 'fresh', turnId)
    await vi.advanceTimersByTimeAsync(45_000)
    expect(reply.workflowAction).toBe('completed')
    expect(reply.content).toContain('原文件交付已恢复')
    expect(reply.outputArtifacts?.[0].metadata).toEqual({ sha256: 'a'.repeat(64), size_bytes: 123 })
    expect(api.messages.value.filter(message => message.role === 'ai' && message.turnId === turnId)).toEqual([reply])
    expect(fetchMock.mock.calls.filter(([, init]) => init?.method === 'POST')).toHaveLength(1)
    expect(resumed).toHaveLength(1)
  })

  it('reopens an undelivered SQL queue row even when no active_turn remains', async () => {
    wrapper.unmount()
    taskStatus = 'completed'
    const originalFetch = fetchMock.getMockImplementation()!
    fetchMock.mockImplementation(async (input, init) => {
      const url = new URL(String(input), window.location.origin)
      if (url.pathname === '/api/conversations/original' && !url.searchParams.has('turn_id')) {
        return new Response(JSON.stringify({ success: true, id: 'original', durable: true, revision: 1,
          messages: [{ id: 8, role: 'assistant', content: '原任务已受理', metadata: JSON.stringify({
            business_harness: { queued_reply: true, turn_id: 'original-turn', run_id: 'original-run' },
            summary: { turn_id: 'original-turn', run_id: 'original-run', status: 'queued' },
          }) }],
        }), { headers: { 'Content-Type': 'application/json' } })
      }
      return originalFetch(input, init)
    })
    mountChat()
    await api.syncSessionMessages({ required: true })
    await vi.advanceTimersByTimeAsync(31_000)
    const reply = originalReply()
    expect(reply.workflowAction).toBe('unknown')
    readReceipt = async () => terminalHistory()
    await vi.advanceTimersByTimeAsync(45_000)
    expect(originalReply()).toBe(reply)
    expect(reply.workflowAction).toBe('completed')
    expect(reply.serverMessageId).toBe(8)
    expect(reply.outputArtifacts).toHaveLength(1)
    expect(resumed).toHaveLength(1)
    expect(fetchMock.mock.calls.filter(([, init]) => init?.method === 'POST')).toHaveLength(0)
  })

  it.each([401, 403, 404, 410])('stops read-only delivery observation after HTTP %i', async status => {
    taskStatus = 'completed'
    receiptHttpStatus = status
    await api.refreshTasks()
    await vi.advanceTimersByTimeAsync(1000)
    const reads = receiptReads().length
    expect(reads).toBe(1)
    expect(resumed[0].signal?.aborted).toBe(true)
    receiptHttpStatus = 200
    readReceipt = async () => terminalHistory()
    await vi.advanceTimersByTimeAsync(60_000)
    expect(receiptReads()).toHaveLength(reads)
    expect(originalReply().workflowAction).toBe([401, 403].includes(status) ? 'waiting_auth' : 'unknown')
  })

  it.each(['session', 'revision', 'turn', 'run', 'deleted'])('retires delivery when the original %s binding changes', async field => {
    taskStatus = 'completed'
    readReceipt = async () => {
      const data = terminalHistory()
      if (field === 'session') data.id = 'other'
      if (field === 'revision') data.revision = 2
      if (field === 'deleted') return { ...data, revision: null, messages: [] }
      if (field === 'turn') data.turn_receipt.turn_id = 'other-turn'
      if (field === 'run') data.turn_receipt.run_id = 'other-run'
      return data
    }
    await api.refreshTasks()
    await vi.advanceTimersByTimeAsync(1000)
    expect(originalReply().workflowAction).toBe('unknown')
    expect(originalReply().content).not.toContain('原文件交付已恢复')
    expect(resumed[0].signal?.aborted).toBe(true)
    const reads = receiptReads().length
    readReceipt = async () => terminalHistory()
    await vi.advanceTimersByTimeAsync(60_000)
    expect(receiptReads()).toHaveLength(reads)
  })

  it.each(['turn', 'run', 'failed', 'uncertain', 'metadata'])(
    'stops polling a conflicting durable %s receipt without publishing its files', async field => {
      taskStatus = 'completed'
      const data = terminalHistory()
      const row = data.messages[0]
      if (field === 'turn') row.metadata.ui.turnId = 'another-turn'
      if (field === 'run') Object.assign(row.metadata.summary, { run_id: 'another-run' })
      if (field === 'failed') Object.assign(row.metadata.summary, { success: false })
      if (field === 'uncertain') Object.assign(row.metadata.ui, { execution: { effect: 'unknown' } })
      if (field === 'metadata') Object.assign(row, { metadata: '{' })
      readReceipt = async () => data
      await api.refreshTasks()
      await vi.advanceTimersByTimeAsync(1000)
      expect(originalReply().workflowAction).toBe('unknown')
      expect(originalReply().outputArtifacts).toBeUndefined()
      expect(resumed[0].signal?.aborted).toBe(true)
      expect(originalReply().content).toContain('核对原任务')
      readReceipt = async () => terminalHistory()
      await vi.advanceTimersByTimeAsync(90_000)
      await api.refreshTasks()
      expect(receiptReads()).toHaveLength(1)
      expect(originalReply().workflowAction).toBe('unknown')
      expect(fetchMock.mock.calls.filter(([, init]) => init?.method === 'POST')).toHaveLength(0)
    },
  )

  it.each(['duplicate', 'blocked-duplicate', 'other-turn', 'other-run', 'waiting-auth', 'uncertain'])(
    'keeps a queued reply unconfirmed when the saved message has %s evidence', async field => {
      const { turnId, reply, publishReceipt } = await beginQueuedTurn('stream')
      const data = terminalHistory('completed', 'fresh', turnId)
      const row = data.messages[0]
      if (field.includes('duplicate')) data.messages.push({ ...row, content: '另一条回复' })
      if (field === 'blocked-duplicate') Object.assign(data, {
        active_turn: { turn_id: turnId, run_id: 'original-run', status: 'blocked' },
      })
      Object.assign(row, { ui_payload: { turnId, runId: 'original-run' } })
      if (field === 'other-turn') row.metadata.ui.turnId = 'other'
      if (field === 'other-run') Object.assign(row.metadata.ui, { runId: 'other' })
      if (field === 'waiting-auth') Object.assign(row.metadata.ui, { workflowAction: 'waiting_auth' })
      if (field === 'uncertain') Object.assign(row.metadata.ui, { execution: { effect: 'unknown' } })
      await publishReceipt(data)
      await vi.advanceTimersByTimeAsync(5000)
      expect(reply.workflowAction).not.toBe('completed')
      expect(reply.content).not.toMatch(/原文件交付已恢复|另一条回复/)
      expect(reply.outputArtifacts).toBeUndefined()
      expect(fetchMock.mock.calls.filter(([, init]) => init?.method === 'POST')).toHaveLength(1)
    },
  )

  it.each(['row', 'receipt'])('allows a pending saved %s to catch up with its completed run', async field => {
    taskStatus = 'completed'
    const data = terminalHistory()
    if (field === 'row') data.messages[0].metadata.summary.status = 'queued'
    else Object.assign(data.turn_receipt, { status: 'queued', execution_state: 'completed' })
    readReceipt = async () => data
    await api.refreshTasks()
    await vi.advanceTimersByTimeAsync(1000)
    expect(originalReply().workflowAction).toBe('running')
    const activity = () => api.historySessions.value.find(session => session.session_id === 'original')?.activity
    expect(activity()).toBe('processing')
    expect(originalReply().outputArtifacts).toBeUndefined()
    readReceipt = async () => terminalHistory()
    await vi.advanceTimersByTimeAsync(10_000)
    await api.refreshTasks()
    await flushPromises()
    expect(originalReply().workflowAction).toBe('completed')
    expect(activity()).toBe('ready')
    expect(originalReply().outputArtifacts).toHaveLength(1)
  })

  it.each([['failed', 'error'], ['cancelled', 'stopped']] as const)('finishes %s with the matching session activity', async (status, activity) => {
    taskStatus = status
    readReceipt = async () => terminalHistory(status)
    await api.refreshTasks()
    await vi.advanceTimersByTimeAsync(1000)
    expect(originalReply().workflowAction).toBe(status)
    expect(api.historySessions.value.find(session => session.session_id === 'original')?.activity).toBe(activity)
  })

  it.each(['event', 'task', 'offline', 'timeout'])('ends the terminal receipt budget for %s without replay', async source => {
    if (source === 'offline') readReceipt = async () => { throw new TypeError('offline') }
    if (source === 'timeout') readReceipt = () => new Promise(() => {})
    if (source === 'task') {
      taskStatus = 'completed'
      await api.refreshTasks()
    } else {
      runStreams[0].emit({ event_id: 'terminal', run_id: 'original-run',
        event_type: 'run.state_changed', data: { to_status: 'completed' } }, 'run.state_changed', 'terminal')
    }
    await flushPromises()
    await vi.advanceTimersByTimeAsync(180_000)
    expect(resumed[0].signal?.aborted).toBe(true)
    expect(originalReply().workflowAction).toBe('unknown')
    expect(originalReply().content).toContain('核对原任务')
    expect(originalReply().outputArtifacts).toBeUndefined()
    expect(receiptReads()).toHaveLength(7)
    readReceipt = async () => terminalHistory()
    await api.refreshTasks()
    await vi.advanceTimersByTimeAsync(90_000)
    expect(receiptReads()).toHaveLength(7)
    expect(fetchMock.mock.calls.filter(([, init]) => init?.method === 'POST')).toHaveLength(0)
  })

  it('accepts delivery on the final read of the terminal receipt budget', async () => {
    let reads = 0
    readReceipt = async () => ++reads === 7 ? terminalHistory() : { success: true, id: 'original', durable: true, revision: 1, messages: [] }
    runStreams[0].emit({ event_id: 'terminal', run_id: 'original-run',
      event_type: 'run.state_changed', data: { to_status: 'completed' } }, 'run.state_changed', 'terminal')
    await flushPromises()
    await vi.advanceTimersByTimeAsync(91_000)
    await flushPromises()
    expect(reads).toBe(7)
    expect(originalReply().workflowAction).toBe('completed')
    expect(originalReply().outputArtifacts).toHaveLength(1)
    expect(reads).toBe(7)
  })

  it.each(['open', 'reopened'])('delivers the original row and files after more than 30 seconds with the chat %s', async mode => {
    taskStatus = 'completed'
    if (mode === 'reopened') {
      wrapper.unmount()
      mountChat()
      await api.syncSessionMessages({ required: true })
    }
    const reply = originalReply()
    await api.refreshTasks()
    await vi.advanceTimersByTimeAsync(31_000)
    expect(reply.workflowAction).toBe('unknown')
    expect(reply.toolProgressLabel).toBeUndefined()
    const file = { run_id: 'original-run', artifact_id: 'xlsx_result', artifact_type: 'file', name: '结果.xlsx',
      uri: '/api/agent/runs/original-run/artifacts/xlsx_result', metadata: { sha256: 'a'.repeat(64), size_bytes: 123 } }
    readReceipt = async () => ({ success: true, id: 'original', durable: true, revision: 1,
      turn_receipt: { turn_id: 'original-turn', run_id: 'original-run', status: 'completed', message_id: 8 },
      messages: [{ id: 8, role: 'assistant', content: '原文件交付已恢复', metadata: {
        summary: { status: 'completed', turn_id: 'original-turn' }, ui: { turnId: 'original-turn', outputArtifacts: [file] },
      } }],
    })
    await vi.advanceTimersByTimeAsync(45_000)
    expect(originalReply()).toBe(reply)
    expect(reply.workflowAction).toBe('completed')
    expect(reply.content).toContain('原文件交付已恢复')
    expect(reply.outputArtifacts).toEqual([file])
    expect(reply.serverMessageId).toBe(8)
    await api.refreshHistorySessions()
    expect(api.historySessions.value.find(session => session.session_id === 'original')?.activity).toBe('ready')
    expect(api.messages.value.filter(message => message.role === 'ai')).toEqual([reply])
    expect(fetchMock.mock.calls.filter(([, init]) => init?.method === 'POST')).toHaveLength(0)
  })

  it.each(['stream', 'history'])('restores delivered files from the %s receipt without another page reload', async source => {
    const reply = originalReply()
    const file = { run_id: 'original-run', artifact_id: 'xlsx_result', artifact_type: 'file', name: '结果.xlsx',
      uri: '/api/agent/runs/original-run/artifacts/xlsx_result', metadata: { sha256: 'a'.repeat(64), size_bytes: 123 } }
    if (source === 'stream') {
      resumed[0].emit({ type: 'done', result: { success: true, response: '结果文件已保存', data: { output_artifacts: [file] } } })
      resumed[0].close()
    } else {
      readReceipt = async () => ({ success: true, id: 'original', durable: true, revision: 1,
        turn_receipt: { turn_id: 'original-turn', run_id: 'original-run', status: 'completed', message: '结果文件已保存', message_id: 8 },
        messages: [{ id: 8, role: 'assistant', content: '结果文件已保存', metadata: { ui: { turnId: 'original-turn', outputArtifacts: [file] } } }],
      })
      taskStatus = 'completed'
      await api.refreshTasks()
    }
    await vi.waitFor(() => expect(reply.workflowAction).toBe('completed'))
    expect(reply.outputArtifacts).toEqual([expect.objectContaining({ run_id: 'original-run', artifact_id: 'xlsx_result', uri: file.uri })])
    expect(fetchMock.mock.calls.filter(([, init]) => init?.method === 'POST')).toHaveLength(0)
  })

  it('resumes one existing turn, renders native tool progress and finishes the same message', async () => {
    const reply = originalReply()
    await api.syncSessionMessages({ required: true })
    await flushPromises()
    expect(resumed).toHaveLength(1)
    expect(originalReply()).toBe(reply)
    expect(resumed[0].signal?.aborted).toBe(false)
    resumed[0].emit({ type: 'tool_call', node_id: 'import', tool_id: 'elt_import', action: 'preview', phase: 'started', label: '核对附件' })
    await flushPromises()
    expect(reply.toolProgressLabel).toBe('核对附件')
    expect(reply.liveSteps?.some(step => step.id === 'import')).toBe(true)
    resumed[0].emit({ type: 'tool_progress', label: '读取原任务回执' })
    await flushPromises()
    expect(reply.toolProgressLabel).toBe('读取原任务回执')
    resumed[0].emit({ type: 'done', result: { success: true, response: '原任务已经完成，未重复提交。' } })
    resumed[0].close()
    await vi.waitFor(() => expect(reply.workflowAction).toBe('completed'))
    expect(reply.content).toContain('原任务已经完成，未重复提交。')
    expect(reply.toolProgressLabel).toBeUndefined()
    expect(reply.recoveryTaskId).toBe('original-task')
    expect(resumed[0].signal?.aborted).toBe(true)
    expect(api.messages.value.filter(message => message.role === 'ai')).toEqual([reply])
    expect(fetchMock.mock.calls.filter(([url]) => /\/api\/ai\/chat(?:\/stream)?(?:\?|$)/.test(String(url)))).toHaveLength(0)
  })

  it.each(['waiting_auth', 'unknown'])('keeps %s when observing an authorization pause', async expectedState => {
    const reply = originalReply()
    resumed[0].emit({ type: 'requires_token', token_name: 'write', token_description: '批准原任务' })
    if (expectedState === 'unknown') {
      resumed[0].emit({ type: 'done', result: { success: true, execution_state: 'unknown', response: '原任务结果待核对。' } })
    }
    resumed[0].close()
    await vi.waitFor(() => expect(reply.workflowAction).toBe(expectedState))
    expect(reply.content).not.toContain('已经完成')
    expect(resumed[0].signal?.aborted).toBe(true)
    expect(receiptReads()).toHaveLength(0)
  })

  it.each(['stream', 'history'])('keeps an uncertain execution in %s from marking the task ready', async source => {
    const reply = originalReply()
    const execution = { committed: false, effect: 'unknown' }
    if (source === 'stream') {
      resumed[0].emit({ type: 'done', result: { success: true, execution_state: 'completed',
        response: '请核对原任务', data: { execution } } })
      resumed[0].close()
    } else {
      readReceipt = async () => ({ success: true, id: 'original', durable: true, revision: 1,
        turn_receipt: { turn_id: 'original-turn', run_id: 'original-run', status: 'completed', message_id: 8 },
        messages: [{ id: 8, role: 'assistant', content: '旧结果', metadata: {
          summary: { turn_id: 'original-turn', success: true }, ui: { execution },
        } }],
      })
      taskStatus = 'completed'
      await api.refreshTasks()
    }
    await flushPromises()
    await vi.waitFor(() => expect(reply.workflowAction).not.toBe('running'))
    expect(reply.workflowAction).toBe('unknown')
    expect(reply.content).not.toContain('旧结果')
    expect(fetchMock.mock.calls.filter(([, init]) => init?.method === 'POST')).toHaveLength(0)
  })

  it.each(['child_approval', 'authorization'])('keeps %s ahead of a runtime completion envelope when observing the original turn', async kind => {
    const reply = originalReply()
    resumed[0].emit({ type: 'done', result: {
      success: true, response: '原任务仍在等待授权。', runtime: 'codex', run_id: 'original-run', execution_state: 'completed',
      runtime_context_update: { agent_runtime_run_id: 'original-run', conversation_id: 'original', status: 'waiting_approval' },
      ...(kind === 'child_approval'
        ? { data: { action: 'approval_pending', data: { approval_card: { run_id: 'original-child', approval_required: true } } } }
        : { requires_token: true }),
    } })
    resumed[0].close()
    await vi.waitFor(() => expect(reply.workflowAction).toBe(kind === 'child_approval' ? 'waiting_approval' : 'waiting_auth'))
    expect(reply.runtimeContinuation).toEqual({ runId: 'original-run', status: 'waiting_approval', sessionId: 'original' })
    if (kind === 'child_approval') expect(reply.approvalCard?.run_id).toBe('original-child')
    else expect(reply.approvalCard).toBeUndefined()
    expect(api.messages.value.filter(message => message.role === 'ai')).toEqual([reply])
    expect(resumed[0].signal?.aborted).toBe(true)
    expect(fetchMock.mock.calls.filter(([, init]) => init?.method === 'POST')).toHaveLength(0)
    expect(receiptReads()).toHaveLength(0)
  })

  it.each(['waiting_auth', 'unknown'])(
    'keeps %s without posting after a retired unlock event or sending password authorization',
    async expectedState => {
      sessionId.value = 'fresh'
      await api.syncSessionMessages({ required: true })
      await flushPromises()
      const originalFetch = fetchMock.getMockImplementation()!
      fetchMock.mockImplementation(async (input, init) => {
        const url = new URL(input instanceof Request ? input.url : String(input), window.location.origin)
        if (url.pathname === '/api/ai/chat/stream' && init?.method === 'POST') {
          const result = expectedState === 'unknown'
            ? { success: true, execution_state: 'unknown', requires_reconciliation: true, response: '原任务结果待核对。' }
            : { success: true, response: '' }
          return new Response(
            'data: {"type":"requires_token","token_name":"DB_WRITE_TOKEN","run_id":"waiting-original-run"}\n\n'
            + `data: ${JSON.stringify({ type: 'done', result })}\n\n`,
            { headers: { 'Content-Type': 'text/event-stream' } },
          )
        }
        return originalFetch(input, init)
      })
      localStorage.setItem('xcagi_db_read_token', 'retired-read-secret')
      localStorage.setItem('xcagi_db_write_token', 'retired-write-secret')
      const prompt = vi.fn()
      window.addEventListener('xcagi:prompt-db-write-token', prompt)
      try {
        await api.sendMessage('请核对本轮资料')
        const chatPosts = () => fetchMock.mock.calls.filter(([url, init]) =>
          String(url).includes('/api/ai/chat/stream') && init?.method === 'POST')
        expect(chatPosts()).toHaveLength(1)
        const body = JSON.parse(String(chatPosts()[0][1]?.body))
        expect(body.context.turn_id).toBeTruthy()
        expect(JSON.stringify(body)).not.toMatch(/db_read_token|db_write_token|chat_db_write_authorized|db_write_stream_resume|retired-/)
        const postsBeforeUnlock = fetchMock.mock.calls.filter(([, init]) => init?.method === 'POST').length
        window.dispatchEvent(new CustomEvent('fhd-db-write-unlocked'))
        window.dispatchEvent(new CustomEvent('fhd-db-write-unlocked'))
        await flushPromises()
        expect(chatPosts()).toHaveLength(1)
        expect(fetchMock.mock.calls.filter(([, init]) => init?.method === 'POST')).toHaveLength(postsBeforeUnlock)
        expect(prompt).not.toHaveBeenCalled()
        expect(api.messages.value.filter(message => message.role === 'ai').at(-1)?.workflowAction).toBe(expectedState)
      } finally {
        window.removeEventListener('xcagi:prompt-db-write-token', prompt)
      }
    },
  )

  it.each([
    ['waiting_auth', 'waiting_auth', '等待授权'],
    ['waiting_input', 'waiting_input', '等待补充信息'],
    ['waiting_user', 'waiting_approval', '等待确认'],
    ['waiting_approval', 'waiting_approval', '等待确认'],
    ['paused', 'paused', '暂停'],
  ])('recovers a silent waiting task after %s without submitting a decision', async (status, action, hint) => {
    taskStatus = status
    const reply = originalReply()
    await api.refreshTasks()
    await flushPromises()
    expect(reply.workflowAction).toBe(action)
    expect(reply.content).toContain(hint)
    expect(reply.recoveryTaskId).toBe('original-task')
    await vi.advanceTimersByTimeAsync(5100)
    expect(reply.workflowAction).toBe(action)
    expect(reply.content).toContain(hint)
    readReceipt = async () => terminalHistory()
    await vi.advanceTimersByTimeAsync(10_000)
    await flushPromises()
    expect(reply.workflowAction).toBe('completed')
    expect(reply.outputArtifacts).toHaveLength(1)
    expect(resumed[0].signal?.aborted).toBe(true)
    expect(fetchMock.mock.calls.filter(([, init]) => init?.method === 'POST')).toHaveLength(0)
  })

  it.each([
    ['waiting_auth', 'waiting_auth', '等待授权'],
    ['waiting_input', 'waiting_input', '等待补充信息'],
    ['waiting_user', 'waiting_approval', '等待确认'],
    ['paused', 'paused', '暂停'],
  ])('shows waiting history for %s while task refresh stalls, then recovers the same reply', async (status, action, hint) => {
    const originalFetch = fetchMock.getMockImplementation()!
    fetchMock.mockImplementation(async (input, init) => {
      if (new URL(String(input), window.location.origin).pathname === '/api/agent/tasks')
        return new Promise<Response>(() => {})
      return originalFetch(input, init)
    })
    void api.refreshTasks()
    const reply = originalReply()
    readReceipt = async () => ({ ...conversation(), active_turn: { ...conversation().active_turn, status } })
    await vi.advanceTimersByTimeAsync(5100)
    await flushPromises()
    expect(reply.workflowAction).toBe(action)
    expect(reply.content).toContain(hint)
    expect(reply.recoveryTaskId).toBe('original-task')
    readReceipt = async () => terminalHistory()
    await vi.advanceTimersByTimeAsync(10_000)
    await flushPromises()
    expect(reply.workflowAction).toBe('completed')
    expect(reply.outputArtifacts).toHaveLength(1)
    expect(resumed).toHaveLength(1)
    expect(fetchMock.mock.calls.filter(([, init]) => init?.method === 'POST')).toHaveLength(0)
  })

  it('ignores waiting history from a different active run even with a matching receipt', async () => {
    readReceipt = async () => ({ ...terminalHistory(), active_turn: {
      turn_id: 'original-turn', run_id: 'other-run', status: 'waiting_auth', message: '其他运行的授权',
    } })
    await vi.advanceTimersByTimeAsync(5100)
    expect(originalReply().content).not.toContain('其他运行的授权')
    expect(originalReply().workflowAction).not.toBe('waiting_auth')
    expect(originalReply().outputArtifacts).toBeUndefined()
  })

  it('reads a saved blocked receipt instead of leaving only the progress note', async () => {
    const reply = originalReply()
    taskStatus = 'waiting_user'
    await api.refreshTasks()
    await flushPromises()
    expect(reply.workflowAction).toBe('waiting_approval')
    expect(reply.content).toContain('等待确认')
    taskStatus = 'blocked'
    readReceipt = async () => ({ ...terminalHistory('blocked'), messages: [{
      id: 8, role: 'assistant', content: '15 题未完成，原任务已阻断。',
      metadata: { summary: { status: 'blocked', turn_id: 'original-turn' } },
    }] })
    await api.refreshTasks()
    await flushPromises()
    expect(reply.workflowAction).toBe('blocked')
    expect(reply.content).toContain('15 题未完成')
    expect(resumed[0].signal?.aborted).toBe(true)
    expect(receiptReads()).toHaveLength(1)
  })

  it('keeps one observer and receipt backoff while a blocked turn has no saved reply yet', async () => {
    const reply = originalReply()
    let resolveReceipt!: (value: unknown) => void
    readReceipt = () => new Promise(resolve => { resolveReceipt = resolve })
    taskStatus = 'blocked'
    await api.refreshTasks()
    await flushPromises()
    await api.refreshTasks()
    await flushPromises()
    expect(receiptReads()).toHaveLength(1)
    const blocked = { success: true, id: 'original', durable: true, revision: 1, messages: [],
      active_turn: { turn_id: 'original-turn', run_id: 'original-run', task_id: 'original-task', status: 'blocked' },
    }
    resolveReceipt(blocked)
    await flushPromises()
    expect(runStreams).toHaveLength(1)
    expect(resumed).toHaveLength(1)
    expect(originalReply()).toBe(reply)
    readReceipt = async () => blocked
    await api.refreshTasks()
    await vi.advanceTimersByTimeAsync(1999)
    await api.refreshTasks()
    await flushPromises()
    expect(receiptReads()).toHaveLength(1)
    await vi.advanceTimersByTimeAsync(1)
    await api.refreshTasks()
    await flushPromises()
    expect(receiptReads()).toHaveLength(2)
    readReceipt = async () => terminalHistory('blocked')
    await vi.advanceTimersByTimeAsync(3999)
    await api.refreshTasks()
    await flushPromises()
    expect(receiptReads()).toHaveLength(2)
    await vi.advanceTimersByTimeAsync(1)
    await api.refreshTasks()
    await flushPromises()
    expect(receiptReads()).toHaveLength(3)
    expect(reply.workflowAction).toBe('blocked')
    expect(reply.content).toContain('原文件交付已恢复')
    expect(runStreams).toHaveLength(1)
    expect(resumed).toHaveLength(1)
    expect(fetchMock.mock.calls.filter(([, init]) => init?.method === 'POST')).toHaveLength(0)
  })

  it.each(['blocked', 'completed'])('clears active model and tool indicators after a saved %s receipt', async status => {
    const reply = originalReply()
    runStreams[0].emit({ event_id: 'tool-start', run_id: 'original-run', event_type: 'runtime.xiaox.item.started',
      data: { item_type: 'mcpToolCall', item_id: 'tool-1', tool_id: 'elt_import', action: 'preview' } }, 'runtime.xiaox.item.started', 'tool-start')
    runStreams[0].emit({ event_id: 'model-start', run_id: 'original-run', event_type: 'runtime.model.started',
      data: { request_id: 'model-1' } }, 'runtime.model.started', 'model-start')
    resumed[0].emit({ type: 'tool_call', node_id: 'import', tool_id: 'elt_import', action: 'preview', phase: 'started', label: '核对附件' })
    await flushPromises()
    expect(reply.waitingHint).toContain('模型正在分析')
    expect(reply.liveSteps?.some(step => step.state === 'running')).toBe(true)
    taskStatus = status
    readReceipt = async () => terminalHistory(status)
    await api.refreshTasks()
    await flushPromises()
    expect(reply.workflowAction).toBe(status)
    expect(reply.content).toContain('原文件交付已恢复')
    expect(reply.waitingHint).toBeUndefined()
    expect(reply.toolProgressLabel).toBeUndefined()
    expect(reply.liveSteps?.some(step => step.state === 'running')).toBe(false)
    expect(reply.agentRunTrace?.status).toBe(status === 'completed' ? 'success' : 'blocked')
    expect(reply.agentRunTrace?.phases.some(phase => phase.status === 'running')).toBe(false)
    expect(reply.agentRunTrace?.phases.find(phase => phase.kind === 'tool')?.status).toBe('waiting')
    expect(resumed[0].signal?.aborted).toBe(true)
  })

  it('shows an evidence-backed stage summary on the original running turn without resubmitting', async () => {
    const reply = originalReply()
    const summary = '阶段性总结：已记录 1 次工具调用结束。小C正在继续原任务，业务结果尚未确认。'
    readReceipt = async () => ({
      success: true, id: 'original', durable: true, revision: 1, messages: [],
      active_turn: { turn_id: 'original-turn', run_id: 'original-run', status: 'running',
        stage_summary: summary, message: summary },
    })
    runStreams[0].emit({ event_id: 'stage-milestone', run_id: 'original-run',
      event_type: 'runtime.xiaox.item.completed', data: { item_type: 'mcpToolCall', item_id: 'tool-1', status: 'completed' },
    }, 'runtime.xiaox.item.completed', 'stage-milestone')
    await flushPromises()
    await api.refreshTasks()
    await flushPromises()
    expect(reply.content).toContain(summary)
    expect(reply.workflowAction).toBe('running')
    expect(api.messages.value.filter(message => message.role === 'ai')).toEqual([reply])
    expect(resumed).toHaveLength(1)
    expect(fetchMock.mock.calls.filter(([, init]) => init?.method === 'POST')).toHaveLength(0)
  })

  it('projects durable model and tool events onto the original chat message', async () => {
    const reply = originalReply()
    expect(runStreams).toHaveLength(1)
    const emit = (type: string, data: Record<string, unknown>, id: string) =>
      runStreams[0].emit({ event_id: id, run_id: 'original-run', event_type: type, data }, type, id)
    emit('runtime.model.started', { request_id: 'model-1' }, 'e1')
    await flushPromises()
    expect(reply.waitingHint).toContain('模型正在分析')
    emit('runtime.model.completed', { request_id: 'model-1' }, 'e1b')
    await flushPromises()
    expect(reply.waitingHint).toBeUndefined()
    expect(reply.toolProgressLabel).toContain('模型响应已完成')
    expect(reply.content).toContain('执行进展')
    expect(reply.content).toContain('小C正在分析任务')
    expect(reply.content).toContain('模型响应已完成')
    const priorBody = reply.content
    emit('runtime.model.completed', { request_id: 'model-1' }, 'e1b')
    await flushPromises()
    expect(reply.content).toBe(priorBody)
    emit('runtime.xiaox.item.started', { item_type: 'mcpToolCall', item_id: 'call-1',
      tool_id: 'excel_analysis', action: 'read' }, 'e2')
    await flushPromises()
    expect(reply.agentRunTrace?.phases).toEqual(expect.arrayContaining([
      expect.objectContaining({ kind: 'tool', status: 'running', node_id: 'call-1' }),
    ]))
    emit('runtime.xiaox.item.completed', { item_type: 'mcpToolCall', item_id: 'call-1',
      status: 'completed' }, 'e3')
    await flushPromises()
    expect(reply.agentRunTrace?.phases).toEqual(expect.arrayContaining([
      expect.objectContaining({ kind: 'tool', status: 'waiting', node_id: 'call-1' }),
    ]))
    expect(reply.content).toContain('工具调用已返回，等待后续处理')
    expect(reply.content).not.toContain('工具执行成功')
    taskStatus = 'blocked'
    readReceipt = async () => ({ ...terminalHistory('blocked'), messages: [{
      id: 8, role: 'assistant', content: '原任务核验未通过。',
      metadata: { summary: { status: 'blocked', turn_id: 'original-turn' } },
    }] })
    emit('runtime.xiaox.finished', {}, 'e4')
    await flushPromises()
    expect(reply.workflowAction).toBe('blocked')
    expect(reply.content).toContain('原任务核验未通过')
    expect(reply.content).not.toContain('执行进展')
  })

  it('reads draft versions from the original snapshot and removes them on lost access', async () => {
    const originalFetch = fetchMock.getMockImplementation()!
    const draft = {
      run_id: 'draft-child', artifact_id: 'doc1', name: '工作稿.docx', artifact_type: 'office_document',
      uri: '/api/agent/runs/draft-child/artifacts/doc1', metadata: { sha256: 'd'.repeat(64) },
      publication_status: 'draft', version: 1, previous_version: null,
    }
    let available = true
    fetchMock.mockImplementation(async (input, init) => {
      const url = new URL(input instanceof Request ? input.url : String(input), window.location.origin)
      if (url.pathname !== '/api/agent/runs/original-run') return originalFetch(input, init)
      return new Response(JSON.stringify(available
        ? { success: true, data: { run_id: 'original-run', status: 'running', draft_artifacts: [draft] } }
        : { detail: 'Not found' }), { status: available ? 200 : 404,
        headers: { 'Content-Type': 'application/json' } })
    })
    const reply = originalReply()
    const emit = (id: string) => runStreams[0].emit({
      run_id: 'original-run', event_id: id, event_type: 'artifact.attached', data: {},
    }, 'artifact.attached', id)
    emit('draft-available')
    await flushPromises()
    expect(reply.draftArtifacts).toEqual([draft])
    expect(reply.intermediateArtifacts).toEqual([])
    expect(reply.workflowAction).toBe('running')
    available = false
    emit('access-retired')
    await flushPromises()
    expect(reply.draftArtifacts).toBeUndefined()
    expect(reply.workflowAction).toBe('unknown')
    expect(reply.content).toContain('原任务已不可用')
  })

  it('advances past earlier review events on the same run without displaying them on the current turn', async () => {
    const reply = originalReply()
    const type = 'runtime.goal.verified'
    const data = { status: 'unavailable', failure_kind: 'goal_verification_context_exhausted', harness: { turn_id: 'earlier' } }
    const old = { run_id: 'original-run', event_id: 'old-review', event_type: type, data }
    runStreams[0].emit(old, type, old.event_id)
    await flushPromises()
    expect(reply.content).not.toContain('核验内容超过上下文容量')
    expect(reply.toolProgressLabel || '').not.toContain('核验内容超过上下文容量')
    const originalFetch = fetchMock.getMockImplementation()!
    fetchMock.mockImplementation(async (input, init) => {
      if (new URL(String(input), window.location.origin).pathname === '/api/agent/runs/original-run') {
        return Response.json({ success: true, data: { run_id: 'original-run', status: 'running', events: [
          { run_id: 'original-run', event_id: 'current', event_type: 'runtime.goal.verification.started', data: {} },
          old,
        ] } })
      }
      return originalFetch(input, init)
    })
    runStreams[0].emit({ run_id: 'original-run', resync_required: true }, 'stream.resync_required')
    await flushPromises()
    await vi.advanceTimersByTimeAsync(1500)
    await flushPromises()
    expect(reply.content).toContain('正在独立核对')
    expect(reply.content).not.toContain('核验内容超过上下文容量')
    expect(reply.thinkingSteps).not.toContain('核验内容超过上下文容量')
    const streams = fetchMock.mock.calls.filter(([url]) => String(url).includes('/api/agent/runs/original-run/events/stream'))
    expect(String(streams.at(-1)?.[0])).toContain('after_event_id=old-review')
  })

  it('shows capacity refusal once on the original turn after reconnect without resubmitting', async () => {
    const reply = originalReply()
    const type = 'runtime.goal.verified'
    const event = { event_id: 'capacity', run_id: 'original-run', event_type: type, data: {
      status: 'unavailable', failure_kind: 'goal_verification_context_exhausted', feedback: 'private draft',
    } }
    runStreams[0].emit(event, type, event.event_id)
    await flushPromises()
    expect(reply.content).toContain('核验内容超过上下文容量')
    runStreams[0].close()
    await vi.advanceTimersByTimeAsync(1500)
    await flushPromises()
    runStreams[1].emit(event, type, event.event_id)
    await flushPromises()
    expect(reply.content.match(/核验内容超过上下文容量/g)).toHaveLength(1)
    expect(reply.thinkingSteps).toContain('勿重复提交')
    expect(reply.content).not.toContain('private draft')
    expect(reply.workflowAction).toBe('running')
    expect(fetchMock.mock.calls.filter(([, init]) => init?.method === 'POST')).toHaveLength(0)
  })

  it('keeps interrupted model receipts on the original message across a reconnect', async () => {
    const reply = originalReply()
    const emit = (stream: number, type: string, data: Record<string, unknown>, id: string) =>
      runStreams[stream].emit({ event_id: id, run_id: 'original-run', event_type: type, data }, type, id)
    emit(0, 'runtime.model.failure', { failure_kind: 'model_stream_interrupted' }, 'broken')
    emit(0, 'runtime.model.receipt_pending', { gateway_state: 'processing' }, 'pending')
    await flushPromises()
    expect(reply.content).toContain('上游模型连接中断')
    expect(reply.content).toContain('上游仍在处理原模型请求')

    runStreams[0].close()
    await flushPromises()
    await vi.advanceTimersByTimeAsync(1500)
    await flushPromises()
    expect(runStreams).toHaveLength(2)
    const streams = fetchMock.mock.calls.filter(([url]) => String(url).includes('/api/agent/runs/original-run/events/stream'))
    expect(String(streams.at(-1)?.[0])).toContain('after_event_id=pending')
    emit(1, 'runtime.model.receipt_pending', { gateway_state: 'processing' }, 'pending')
    emit(1, 'runtime.model.reconciled', { model_request_id: 'private-id' }, 'settled')
    await flushPromises()
    expect(reply.content).toContain('已收到 3 条')
    expect(reply.content).toContain('已核对原模型请求的终态和用量')
    expect(reply.content).not.toMatch(/private-id|业务任务已完成/)
    expect(reply.workflowAction).toBe('running')
    expect(api.messages.value.filter(message => message.role === 'ai')).toEqual([reply])
    expect(fetchMock.mock.calls.filter(([, init]) => init?.method === 'POST')).toHaveLength(0)
  })

  it('resubscribes after cursor resync using the original run snapshot without replaying tools', async () => {
    const originalFetch = fetchMock.getMockImplementation()!
    fetchMock.mockImplementation(async (input, init) => {
      const url = new URL(String(input), window.location.origin)
      if (url.pathname === '/api/agent/runs/original-run') return Response.json({ success: true, data: {
        run_id: 'original-run', user_id: 'owner', message: 'Original', status: 'running', events: [
          { event_id: 'baseline', run_id: 'original-run', event_type: 'runtime.model.completed', data: { request_id: 'old' } },
          { event_id: 'pending', run_id: 'original-run', event_type: 'runtime.model.receipt_pending', data: { gateway_state: 'settling' } },
          { event_id: 'stage-1', run_id: 'original-run', event_type: 'runtime.xiaox.turn.completed',
            data: { protocol: 'xiaox.lifecycle.v1', stage_summary: '阶段性总结：原轮次已结束。', harness: { turn_id: 'original-turn' } } },
        ],
      } })
      return originalFetch(input, init)
    })
    const reply = originalReply()
    runStreams[0].emit({ run_id: 'original-run', resync_required: true }, 'stream.resync_required')
    await flushPromises()
    await vi.advanceTimersByTimeAsync(1500)
    await flushPromises()
    expect(runStreams).toHaveLength(2)
    const requests = fetchMock.mock.calls.filter(([url]) => String(url).includes('/api/agent/runs/original-run/events/stream'))
    expect(String(requests.at(-1)?.[0])).toContain('after_event_id=stage-1')
    expect(reply.thinkingSteps).toContain('阶段性总结：原轮次已结束。')
    expect(reply.content).toContain('上游正在结算')
    runStreams[1].emit({ event_id: 'stage-1', run_id: 'original-run', event_type: 'runtime.xiaox.turn.completed',
      data: { protocol: 'xiaox.lifecycle.v1', stage_summary: '阶段性总结：原轮次已结束。', harness: { turn_id: 'original-turn' } } }, 'runtime.xiaox.turn.completed', 'stage-1')
    await flushPromises()
    expect(reply.thinkingSteps?.split('阶段性总结：原轮次已结束。')).toHaveLength(2)
    expect(resumed).toHaveLength(1)
    expect(fetchMock.mock.calls.filter(([, init]) => init?.method === 'POST')).toHaveLength(0)
    // The old model event builds the baseline trace but is not a new live hint.
    expect(reply.toolProgressLabel).not.toBe('模型响应已完成')
    expect(reply.content).toContain('1. 模型响应已完成')
    runStreams[1].emit({ event_id: 'next', run_id: 'original-run', event_type: 'runtime.model.started', data: { request_id: 'new' } }, 'runtime.model.started', 'next')
    await flushPromises()
    expect(reply.waitingHint).toContain('模型正在分析')
    expect(reply.content).toContain('已收到 4 条')
    expect(reply.content).toContain('4. 小C正在分析任务')
  })

  it('reconnects from the last accepted event after a stalled cursor snapshot without a new turn', async () => {
    const originalFetch = fetchMock.getMockImplementation()!
    let finish!: (value: Response) => void
    let signal: AbortSignal | null | undefined
    let pending = true
    fetchMock.mockImplementation(async (input, init) => {
      const url = new URL(String(input), window.location.origin)
      if (pending && url.pathname === '/api/agent/runs/original-run') {
        pending = false
        signal = init?.signal
        return new Promise(resolve => { finish = resolve })
      }
      return originalFetch(input, init)
    })
    const reply = originalReply()
    runStreams[0].emit({ event_id: 'known', run_id: 'original-run', event_type: 'runtime.model.started',
      data: { request_id: 'first' } }, 'runtime.model.started', 'known')
    await flushPromises()
    runStreams[0].emit({ run_id: 'original-run', resync_required: true }, 'stream.resync_required')
    await flushPromises()
    await vi.advanceTimersByTimeAsync(9_500)
    await flushPromises()
    expect(signal?.aborted).toBe(true)
    expect(runStreams).toHaveLength(2)
    const requests = fetchMock.mock.calls.filter(([url]) => String(url).includes('/original-run/events/stream'))
    expect(String(requests.at(-1)?.[0])).toContain('after_event_id=known')
    finish(Response.json({ success: true, data: { run_id: 'original-run', status: 'completed', events: [] } }))
    await flushPromises()
    runStreams[1].emit({ event_id: 'next', run_id: 'original-run', event_type: 'runtime.model.started',
      data: { request_id: 'second' } }, 'runtime.model.started', 'next')
    await flushPromises()
    expect(reply.content).toContain('已收到 2 条')
    expect(resumed).toHaveLength(1)
    expect(fetchMock.mock.calls.filter(([, init]) => init?.method === 'POST')).toHaveLength(0)
  })

  it('does not lose the accepted cursor when a rejected snapshot contains stale events', async () => {
    const originalFetch = fetchMock.getMockImplementation()!
    fetchMock.mockImplementation(async (input, init) => {
      const url = new URL(String(input), window.location.origin)
      if (url.pathname === '/api/agent/runs/original-run') return Response.json({ success: false, data: {
        run_id: 'original-run', status: 'running',
        events: [{ event_id: 'stale', run_id: 'original-run', event_type: 'runtime.model.started', data: {} }],
      } })
      return originalFetch(input, init)
    })
    runStreams[0].emit({ event_id: 'known', run_id: 'original-run', event_type: 'runtime.model.started',
      data: { request_id: 'first' } }, 'runtime.model.started', 'known')
    await flushPromises()
    runStreams[0].emit({ run_id: 'original-run', resync_required: true }, 'stream.resync_required')
    await flushPromises()
    await vi.advanceTimersByTimeAsync(1500)
    await flushPromises()
    const streams = fetchMock.mock.calls.filter(([url]) => String(url).includes('/original-run/events/stream'))
    expect(String(streams.at(-1)?.[0])).toContain('after_event_id=known')
  })

  it.each([403, 404, 410])('stops a cursor refresh on HTTP %i without polling an unavailable run', async status => {
    const originalFetch = fetchMock.getMockImplementation()!
    fetchMock.mockImplementation(async (input, init) => {
      const url = new URL(String(input), window.location.origin)
      if (url.pathname === '/api/agent/runs/original-run') return Response.json({ success: false }, { status })
      return originalFetch(input, init)
    })
    const reply = originalReply()
    runStreams[0].emit({ run_id: 'original-run', resync_required: true }, 'stream.resync_required')
    await flushPromises()
    await vi.advanceTimersByTimeAsync(3000)
    await flushPromises()
    expect(runStreams).toHaveLength(1)
    expect(reply.workflowAction).toBe(status === 403 ? 'waiting_auth' : 'unknown')
    expect(fetchMock.mock.calls.filter(([, init]) => init?.method === 'POST')).toHaveLength(0)
  })

  it('aborts a cursor resync read on unmount and never restarts the old subscription', async () => {
    const originalFetch = fetchMock.getMockImplementation()!
    let resolveSnapshot!: (value: Response) => void
    let signal: AbortSignal | null | undefined
    fetchMock.mockImplementation(async (input, init) => {
      const url = new URL(String(input), window.location.origin)
      if (url.pathname === '/api/agent/runs/original-run') {
        signal = init?.signal
        return new Promise(resolve => { resolveSnapshot = resolve })
      }
      return originalFetch(input, init)
    })
    runStreams[0].emit({ run_id: 'original-run', resync_required: true }, 'stream.resync_required')
    await flushPromises()
    wrapper.unmount()
    expect(signal?.aborted).toBe(true)
    resolveSnapshot(Response.json({ success: true, data: { run_id: 'original-run', status: 'running', events: [] } }))
    await flushPromises()
    await vi.advanceTimersByTimeAsync(2000)
    await flushPromises()
    expect(runStreams).toHaveLength(1)
    expect(fetchMock.mock.calls.filter(([, init]) => init?.method === 'POST')).toHaveLength(0)
  })

  it('reads the original turn receipt when the task finishes and ignores another turn receipt', async () => {
    const reply = originalReply()
    readReceipt = async () => ({
      success: true, id: 'original', durable: true, revision: 1,
      turn_receipt: { turn_id: 'original-turn', run_id: 'original-run', status: 'completed', message_id: 8, message: '原会话保存的完成回执' },
      messages: [
        { id: 8, role: 'assistant', content: '原会话保存的完成回执', metadata: { summary: { turn_id: 'original-turn', success: true } } },
        { id: 9, role: 'assistant', content: '别的轮次', metadata: { summary: { turn_id: 'other-turn', success: true } } },
      ],
    })
    taskStatus = 'completed'
    await api.refreshTasks()
    await vi.waitFor(() => expect(reply.workflowAction).toBe('completed'))
    expect(reply.content).toContain('原会话保存的完成回执')
    expect(reply.content).not.toContain('别的轮次')
    expect(receiptReads()).toHaveLength(1)
    expect(resumed[0].signal?.aborted).toBe(true)
  })

  it.each(['missing', 'unavailable'])('keeps the business outcome unknown when the terminal task receipt is %s', async mode => {
    const reply = originalReply()
    readReceipt = async () => {
      if (mode === 'unavailable') throw new TypeError('connection unavailable')
      return { success: true, turn_receipt: { turn_id: 'other-turn', run_id: 'other-run', status: 'completed', message: '不能使用别的轮次回执' } }
    }
    taskStatus = 'completed'
    await api.refreshTasks()
    await vi.waitFor(() => expect(reply.workflowAction).toBe('unknown'))
    expect(reply.content).toContain(mode === 'missing' ? '原会话或任务回执已改变' : '业务结果请在原任务中核对')
    expect(reply.content).not.toContain('不能使用别的轮次回执')
    expect(resumed[0].signal?.aborted).toBe(mode === 'missing')
  })

  it.each(['switch', 'unmount', 'account', 'stop'])('isolates a late receipt after a session %s', async action => {
    const reply = originalReply()
    let resolveReceipt!: (value: unknown) => void
    readReceipt = () => new Promise(resolve => { resolveReceipt = resolve })
    taskStatus = 'completed'
    await api.refreshTasks()
    await vi.waitFor(() => expect(receiptReads()).toHaveLength(1))
    // A second task update while the read is pending must not issue another read.
    await api.refreshTasks()
    await flushPromises()
    expect(receiptReads()).toHaveLength(1)
    if (action === 'switch') {
      sessionId.value = 'new-session'
      await api.syncSessionMessages({ required: true })
    } else if (action === 'account') productReadAccountEpoch.value++
    else if (action === 'stop') api.stopReply()
    else wrapper.unmount()
    expect(resumed[0].signal?.aborted).toBe(true)
    resolveReceipt({ success: true, turn_receipt: { turn_id: 'original-turn', run_id: 'original-run', status: 'completed', message: '迟到的旧回执' } })
    await flushPromises()
    expect(reply.workflowAction).not.toBe('completed')
    expect(reply.content).not.toContain('迟到的旧回执')
    if (action === 'switch') {
      expect(api.messages.value.some(message => message.content.includes('请求 new-session'))).toBe(true)
      expect(api.messages.value.some(message => message.content.includes('迟到的旧回执'))).toBe(false)
    }
    expect(resumed).toHaveLength(1)
  })
})
