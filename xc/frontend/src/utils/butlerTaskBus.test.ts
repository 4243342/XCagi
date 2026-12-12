import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { publishButlerTask } from './butlerTaskBus'
import { productReadAccountEpoch } from './productReadAccountScope'

const { post, confirm } = vi.hoisted(() => ({ post: vi.fn(), confirm: vi.fn() }))
vi.mock('@/api/core', () => ({ default: { post } }))
vi.mock('@/utils/appDialog', () => ({ appConfirm: confirm }))

const task = { employeeId: 'emp', employeeName: '订单员', brief: '核对进度', inputData: { order: 'A' } }

describe('desktop butler receipt', () => {
  beforeEach(() => { vi.resetAllMocks(); confirm.mockResolvedValue(true) })
  afterEach(() => vi.useRealTimers())

  it('sends the reviewed task to the original butler exactly once and displays the conversation', async () => {
    post.mockResolvedValue({ conversation_id: 17, text: '待核对', tool_calls: [] })
    const result = await publishButlerTask(task)
    expect(confirm).toHaveBeenCalledWith(expect.stringContaining('费用'), expect.any(Object))
    expect(post).toHaveBeenCalledOnce()
    expect(post).toHaveBeenCalledWith('/api/xcmax/market-proxy/agent/butler/chat/analysis',
      expect.objectContaining({ request_id: expect.any(String), messages: [
        { role: 'user', content: expect.stringContaining('核对进度') },
      ] }), expect.objectContaining({ signal: expect.any(AbortSignal), retry: false, authRetried: true }))
    expect(result).toContain('#17')
    expect(result).toContain('待核对')
  })

  it.each(['cancel', 'switch', 'leave'])('does not send after %s while confirming', async mode => {
    confirm.mockResolvedValue(mode !== 'cancel')
    const pending = publishButlerTask(task, () => mode !== 'leave')
    if (mode === 'switch') productReadAccountEpoch.value++
    expect(await pending).toBeNull()
    expect(post).not.toHaveBeenCalled()
  })

  it.each([{}, { text: 'completed' }, { conversation_id: 0, text: 'completed' },
    { success: false, conversation_id: 1, text: 'completed' },
    { conversation_id: 2, text: 'completed', capability_receipts: [{ result: { success: false } }] },
    { conversation_id: 1, text: 'completed', tool_calls: [{ name: 'click' }] },
  ])('does not present an incomplete response as executed %j', async response => {
    post.mockResolvedValue(response)
    await expect(publishButlerTask(task)).rejects.toThrow('核对')
    expect(post).toHaveBeenCalledOnce()
  })

  it('leaves a timed out command unconfirmed without replay', async () => {
    vi.useFakeTimers()
    post.mockReturnValue(new Promise(() => {}))
    const failed = vi.fn()
    void publishButlerTask(task).catch(failed)
    await vi.advanceTimersByTimeAsync(210_000)
    expect(failed).toHaveBeenCalledWith(expect.objectContaining({ message: expect.stringContaining('勿重复') }))
    expect(post).toHaveBeenCalledOnce()
    expect(post.mock.calls[0][2].signal.aborted).toBe(true)
  })
})
