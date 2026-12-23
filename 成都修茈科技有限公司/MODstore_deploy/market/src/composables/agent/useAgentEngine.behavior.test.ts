import { createPinia, setActivePinia } from 'pinia'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { useAgentStore } from '../../stores/agent'
import { useAuthStore } from '../../stores/auth'
import { xiaocLifeApi, type XiaoCLifeState } from '../../application/xiaocLifeApi'
import type { AgentSkill, LLMToolCall, SkillResult } from '../../types/agent'
import { useAgentEngine } from './useAgentEngine'

const mocks = vi.hoisted(() => {
  const successful = (message: string): Promise<SkillResult> => Promise.resolve({ success: true, message })
  return {
    agentButlerChat: vi.fn(),
    matchByIntent: vi.fn(),
    getById: vi.fn(),
    serializeVisibleDom: vi.fn(() => 'visible controls'),
    getPageContext: vi.fn(() => 'page context'),
    captureViewport: vi.fn(),
    executor: {
      navigate: vi.fn(() => successful('navigated')),
      click: vi.fn(() => successful('clicked')),
      fill: vi.fn(() => successful('filled')),
      select: vi.fn(() => successful('selected')),
      scroll: vi.fn(() => successful('scrolled')),
      read: vi.fn(() => successful('read page')),
      enhanceCurrentPage: vi.fn(() => successful('enhanced')),
    },
  }
})

vi.mock('vue-router', () => ({
  useRouter: () => ({ push: vi.fn() }),
  useRoute: () => ({ fullPath: '/workbench/mod/testmod', name: 'mod-authoring' }),
}))

vi.mock('../../api', () => ({
  api: { agentButlerChat: mocks.agentButlerChat },
}))

vi.mock('../../utils/agent/agentSkillRegistry', () => ({
  skillRegistry: {
    matchByIntent: mocks.matchByIntent,
    getById: mocks.getById,
  },
}))

vi.mock('../../utils/agent/pageSerializer', () => ({
  serializeVisibleDom: mocks.serializeVisibleDom,
}))

vi.mock('./useActionExecutor', () => ({
  useActionExecutor: () => mocks.executor,
}))

vi.mock('./usePageAnalyzer', () => ({
  usePageAnalyzer: () => ({ getPageContext: mocks.getPageContext }),
}))

vi.mock('../../utils/agent/screenshotCapture', () => ({
  captureViewport: mocks.captureViewport,
}))

function tool(name: string, args: Record<string, unknown> = {}): LLMToolCall {
  return { id: `tool-${name}`, name, args }
}

function latestReply(): string | undefined {
  const { messages } = useAgentStore()
  return messages[messages.length - 1]?.content
}

describe('useAgentEngine behavior', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
    document.title = 'Market test'
    mocks.matchByIntent.mockReset().mockReturnValue(null)
    mocks.getById.mockReset().mockReturnValue(undefined)
    mocks.agentButlerChat.mockReset().mockResolvedValue({ text: 'LLM reply', tool_calls: [] })
    mocks.captureViewport.mockResolvedValue({
      ok: true,
      kind: 'image',
      dataUrl: 'data:image/png;base64,capture',
    })
  })

  it('管理端 L2 拒绝多工具批次，L1 也不能经离线技能绕过限制', async () => {
    const auth = useAuthStore()
    auth.user = { id: 11, username: 'admin', is_admin: true }
    auth.currentMode = 'admin'
    const read = vi.spyOn(xiaocLifeApi, 'read').mockResolvedValue({ scope: 'enterprise', level: 2 } as XiaoCLifeState)
    mocks.agentButlerChat.mockResolvedValue({ tool_calls: [tool('navigate', { name: 'plans' }), tool('click', { selector: '#buy' })] })
    const engine = useAgentEngine()
    await engine.handleInput('执行两个操作')
    expect(mocks.executor.navigate).not.toHaveBeenCalled()
    expect(mocks.executor.click).not.toHaveBeenCalled()
    expect(latestReply()).toContain('多步骤')
    const execute = vi.fn(async () => ({ success: true, message: 'should not run' }))
    mocks.matchByIntent.mockReturnValue({ id: 'builtin:navigate', execute } as unknown as AgentSkill)
    read.mockResolvedValue({ scope: 'enterprise', level: 1 } as XiaoCLifeState)
    mocks.agentButlerChat.mockResolvedValue({ text: '当前为对话模式，可以为你说明页面入口。', tool_calls: [] })
    await engine.handleInput('打开页面')
    expect(execute).not.toHaveBeenCalled()
    expect(latestReply()).toContain('可以为你说明页面入口')
  })

  it('ignores empty input and executes an offline skill without calling the LLM', async () => {
    const execute = vi.fn(async () => ({
      success: true,
      message: 'offline result',
      assistantReply: 'offline reply',
    }))
    mocks.matchByIntent.mockReturnValue({ execute } as unknown as AgentSkill)
    const engine = useAgentEngine()

    await engine.handleInput('   ')
    expect(useAgentStore().messages).toHaveLength(0)

    await engine.handleInput('run local skill')
    expect(execute).toHaveBeenCalledOnce()
    expect(mocks.agentButlerChat).not.toHaveBeenCalled()
    expect(latestReply()).toBe('offline reply')
    expect(useAgentStore().mode).toBe('idle')
  })

  it('builds text and uploaded-image LLM requests and persists the conversation id', async () => {
    mocks.agentButlerChat
      .mockResolvedValueOnce({ text: 'plain answer', conversation_id: 42 })
      .mockResolvedValueOnce({ text: 'image answer', tool_calls: [] })
    const engine = useAgentEngine()

    await engine.handleInput('plain request')
    const firstPayload = mocks.agentButlerChat.mock.calls[0]?.[0]
    expect(firstPayload.request_id).toBe(useAgentStore().messages[0].id)
    expect(firstPayload.messages[0].role).toBe('system')
    expect(firstPayload.messages.at(-1)).toEqual({ role: 'user', content: 'plain request' })
    expect(useAgentStore().currentConversationId).toBe(42)
    expect(latestReply()).toBe('plain answer')

    await engine.handleInput('', { imageDataUrl: ' data:image/png;base64,upload ' })
    const secondPayload = mocks.agentButlerChat.mock.calls[1]?.[0]
    expect(secondPayload.request_id).toBeTruthy()
    expect(secondPayload.request_id).not.toBe(firstPayload.request_id)
    expect(secondPayload.messages.at(-1).content).toEqual([
      { type: 'text', text: '[图片]' },
      { type: 'image_url', image_url: { url: 'data:image/png;base64,upload', detail: 'low' } },
    ])
    expect(latestReply()).toBe('image answer')
  })

  it('captures a requested screenshot and reports an unavailable capture before calling the model', async () => {
    const engine = useAgentEngine()
    await engine.handleInput('inspect screenshot', { withScreenshot: true })
    expect(mocks.captureViewport).toHaveBeenCalledOnce()
    expect(mocks.agentButlerChat.mock.calls[0]?.[0].messages.at(-1).content).toEqual([
      { type: 'text', text: 'inspect screenshot' },
      { type: 'image_url', image_url: { url: 'data:image/png;base64,capture', detail: 'low' } },
    ])

    mocks.captureViewport.mockRejectedValueOnce(new Error('capture unavailable'))
    await engine.handleInput('inspect the missing screenshot', { withScreenshot: true })
    expect(mocks.agentButlerChat).toHaveBeenCalledOnce()
    expect(latestReply()).toContain('页面截图未取得')
    expect(useAgentStore().mode).toBe('error')
  })

  it.each([
    { ok: false, message: 'capture blocked', textFallback: 'page summary' },
    { ok: true, kind: 'text-snapshot', dataUrl: 'data:application/json;base64,summary' },
    { ok: true, kind: 'image', dataUrl: '' },
  ])('does not substitute text or an empty image for an explicitly requested screenshot: %j', async (capture) => {
    mocks.captureViewport.mockResolvedValueOnce(capture)
    await useAgentEngine().handleInput('read this screenshot', { withScreenshot: true })
    expect(mocks.agentButlerChat).not.toHaveBeenCalled()
    expect(latestReply()).toContain('页面截图未取得')
    expect(useAgentStore().isLoading).toBe(false)
  })

  it.each([
    ['navigate', { route: 'plans' }, 'navigate'],
    ['click', { selector: '#buy' }, 'click'],
    ['fill', { selector: '#name', value: 'Ada' }, 'fill'],
    ['select', { selector: '#tier', value: 'pro' }, 'select'],
    ['scroll', { direction: 'down' }, 'scroll'],
    ['read', {}, 'read'],
    ['enhance_current_page', { brief: 'improve it' }, 'enhanceCurrentPage'],
  ] as const)('dispatches the %s tool to its executor', async (name, args, executorName) => {
    mocks.agentButlerChat.mockResolvedValueOnce({ text: '', tool_calls: [tool(name, args)] })
    await useAgentEngine().handleInput(`invoke ${name}`)

    expect(mocks.executor[executorName]).toHaveBeenCalledOnce()
    expect(latestReply()).toBe(
      name === 'navigate'
        ? 'navigated'
        : name === 'click'
          ? 'clicked'
          : name === 'fill'
            ? 'filled'
            : name === 'select'
              ? 'selected'
              : name === 'scroll'
                ? 'scrolled'
                : name === 'read'
                  ? 'read page'
                  : 'enhanced',
    )
    expect(useAgentStore().mode).toBe('idle')
  })

  it('executes a registered E-Skill and reports unknown tools', async () => {
    const execute = vi.fn(async () => ({ success: true, message: 'skill result' }))
    mocks.getById.mockReturnValueOnce({ execute } as unknown as AgentSkill)
    mocks.agentButlerChat
      .mockResolvedValueOnce({ text: '', tool_calls: [tool('custom:skill', { value: 1 })] })
      .mockResolvedValueOnce({ text: '', tool_calls: [tool('missing:tool')] })
    const engine = useAgentEngine()

    await engine.handleInput('custom operation')
    expect(execute).toHaveBeenCalledWith(
      expect.objectContaining({
        route: '/workbench/mod/testmod',
        pageSummary: 'page context',
      }),
      { value: 1 },
    )
    expect(latestReply()).toBe('skill result')

    await engine.handleInput('unknown operation')
    expect(latestReply()).toBe('未知工具：missing:tool')
  })

  it('keeps a failed conversation available for a real model retry without error text in its history', async () => {
    const execute = vi.fn(async () => ({ success: true, message: 'fallback result' }))
    mocks.agentButlerChat.mockRejectedValueOnce(new Error('offline')).mockResolvedValueOnce({ text: 'recovered reply' })
    mocks.matchByIntent.mockReturnValue({ execute } as unknown as AgentSkill)
    const engine = useAgentEngine()
    const store = useAgentStore()
    store.currentConversationId = 9

    await engine.handleInput('fallback-capable request')
    expect(latestReply()).toBe('出错了：offline')
    expect(execute).not.toHaveBeenCalled()

    await engine.handleInput('retry our conversation')
    expect(latestReply()).toBe('recovered reply')
    expect(mocks.agentButlerChat.mock.calls[1]?.[0].conversation_id).toBe(9)
    expect(
      mocks.agentButlerChat.mock.calls[1]?.[0].messages.some((message: { content: string }) => message.content.includes('offline')),
    ).toBe(false)
  })

  it.each(['receipt', 'error'] as const)('拒绝账号 A 切换后的迟到 %s，不在 B 账号执行工具或兜底', async (outcome) => {
    const auth = useAuthStore()
    auth.user = { id: 11, username: 'A', is_admin: false }
    let resolve!: (value: unknown) => void
    let reject!: (reason: Error) => void
    mocks.agentButlerChat.mockImplementationOnce(() => new Promise((yes, no) => { resolve = yes; reject = no }))
    const fallback = vi.fn(async () => ({ success: true, message: 'old fallback' }))
    mocks.matchByIntent.mockReturnValueOnce(null).mockReturnValue({ execute: fallback } as unknown as AgentSkill)
    const store = useAgentStore()
    const pending = useAgentEngine().handleInput('private A request')
    auth.user = { id: 22, username: 'B', is_admin: false }
    if (outcome === 'error') reject(new Error('old request failed'))
    else resolve({ conversation_id: 99, text: 'private A result', tool_calls: [tool('navigate', { name: 'plans' })] })
    await pending
    expect(mocks.executor.navigate).not.toHaveBeenCalled()
    expect(fallback).not.toHaveBeenCalled()
    expect(store.messages).toEqual([])
    expect(store.currentConversationId).toBeNull()
  })

  it('清空后新对话的等待状态不受旧工具回执影响', async () => {
    const resolvers: ((value: unknown) => void)[] = []
    mocks.agentButlerChat.mockImplementation(() => new Promise((resolve) => { resolvers.push(resolve) }))
    const engine = useAgentEngine()
    const store = useAgentStore()
    const old = engine.handleInput('old request')
    store.clearMessages()
    const next = engine.handleInput('new request')
    resolvers[0]({ conversation_id: 10, tool_calls: [tool('navigate', { name: 'plans' })] })
    await old
    const stillWaiting = store.isLoading
    const oldConversationLeaked = store.currentConversationId
    resolvers[1]({ conversation_id: 20, text: 'new answer' })
    await next
    expect(mocks.executor.navigate).not.toHaveBeenCalled()
    expect(stillWaiting).toBe(true)
    expect(oldConversationLeaked).toBeNull()
    expect(store.currentConversationId).toBe(20)
    expect(store.messages.map((message) => message.content)).toEqual(['new request', 'new answer'])
  })

  it('stops a stalled capture before it can send anything and accepts a new question', async () => {
    let finish!: (value: unknown) => void
    mocks.captureViewport.mockReturnValueOnce(new Promise((resolve) => { finish = resolve }))
    const engine = useAgentEngine()
    const store = useAgentStore()
    const pending = engine.handleInput('inspect', { withScreenshot: true })
    await vi.waitFor(() => expect(mocks.captureViewport).toHaveBeenCalledOnce())
    const options = mocks.captureViewport.mock.calls[0][0]
    store.stopRequest()
    await pending
    expect(options.signal.aborted).toBe(true)
    expect(options.enableCache).toBe(false)
    expect(mocks.agentButlerChat).not.toHaveBeenCalled()
    await engine.handleInput('next question')
    finish({ ok: true, kind: 'image', dataUrl: 'data:image/png;base64,obsolete' })
    await Promise.resolve()
    expect(latestReply()).toBe('LLM reply')
    expect(mocks.agentButlerChat).toHaveBeenCalledOnce()
  })

  it('releases the turn on capture timeout without sending text or reusing a late screenshot', async () => {
    vi.useFakeTimers()
    try {
      let finish!: (value: unknown) => void
      mocks.captureViewport.mockReturnValueOnce(new Promise((resolve) => { finish = resolve }))
      const store = useAgentStore()
      const engine = useAgentEngine()
      const pending = engine.handleInput('inspect', { withScreenshot: true })
      await vi.waitFor(() => expect(mocks.captureViewport).toHaveBeenCalledOnce())
      await vi.advanceTimersByTimeAsync(30_000)
      expect(store.isLoading).toBe(false)
      await pending
      expect(store.requestController).toBeNull()
      expect(mocks.captureViewport.mock.calls[0][0].signal.aborted).toBe(true)
      expect(latestReply()).toContain('截图超时')
      expect(mocks.agentButlerChat).not.toHaveBeenCalled()
      await engine.handleInput('retake', { withScreenshot: true })
      finish({ ok: true, kind: 'image', dataUrl: 'data:image/png;base64,late' })
      await vi.advanceTimersByTimeAsync(1)
      expect(latestReply()).toBe('LLM reply')
      expect(mocks.agentButlerChat).toHaveBeenCalledOnce()
      expect(vi.getTimerCount()).toBe(0)
    } finally {
      vi.useRealTimers()
    }
  })

  it('截图等待期间切账号，不把旧页面和问题发送到新账号', async () => {
    const auth = useAuthStore()
    auth.user = { id: 11, username: 'A', is_admin: false }
    let finish!: (value: unknown) => void
    mocks.captureViewport.mockImplementationOnce(() => new Promise((resolve) => { finish = resolve }))
    const pending = useAgentEngine().handleInput('private page A', { withScreenshot: true })
    await vi.waitFor(() => expect(mocks.captureViewport).toHaveBeenCalledOnce())
    auth.user = { id: 22, username: 'B', is_admin: false }
    finish({ ok: true, kind: 'image', dataUrl: 'data:image/png;base64,private-A' })
    await pending
    expect(mocks.agentButlerChat).not.toHaveBeenCalled()
    expect(useAgentStore().messages).toEqual([])
  })

  it('停止接收后保留结果未知提示，迟到工具不执行也不宣称完成', async () => {
    let finish!: (value: unknown) => void
    mocks.agentButlerChat.mockImplementationOnce(() => new Promise((resolve) => { finish = resolve }))
    const engine = useAgentEngine()
    const store = useAgentStore()
    const pending = engine.handleInput('original request')
    store.stopRequest()
    const stoppedReply = store.messages[store.messages.length - 1]
    finish({ conversation_id: 99, text: 'completed', tool_calls: [tool('navigate', { name: 'plans' })] })
    await pending
    expect(mocks.executor.navigate).not.toHaveBeenCalled()
    expect(store.messages[store.messages.length - 1]).toEqual(stoppedReply)
    expect(stoppedReply?.content).toContain('结果尚未确认')
    expect(store.currentConversationId).toBeNull()
    expect(store.isLoading).toBe(false)
  })

  it('surfaces preprocessing errors and resets loading state', async () => {
    mocks.serializeVisibleDom.mockImplementationOnce(() => {
      throw new Error('DOM failed')
    })
    const engine = useAgentEngine()
    await engine.handleInput('trigger preprocessing')

    expect(latestReply()).toBe('出错了：DOM failed')
    expect(useAgentStore().mode).toBe('error')
    expect(useAgentStore().isLoading).toBe(false)
  })

  it('sends each user turn once and keeps loading placeholders out of model history', async () => {
    const engine = useAgentEngine()
    await engine.handleInput('first question')
    expect(mocks.agentButlerChat.mock.calls[0]?.[0].messages.slice(1)).toEqual([{ role: 'user', content: 'first question' }])
    await engine.handleInput('second question')
    expect(mocks.agentButlerChat.mock.calls[1]?.[0].messages.slice(1)).toEqual([
      { role: 'user', content: 'first question' },
      { role: 'assistant', content: 'LLM reply' },
      { role: 'user', content: 'second question' },
    ])
  })

  it('reuses a preinserted turn without repeating its user message', async () => {
    const store = useAgentStore()
    store.addMessage({ id: 'existing-user', role: 'user', content: 'already inserted', timestamp: 1 })
    store.addMessage({ id: 'existing-reply', role: 'assistant', content: '…', timestamp: 2, isLoading: true })
    await useAgentEngine().handleInput('already inserted', { skipUserInsert: true })
    expect(mocks.agentButlerChat.mock.calls[0]?.[0].messages.slice(1)).toEqual([{ role: 'user', content: 'already inserted' }])
    expect(store.messages.map((message) => message.id)).toEqual(['existing-user', 'existing-reply'])
    expect(latestReply()).toBe('LLM reply')
  })

  it('allows a real L1 conversation when a keyword also matches a page skill', async () => {
    const auth = useAuthStore()
    auth.user = { id: 11, username: 'admin', is_admin: true }
    auth.currentMode = 'admin'
    vi.spyOn(xiaocLifeApi, 'read').mockResolvedValue({ scope: 'enterprise', level: 1 } as XiaoCLifeState)
    const execute = vi.fn(async () => ({ success: true, message: 'must not execute' }))
    mocks.matchByIntent.mockReturnValue({ id: 'builtin:navigate', execute } as unknown as AgentSkill)
    mocks.agentButlerChat.mockResolvedValue({ text: '可以这样设计跳转按钮的代码。', tool_calls: [] })

    await useAgentEngine().handleInput('帮我写打开页面的按钮代码')

    expect(execute).not.toHaveBeenCalled()
    expect(mocks.agentButlerChat).toHaveBeenCalledOnce()
    expect(latestReply()).toBe('可以这样设计跳转按钮的代码。')
  })

  it('does not mark an empty model reply as a completed answer', async () => {
    mocks.agentButlerChat.mockResolvedValue({ text: '   ', tool_calls: [] })
    await useAgentEngine().handleInput('write an explanation')
    expect(latestReply()).toContain('未收到有效回复')
    expect(useAgentStore().mode).toBe('error')
    expect(useAgentStore().isLoading).toBe(false)
  })

  it('does not run a replacement skill after a dispatched model request fails', async () => {
    const execute = vi.fn(async () => ({ success: true, message: 'unexpected side effect' }))
    mocks.matchByIntent.mockReturnValue({ id: 'builtin:navigate', execute } as unknown as AgentSkill)
    mocks.agentButlerChat.mockRejectedValue(new Error('provider unavailable'))
    useAgentStore().currentConversationId = 9

    await useAgentEngine().handleInput('continue our discussion of page navigation')

    expect(execute).not.toHaveBeenCalled()
    expect(latestReply()).toContain('provider unavailable')
    expect(useAgentStore().mode).toBe('error')
    expect(useAgentStore().currentConversationId).toBe(9)
  })

  it('ignores concurrent submissions while the original turn is still pending', async () => {
    let finish!: (value: { text: string }) => void
    mocks.agentButlerChat.mockReturnValueOnce(
      new Promise((resolve) => {
        finish = resolve
      }),
    )
    const engine = useAgentEngine()
    const first = engine.handleInput('first question')
    const second = engine.handleInput('second via Enter or quick action')
    const count = mocks.agentButlerChat.mock.calls.length
    const messages = [...useAgentStore().messages]
    finish({ text: 'first answer' })
    await Promise.all([first, second])

    expect(count).toBe(1)
    expect(messages).toHaveLength(2)
    expect(useAgentStore().messages.map((message) => message.content)).toEqual(['first question', 'first answer'])
  })

  it('keeps a cleared conversation and its new pending turn separate from a late receipt', async () => {
    let finishOld!: (value: { text: string; conversation_id: number }) => void
    let finishNew!: (value: { text: string; conversation_id: number }) => void
    mocks.agentButlerChat
      .mockReturnValueOnce(
        new Promise((resolve) => {
          finishOld = resolve
        }),
      )
      .mockReturnValueOnce(
        new Promise((resolve) => {
          finishNew = resolve
        }),
      )
    const engine = useAgentEngine()
    const store = useAgentStore()
    const old = engine.handleInput('old question')
    store.clearMessages()
    const fresh = engine.handleInput('new question')
    finishOld({ text: 'old answer', conversation_id: 101 })
    await old
    const pending = { messages: [...store.messages], conversation: store.currentConversationId, loading: store.isLoading }
    finishNew({ text: 'new answer', conversation_id: 202 })
    await fresh

    expect(pending.conversation).toBeNull()
    expect(pending.loading).toBe(true)
    expect(pending.messages.at(-1)?.isLoading).toBe(true)
    expect(pending.messages.some((message) => message.content === 'old answer')).toBe(false)
    expect(store.currentConversationId).toBe(202)
    expect(store.messages.map((message) => message.content)).toEqual(['new question', 'new answer'])
  })

  it('clears account A data and rejects its late tool receipt after switching to account B', async () => {
    let finish!: (value: { text: string; conversation_id: number; tool_calls: LLMToolCall[] }) => void
    mocks.agentButlerChat.mockReturnValueOnce(
      new Promise((resolve) => {
        finish = resolve
      }),
    )
    const auth = useAuthStore()
    auth.user = { id: 11, username: 'A', is_admin: false }
    const engine = useAgentEngine()
    const store = useAgentStore()
    const request = engine.handleInput('account A question')
    auth.user = { id: 22, username: 'B', is_admin: false }
    const messagesAfterSwitch = [...store.messages]
    finish({ text: 'account A private reply', conversation_id: 101, tool_calls: [tool('navigate', { name: 'plans' })] })
    await request

    expect(messagesAfterSwitch).toEqual([])
    expect(store.messages).toEqual([])
    expect(store.currentConversationId).toBeNull()
    expect(mocks.executor.navigate).not.toHaveBeenCalled()
    expect(store.isLoading).toBe(false)
  })

  it('releases a stalled chat without replaying it or executing its late tools', async () => {
    vi.useFakeTimers()
    try {
      let finish!: (value: unknown) => void
      mocks.agentButlerChat.mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
        .mockResolvedValueOnce({ text: 'next reply', conversation_id: 8 })
      const store = useAgentStore()
      store.currentConversationId = 7
      const engine = useAgentEngine()
      const pending = engine.handleInput('first request')
      const [payload, signal] = mocks.agentButlerChat.mock.calls[0]
      await vi.advanceTimersByTimeAsync(210_000)
      expect(store.isLoading).toBe(false)
      expect(signal.aborted).toBe(true)
      expect(store.requestController).toBeNull()
      expect(latestReply()).toContain(payload.request_id)
      expect(latestReply()).toContain('勿重复提交')
      expect(mocks.agentButlerChat).toHaveBeenCalledOnce()
      await pending
      await engine.handleInput('check original task')
      expect(mocks.agentButlerChat.mock.calls[1][0].conversation_id).toBe(7)
      finish({ conversation_id: 99, tool_calls: [tool('navigate', { name: 'plans' })] })
      await vi.advanceTimersByTimeAsync(1)
      expect(store.currentConversationId).toBe(8)
      expect(latestReply()).toBe('next reply')
      expect(mocks.executor.navigate).not.toHaveBeenCalled()
      expect(vi.getTimerCount()).toBe(0)
    } finally {
      vi.useRealTimers()
    }
  })

  it('stops receiving the original turn and never executes its late tools', async () => {
    let finish!: (value: { text: string; tool_calls: LLMToolCall[] }) => void
    mocks.agentButlerChat.mockReturnValueOnce(
      new Promise((resolve) => {
        finish = resolve
      }),
    )
    const store = useAgentStore()
    const request = useAgentEngine().handleInput('pending request')
    const signal = mocks.agentButlerChat.mock.calls[0]?.[1] as AbortSignal | undefined
    const stop = (store as unknown as { stopRequest?: () => void }).stopRequest
    stop?.()
    finish({ text: '', tool_calls: [tool('navigate', { name: 'plans' })] })
    await request

    expect(stop).toBeTypeOf('function')
    expect(signal?.aborted).toBe(true)
    expect(mocks.executor.navigate).not.toHaveBeenCalled()
    expect(latestReply()).toContain('已停止接收')
    expect(store.isLoading).toBe(false)
  })
})

describe('小 C 多步操作', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
    mocks.matchByIntent.mockReset().mockReturnValue(null)
    mocks.agentButlerChat.mockReset().mockResolvedValue({ tool_calls: [tool('navigate', { name: 'orders' }), tool('read')] })
  })

  it.each([
    [{ execution_state: 'waiting_approval', pending_approval: true, approval_request_id: 'approval-7' }, '待审批', 'approval-7'],
    [{ pending_approval: true, approval_request_id: 'approval-8' }, '待审批', 'approval-8'],
    [{ execution_state: 'running' }, '执行中', 'task-8'],
    [{ execution_state: 'queued' }, '已排队', 'task-8'],
    [{ execution_state: 'waiting_user', requires_confirmation: true }, '等待确认', 'task-8'],
    [{ execution_state: 'unknown', requires_reconciliation: true }, '结果待核对', 'task-8'],
    [{ execution_state: 'failed' }, '执行失败', 'task-8'],
  ] as const)('仅宿主回执展示真实状态 %o', async (state, label, identity) => {
    mocks.agentButlerChat.mockImplementationOnce(async ({ request_id }) => ({
      text: '全部工作已完成',
      capability_receipts: [{
        name: 'execute_capability',
        result: { success: false, task_id: 'task-8', request_id: 'admin-butler:' + request_id + ':0', ...state },
      }],
      conversation_id: 17,
    }))
    const engine = useAgentEngine()
    await engine.handleInput('办理原任务')
    const pending = !['执行失败', '结果待核对'].includes(label)
    expect(useAgentStore().mode).toBe(pending ? 'idle' : 'error')
    expect(useAgentStore().messages.at(-1)?.isError).toBe(!pending)
    expect(latestReply()).toContain(label)
    expect(latestReply()).toContain(identity)
    expect(latestReply()).toContain('admin-butler:' + mocks.agentButlerChat.mock.calls[0][0].request_id + ':0')
    expect(latestReply()).not.toContain('全部工作已完成')
    expect(latestReply()).toContain('勿重复提交')
    expect(useAgentStore().isLoading).toBe(false)
    expect(mocks.agentButlerChat).toHaveBeenCalledOnce()
    mocks.agentButlerChat.mockResolvedValueOnce({ text: '已收到核对请求' })
    await engine.handleInput('核对原任务')
    expect(mocks.agentButlerChat.mock.calls[1][0].conversation_id).toBe(17)
    expect(latestReply()).toBe('已收到核对请求')
  })

  it('仅宿主回执有已确认结果时不因正文为空提示重试', async () => {
    mocks.agentButlerChat.mockImplementationOnce(async ({ request_id }) => ({
      capability_receipts: [{ name: 'execute_capability', result: {
        success: true, execution_state: 'completed', request_id: 'admin-butler:' + request_id + ':0', task_id: 'done-9',
      } }],
    }))
    await useAgentEngine().handleInput('执行任务')
    expect(latestReply()).toContain('done-9')
    expect(latestReply()).not.toContain('重试')
    expect(useAgentStore().mode).toBe('idle')
  })

  it('企业小C展示 AI 员工已完成回执与结果正文', async () => {
    mocks.agentButlerChat.mockImplementationOnce(async ({ request_id }) => ({
      text: '【AI 员工「智能会计」已处理】\n已生成凭证草稿',
      capability_receipts: [{
        name: 'delegate_employee',
        result: {
          request_id: 'employee-butler:' + request_id + ':0',
          success: true,
          execution_state: 'completed',
          employee_id: 'xc-smart-accountant',
          employee_name: '智能会计',
          reply_text: '已生成凭证草稿',
        },
      }],
    }))
    await useAgentEngine().handleInput('帮我生成凭证')
    expect(latestReply()).toContain('已生成凭证草稿')
    expect(latestReply()).not.toContain('勿重复提交')
    expect(useAgentStore().mode).toBe('idle')
  })

  it('企业小C仅接受匹配轮次的员工回执并拦截未确认结果', async () => {
    mocks.agentButlerChat.mockResolvedValueOnce({
      text: '模型预测员工已完成',
      capability_receipts: [{
        name: 'delegate_employee',
        result: {
          request_id: 'employee-butler:old:0',
          success: true,
          execution_state: 'completed',
          employee_id: 'xc-smart-accountant',
          employee_name: '智能会计',
        },
      }],
    })
    await useAgentEngine().handleInput('帮我生成凭证')
    expect(latestReply()).not.toContain('模型预测')
    expect(latestReply()).toContain('勿重复提交')
    expect(useAgentStore().mode).toBe('error')

    mocks.agentButlerChat.mockImplementationOnce(async ({ request_id }) => ({
      text: '模型预测',
      capability_receipts: [{
        name: 'delegate_employee',
        result: {
          request_id: 'employee-butler:' + request_id + ':0',
          success: false,
          execution_state: 'unknown',
          requires_reconciliation: true,
          employee_id: 'xc-smart-accountant',
          employee_name: '智能会计',
        },
      }],
    }))
    await useAgentEngine().handleInput('帮我生成凭证')
    expect(latestReply()).toContain('结果待核对')
    expect(latestReply()).toContain('勿重复提交')
    expect(useAgentStore().mode).toBe('error')
  })

  it('仅宿主回执拒绝错轮任务和审批编号', async () => {
    mocks.agentButlerChat.mockResolvedValueOnce({
      text: '旧任务 old-task',
      capability_receipts: [{ name: 'execute_capability', result: {
        success: false, pending_approval: true, request_id: 'admin-butler:old:0', task_id: 'old-task', approval_request_id: 'old-approval',
      } }],
    })
    await useAgentEngine().handleInput('执行新任务')
    expect(latestReply()).not.toContain('old')
    expect(latestReply()).toContain('勿重复提交')
    expect(useAgentStore().mode).toBe('error')
  })

  it('保留已完成步骤与后续审批回执，不把未执行的页面步骤误报为成功', async () => {
    mocks.agentButlerChat.mockImplementationOnce(async ({ request_id }) => ({
      text: '已全部完成',
      capability_receipts: [
        { name: 'execute_capability', result: {
          request_id: 'admin-butler:' + request_id + ':0', task_id: 'completed-task', execution_state: 'completed', success: true,
        } },
        { name: 'execute_capability', result: {
          request_id: 'admin-butler:' + request_id + ':2', task_id: 'approval-task', execution_state: 'waiting_approval', success: false,
        } },
      ],
      tool_calls: [tool('click')],
    }))
    await useAgentEngine().handleInput('分步办理')
    expect(latestReply()).toContain('completed-task')
    expect(latestReply()).toContain('approval-task')
    expect(latestReply()).toContain('待审批')
    expect(latestReply()).toContain('后续页面操作未执行')
    expect(mocks.executor.click).not.toHaveBeenCalled()
    expect(useAgentStore().mode).toBe('idle')
  })

  it('只读查询保留原答复，不要求执行编号', async () => {
    mocks.agentButlerChat.mockResolvedValueOnce({
      text: '当前有三个任务',
      capability_receipts: [{ name: 'read_enterprise_state', result: { success: true } }],
    })
    await useAgentEngine().handleInput('查询任务')
    expect(latestReply()).toBe('当前有三个任务')
  })

  function hostReply(calls: LLMToolCall[], patch: Record<string, unknown> = {}) {
    mocks.agentButlerChat.mockImplementationOnce(async ({ request_id }) => ({
      text: '模型预测全部成功',
      capability_receipts: [{
        name: 'execute_capability', tool_call_id: 'first',
        result: { success: true, execution_state: 'completed', request_id: 'admin-butler:' + request_id + ':1', task_id: 'task-42', ...patch },
      }],
      tool_calls: calls,
    }))
  }

  it.each([true, false])('页面结果 %s 保留宿主回执，不沿用模型预判', async success => {
    hostReply([tool('read')])
    mocks.executor.read.mockResolvedValueOnce({ success, message: success ? '页面已读' : '页面读取失败' })
    await useAgentEngine().handleInput('处理任务并读取页面')
    const id = mocks.agentButlerChat.mock.calls[0][0].request_id
    expect(latestReply()).toContain('admin-butler:' + id + ':1')
    expect(latestReply()).toContain('task-42')
    expect(latestReply()).toContain(success ? '页面已读' : '页面读取失败')
    expect(latestReply()).not.toContain('模型预测')
    expect(mocks.agentButlerChat).toHaveBeenCalledOnce()
    expect(useAgentStore().isLoading).toBe(false)
  })

  it.each([{ request_id: 'admin-butler:old:0' }, { pending_approval: true }, { execution_state: 'unknown' }, { success: false }])(
    '宿主回执不匹配或未确认时停止后续页面操作 %o', async patch => {
      hostReply([tool('click')], patch)
      await useAgentEngine().handleInput('处理任务再操作页面')
      expect(mocks.executor.click).not.toHaveBeenCalled()
      expect(latestReply()).toContain('勿重复提交')
      expect(latestReply()).not.toContain('task-42')
      expect(useAgentStore().messages.at(-1)?.isError).toBe(true)
      expect(useAgentStore().isLoading).toBe(false)
    })

  it('页面工具编号重复时仍保留已确认的宿主回执', async () => {
    hostReply([tool('click'), tool('click')])
    await useAgentEngine().handleInput('处理并打开页面')
    expect(latestReply()).toContain('task-42')
    expect(latestReply()).toContain('未执行')
    expect(mocks.executor.click).not.toHaveBeenCalled()
  })

  it('停止页面等待后保留已确认的宿主回执，迟到结果不覆盖', async () => {
    hostReply([tool('read')])
    let release!: (value: SkillResult) => void
    mocks.executor.read.mockReturnValueOnce(new Promise(resolve => { release = resolve }))
    const run = useAgentEngine().handleInput('处理并查看')
    await vi.waitFor(() => expect(mocks.executor.read).toHaveBeenCalledOnce())
    const during = latestReply()
    useAgentStore().stopRequest()
    release({ success: true, message: '迟到结果' })
    await run
    expect(during).toContain('task-42')
    expect(latestReply()).toContain('task-42')
    expect(latestReply()).not.toContain('迟到结果')
  })

  it('混合宿主回执只保留确认的步骤，遇到重复编号停止页面操作', async () => {
    mocks.agentButlerChat.mockImplementationOnce(async ({ request_id }) => {
      const request = 'admin-butler:' + request_id + ':2'
      const result = { success: true, execution_state: 'completed', request_id: request, task_id: 'first-task' }
      return {
        capability_receipts: [
          { name: 'read_enterprise_state', result: { data: 'internal' } },
          { name: 'execute_capability', result },
          { name: 'execute_capability', result: { ...result, task_id: 'second-task' } },
        ],
        tool_calls: [tool('click')],
      }
    })
    await useAgentEngine().handleInput('核对后操作')
    expect(latestReply()).toContain('first-task')
    expect(latestReply()).not.toContain('second-task')
    expect(latestReply()).not.toContain('internal')
    expect(mocks.executor.click).not.toHaveBeenCalled()
  })

  it('按顺序执行并保留两步回执', async () => {
    await useAgentEngine().handleInput('打开并读取订单')
    expect(mocks.executor.read).toHaveBeenCalledOnce()
    expect(mocks.executor.navigate.mock.invocationCallOrder[0]).toBeLessThan(mocks.executor.read.mock.invocationCallOrder[0])
    expect(latestReply()).toContain('navigated')
    expect(latestReply()).toContain('read page')
    expect(mocks.agentButlerChat).toHaveBeenCalledOnce()
  })

  it('权限变化后保留已完成步骤并停止余下工具', async () => {
    const auth = useAuthStore()
    auth.user = { id: 11, username: 'admin', is_admin: true }
    auth.currentMode = 'admin'
    const read = vi.spyOn(xiaocLifeApi, 'read')
      .mockResolvedValueOnce({ scope: 'enterprise', level: 3 } as XiaoCLifeState)
      .mockResolvedValue({ scope: 'enterprise', level: 2 } as XiaoCLifeState)
    try {
      await useAgentEngine().handleInput('打开并读取订单')
      expect(mocks.executor.navigate).toHaveBeenCalledOnce()
      expect(mocks.executor.read).not.toHaveBeenCalled()
      expect(latestReply()).toContain('navigated')
      expect(latestReply()).toContain('多步骤')
      expect(useAgentStore().messages.at(-1)?.isError).toBe(true)
    } finally { read.mockRestore() }
  })

  it('第二步失败后不继续提交剩余操作', async () => {
    mocks.agentButlerChat.mockResolvedValue({ tool_calls: [tool('read'), tool('click'), tool('fill')] })
    mocks.executor.click.mockResolvedValueOnce({ success: false, message: '用户已取消' })
    await useAgentEngine().handleInput('按顺序处理')
    expect(mocks.executor.click).toHaveBeenCalledOnce()
    expect(mocks.executor.fill).not.toHaveBeenCalled()
    expect(latestReply()).toContain('用户已取消')
    expect(latestReply()).toContain('未执行')
    expect(useAgentStore().isLoading).toBe(false)
  })

  it('重复的调用编号不执行两次或部分执行', async () => {
    mocks.agentButlerChat.mockResolvedValue({ tool_calls: [tool('click'), tool('click')] })
    await useAgentEngine().handleInput('确认操作')
    expect(mocks.executor.click).not.toHaveBeenCalled()
    expect(useAgentStore().messages.at(-1)?.isError).toBe(true)
  })
})

it('截图无回执时解除输入等待，迟到图片不会进入下一轮', async () => {
  setActivePinia(createPinia())
  vi.clearAllMocks()
  vi.useFakeTimers()
  try {
    let finish!: (result: unknown) => void
    mocks.captureViewport.mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
    const engine = useAgentEngine()
    void engine.handleInput('截图查看', { withScreenshot: true })
    await vi.advanceTimersByTimeAsync(30_000)
    expect(useAgentStore().isLoading).toBe(false)
    expect(latestReply()).toContain('页面截图超时')
    finish({ ok: true, kind: 'image', dataUrl: 'data:image/png;base64,late' })
    await vi.advanceTimersByTimeAsync(0)
    expect(mocks.agentButlerChat).not.toHaveBeenCalled()
  } finally { vi.useRealTimers() }
})
