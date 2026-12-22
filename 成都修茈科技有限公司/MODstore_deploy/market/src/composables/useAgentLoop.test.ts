import { ref } from 'vue'
import { useLeftRailAgent } from '../views/workbench/panels/left-rail/useLeftRailAgent'
import { createPinia, setActivePinia } from 'pinia'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { useWorkbenchStore } from '../stores/workbench'
import { useAgentLoop } from './useAgentLoop'

vi.mock('../infrastructure/storage/tokenStore', () => ({
  getAccessToken: vi.fn(() => 'agent-token'),
}))

function sseResponse(events: Array<Record<string, unknown> | string>, options: ResponseInit = {}) {
  const body = events.map((event) => (typeof event === 'string' ? event : `data: ${JSON.stringify(event)}`)).join('\n') + '\n'
  return new Response(body, { status: 200, ...options })
}

describe('useAgentLoop', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.restoreAllMocks()
  })

  it('consumes every employee draft stage and finishes with a manifest', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () =>
        sseResponse([
          { event: 'review_reply', message: 'ignored structural event' },
          { event: 'clarification_question', message: 'question' },
          { event: 'stage_start', stage: 'parse_intent' },
          { event: 'stage_progress', stage: 'design_v2', message: 'working' },
          { event: 'stage_done', stage: 'assemble', data: { ok: true } },
          { event: 'stage_error', stage: 'suggest_skills', error: 'optional failure' },
          { event: 'pipeline_done', manifest: { id: 'employee-a' } },
          'data: malformed-json',
        ]),
      ),
    )
    const loop = useAgentLoop()
    const result = await loop.runEmployeeDraft('build employee', {
      provider: 'deepseek',
      model: 'chat',
      suggestedId: 'employee-a',
    })
    const store = useWorkbenchStore()
    const run = store.agentRuns.find((candidate) => candidate.id === result.runId)
    expect(run?.status).toBe('done')
    expect(run?.events.length).toBeGreaterThanOrEqual(4)
    expect(result.runId).toBeTruthy()
    result.abort()
  })

  it('records pipeline errors and resumes an early stream ending by job polling', async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(sseResponse([{ event: 'pipeline_error', error: 'bad pipeline' }]))
      .mockResolvedValueOnce(sseResponse([{ event: 'stage_start', stage: 'parse_intent' }]))
      .mockResolvedValueOnce(
        new Response(
          JSON.stringify({
            job_id: 'ed-test',
            status: 'done',
            events: [
              { event: 'stage_start', stage: 'parse_intent' },
              { event: 'stage_done', stage: 'parse_intent', data: { id: 'resumed' } },
              { event: 'pipeline_done', manifest: { id: 'resumed' } },
            ],
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        ),
      )
    vi.stubGlobal('fetch', fetchMock)
    const loop = useAgentLoop()
    await loop.runEmployeeDraft('bad')
    expect(useWorkbenchStore().currentRun?.status).toBe('error')
    await loop.runEmployeeDraft('ends early')
    const store = useWorkbenchStore()
    expect(store.currentRun?.status).toBe('done')
    expect(store.target.manifest.id).toBe('resumed')
    expect(fetchMock.mock.calls.at(-1)?.[0]).toContain('/api/workbench/employee-ai/draft/jobs/')
  })

  it('maps script workflow progress, completion and error events', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () =>
        sseResponse([
          { event: 'context', message: 'context' },
          { type: 'plan', message: 'plan' },
          { event: 'done', result: { ok: true } },
        ]),
      ),
    )
    const loop = useAgentLoop()
    await loop.runScriptWorkflow({ description: 'script task' })
    expect(useWorkbenchStore().agentRuns[0]?.status).toBe('done')

    vi.stubGlobal(
      'fetch',
      vi.fn(async () => sseResponse([{ event: 'error', error: 'boom' }])),
    )
    await loop.runScriptWorkflow({ brief: 'bad script' })
    expect(useWorkbenchStore().agentRuns[0]?.status).toBe('error')
  })

  it('surfaces HTTP JSON errors, missing bodies and network failures', async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(
        new Response(JSON.stringify({ detail: 'denied' }), {
          status: 403,
          headers: { 'Content-Type': 'application/json' },
        }),
      )
      .mockResolvedValueOnce({ ok: true, status: 200, body: null })
      .mockRejectedValueOnce(new Error('offline'))
    vi.stubGlobal('fetch', fetchMock)
    const loop = useAgentLoop()
    await loop.runEmployeeDraft('denied')
    expect(useWorkbenchStore().employeeDraftStatus.fatalError).toBe('denied')
    await loop.runScriptWorkflow({ description: 'no body' })
    expect(useWorkbenchStore().agentRuns[0]?.status).toBe('error')
    await loop.runScriptWorkflow({ description: 'offline' })
    expect(useWorkbenchStore().agentRuns[0]?.events.at(-1)?.stage).toBe('network')
  })
})

describe('workbench stream recovery', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    return () => {
      vi.useRealTimers()
      vi.unstubAllGlobals()
    }
  })

  it('stops before headers and keeps a replacement draft active despite a late first response', async () => {
    function deferredResponse() {
      let resolve!: (response: Response) => void
      const promise = new Promise<Response>((done) => {
        resolve = done
      })
      return { promise, resolve }
    }
    const first = deferredResponse()
    const second = deferredResponse()
    const fetchMock = vi.fn().mockReturnValueOnce(first.promise).mockReturnValueOnce(second.promise)
    vi.stubGlobal('fetch', fetchMock)
    const store = useWorkbenchStore()
    const rail = useLeftRailAgent({ store, agentLoop: useAgentLoop(), view: ref('list'), loadEmployees: async () => {} })
    rail.agentInput.value = 'draft'
    const pending = rail.runAgentDraft()
    rail.abortCurrentRun()
    expect(fetchMock.mock.calls[0][1].signal.aborted).toBe(true)
    const replacement = rail.retryEmployeeDraft()
    await pending
    expect(rail.agentRunning.value).toBe(true)
    first.resolve(sseResponse([{ event: 'pipeline_done', manifest: { id: 'obsolete' } }]))
    await vi.waitFor(() => expect(store.agentRuns[1].status).toBe('error'))
    expect(store.employeeDraftStatus.phase).toBe('running')
    expect(store.target.manifest.id).not.toBe('obsolete')
    second.resolve(sseResponse([{ event: 'pipeline_done', manifest: { id: 'replacement' } }]))
    await replacement
    expect(rail.agentRunning.value).toBe(false)
    expect(store.target.manifest.id).toBe('replacement')
  })

  it('ends idle reads, releases the stream and keeps the brief for a manual retry', async () => {
    vi.useFakeTimers()
    const cancel = vi.fn()
    const request = vi.fn(async () => new Response(new ReadableStream({ cancel })))
    vi.stubGlobal('fetch', request)
    const pending = useAgentLoop().runEmployeeDraft('keep me')
    await vi.advanceTimersByTimeAsync(120_000)
    await pending
    const store = useWorkbenchStore()
    expect(store.currentRun).toMatchObject({ status: 'error', brief: 'keep me' })
    expect(store.employeeDraftStatus.fatalError).toContain('超时')
    expect(cancel).toHaveBeenCalledOnce()
    expect(request).toHaveBeenCalledOnce()
    expect(vi.getTimerCount()).toBe(0)
  })

  it('stops waiting when the target changes', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(() => new Promise(() => {})),
    )
    const pending = useAgentLoop().runEmployeeDraft('first')
    const store = useWorkbenchStore()
    store.setTarget('employee', 'next', { id: 'next' })
    await pending
    expect(store.currentRun?.status).toBe('error')
    expect(store.target.manifest.id).toBe('next')
  })

  it('accepts a terminal event without waiting for EOF and ignores later events', async () => {
    const cancel = vi.fn()
    const stream = new ReadableStream({
      start(controller) {
        controller.enqueue(new TextEncoder().encode('data:{"event":"done"}\ndata: {"event":"error"}\n'))
      },
      cancel,
    })
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => new Response(stream)),
    )
    await useAgentLoop().runScriptWorkflow({})
    expect(useWorkbenchStore().currentRun?.status).toBe('done')
    expect(cancel).toHaveBeenCalledOnce()
  })

  it('settles a truncated script and consumes a final unterminated event', async () => {
    vi.stubGlobal(
      'fetch',
      vi
        .fn()
        .mockResolvedValueOnce(sseResponse([{ event: 'plan' }]))
        .mockResolvedValueOnce(new Response('data:{"event":"done"}')),
    )
    const loop = useAgentLoop()
    await loop.runScriptWorkflow({})
    expect(useWorkbenchStore().currentRun?.status).toBe('error')
    await loop.runScriptWorkflow({})
    expect(useWorkbenchStore().currentRun?.status).toBe('done')
  })
})
