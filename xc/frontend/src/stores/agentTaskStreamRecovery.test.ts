import { createPinia } from 'pinia'
import { expect, it, vi } from 'vitest'
import { useAgentTaskCenterStore } from './agentTaskCenter'

const path = '/api/agent/tasks/events/stream'
vi.mock('@/api/core', () => ({ buildFullApiUrl: (url: string) => url }))
vi.mock('@/api/agentRuns', () => ({default: {
  taskEventStreamPath: () => path,
  listTasks: async () => ({success: true, data: []}),
  getTaskRuntime: async () => ({success: true, data: {}}),
}}))

it.each(['silent', 'immediate error'])('recovers a %s task stream using the existing store reconnect delay', async failure => {
  vi.useFakeTimers()
  const fetchMock = vi.fn().mockImplementationOnce(() => {
    if (failure === 'immediate error') throw new Error('adapter failed')
    return new Promise(() => {})
  }).mockResolvedValueOnce(new Response(new ReadableStream({start(c) {
    const record = {task_id: 'original', active_run_id: 'first', status: 'completed', attempt: 1}
    c.enqueue(new TextEncoder().encode('event: task.snapshot\ndata: ' + JSON.stringify([record]) + '\n\n'))
  }})))
  vi.stubGlobal('fetch', fetchMock)
  const store = useAgentTaskCenterStore(createPinia())
  try {
    store.start()
    await vi.advanceTimersByTimeAsync((failure === 'silent' ? 30_000 : 0) + 1499)
    expect(fetchMock).toHaveBeenCalledOnce()
    expect(store.connected).toBe(false)
    await vi.advanceTimersByTimeAsync(2)
    expect(fetchMock).toHaveBeenCalledTimes(2)
    for (const [url, opts] of fetchMock.mock.calls) {
      expect(url).toBe(path)
      expect(opts.method ?? 'GET').toBe('GET')
    }
    expect(store.connected).toBe(true)
    expect(store.tasks).toMatchObject([{task_id: 'original', status: 'completed'}])
    store.stop()
    await vi.advanceTimersByTimeAsync(60_000)
    expect(fetchMock).toHaveBeenCalledTimes(2)
  } finally { store.stop(); store.$dispose(); vi.unstubAllGlobals(); vi.useRealTimers() }
})
