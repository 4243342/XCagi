import { afterEach, expect, it, vi } from 'vitest'
import { AuthenticatedEventStream } from './authenticatedEventStream'
const scopeState = vi.hoisted(() => ({ mod: 'mod-a', user: 'u1' }))
vi.mock('@/utils/apiBase', () => ({ getActiveExtensionModHeaders: () => ({ 'X-XCAGI-Active-Mod-Id': scopeState.mod }) }))
vi.mock('@/utils/tenantStorageScopeRuntime', () => ({ getRuntimeTenantStorageScopeInput: () => ({ localUserId: scopeState.user }) }))
vi.mock('@/utils/clientShell', () => ({ clientShellRequestHeaders: () => ({ 'X-XCMAX-Client-Shell': 'enterprise' }) }))
afterEach(() => { vi.unstubAllGlobals(); scopeState.mod = 'mod-a'; scopeState.user = 'u1' })
it('carries scope and decodes fragmented UTF-8 and CRLF', async () => {
  const bytes = new TextEncoder().encode('event: task.snapshot\r\ndata: ["任务"]\r\n\r\n')
  const fetchMock = vi.fn().mockResolvedValue(new Response(new ReadableStream({ start(controller) {
    for (const byte of bytes) controller.enqueue(new Uint8Array([byte]))
    controller.close()
  } })))
  vi.stubGlobal('fetch', fetchMock)
  const stream = new AuthenticatedEventStream('/api/agent/tasks/events/stream')
  const seen = vi.fn()
  stream.addEventListener('task.snapshot', (event) => seen((event as MessageEvent).data))
  await vi.waitFor(() => expect(seen).toHaveBeenCalledWith('["任务"]'))
  expect(fetchMock).toHaveBeenCalledWith('/api/agent/tasks/events/stream', expect.objectContaining({ credentials: 'include', headers: expect.objectContaining({ 'X-XCAGI-Active-Mod-Id': 'mod-a', 'X-XCMAX-Client-Shell': 'enterprise' }) }))
  stream.close()
})
it('shares one physical connection between subscribers of the same URL', async () => {
  const bytes = new TextEncoder().encode('event: task.snapshot\ndata: ["共享"]\n\n')
  const fetchMock = vi.fn().mockResolvedValue(new Response(new ReadableStream({ start(controller) {
    controller.enqueue(bytes)
  } })))
  vi.stubGlobal('fetch', fetchMock)
  const a = new AuthenticatedEventStream('/api/agent/tasks/events/stream')
  const b = new AuthenticatedEventStream('/api/agent/tasks/events/stream')
  const seenA = vi.fn()
  const seenB = vi.fn()
  a.addEventListener('task.snapshot', (event) => seenA((event as MessageEvent).data))
  b.addEventListener('task.snapshot', (event) => seenB((event as MessageEvent).data))
  await vi.waitFor(() => expect(seenA).toHaveBeenCalledWith('["共享"]'))
  expect(seenB).toHaveBeenCalledWith('["共享"]')
  expect(fetchMock).toHaveBeenCalledTimes(1)
  a.close()
  b.close()
})

it('uses the SSE grammar for bare CR, multiline data, event IDs and heartbeats', async () => {
  const bytes = new TextEncoder().encode('\ufeff: keepalive\rid: task-7\revent: task.snapshot\rdata: [\rdata: "任务"]\r\r')
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(new ReadableStream({ start(controller) {
    for (const byte of bytes) controller.enqueue(new Uint8Array([byte]))
    controller.close()
  } }))))
  const stream = new AuthenticatedEventStream('/api/agent/tasks/events/stream')
  const snapshot = vi.fn()
  const heartbeat = vi.fn()
  stream.addEventListener('task.snapshot', snapshot)
  stream.addEventListener('stream.heartbeat', heartbeat)
  await vi.waitFor(() => expect(snapshot).toHaveBeenCalledOnce())
  expect(snapshot.mock.calls[0][0]).toMatchObject({ data: '[\n"任务"]', lastEventId: 'task-7' })
  expect(heartbeat).toHaveBeenCalledOnce()
  stream.close()
})

it('does not log out a new identity when an earlier request returns unauthorized', async () => {
  let resolve!: (response: Response) => void
  vi.stubGlobal('fetch', vi.fn(() => new Promise<Response>(r => { resolve = r })))
  const stream = new AuthenticatedEventStream('/api/agent/tasks/events/stream')
  const unauthorized = vi.fn()
  const reconnect = vi.fn()
  stream.addEventListener('stream.unauthorized', unauthorized)
  stream.onerror = reconnect
  scopeState.user = 'another-user'
  resolve(new Response(null, { status: 401 }))
  await vi.waitFor(() => expect(reconnect).toHaveBeenCalledOnce())
  expect(unauthorized).not.toHaveBeenCalled()
  stream.close()
})

it('stops when the task stream is unauthorized', async () => {
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(null, { status: 401 })))
  const stream = new AuthenticatedEventStream('/api/agent/tasks/events/stream')
  const unauthorized = vi.fn()
  stream.addEventListener('stream.unauthorized', unauthorized)
  await vi.waitFor(() => expect(unauthorized).toHaveBeenCalledOnce())
  expect((unauthorized.mock.calls[0][0] as CustomEvent).detail).toBe(401)
  stream.close()
})

it('suppresses late snapshots and errors after close', async () => {
  let resolve!: (response: Response) => void
  vi.stubGlobal('fetch', vi.fn(() => new Promise<Response>((r) => { resolve = r })))
  const stream = new AuthenticatedEventStream('/api/agent/tasks/events/stream')
  const seen = vi.fn()
  stream.addEventListener('task.snapshot', seen)
  stream.onerror = seen
  stream.close()
  resolve(new Response('event: task.snapshot\ndata: []\n\n'))
  await new Promise((r) => setTimeout(r, 10))
  expect(seen).not.toHaveBeenCalled()
})

it.each(['mod', 'user'] as const)('rejects late snapshots after %s changes', async (field) => {
  scopeState.mod = 'mod-a'
  scopeState.user = 'u1'
  let controller!: ReadableStreamDefaultController<Uint8Array>
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(new ReadableStream<Uint8Array>({ start(c) { controller = c } }))))
  const stream = new AuthenticatedEventStream('/api/agent/tasks/events/stream')
  const seen = vi.fn()
  const reconnect = vi.fn()
  stream.addEventListener('task.snapshot', seen)
  stream.onerror = reconnect
  await Promise.resolve()
  scopeState[field] = 'changed'
  controller.enqueue(new TextEncoder().encode('event: task.snapshot\ndata: ["old scope"]\n\n'))
  await vi.waitFor(() => expect(reconnect).toHaveBeenCalledTimes(1))
  expect(seen).not.toHaveBeenCalled()
  stream.close()
})

it.each(['headers', 'body', 'partial frame'])('retires a stalled shared stream during %s and admits a fresh read', async phase => {
  vi.useFakeTimers()
  const path = '/api/agent/tasks/events/stream'
  const encoder = new TextEncoder()
  let send!: ReadableStreamDefaultController<Uint8Array>
  const body = new ReadableStream<Uint8Array>({start(c) { send = c }})
  let reply!: (response: Response) => void
  const first = new Promise<Response>(resolve => { reply = resolve })
  const fetchMock = vi.fn().mockReturnValueOnce(first)
    .mockResolvedValueOnce(new Response(new ReadableStream({start(c) {
      c.enqueue(encoder.encode('event: task.snapshot\ndata: ["fresh"]\n\n'))
    }})))
  vi.stubGlobal('fetch', fetchMock)
  const a = new AuthenticatedEventStream(path)
  const b = new AuthenticatedEventStream(path)
  const disconnect = vi.fn(), snapshot = vi.fn(), unauthorized = vi.fn()
  a.onerror = b.onerror = disconnect
  a.addEventListener('task.snapshot', snapshot)
  a.addEventListener('stream.unauthorized', unauthorized)
  let next: AuthenticatedEventStream | undefined
  try {
    if (phase !== 'headers') reply(new Response(body))
    await vi.advanceTimersByTimeAsync(20_000)
    if (phase === 'partial frame') send.enqueue(encoder.encode('event: task.snapshot\ndata: ["old"]'))
    expect(disconnect).not.toHaveBeenCalled()
    await vi.advanceTimersByTimeAsync(10_001)
    expect(disconnect).toHaveBeenCalledTimes(2)
    expect(fetchMock.mock.calls[0][1].signal.aborted).toBe(true)
    next = new AuthenticatedEventStream(path)
    next.addEventListener('task.snapshot', snapshot)
    if (phase === 'headers') reply(new Response(null, {status: 401}))
    await vi.advanceTimersByTimeAsync(1)
    expect(fetchMock).toHaveBeenCalledTimes(2)
    expect(unauthorized).not.toHaveBeenCalled()
    expect(snapshot).toHaveBeenCalledOnce()
    expect(snapshot.mock.calls[0][0].data).toBe('["fresh"]')
    expect(disconnect).toHaveBeenCalledTimes(2)
  } finally { a.close(); b.close(); next?.close(); vi.useRealTimers() }
})

it('renews on complete events and heartbeats and stops watching when the last view closes', async () => {
  vi.useFakeTimers()
  let send!: ReadableStreamDefaultController<Uint8Array>
  const cancel = vi.fn()
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(new ReadableStream({
    start(c) { send = c }, cancel,
  }))))
  const stream = new AuthenticatedEventStream('/api/agent/runs/run-1/events/stream?after_event_id=ev1')
  const disconnect = vi.fn()
  stream.onerror = disconnect
  try {
    for (const text of [': keep-alive\n\n', 'event: run.event\ndata: {}\n\n', ': keep-alive\n\n']) {
      await vi.advanceTimersByTimeAsync(20_000)
      send.enqueue(new TextEncoder().encode(text))
    }
    await vi.advanceTimersByTimeAsync(15_000)
    expect(disconnect).not.toHaveBeenCalled()
    stream.close()
    await vi.advanceTimersByTimeAsync(35_000)
    expect(disconnect).not.toHaveBeenCalled()
    expect(cancel).toHaveBeenCalledOnce()
    expect(vi.getTimerCount()).toBe(0)
  } finally { stream.close(); vi.useRealTimers() }
})
