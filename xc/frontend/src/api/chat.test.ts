import { describe, it, expect, vi, beforeEach } from 'vitest'

const apiMock = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  put: vi.fn(),
  delete: vi.fn(),
}))
const sse = vi.hoisted(() => ({
  readPlannerSseResponse: vi.fn().mockResolvedValue(undefined),
  resolveChatStreamPath: vi.fn(() => '/api/ai/chat/stream'),
}))

vi.mock('./core', () => ({
  api: apiMock,
  default: apiMock,
  buildFullApiUrl: (u: string) => `http://x${u}`,
}))
vi.mock('@/utils/chatSseStream', () => ({
  readPlannerSseResponse: sse.readPlannerSseResponse,
  resolveChatStreamPath: sse.resolveChatStreamPath,
}))

import chatApi, { parseChatStreamErrorResponse } from './chat'
import { persistMarketTokensFromHandoff } from './marketAccount'
import { setRuntimeTenantStorageScopeInput } from '@/utils/tenantStorageScopeRuntime'
import { writeActiveExtensionModIdToStorage } from '@/utils/xcagiStorageKeys'
import { invalidateTenantStorageScopeCache } from '@/utils/tenantStorageScope'

function setMarketToken(token: string) {
  setRuntimeTenantStorageScopeInput({ tenantId: 9, marketUserId: 1, accountKind: 'enterprise' })
  persistMarketTokensFromHandoff({ token, market_base_url: '' })
}

beforeEach(() => {
  apiMock.get.mockReset().mockResolvedValue({ success: true })
  apiMock.post.mockReset().mockResolvedValue({ success: true })
  apiMock.put.mockReset().mockResolvedValue({ ok: true })
  sse.readPlannerSseResponse.mockClear()
  globalThis.fetch = vi.fn()
  localStorage.clear()
  setRuntimeTenantStorageScopeInput(null)
  document.cookie = 'csrf_token=desktop-csrf'
})

describe('chatApi thin wrappers', () => {
  it.each([['1', 'admin'], ['0', 'enterprise']])('uses the %s shell for chat and resume', async (flag, shell) => {
    vi.stubEnv('VITE_XCMAX_ADMIN_CONSOLE', flag)
    try {
      await chatApi.sendChatStream({ message: 'hi' } as never, { headers: { 'x-xcmax-client-shell': 'stale' } })
      await chatApi.resumeChatStream('turn')
      expect(fetch).toHaveBeenCalledTimes(2)
      for (const [, init] of vi.mocked(fetch).mock.calls) {
        expect(new Headers(init?.headers).get('X-XCMAX-Client-Shell')).toBe(shell)
      }
    } finally {
      vi.unstubAllEnvs()
    }
  })

  it('observes a submitted turn using only its identifier on a GET request', async () => {
    const signal = new AbortController().signal
    await chatApi.resumeChatStream('turn/id', signal)
    expect(fetch).toHaveBeenCalledWith('http://x/api/ai/chat/stream/resume?turn_id=turn%2Fid',
      expect.objectContaining({ method: 'GET', signal, credentials: 'include' }))
    expect(vi.mocked(fetch).mock.calls[0][1]?.body).toBeUndefined()
  })
  it.each([
    ['clear', apiMock.post, () => chatApi.clearConversations(), 20_000],
    ['rename', apiMock.put, () => chatApi.renameConversation('sid', 'title'), 20_000],
    ['delete', apiMock.delete, () => chatApi.deleteConversation('sid'), 20_000],
    ['recall', apiMock.post, () => chatApi.recallMessage('sid', 12), 90_000],
  ] as const)('bounds %s without replaying a change when the adapter ignores abort', async (_, adapter, submit, timeoutMs) => {
    vi.useFakeTimers()
    try {
      let finish!: (result: unknown) => void
      adapter.mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
      const pending = submit()
      const outcome = vi.fn()
      void pending.then(outcome, error => outcome(error.message))
      await vi.advanceTimersByTimeAsync(timeoutMs - 1)
      expect(outcome).not.toHaveBeenCalled()
      await vi.advanceTimersByTimeAsync(1)
      expect(outcome).toHaveBeenCalledWith(expect.stringContaining('结果未确认'))
      expect(adapter.mock.calls[0][2]).toMatchObject({ retry: false, signal: { aborted: true } })
      finish({ success: true })
      await vi.advanceTimersByTimeAsync(1)
      expect(outcome).toHaveBeenCalledTimes(1)
      expect(adapter).toHaveBeenCalledTimes(1)
    } finally {
      vi.useRealTimers()
    }
  })

  it('uses the dedicated rollback and recall route', async () => {
    await chatApi.recallMessage('session/one', 12)
    expect(apiMock.post).toHaveBeenCalledWith('/api/conversations/session%2Fone/messages/12/recall', {}, expect.objectContaining({ signal: expect.any(AbortSignal), retry: false }))
  })

  it('reads model status through the session-owned client endpoint without selecting another account', async () => {
    const { signal } = new AbortController()
    await chatApi.getModelStatus(signal)
    expect(apiMock.get).toHaveBeenCalledWith('/api/conversation/model-status', {}, { signal, retry: false, timeoutMs: 20_000, cache: 'no-store' })
  })
  it('restores platform routing only through the session-bound preference endpoint', async () => {
    const { signal } = new AbortController()
    await chatApi.followPlatformModel(signal)
    expect(apiMock.put).toHaveBeenCalledWith('/api/conversation/model-preference', { mode: 'platform' }, { signal, retry: false, timeoutMs: 30_000 })
  })
  it('covers post/get endpoints', async () => {
    await chatApi.sendChat({ message: 'hi' } as never)
    await chatApi.getContext({ user_id: 'u' })
    await chatApi.clearContext({ user_id: 'u' })
    await chatApi.getConfig()
    await chatApi.testIntent({ text: 't' })
    await chatApi.sendChatBatch({ messages: ['a', 'b'] } as never)
    await chatApi.getConversations({ page: 1 })
    await chatApi.clearConversations()
    await chatApi.getConversation('sid')
    await chatApi.saveMessage({ x: 1 })
    await chatApi.newConversation()
    expect(apiMock.post).toHaveBeenCalled()
    expect(apiMock.get).toHaveBeenCalledWith('/api/ai/context', { user_id: 'u' })
    expect(apiMock.post).toHaveBeenCalledWith('/api/conversations/message', { x: 1 }, { signal: expect.any(AbortSignal), timeoutMs: 20_000, retry: false })
  })

  it('merges market authorization header when token present', async () => {
    setMarketToken('abc')
    await chatApi.sendChat({ message: 'hi' } as never)
    const [, , options] = apiMock.post.mock.calls[0]
    expect((options as { headers: Record<string, string> }).headers.Authorization).toContain('Bearer')
    expect((options as { headers: Record<string, string> }).headers['X-CSRF-Token']).toBe('desktop-csrf')
    window.localStorage.removeItem('xcagi_market_access_token')
  })

  it('does not send an unowned or another account token on normal or streaming chat', async () => {
    localStorage.setItem('xcagi_market_access_token', 'unowned')
    await chatApi.sendChat({ message: 'hi' } as never)
    expect(apiMock.post.mock.calls[0][2]?.headers?.Authorization).toBeUndefined()
    setMarketToken('account-a')
    setRuntimeTenantStorageScopeInput({ tenantId: 9, marketUserId: 2, accountKind: 'enterprise' })
    await chatApi.sendChat({ message: 'hi' } as never)
    expect(apiMock.post.mock.calls[1][2]?.headers?.Authorization).toBeUndefined()
    ;(globalThis.fetch as ReturnType<typeof vi.fn>).mockResolvedValueOnce({ ok: true } as Response)
    await chatApi.sendChatStream({ message: 'hi' } as never)
    expect((globalThis.fetch as ReturnType<typeof vi.fn>).mock.calls[0][1].headers.Authorization).toBeUndefined()
  })
})

describe('parseChatStreamErrorResponse', () => {
  it('extracts json message', async () => {
    const res = {
      status: 400,
      headers: { get: () => 'application/json' },
      json: async () => ({ message: '出错了' }),
    } as unknown as Response
    expect(await parseChatStreamErrorResponse(res)).toBe('出错了')
  })

  it('retains safe failed route metadata from an HTTP error envelope for the caller', async () => {
    const route = { provider: 'xiaomi', model: 'flash', route_source: 'platform_configuration', key_source: 'platform', config_revision: 'a', route_state: 'failed' }
    const record = vi.fn()
    const res = { status: 401, headers: { get: () => 'application/json' }, json: async () => ({ message: '上游授权失败', detail: { route_metadata: route } }) } as unknown as Response
    expect(await parseChatStreamErrorResponse(res, record)).toBe('上游授权失败')
    expect(record).toHaveBeenCalledWith(route)
  })

  it('falls back to default on non-json', async () => {
    const res = {
      status: 500,
      headers: { get: () => 'text/plain' },
      json: async () => ({}),
    } as unknown as Response
    expect(await parseChatStreamErrorResponse(res)).toContain('500')
  })

  it('falls back when json throws', async () => {
    const res = {
      status: 502,
      headers: { get: () => 'application/json' },
      json: async () => {
        throw new Error('bad')
      },
    } as unknown as Response
    expect(await parseChatStreamErrorResponse(res)).toContain('502')
  })
})

describe('chatApi stream methods', () => {
  it.each(['send', 'resume'])('binds a %s stream to the current tenant-scoped Mod header', async mode => {
    setRuntimeTenantStorageScopeInput({ tenantId: 9, localUserId: 1 })
    invalidateTenantStorageScopeCache()
    writeActiveExtensionModIdToStorage('finance-mod')
    vi.mocked(fetch).mockResolvedValue({ ok: true } as Response)
    if (mode === 'send') await chatApi.sendChatStream({ message: 'hi' } as never)
    else await chatApi.resumeChatStream('original-turn')
    expect(vi.mocked(fetch).mock.calls[0][1]?.headers).toMatchObject({ 'X-XCAGI-Active-Mod-Id': 'finance-mod' })
    setRuntimeTenantStorageScopeInput({ tenantId: 10, localUserId: 2 })
    invalidateTenantStorageScopeCache()
    await chatApi.resumeChatStream('other-turn')
    expect(new Headers(vi.mocked(fetch).mock.calls[1][1]?.headers).has('X-XCAGI-Active-Mod-Id')).toBe(false)
  })

  it('does not allow a retired per-request path to replace the host SSE endpoint', async () => {
    vi.mocked(fetch).mockResolvedValueOnce({ ok: true } as Response)
    await chatApi.sendChatStream({ message: 'hi' } as never, { streamPath: '/retired/stream' } as RequestInit)
    expect(vi.mocked(fetch).mock.calls[0][0]).toBe('http://x/api/ai/chat/stream')
  })

  it('sendChatStream issues POST fetch', async () => {
    ;(globalThis.fetch as ReturnType<typeof vi.fn>).mockResolvedValueOnce({ ok: true } as Response)
    await chatApi.sendChatStream({ message: 'hi' } as never)
    expect(globalThis.fetch).toHaveBeenCalledWith(
      'http://x/api/ai/chat/stream',
      expect.objectContaining({
        method: 'POST',
        headers: expect.objectContaining({ 'X-CSRF-Token': 'desktop-csrf' }),
      }),
    )
  })

  it('keeps csrf header when market bearer is present', async () => {
    setMarketToken('market-token')
    ;(globalThis.fetch as ReturnType<typeof vi.fn>).mockResolvedValueOnce({ ok: true } as Response)
    await chatApi.sendChatStream({ message: 'hi' } as never)
    const [, init] = (globalThis.fetch as ReturnType<typeof vi.fn>).mock.calls[0]
    expect(init.headers).toMatchObject({
      Authorization: 'Bearer market-token',
      'X-CSRF-Token': 'desktop-csrf',
    })
    window.localStorage.removeItem('xcagi_market_access_token')
  })

  it('consumeChatStream reads sse when ok', async () => {
    ;(globalThis.fetch as ReturnType<typeof vi.fn>).mockResolvedValueOnce({ ok: true } as Response)
    const onEvent = vi.fn()
    await chatApi.consumeChatStream({ message: 'hi' } as never, onEvent)
    expect(sse.readPlannerSseResponse).toHaveBeenCalled()
  })

  it('consumeChatStream throws on non-ok', async () => {
    ;(globalThis.fetch as ReturnType<typeof vi.fn>).mockResolvedValueOnce({
      ok: false,
      status: 503,
      headers: { get: () => 'text/plain' },
      json: async () => ({}),
    } as unknown as Response)
    await expect(chatApi.consumeChatStream({ message: 'hi' } as never, vi.fn())).rejects.toThrow()
  })
})

it.each(['message', 'turn'])('bounds the entire %s save even if the adapter ignores abort', async kind => {
  vi.useFakeTimers()
  try {
    apiMock.post.mockReturnValueOnce(new Promise(() => {}))
    const send = () => kind === 'message'
      ? chatApi.saveMessage({ client_message_id: 'stable' })
      : chatApi.retryTurnPersistence('room', 'turn', 4)
    const settled = vi.fn()
    const pending = send().catch(settled)
    await vi.advanceTimersByTimeAsync(20_000)
    expect(settled).toHaveBeenCalledOnce()
    await pending
    expect(apiMock.post).toHaveBeenCalledOnce()
    expect(apiMock.post.mock.calls[0][2]).toMatchObject({ retry: false, signal: expect.objectContaining({ aborted: true }) })
    await send()
    expect(apiMock.post.mock.calls[1].slice(0, 2)).toEqual(apiMock.post.mock.calls[0].slice(0, 2))
    expect(vi.getTimerCount()).toBe(0)
  } finally {
    vi.useRealTimers()
  }
})

it('releases active conversation restoration when the response ignores cancellation', async () => {
  vi.useFakeTimers()
  try {
    apiMock.get.mockReturnValueOnce(new Promise(() => {}))
    const failure = vi.fn()
    void chatApi.getActiveConversation().catch(failure)
    await vi.advanceTimersByTimeAsync(20_001)
    expect(failure).toHaveBeenCalledOnce()
    expect(apiMock.get.mock.calls[0][2].signal.aborted).toBe(true)
    expect(apiMock.get).toHaveBeenCalledOnce()
  } finally { vi.useRealTimers() }
})
