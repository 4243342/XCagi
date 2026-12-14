import { afterAll, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { defineComponent } from 'vue'
import { productReadAccountEpoch } from '@/utils/productReadAccountScope'
import { apiFetch } from '@/utils/apiBase'
import { useOpenIMGroup, openimGroupUnread } from '../useOpenIMGroup'
const compileWasm = vi.spyOn(WebAssembly, 'compile').mockResolvedValue({} as WebAssembly.Module)
afterAll(() => compileWasm.mockRestore())
const fake = vi.hoisted(() => ({ callbacks: new Map<string, (event: unknown) => void>(), login: vi.fn().mockResolvedValue(undefined), logout: vi.fn().mockResolvedValue(undefined), initFailure: false, history: vi.fn().mockResolvedValue({ data: { messageList: [], isEnd: true } }), read: vi.fn().mockResolvedValue(undefined), conversation: vi.fn(), conversations: vi.fn().mockResolvedValue({ data: [] }) }))
vi.mock('@/utils/apiBase', () => ({ apiFetch: vi.fn().mockResolvedValue({ ok: true, json: async () => ({
  enabled: true, userID: 'owner', token: 'synthetic', platformID: 5, apiAddr: '', wsAddr: '', groupID: 'remote', senders: { worker: 'employee' },
}) }) }))
vi.mock('@openim/wasm-client-sdk', () => ({
  CbEvents: Object.fromEntries(['OnConversationChanged', 'OnNewConversation', 'OnRecvNewMessage', 'OnConnectSuccess', 'OnConnecting', 'OnConnectFailed', 'OnKickedOffline', 'OnUserTokenExpired', 'OnUserTokenInvalid'].map(name => [name, name])),
  getSDK: () => { if (fake.initFailure) throw new Error('synthetic WebAssembly unavailable'); return ({
    on: (event: string, cb: (event: unknown) => void) => fake.callbacks.set(event, cb),
    off: (event: string) => fake.callbacks.delete(event),
    login: fake.login, logout: fake.logout,
    getOneConversation: fake.conversation,
    getAllConversationList: fake.conversations,
    getAdvancedHistoryMessageList: fake.history,
    markConversationMessageAsRead: fake.read,
  }) },
}))
it('falls back when the existing CSP forbids WASM compilation', async () => {
  compileWasm.mockRejectedValueOnce(new WebAssembly.CompileError('CSP blocked'))
  let transport!: ReturnType<typeof useOpenIMGroup>
  const wrapper = mount(defineComponent({ setup() { transport = useOpenIMGroup(vi.fn()); return () => null } }))
  try {
    expect(await transport.start('local')).toBe(false)
    expect(transport.active.value).toBe(false)
    expect(transport.error.value).toContain('主机消息同步')
  } finally { wrapper.unmount() }
})
it('uses host mode when WASM initialization fails without changing CSP', async () => {
  fake.initFailure = true
  let transport!: ReturnType<typeof useOpenIMGroup>
  const wrapper = mount(defineComponent({ setup() { transport = useOpenIMGroup(vi.fn()); return () => null } }))
  try {
    const started = transport.start('local')
    await flushPromises()
    document.querySelector<HTMLScriptElement>('script[src$="openim/wasm_exec.js"]')?.dispatchEvent(new Event('load'))
    expect(await started).toBe(false)
    expect(transport.active.value).toBe(false)
    expect(transport.connected.value).toBe(false)
    expect(transport.error.value).toContain('主机消息同步')
  } finally { fake.initFailure = false; wrapper.unmount() }
})
it('retires SDK callbacks on account changes even when an old queued callback arrives', async () => {
  fake.conversation.mockResolvedValue({ data: { conversationID: 'conversation' } })
  const receive = vi.fn()
  let transport!: ReturnType<typeof useOpenIMGroup>
  const wrapper = mount(defineComponent({ setup() { transport = useOpenIMGroup(receive); return () => null } }))
  try {
    const started = transport.start('local')
    await flushPromises()
    const script = document.querySelector<HTMLScriptElement>('script[src$="openim/wasm_exec.js"]')!
    script?.dispatchEvent(new Event('load'))
    await started
    expect(transport.connected.value).toBe(true)
    const late = fake.callbacks.get('OnRecvNewMessage')!
    const lateReconnect = fake.callbacks.get('OnConnectSuccess')!
    receive.mockClear()
    productReadAccountEpoch.value++
    late({ data: { groupID: 'remote', sendID: 'worker', customElem: { extension: 'xcagi-group-v1', data: JSON.stringify({ id: 'old', group_id: 'local', sender_id: 'employee', role: 'ai', body: 'old account result' }) } } })
    lateReconnect(undefined)
    await flushPromises()
    expect(receive).not.toHaveBeenCalled()
    expect(transport.connected.value).toBe(false)
    expect(transport.active.value).toBe(false)
    expect(fake.callbacks.has('OnRecvNewMessage')).toBe(false)
    expect(fake.logout).toHaveBeenCalled()
    script?.remove()
  } finally { wrapper.unmount() }
})

it('does not reactivate a retired account after delayed conversation lookup', async () => {
  let resolve!: (value: { data: { conversationID: string } }) => void
  fake.conversation.mockImplementationOnce(() => new Promise(r => { resolve = r }))
  fake.conversations.mockClear()
  const receive = vi.fn()
  let transport!: ReturnType<typeof useOpenIMGroup>
  const wrapper = mount(defineComponent({ setup() { transport = useOpenIMGroup(receive); return () => null } }))
  try {
    const started = transport.start('local')
    await flushPromises()
    expect(resolve).toBeDefined()
    productReadAccountEpoch.value++
    resolve({ data: { conversationID: 'old-conversation' } })
    await started
    await flushPromises()
    expect(fake.conversations).not.toHaveBeenCalled()
    expect(receive).not.toHaveBeenCalled()
    expect(transport.connected.value).toBe(false)
    expect(transport.active.value).toBe(false)
  } finally { wrapper.unmount() }
})


it('does not turn a forbidden transport response into host fallback', async () => {
  vi.mocked(apiFetch).mockResolvedValueOnce({ ok: false, status: 403 } as Response)
  let transport!: ReturnType<typeof useOpenIMGroup>
  const wrapper = mount(defineComponent({ setup() { transport = useOpenIMGroup(vi.fn()); return () => null } }))
  try { await expect(transport.start('forbidden')).rejects.toMatchObject({ status: 403, message: expect.stringContaining('消息服务连接失败') }) }
  finally { wrapper.unmount() }
})

it('syncs history, unread receipts and connection recovery without hiding errors', async () => {
  const row = { id: 'receipt', group_id: 'local', sender_id: 'employee', role: 'ai', body: 'result' }
  const message = { clientMsgID: 'oldest', groupID: 'remote', sendID: 'worker', customElem: { extension: 'xcagi-group-v1', data: JSON.stringify(row) } }
  fake.history.mockResolvedValue({ data: { messageList: [message], isEnd: false } })
  fake.conversation.mockResolvedValue({ data: { conversationID: 'conversation' } })
  fake.conversations.mockResolvedValue({ data: [{ groupID: 'remote', unreadCount: 3 }] })
  const receive = vi.fn()
  let transport!: ReturnType<typeof useOpenIMGroup>
  const wrapper = mount(defineComponent({ setup() { transport = useOpenIMGroup(receive); return () => null } }))
  try {
    await transport.history()
    expect(await transport.start('local')).toBe(true)
    expect(receive).toHaveBeenCalledWith([row])
    expect(transport.hasOlder.value).toBe(true)
    expect(openimGroupUnread.local).toBe(3)
    fake.history.mockResolvedValueOnce(historyPage('earlier'))
    await transport.history(true)
    expect(fake.history).toHaveBeenLastCalledWith(expect.objectContaining({ startClientMsgID: 'oldest' }))
    fake.callbacks.get('OnConversationChanged')!({ data: [{ groupID: 'remote', unreadCount: 1 }] })
    expect(openimGroupUnread.local).toBe(1)
    fake.read.mockRejectedValueOnce(new Error('offline'))
    fake.callbacks.get('OnRecvNewMessage')!({ data: message })
    await flushPromises()
    expect(transport.error.value).toContain('已读状态同步失败')
    fake.callbacks.get('OnConnecting')!(undefined)
    expect(transport.connected.value).toBe(false)
    fake.callbacks.get('OnConnectSuccess')!(undefined)
    await flushPromises()
    expect(transport.connected.value).toBe(true)
    fake.history.mockRejectedValueOnce(new Error('offline'))
    document.dispatchEvent(new Event('visibilitychange'))
    await flushPromises()
    expect(transport.error.value).toContain('历史消息同步失败')
    fake.history.mockResolvedValueOnce({ data: { errCode: 500 } })
    await expect(transport.history()).rejects.toThrow('历史消息加载失败')
    fake.read.mockRejectedValueOnce(new Error('offline'))
    await transport.history()
    expect(transport.error.value).toContain('已读状态同步失败，请重新连接')
    fake.callbacks.get('OnUserTokenExpired')!(undefined)
    expect(transport.connected.value).toBe(false)
    expect(transport.error.value).toContain('消息连接已失效')
    productReadAccountEpoch.value++
    await flushPromises()
    expect(openimGroupUnread.local).toBeUndefined()
  } finally { wrapper.unmount() }
})

async function openConnectedGroup() {
  fake.conversation.mockResolvedValue({ data: { conversationID: 'conversation' } })
  fake.history.mockResolvedValue({ data: { messageList: [], isEnd: true } })
  const receive = vi.fn()
  let transport!: ReturnType<typeof useOpenIMGroup>
  const wrapper = mount(defineComponent({ setup() { transport = useOpenIMGroup(receive); return () => null } }))
  const started = transport.start('local')
  await flushPromises()
  document.querySelector<HTMLScriptElement>('script[src$="openim/wasm_exec.js"]')?.dispatchEvent(new Event('load'))
  await started
  receive.mockClear()
  return { transport, receive, wrapper }
}

it.each(['OnConnectFailed', 'OnConnecting'])('keeps a reconnect action available after %s during a history read', async event => {
  const { transport, wrapper } = await openConnectedGroup()
  try {
    let finish!: (page: unknown) => void
    fake.history.mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
    const reading = transport.history()
    fake.callbacks.get(event)!(undefined)
    finish({ data: { messageList: [], isEnd: true } })
    await reading
    expect(transport.connected.value).toBe(false)
    expect(transport.error.value).toContain('重新连接')
    fake.callbacks.get('OnConnectSuccess')!(undefined)
    await flushPromises()
    expect(transport.connected.value).toBe(true)
    expect(transport.error.value).toBe('')
  } finally { wrapper.unmount() }
})

it.each(['OnUserTokenExpired', 'OnUserTokenInvalid', 'OnKickedOffline'])('ignores a queued success after %s until explicit reconnect', async event => {
  const { transport, receive, wrapper } = await openConnectedGroup()
  try {
    const late = fake.callbacks.get('OnConnectSuccess')!
    fake.callbacks.get(event)!(undefined)
    late(undefined)
    await flushPromises()
    expect(transport.connected.value).toBe(false)
    expect(transport.error.value).toContain('消息连接已失效')
    expect(receive).not.toHaveBeenCalled()
    await transport.start('local')
    expect(transport.connected.value).toBe(true)
  } finally { wrapper.unmount() }
})

it('bounds a stuck older page without overwriting a successful retry', async () => {
  const { transport, receive, wrapper } = await openConnectedGroup()
  vi.useFakeTimers()
  try {
    let finish!: (page: unknown) => void
    fake.history.mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
    const reading = transport.history(true).catch(() => 'timeout')
    await vi.advanceTimersByTimeAsync(15_000)
    expect(await Promise.race([reading, Promise.resolve('stalled')])).toBe('timeout')
    await transport.history(true)
    finish({ data: { messageList: [], isEnd: false } })
    await flushPromises()
    expect(receive).toHaveBeenCalledTimes(1)
    expect(transport.hasOlder.value).toBe(false)
  } finally { vi.useRealTimers(); wrapper.unmount() }
})

it('keeps an interrupted startup offline even after conversation lookup succeeds', async () => {
  const { transport, wrapper } = await openConnectedGroup()
  try {
    let finish!: (value: unknown) => void
    fake.conversation.mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
    const starting = transport.start('local')
    await flushPromises()
    fake.callbacks.get('OnConnectFailed')!(undefined)
    finish({ data: { conversationID: 'conversation' } })
    await starting
    expect(transport.connected.value).toBe(false)
    expect(transport.error.value).toContain('重新连接')
    fake.callbacks.get('OnConnectSuccess')!(undefined)
    await flushPromises()
    expect(transport.connected.value).toBe(true)
  } finally { wrapper.unmount() }
})

it('keeps a late read acknowledgement failure out of a replacement group', async () => {
  const { transport, wrapper } = await openConnectedGroup()
  try {
    let reject!: (error: Error) => void
    fake.read.mockReturnValueOnce(new Promise((_, fail) => { reject = fail }))
    const read = transport.history()
    await flushPromises()
    await transport.start('next')
    reject(new Error('offline'))
    await read
    expect(transport.connected.value).toBe(true)
    expect(transport.error.value).toBe('')
  } finally { wrapper.unmount() }
})

it('keeps the conversation usable when marking history as read stalls', async () => {
  const { transport, wrapper } = await openConnectedGroup()
  vi.useFakeTimers()
  try {
    fake.read.mockReturnValueOnce(new Promise(() => {}))
    const read = transport.history()
    await vi.advanceTimersByTimeAsync(5000)
    expect(transport.error.value).toContain('已读状态同步失败')
    await read
    expect(transport.connected.value).toBe(true)
    await transport.history()
    expect(transport.error.value).toBe('')
  } finally { vi.useRealTimers(); wrapper.unmount() }
})

it.each(['OnConnectSuccess', 'OnUserTokenInvalid', 'OnKickedOffline', 'OnUserTokenExpired', 'retire'])(
  'separates transient interruption from %s and ignores callbacks after retirement', async event => {
    const { transport, receive, wrapper } = await openConnectedGroup()
    try {
      const late = fake.callbacks.get('OnConnecting')!
      fake.callbacks.get('OnConnectFailed')!(undefined)
      expect(transport.interrupted.value).toBe(true)
      expect(transport.connected.value).toBe(false)
      if (event === 'retire') transport.retire()
      else fake.callbacks.get(event)!(undefined)
      await flushPromises()
      expect(transport.interrupted.value).toBe(false)
      expect(transport.connected.value).toBe(event === 'OnConnectSuccess')
      if (event !== 'OnConnectSuccess') {
        late(undefined)
        expect(transport.interrupted.value).toBe(false)
        expect(fake.callbacks.has('OnRecvNewMessage')).toBe(false)
        expect(receive).not.toHaveBeenCalled()
      }
    } finally { wrapper.unmount() }
  },
)

it.each(['login', 'logout'] as const)('uses host messages while SDK %s stalls without overlapping sessions', async step => {
  const { transport, receive, wrapper } = await openConnectedGroup()
  vi.useFakeTimers()
  let release!: () => void
  try {
    fake.login.mockClear()
    fake.logout.mockClear()
    fake.conversation.mockClear()
    vi.mocked(apiFetch).mockClear()
    fake[step].mockReturnValueOnce(new Promise<void>(resolve => { release = resolve }))
    for (const group of ['first', 'second']) {
      const connecting = transport.start(group).catch(() => 'error')
      await vi.advanceTimersByTimeAsync(8000)
      expect(await Promise.race([connecting, Promise.resolve('stalled')])).toBe(false)
      expect(transport.active.value).toBe(false)
      expect(transport.connected.value).toBe(false)
      expect(transport.error.value).toContain('主机消息同步')
      expect(fake.callbacks.has('OnRecvNewMessage')).toBe(false)
    }
    expect(apiFetch).toHaveBeenCalledTimes(step === 'login' ? 1 : 0)
    expect(fake.login).toHaveBeenCalledTimes(step === 'login' ? 1 : 0)
    expect(fake.logout).toHaveBeenCalledOnce()
    fake.callbacks.get('OnConversationChanged')!({ data: [{ groupID: 'remote', unreadCount: 88 }] })
    expect(openimGroupUnread.first).not.toBe(88)
    release()
    await flushPromises()
    expect(fake.conversation).not.toHaveBeenCalled()
    expect(receive).not.toHaveBeenCalled()
    expect(transport.connected.value).toBe(false)
    expect(await transport.start('third')).toBe(true)
    expect(transport.connected.value).toBe(true)
    expect(fake.conversation).toHaveBeenCalledOnce()
  } finally {
    wrapper.unmount()
    release?.()
    await flushPromises()
    vi.useRealTimers()
  }
})

it('does not switch to host mode for a rejected SDK login', async () => {
  const { transport, wrapper } = await openConnectedGroup()
  try {
    fake.login.mockRejectedValueOnce({ status: 403 })
    await expect(transport.start('denied')).rejects.toMatchObject({ status: 403 })
    expect(transport.error.value).not.toContain('主机消息同步')
  } finally { wrapper.unmount() }
})

it.each(['timeout', 'account', 'unmount'])('retires a late SDK login once after %s without another group selection', async reason => {
  const { transport, receive, wrapper } = await openConnectedGroup()
  vi.useFakeTimers()
  let release!: () => void
  try {
    fake.login.mockReturnValueOnce(new Promise<void>(resolve => { release = resolve }))
    fake.logout.mockClear()
    fake.conversation.mockClear()
    const pending = transport.start('interrupted')
    await vi.advanceTimersByTimeAsync(0)
    expect(fake.logout).toHaveBeenCalledOnce()
    if (reason === 'account') productReadAccountEpoch.value++
    else if (reason === 'unmount') wrapper.unmount()
    else await vi.advanceTimersByTimeAsync(8000)
    expect(await pending).toBe(reason !== 'timeout')
    expect(fake.logout).toHaveBeenCalledOnce()
    release()
    await flushPromises()
    expect(fake.logout).toHaveBeenCalledTimes(2)
    expect(fake.conversation).not.toHaveBeenCalled()
    expect(receive).not.toHaveBeenCalled()
    expect(transport.connected.value).toBe(false)
  } finally {
    if (reason !== 'unmount') wrapper.unmount()
    release?.()
    await flushPromises()
    vi.useRealTimers()
  }
})

function historyPage(cursor: string, isEnd = false) {
  return { data: { messageList: [{ clientMsgID: cursor, groupID: 'remote' }], isEnd } }
}

it.each(['reconnect', 'visible', 'late', 'end'])('preserves the older page after %s refresh', async mode => {
  const { transport, wrapper } = await openConnectedGroup()
  try {
    fake.history.mockResolvedValueOnce(historyPage('first'))
    await transport.history()
    let finish!: (page: unknown) => void
    let pending: Promise<void> | undefined
    if (mode === 'late') {
      fake.history.mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
      pending = transport.history()
      expect(fake.history).toHaveBeenLastCalledWith(expect.objectContaining({ startClientMsgID: '' }))
    }
    fake.history.mockResolvedValueOnce(historyPage('second', mode === 'end'))
    await transport.history(true)
    if (pending) {
      finish(historyPage('latest'))
      await pending
    } else {
      fake.history.mockResolvedValueOnce(historyPage('latest'))
      if (mode === 'reconnect') fake.callbacks.get('OnConnectSuccess')!(undefined)
      else document.dispatchEvent(new Event('visibilitychange'))
      await flushPromises()
      expect(fake.history).toHaveBeenLastCalledWith(expect.objectContaining({ startClientMsgID: '' }))
    }
    expect(transport.hasOlder.value).toBe(mode !== 'end')
    if (mode !== 'end') {
      await transport.history(true)
      expect(fake.history).toHaveBeenLastCalledWith(expect.objectContaining({ startClientMsgID: 'second' }))
    }
  } finally { wrapper.unmount() }
})

it('deduplicates overlapping page reads and resets pagination for another group', async () => {
  const { transport, wrapper } = await openConnectedGroup()
  try {
    fake.history.mockResolvedValueOnce(historyPage('first'))
    await transport.history()
    fake.history.mockClear()
    let finish!: (page: unknown) => void
    fake.history.mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
    const first = transport.history(true)
    const second = transport.history(true)
    finish(historyPage('second'))
    await Promise.all([first, second])
    expect(fake.history).toHaveBeenCalledTimes(1)
    fake.history.mockResolvedValueOnce(historyPage('new-group'))
    await transport.start('next')
    await transport.history(true)
    expect(fake.history).toHaveBeenLastCalledWith(expect.objectContaining({ startClientMsgID: 'new-group' }))
  } finally { wrapper.unmount() }
})

it.each(['', '  ', undefined])('keeps the last usable cursor if a nonterminal page has cursor %j', async cursor => {
  const { transport, wrapper } = await openConnectedGroup()
  try {
    fake.history.mockResolvedValueOnce(historyPage('first'))
    await transport.history()
    fake.history.mockResolvedValueOnce(cursor === undefined
      ? { data: { messageList: [], isEnd: false } } : historyPage(cursor))
    await expect(transport.history(true)).rejects.toThrow('历史消息加载失败')
    expect(transport.hasOlder.value).toBe(true)
    await transport.history(true)
    expect(fake.history).toHaveBeenLastCalledWith(expect.objectContaining({ startClientMsgID: 'first' }))
  } finally { wrapper.unmount() }
})

it('keeps a healthy receipt available when the first history row is damaged during startup', async () => {
  const { transport, receive, wrapper } = await openConnectedGroup()
  try {
    const row = { id: 'receipt', group_id: 'local', sender_id: 'employee', role: 'ai', body: 'result' }
    const message = { clientMsgID: 'good', groupID: 'remote', sendID: 'worker',
      customElem: { extension: 'xcagi-group-v1', data: JSON.stringify(row) } }
    fake.history.mockResolvedValueOnce({ data: { messageList: [null, message], isEnd: false } })
    await transport.start('local')
    expect(transport.connected.value).toBe(true)
    expect(receive).toHaveBeenCalledWith([row])
    expect(transport.hasOlder.value).toBe(true)
    await transport.history(true)
    expect(fake.history).toHaveBeenLastCalledWith(expect.objectContaining({ startClientMsgID: 'good' }))
  } finally { wrapper.unmount() }
})

it.each(['stalled', 'offline', 'malformed'])('opens the current group when unread counts are %s', async mode => {
  const { transport, wrapper, receive } = await openConnectedGroup()
  vi.useFakeTimers()
  try {
    let finish: ((value: unknown) => void) | undefined
    if (mode === 'stalled') fake.conversations.mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
    if (mode === 'offline') fake.conversations.mockRejectedValueOnce(new Error('offline'))
    if (mode === 'malformed') fake.conversations.mockResolvedValueOnce({ data: null })
    const opening = transport.start('local').catch(() => 'error')
    await vi.advanceTimersByTimeAsync(5000)
    expect(await Promise.race([opening, Promise.resolve('stalled')])).toBe(true)
    expect(transport.connected.value).toBe(true)
    expect(receive).toHaveBeenCalledTimes(1)
    expect(transport.error.value).toContain('未读')
    finish?.({ data: [{ groupID: 'remote', unreadCount: 900 }] })
    await vi.advanceTimersByTimeAsync(1)
    expect(openimGroupUnread.local).not.toBe(900)
    await transport.start('local')
    expect(transport.error.value).toBe('')
  } finally { wrapper.unmount(); vi.useRealTimers() }
})

it('keeps live unread updates when a stale summary arrives after them', async () => {
  const { transport, wrapper } = await openConnectedGroup()
  try {
    let finish!: (value: unknown) => void
    fake.conversations.mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
    const opening = transport.start('local')
    await flushPromises()
    fake.callbacks.get('OnConversationChanged')!({ data: [{ groupID: 'remote', unreadCount: 7 }] })
    finish({ data: [{ groupID: 'remote', unreadCount: 2 }] })
    await opening
    expect(openimGroupUnread.local).toBe(7)
  } finally { wrapper.unmount() }
})

it('ignores damaged unread records without losing healthy groups or replacing known counts', async () => {
  const { transport, wrapper } = await openConnectedGroup()
  try {
    fake.conversations.mockResolvedValueOnce({ data: [null, { groupID: 'remote', unreadCount: 6 }] })
    await transport.start('local')
    for (const unreadCount of [-1, 0.2, '4', null]) {
      fake.callbacks.get('OnConversationChanged')!({ data: [{ groupID: 'remote', unreadCount }] })
    }
    expect(openimGroupUnread.local).toBe(6)
  } finally { wrapper.unmount() }
})

it.each([401, 403])('keeps access denial %s blocking group startup', async status => {
  const { transport, wrapper, receive } = await openConnectedGroup()
  try {
    fake.conversations.mockRejectedValueOnce(Object.assign(new Error('denied'), { status }))
    await expect(transport.start('local')).rejects.toMatchObject({ status })
    expect(transport.connected.value).toBe(false)
    expect(receive).not.toHaveBeenCalled()
  } finally { wrapper.unmount() }
})

it.each(['', '   ', undefined])('does not show connected without a usable conversation ID %j', async conversationID => {
  const { transport, wrapper } = await openConnectedGroup()
  try {
    fake.conversation.mockResolvedValueOnce({ data: { conversationID } })
    fake.history.mockClear()
    await expect(transport.start('local')).rejects.toThrow('会话')
    expect(transport.connected.value).toBe(false)
    expect(fake.history).not.toHaveBeenCalled()
  } finally { wrapper.unmount() }
})

it('does not treat SDK errors as missing unread counts', async () => {
  const { transport, wrapper, receive } = await openConnectedGroup()
  try {
    fake.conversations.mockResolvedValueOnce({ errCode: 1001, data: [] })
    await expect(transport.start('local')).rejects.toMatchObject({ errCode: 1001 })
    expect(receive).not.toHaveBeenCalled()
    expect(transport.connected.value).toBe(false)
  } finally { wrapper.unmount() }
})

it.each(['during', 'after', 'timeout'])('keeps the first older cursor across a refresh %s an unsuccessful request', async mode => {
  const { transport, wrapper } = await openConnectedGroup()
  vi.useFakeTimers()
  try {
    fake.history.mockResolvedValueOnce(historyPage('first'))
    await transport.history()
    let rejectPage!: (error: Error) => void
    fake.history.mockReturnValueOnce(new Promise((_, reject) => { rejectPage = reject }))
    const older = transport.history(true).catch(() => 'failed')
    if (mode === 'after') {
      rejectPage(new Error('offline'))
      expect(await older).toBe('failed')
    }
    fake.history.mockResolvedValueOnce(historyPage('newest', true))
    fake.callbacks.get('OnConnectSuccess')!(undefined)
    await flushPromises()
    if (mode === 'timeout') await vi.advanceTimersByTimeAsync(15_000)
    if (mode === 'during') rejectPage(new Error('offline'))
    expect(await older).toBe('failed')
    expect(transport.hasOlder.value).toBe(true)
    fake.history.mockResolvedValueOnce(historyPage('second'))
    await transport.history(true)
    expect(fake.history).toHaveBeenLastCalledWith(expect.objectContaining({ startClientMsgID: 'first' }))
    await transport.history(true)
    expect(fake.history).toHaveBeenLastCalledWith(expect.objectContaining({ startClientMsgID: 'second' }))
    expect(transport.hasOlder.value).toBe(false)
  } finally { vi.useRealTimers(); wrapper.unmount() }
})

it.each(['repeat', 'invalid-end'])('keeps the last group history position on %s', async mode => {
  const { transport, receive, wrapper } = await openConnectedGroup()
  try {
    fake.history.mockResolvedValueOnce(historyPage('start'))
    await transport.history()
    receive.mockClear()
    fake.history.mockResolvedValueOnce(mode === 'repeat' ? historyPage('start') :
      { data: { ...historyPage('next').data, isEnd: 'false' } })
    await expect(transport.history(true)).rejects.toThrow('历史消息加载失败')
    expect(receive).not.toHaveBeenCalled()
    expect(transport.hasOlder.value).toBe(true)
    fake.history.mockResolvedValueOnce(historyPage('next', true))
    await transport.history(true)
    expect(fake.history).toHaveBeenLastCalledWith(expect.objectContaining({ startClientMsgID: 'start' }))
    expect(transport.hasOlder.value).toBe(false)
  } finally { wrapper.unmount() }
})

it('keeps a retry available when the first page has more history but no cursor', async () => {
  const { transport, wrapper } = await openConnectedGroup()
  try {
    fake.history.mockResolvedValueOnce(historyPage(' '))
    await transport.start('local')
    expect(transport.connected.value).toBe(true)
    expect(transport.hasOlder.value).toBe(true)
    fake.history.mockResolvedValueOnce(historyPage('next'))
    await transport.history(true)
    expect(fake.history).toHaveBeenLastCalledWith(expect.objectContaining({ startClientMsgID: '' }))
    await transport.history(true)
    expect(fake.history).toHaveBeenLastCalledWith(expect.objectContaining({ startClientMsgID: 'next' }))
  } finally { wrapper.unmount() }
})

it.each(['cycle', 'sdk-error', 'foreign-end', 'broken-list'])('rejects %s without consuming the history page or marking it read', async mode => {
  const { transport, receive, wrapper } = await openConnectedGroup()
  try {
    fake.history.mockResolvedValueOnce(historyPage('first'))
      .mockResolvedValueOnce(historyPage('second'))
      .mockResolvedValueOnce(historyPage('third'))
    await transport.history()
    await transport.history(true)
    await transport.history(true)
    receive.mockClear()
    fake.read.mockClear()
    fake.history.mockResolvedValueOnce({
      cycle: historyPage('first'),
      'sdk-error': { ...historyPage('last', true), errCode: 1001 },
      'foreign-end': { data: { messageList: [{ groupID: 'other', clientMsgID: 'last' }], isEnd: true } },
      'broken-list': { data: { messageList: null, isEnd: true } },
    }[mode])
    await expect(transport.history(true)).rejects.toThrow('历史消息加载失败')
    expect(receive).not.toHaveBeenCalled()
    expect(fake.read).not.toHaveBeenCalled()
    expect(transport.hasOlder.value).toBe(true)
    fake.history.mockResolvedValueOnce(historyPage('last', true))
    await transport.history(true)
    expect(fake.history).toHaveBeenLastCalledWith(expect.objectContaining({ startClientMsgID: 'third' }))
    expect(transport.hasOlder.value).toBe(false)
    fake.history.mockResolvedValueOnce(historyPage('new')).mockResolvedValueOnce(historyPage('first'))
    await transport.start('another')
    await transport.history(true)
    expect(transport.hasOlder.value).toBe(true)
  } finally { wrapper.unmount() }
})

it.each(['old-end', 'old-error', 'old-ack'])('keeps a successful reconnect after a late %s', async mode => {
  const { transport, receive, wrapper } = await openConnectedGroup()
  try {
    let settle!: () => void
    const pending = new Promise((resolve, reject) => {
      settle = () => mode === 'old-end' ? resolve(historyPage('stale', true)) : reject(new Error('offline'))
    })
    if (mode === 'old-ack') fake.read.mockReturnValueOnce(pending)
    else fake.history.mockReturnValueOnce(pending)
    document.dispatchEvent(new Event('visibilitychange'))
    await flushPromises()
    fake.history.mockResolvedValueOnce(historyPage('new'))
    fake.callbacks.get('OnConnectSuccess')!(undefined)
    await flushPromises()
    receive.mockClear()
    fake.read.mockClear()
    settle()
    await flushPromises()
    expect(transport.error.value).toBe('')
    expect(transport.hasOlder.value).toBe(true)
    expect(receive).not.toHaveBeenCalled()
    expect(fake.read).not.toHaveBeenCalled()
    await transport.history(true)
    expect(fake.history).toHaveBeenLastCalledWith(expect.objectContaining({ startClientMsgID: 'new' }))
  } finally { wrapper.unmount() }
})

it.each(['lookup', 'late-ack'])('keeps live messages during %s without a stale read marker', async mode => {
  const { transport, receive, wrapper } = await openConnectedGroup()
  try {
    const row = { id: 'live', group_id: 'local', sender_id: 'employee', role: 'ai', body: 'result' }
    const data = { groupID: 'remote', sendID: 'worker',
      customElem: { extension: 'xcagi-group-v1', data: JSON.stringify(row) } }
    let finish!: () => void
    let starting: Promise<boolean> | undefined
    if (mode === 'lookup') {
      fake.conversation.mockReturnValueOnce(new Promise(resolve => {
        finish = () => resolve({ data: { conversationID: 'current' } })
      }))
      starting = transport.start('local')
      await flushPromises()
    } else {
      fake.read.mockReturnValueOnce(new Promise((_, reject) => { finish = () => reject(new Error('offline')) }))
    }
    fake.read.mockClear()
    fake.callbacks.get('OnRecvNewMessage')!({ data })
    expect(receive).toHaveBeenCalledWith([row])
    if (starting) expect(fake.read).not.toHaveBeenCalled()
    else await transport.history()
    finish()
    await starting
    await flushPromises()
    expect(fake.read).toHaveBeenLastCalledWith(starting ? 'current' : 'conversation')
    expect(transport.error.value).toBe('')
  } finally { wrapper.unmount() }
})

it('still accepts an earlier page when a newer refresh fails', async () => {
  const { transport, wrapper } = await openConnectedGroup()
  try {
    let finish!: () => void
    fake.history.mockReturnValueOnce(new Promise(resolve => { finish = () => resolve(historyPage('usable')) }))
    const first = transport.history()
    fake.history.mockRejectedValueOnce(new Error('offline'))
    await expect(transport.history()).rejects.toThrow('offline')
    finish()
    await first
    expect(transport.hasOlder.value).toBe(true)
    await transport.history(true)
    expect(fake.history).toHaveBeenLastCalledWith(expect.objectContaining({ startClientMsgID: 'usable' }))
  } finally { wrapper.unmount() }
})

it.each(['stalled', 'rejected', 'returned-error', 'history-failure', 'superseded', 'already-read'])(
  'recovers live read acknowledgments independently of history (%s)', async mode => {
    const { transport, receive, wrapper } = await openConnectedGroup()
    vi.useFakeTimers()
    try {
      const emit = (id: string) => {
        const row = { id, group_id: 'local', sender_id: 'employee', role: 'ai', body: 'result' }
        fake.callbacks.get('OnRecvNewMessage')!({ data: { groupID: 'remote', sendID: 'worker',
          customElem: { extension: 'xcagi-group-v1', data: JSON.stringify(row) } } })
        expect(receive).toHaveBeenLastCalledWith([row])
      }
      if (mode === 'history-failure') {
        fake.history.mockRejectedValueOnce(new Error('offline'))
        document.dispatchEvent(new Event('visibilitychange'))
        await vi.advanceTimersByTimeAsync(0)
      }
      if (mode === 'stalled' || mode === 'superseded') fake.read.mockReturnValueOnce(new Promise(() => {}))
      else if (mode === 'returned-error') fake.read.mockResolvedValueOnce({ errCode: 1506 })
      else if (mode === 'already-read') fake.read.mockResolvedValueOnce({ errCode: 10303 })
      else fake.read.mockRejectedValueOnce(new Error('offline'))
      emit('first')
      if (mode === 'superseded') emit('newer')
      await vi.advanceTimersByTimeAsync(5000)
      expect(transport.connected.value).toBe(true)
      if (mode === 'history-failure') expect(transport.error.value).toContain('历史消息同步失败')
      else if (mode === 'superseded' || mode === 'already-read') expect(transport.error.value).toBe('')
      else expect(transport.error.value).toContain('已读状态同步失败')
      emit('recovered')
      await vi.advanceTimersByTimeAsync(0)
      if (mode === 'history-failure') expect(transport.error.value).toContain('历史消息同步失败')
      else expect(transport.error.value).toBe('')
    } finally { vi.useRealTimers(); wrapper.unmount() }
  },
)
