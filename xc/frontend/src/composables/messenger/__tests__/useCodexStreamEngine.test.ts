import { afterEach, describe, expect, it, vi } from 'vitest'
import { nextTick, ref } from 'vue'
import { useCodexStreamEngine } from '../useCodexStreamEngine'

afterEach(() => vi.useRealTimers())
const engine = () => useCodexStreamEngine({
  codexMessages: ref([]), codexScrollEl: ref(null), activeSystemEntry: ref(null), fetchActiveSuperMessages: async () => [],
})

describe('completed super-employee replies', () => {
  it('does not pull a reader away from earlier messages when a completed result appears', async () => {
    const el = { scrollTop: 120, scrollHeight: 1000, clientHeight: 200 } as HTMLElement
    const stream = useCodexStreamEngine({ codexMessages: ref([]), codexScrollEl: ref(el), activeSystemEntry: ref(null), fetchActiveSuperMessages: async () => [] })
    stream.startCodexTypewriter({ body: '结果'.repeat(10000), active: false })
    await nextTick()
    expect(el.scrollTop).toBe(120)
    el.scrollTop = 800
    stream.startCodexTypewriter({ body: '完整结果'.repeat(10000), active: false })
    await nextTick()
    expect(el.scrollTop).toBe(1000)
  })
  it.each([1000, 5000, 10000, 20000])('makes all %s characters readable without an animation tick', (length) => {
    vi.useFakeTimers()
    const stream = engine()
    const body = '测'.repeat(length)
    stream.startCodexTypewriter({ body, messageId: 'result', active: false, reset: true })
    expect(stream.codexStreamBody.value).toBe(body)
    expect(stream.codexStreamActive.value).toBe(false)
    expect(vi.getTimerCount()).toBe(0)
  })

  it('replaces live progress and retires its timer when the matching result arrives', async () => {
    vi.useFakeTimers()
    const stream = engine()
    stream.startCodexTypewriter({ body: '正在执行'.repeat(100), requestId: 'r1', active: true })
    await vi.advanceTimersByTimeAsync(34)
    expect(vi.getTimerCount()).toBe(1)
    const body = '完整结果'.repeat(5000)
    expect(stream.syncCodexStreamFromMessages([
      { id: 'result', role: 'assistant', kind: 'codex_result', body, created_at: 'now', dispatch_request_id: 'r1' },
    ], 'r1')).toBe(false)
    expect(stream.codexStreamBody.value).toBe(body)
    expect(stream.codexStreamMessageId.value).toBe('result')
    expect(stream.codexStreamActive.value).toBe(false)
    expect(vi.getTimerCount()).toBe(0)
  })
})

describe('multi-device task progress', () => {
  const dispatcher = {
    id: 'd', role: 'system' as const, kind: 'dispatcher', dispatch_request_id: 'original',
    task_id: 'task', created_at: 'now', body: '任务运行中，进度 50%',
  }
  const partial = {
    ...dispatcher, role: 'assistant' as const, id: 'partial', subtask_id: 'one',
    kind: 'codex_result', body: '第一台设备已完成', status: 'completed',
  }

  it.each(['dispatch_pending', 'dispatch_unknown', 'dispatching'])(
    'keeps an incomplete dispatch open on reload even if a remote parent completed (%s)', status => {
      vi.useFakeTimers()
      const stream = engine()
      const snapshot = [
        { ...dispatcher, status, task_status: 'completed', body: '部分设备待核对' },
        { ...partial, task_status: 'completed' },
      ]
      expect(stream.syncCodexStreamFromMessages(snapshot)).toBe(true)
      expect(stream.syncCodexStreamFromMessages(snapshot, 'original')).toBe(true)
      expect(stream.codexStreamRequestId.value).toBe('original')
      expect(stream.codexStreamBody.value).toContain('待核对')
      stream.stopCodexTypewriter(true)
    },
  )

  it('keeps checking a running parent and only settles on the final result', () => {
    vi.useFakeTimers()
    const stream = engine()
    const snapshot = [{ ...dispatcher, task_status: 'running' }, { ...partial, task_status: 'running' }]
    expect(stream.syncCodexStreamFromMessages(snapshot, 'original')).toBe(true)
    expect(stream.codexStreamMessageId.value).not.toBe('partial')
    expect(stream.syncCodexStreamFromMessages([
      { ...dispatcher, task_status: 'completed' },
      partial,
      { ...partial, id: 'last', subtask_id: 'two', body: '全部完成', task_status: 'completed' },
    ], 'original')).toBe(false)
    expect(stream.codexStreamBody.value).toBe('全部完成')
  })

  it('keeps checking when only one subtask remains on the history page', () => {
    vi.useFakeTimers()
    const stream = engine()
    expect(stream.syncCodexStreamFromMessages([{ ...partial, task_status: 'running' }], 'original')).toBe(true)
    stream.stopCodexTypewriter(true)
  })

  it('shows cancellation even when an earlier subtask returned successfully', () => {
    const stream = engine()
    const rows = [{ ...dispatcher, task_status: 'cancelled' }, partial]
    expect(stream.syncCodexStreamFromMessages(rows, 'original')).toBe(false)
    expect(stream.codexStreamBody.value).toContain('已取消')
    expect(stream.codexStreamActive.value).toBe(false)
  })
})
