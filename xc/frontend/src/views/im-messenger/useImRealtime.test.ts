import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { ref } from 'vue'
import { useImRealtime } from './useImRealtime'

vi.mock('@/api/im', () => ({ imWebSocketUrl: () => 'ws://localhost/ws' }))

const sockets: Socket[] = []
class Socket {
  onopen: (() => void) | null = null
  onerror: (() => void) | null = null
  onclose: ((event: { code: number }) => void) | null = null
  onmessage: ((event: { data: string }) => void) | null = null
  send = vi.fn()
  close = vi.fn() // A half-open connection may never dispatch a close event.
  constructor() { sockets.push(this) }
}

beforeEach(() => {
  vi.useFakeTimers()
  vi.stubGlobal('WebSocket', Socket)
})
afterEach(() => {
  vi.useRealTimers()
  vi.unstubAllGlobals()
  sockets.length = 0
})

function start() {
  const wsConnected = ref(false)
  const wsConnecting = ref(false)
  const loadConversations = vi.fn(async () => {})
  const { connectWs, disconnectWs } = useImRealtime({
    wsConnected, wsConnecting, loadConversations, localUserId: ref(1),
    conversations: ref([]), activeConversationId: ref(null), messages: ref([]),
    scrollEl: ref(null), playIncoming: vi.fn(), isCustomerEnterpriseCs: () => false,
  })
  connectWs()
  return { wsConnected, wsConnecting, loadConversations, disconnectWs }
}

const pong = { data: '{"type":"pong"}' }

it.each(['open', 'pong'])('recovers when %s never arrives and close stays silent', (missing) => {
  const { wsConnecting, disconnectWs } = start()
  if (missing === 'pong') sockets[0].onopen?.()
  vi.advanceTimersByTime(10_000)
  expect(wsConnecting.value).toBe(false)
  expect(sockets[0].close).toHaveBeenCalledOnce()
  vi.advanceTimersByTime(1000)
  expect(sockets).toHaveLength(2)
  disconnectWs()
  vi.advanceTimersByTime(60_000)
  expect(sockets).toHaveLength(2)
})

it('detects lost heartbeats and refreshes once after a verified reconnect', () => {
  const { wsConnected, loadConversations, disconnectWs } = start()
  const first = sockets[0]
  first.onopen?.()
  const receive = first.onmessage
  receive?.(pong)
  vi.advanceTimersByTime(20_000)
  expect(first.send).toHaveBeenCalledTimes(2)
  receive?.(pong)
  vi.advanceTimersByTime(29_999)
  expect(wsConnected.value).toBe(true)
  vi.advanceTimersByTime(1001)
  expect(sockets).toHaveLength(2)
  receive?.(pong)
  expect(wsConnected.value).toBe(false)
  sockets[1].onopen?.()
  expect(loadConversations).not.toHaveBeenCalled()
  sockets[1].onmessage?.(pong)
  sockets[1].onmessage?.(pong)
  expect(loadConversations).toHaveBeenCalledOnce()
  disconnectWs()
  vi.advanceTimersByTime(60_000)
  expect(sockets[1].send).toHaveBeenCalledOnce()
})

it('schedules one retry when ping throws', () => {
  start()
  sockets[0].send.mockImplementation(() => { throw new Error('closed') })
  sockets[0].onopen?.()
  vi.advanceTimersByTime(1000)
  expect(sockets).toHaveLength(2)
})

it.each([4401, 4403, undefined])('waits for close after error, close code %s', (code) => {
  start()
  sockets[0].onopen?.()
  sockets[0].onmessage?.(pong)
  sockets[0].onerror?.()
  if (code) sockets[0].onclose?.({ code })
  vi.advanceTimersByTime(11_000)
  expect(sockets).toHaveLength(code ? 1 : 2)
})
