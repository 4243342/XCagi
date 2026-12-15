import { afterEach, describe, expect, it, vi } from 'vitest'
import { ref } from 'vue'
import { runtimeHealthPresentation } from './runtimeHealthPresentation'
import { useSidebarAppVersion } from './useSidebarAppVersion'
import { noteModelPath, resetModelPath } from './modelPathHealth'

afterEach(() => {
  resetModelPath()
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
  vi.useRealTimers()
})

describe('service health presented to the user', () => {
  it('does not claim readiness before a valid health response', () => {
    expect(runtimeHealthPresentation(null, 'checking').tone).toBe('pending')
    expect(runtimeHealthPresentation({}).tone).toBe('pending')
    expect(runtimeHealthPresentation({ status: 'unexpected' }).text).toBe('服务状态待确认')
  })

  it('does not describe an unscoped provider check as local AI or cloud availability', () => {
    const state = runtimeHealthPresentation({
      status: 'degraded', runtime: { status: 'healthy' }, degradedReasons: ['LLM_RUNTIME_UNAVAILABLE'],
    })
    expect(state.text).toBe('部分 AI 能力未就绪')
    expect(state.detail).toContain('业务服务可连接')
    expect(state.detail).toContain('尚未确认可用的模型配置')
    expect(state.tone).toBe('warning')
  })

  it.each([
    ['login_required', 'AI 账号连接异常'],
    ['auth_error', 'AI 账号连接异常'],
    ['configuration_error', '默认 AI 配置不可用'],
    ['connection_error', 'AI 服务连接未完成'],
  ])('shows the current session %s model failure', (status, text) => {
    const state = runtimeHealthPresentation({ status: 'degraded', sessionModel: { status } })
    expect(state.text).toBe(text)
    expect(state.tone).toBe('warning')
    expect(runtimeHealthPresentation({ status: 'unhealthy', sessionModel: { status } }).text).toBe('业务服务异常')
  })

  it('does not call a resolved model configuration a successful completion', () => {
    const state = runtimeHealthPresentation({ status: 'healthy', sessionModel: { status: 'configured', completion: 'not_tested' } })
    expect(state.tone).toBe('online')
    expect(state.detail).toContain('实际模型响应以具体任务为准')
  })

  it('prioritizes business blockers over optional AI degradation', () => {
    expect(runtimeHealthPresentation({
      status: 'degraded', runtime: { blockers: ['database_unavailable'] },
      degradedReasons: ['LLM_RUNTIME_UNAVAILABLE'],
    }).text).toBe('业务服务异常')
  })

  it('reports healthy only from an explicit successful response without blockers', () => {
    expect(runtimeHealthPresentation({ status: 'healthy', runtime: { status: 'healthy' } }).tone).toBe('online')
    expect(runtimeHealthPresentation({ status: 'healthy', degradedReasons: ['DEPENDENCY_UNAVAILABLE'] }).tone).toBe('warning')
  })
})

describe('live sidebar health', () => {
  it('uses the configured business API origin for health checks', async () => {
    const fetchMock = vi.fn().mockResolvedValue({ ok: true, json: async () => ({ status: 'healthy' }) })
    vi.stubGlobal('__XCMAX_API_BASE__', 'https://business.example.test')
    vi.stubGlobal('fetch', fetchMock)
    const sidebar = useSidebarAppVersion({ shouldShowAdminDeployStatus: ref(false) })
    await sidebar.refreshHealthAppVersion()
    expect(fetchMock).toHaveBeenCalledWith('https://business.example.test/api/health?lite=1', expect.objectContaining({ credentials: 'include' }))
    sidebar.stopHealthPolling()
  })

  it('recovers after a connection failure and keeps the product version separate', async () => {
    const fetchMock = vi.fn()
      .mockRejectedValueOnce(new TypeError('Failed to fetch'))
      .mockResolvedValueOnce({ ok: true, json: async () => ({ status: 'healthy', version: '1.0.0.1' }) })
    vi.stubGlobal('fetch', fetchMock)
    const sidebar = useSidebarAppVersion({ shouldShowAdminDeployStatus: ref(false) })
    await sidebar.refreshHealthAppVersion()
    expect(sidebar.runtimeHealth.value.text).toBe('健康检查未响应')
    await sidebar.refreshHealthAppVersion()
    expect(sidebar.runtimeHealth.value.text).toBe('系统正常')
    expect(sidebar.sidebarAppVersionText.value).toBe('v1.0.0.1')
    noteModelPath('degraded')
    expect(sidebar.runtimeHealth.value.text).toBe('模型服务异常')
    expect(sidebar.runtimeHealth.value.text).not.toBe('系统正常')
    noteModelPath('healthy')
    expect(sidebar.runtimeHealth.value.text).toBe('系统正常')
    sidebar.stopHealthPolling()
  })

  it('does not keep 系统正常 after an explicit HTTP 502', async () => {
    const fetchMock = vi.fn()
      .mockResolvedValueOnce({ ok: true, status: 200, json: async () => ({ status: 'healthy', version: '1.0.0.7' }) })
      .mockResolvedValueOnce({ ok: false, status: 502, json: async () => { throw new Error('not json') } })
    vi.stubGlobal('fetch', fetchMock)
    const sidebar = useSidebarAppVersion({ shouldShowAdminDeployStatus: ref(false) })
    await sidebar.refreshHealthAppVersion()
    expect(sidebar.runtimeHealth.value.text).toBe('系统正常')
    await sidebar.refreshHealthAppVersion()
    expect(sidebar.runtimeHealth.value.text).not.toBe('系统正常')
    expect(sidebar.runtimeHealth.value.tone).toBe('offline')
    sidebar.stopHealthPolling()
  })

  it('shows the health body of a degraded HTTP 503 response', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({
      ok: false, status: 503,
      json: async () => ({ status: 'degraded', degradedReasons: ['LLM_RUNTIME_UNAVAILABLE'] }),
    }))
    const sidebar = useSidebarAppVersion({ shouldShowAdminDeployStatus: ref(true) })
    await sidebar.refreshHealthAppVersion()
    expect(sidebar.runtimeHealth.value.tone).toBe('warning')
    expect(sidebar.sidebarAppVersionText.value).toBe('')
    sidebar.stopHealthPolling()
  })

  it('times out a stalled request and stops polling on teardown', async () => {
    vi.useFakeTimers()
    const fetchMock = vi.fn((_url, options: RequestInit) => new Promise((_resolve, reject) => {
      options.signal?.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')))
    }))
    vi.stubGlobal('fetch', fetchMock)
    const sidebar = useSidebarAppVersion({ shouldShowAdminDeployStatus: ref(false) })
    sidebar.startHealthPolling()
    await vi.advanceTimersByTimeAsync(8_000)
    expect(sidebar.runtimeHealth.value.text).toBe('健康检查未响应')
    sidebar.stopHealthPolling()
    await vi.advanceTimersByTimeAsync(60_000)
    expect(fetchMock).toHaveBeenCalledTimes(1)
  })
})

describe('health timestamps and bounded retries', () => {
  function setup(fetchMock) {
    vi.useFakeTimers()
    vi.setSystemTime(new Date('2026-10-21T01:00:00Z'))
    vi.spyOn(document, 'hidden', 'get').mockReturnValue(false)
    vi.stubGlobal('fetch', fetchMock)
    return useSidebarAppVersion({ shouldShowAdminDeployStatus: ref(false) })
  }
  const healthy = () => ({ ok: true, json: async () => ({ status: 'healthy', version: '1.0.0.6' }) })

  it('shows no invented check time before the first completed request', async () => {
    const sidebar = setup(vi.fn().mockResolvedValue(healthy()))
    expect(sidebar.runtimeHealthCheck.value.text).toBe('尚未检测')
    expect(sidebar.runtimeHealthCheck.value.iso).toBe('')
    await sidebar.refreshHealthAppVersion()
    expect(sidebar.runtimeHealthCheck.value.iso).toBe('2026-10-21T01:00:00.000Z')
    expect(sidebar.runtimeHealthCheck.value.title).toContain('2026')
    sidebar.stopHealthPolling()
  })

  it('backs off failures for 60, 120, 240 and at most 300 seconds', async () => {
    const fetchMock = vi.fn().mockRejectedValue(new Error('offline'))
    const sidebar = setup(fetchMock)
    sidebar.startHealthPolling()
    await vi.advanceTimersByTimeAsync(0)
    for (const interval of [60_000, 120_000, 240_000, 300_000, 300_000]) {
      const before = fetchMock.mock.calls.length
      await vi.advanceTimersByTimeAsync(interval - 1)
      expect(fetchMock).toHaveBeenCalledTimes(before)
      await vi.advanceTimersByTimeAsync(1)
      expect(fetchMock).toHaveBeenCalledTimes(before + 1)
    }
    expect(sidebar.runtimeHealthCheck.value.iso).toBe('2026-10-21T01:17:00.000Z')
    sidebar.stopHealthPolling()
    expect(vi.getTimerCount()).toBe(0)
  })

  it('restores the normal 30 second cadence after recovery, including valid 503 bodies', async () => {
    const fetchMock = vi.fn().mockRejectedValueOnce(new Error('offline'))
      .mockResolvedValueOnce({ ok: false, status: 503, json: async () => ({ status: 'degraded', degradedReasons: ['LLM_RUNTIME_UNAVAILABLE'] }) })
      .mockResolvedValue(healthy())
    const sidebar = setup(fetchMock)
    sidebar.startHealthPolling()
    await vi.advanceTimersByTimeAsync(60_000)
    expect(fetchMock).toHaveBeenCalledTimes(2)
    expect(sidebar.runtimeHealth.value.tone).toBe('warning')
    await vi.advanceTimersByTimeAsync(30_000)
    expect(fetchMock).toHaveBeenCalledTimes(3)
    expect(sidebar.runtimeHealth.value.tone).toBe('online')
    sidebar.stopHealthPolling()
  })

  it.each(['http', 'json', 'timeout'])('timestamps a failed %s probe without showing healthy', async (failure) => {
    const fetchMock = failure === 'timeout'
      ? vi.fn((_url, options: RequestInit) => new Promise((_resolve, reject) => options.signal?.addEventListener('abort', () => reject(new Error('timeout')))))
      : vi.fn().mockResolvedValue(failure === 'http'
        ? { ok: false, status: 500 }
        : { ok: true, json: async () => { throw new Error('invalid json') } })
    const sidebar = setup(fetchMock)
    sidebar.startHealthPolling()
    await vi.advanceTimersByTimeAsync(failure === 'timeout' ? 8_000 : 0)
    expect(sidebar.runtimeHealth.value.tone).toBe('offline')
    expect(sidebar.runtimeHealthCheck.value.iso).toBe(failure === 'timeout' ? '2026-10-21T01:00:08.000Z' : '2026-10-21T01:00:00.000Z')
    sidebar.stopHealthPolling()
  })

  it('does not let visibility and online events bypass backoff or duplicate a pending probe', async () => {
    const fetchMock = vi.fn().mockRejectedValueOnce(new Error('offline')).mockImplementation(() => new Promise(() => {}))
    const sidebar = setup(fetchMock)
    sidebar.startHealthPolling()
    await vi.advanceTimersByTimeAsync(0)
    for (let i = 0; i < 5; i++) {
      document.dispatchEvent(new Event('visibilitychange'))
      window.dispatchEvent(new Event('online'))
    }
    await vi.advanceTimersByTimeAsync(30_000)
    expect(fetchMock).toHaveBeenCalledTimes(1)
    await vi.advanceTimersByTimeAsync(30_000)
    document.dispatchEvent(new Event('visibilitychange'))
    window.dispatchEvent(new Event('online'))
    await vi.advanceTimersByTimeAsync(0)
    expect(fetchMock).toHaveBeenCalledTimes(2)
    sidebar.stopHealthPolling()
    expect(vi.getTimerCount()).toBe(0)
  })

  it.each([200, 502, 504])('ignores an old HTTP %s response after stop/start and preserves the new pending request', async (status) => {
    const resolves: Array<(value: unknown) => void> = []
    const fetchMock = vi.fn(() => new Promise((resolve) => resolves.push(resolve)))
    const sidebar = setup(fetchMock)
    sidebar.startHealthPolling()
    await vi.advanceTimersByTimeAsync(0)
    sidebar.stopHealthPolling()
    sidebar.startHealthPolling()
    await vi.advanceTimersByTimeAsync(0)
    resolves[0]({ ...healthy(), status })
    await vi.advanceTimersByTimeAsync(0)
    expect(sidebar.runtimeHealthCheck.value.iso).toBe('')
    const pending = sidebar.refreshHealthAppVersion()
    expect(fetchMock).toHaveBeenCalledTimes(2)
    resolves[1](healthy())
    await pending
    expect(sidebar.runtimeHealthCheck.value.iso).toBe('2026-10-21T01:00:00.000Z')
    sidebar.stopHealthPolling()
    expect(vi.getTimerCount()).toBe(0)
  })

  it('skips hidden-page polling and removes event listeners on teardown', async () => {
    const fetchMock = vi.fn().mockResolvedValue(healthy())
    const sidebar = setup(fetchMock)
    sidebar.startHealthPolling()
    await vi.advanceTimersByTimeAsync(0)
    vi.spyOn(document, 'hidden', 'get').mockReturnValue(true)
    await vi.advanceTimersByTimeAsync(90_000)
    expect(fetchMock).toHaveBeenCalledTimes(1)
    sidebar.stopHealthPolling()
    expect(sidebar.runtimeHealthCheck.value.iso).toBe('2026-10-21T01:00:00.000Z')
    window.dispatchEvent(new Event('online'))
    await vi.advanceTimersByTimeAsync(30_000)
    expect(fetchMock).toHaveBeenCalledTimes(1)
  })
})

it('retries a cold timeout twice before returning to normal polling backoff', async () => {
  vi.useFakeTimers()
  vi.setSystemTime(new Date('2026-10-21T01:00:00Z'))
  vi.spyOn(document, 'hidden', 'get').mockReturnValue(false)
  const fetchMock = vi.fn((_url, options: RequestInit) => new Promise((_resolve, reject) => {
    options.signal?.addEventListener('abort', () => reject(new Error('timeout')))
  }))
  vi.stubGlobal('fetch', fetchMock)
  const sidebar = useSidebarAppVersion({ shouldShowAdminDeployStatus: ref(false) })
  sidebar.startHealthPolling()
  await vi.advanceTimersByTimeAsync(8_000)
  expect(sidebar.runtimeHealthCheck.value.iso).toBe('2026-10-21T01:00:08.000Z')
  // Timeouts at 8s, 24s and 47s. The next regular tick after 107s is 120s.
  for (const delay of [8_000, 23_000, 81_000]) {
    const before = fetchMock.mock.calls.length
    await vi.advanceTimersByTimeAsync(delay - 1)
    expect(fetchMock).toHaveBeenCalledTimes(before)
    await vi.advanceTimersByTimeAsync(1)
    expect(fetchMock).toHaveBeenCalledTimes(before + 1)
  }
  sidebar.stopHealthPolling()
  expect(vi.getTimerCount()).toBe(0)
})


it('does not timestamp a pending request aborted by teardown', async () => {
  vi.useFakeTimers()
  const fetchMock = vi.fn((_url, options: RequestInit) => new Promise((_resolve, reject) => {
    options.signal?.addEventListener('abort', () => reject(new Error('stopped')))
  }))
  vi.stubGlobal('fetch', fetchMock)
  const sidebar = useSidebarAppVersion({ shouldShowAdminDeployStatus: ref(false) })
  sidebar.startHealthPolling()
  await vi.advanceTimersByTimeAsync(0)
  sidebar.stopHealthPolling()
  await vi.advanceTimersByTimeAsync(0)
  expect(sidebar.runtimeHealthCheck.value.iso).toBe('')
  expect(sidebar.runtimeHealth.value.tone).toBe('pending')
  expect(vi.getTimerCount()).toBe(0)
})

it('same-tick stop/start does not start a stale fetch or clear the new request', async () => {
  vi.useFakeTimers()
  const fetchMock = vi.fn().mockResolvedValue({ ok: true, json: async () => ({ status: 'healthy' }) })
  vi.stubGlobal('fetch', fetchMock)
  const sidebar = useSidebarAppVersion({ shouldShowAdminDeployStatus: ref(false) })
  sidebar.startHealthPolling()
  sidebar.stopHealthPolling()
  sidebar.startHealthPolling()
  await vi.advanceTimersByTimeAsync(0)
  expect(fetchMock).toHaveBeenCalledTimes(1)
  expect(sidebar.runtimeHealth.value.tone).toBe('online')
  sidebar.stopHealthPolling()
  expect(vi.getTimerCount()).toBe(0)
})

it('keeps the last healthy status through one navigation-time probe miss', async () => {
  vi.useFakeTimers()
  vi.setSystemTime(new Date('2026-10-21T01:00:00Z'))
  const fetchMock = vi.fn()
    .mockResolvedValueOnce({ ok: true, json: async () => ({ status: 'healthy', version: '1.0.0.7' }) })
    .mockImplementation((_url: string, options: RequestInit) => new Promise((_resolve, reject) => {
      options.signal?.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')))
    }))
  vi.stubGlobal('fetch', fetchMock)
  const sidebar = useSidebarAppVersion({ shouldShowAdminDeployStatus: ref(false) })
  await sidebar.refreshHealthAppVersion()
  expect(sidebar.runtimeHealth.value.text).toBe('系统正常')
  const pending = sidebar.refreshHealthAppVersion()
  await vi.advanceTimersByTimeAsync(8_000)
  await pending
  expect(sidebar.runtimeHealth.value.text).toBe('系统正常')
  expect(sidebar.runtimeHealth.value.tone).not.toBe('offline')
  const again = sidebar.refreshHealthAppVersion()
  await vi.advanceTimersByTimeAsync(8_000)
  await again
  expect(sidebar.runtimeHealth.value.text).toBe('健康检查未响应')
  sidebar.stopHealthPolling()
})

it('clears false offline after xcagi:api-reachable (e.g. successful voice)', async () => {
  vi.useFakeTimers()
  const fetchMock = vi.fn()
    .mockRejectedValueOnce(new TypeError('Failed to fetch'))
    .mockResolvedValue({ ok: true, json: async () => ({ status: 'healthy', version: '1.0.0.7' }) })
  vi.stubGlobal('fetch', fetchMock)
  const sidebar = useSidebarAppVersion({ shouldShowAdminDeployStatus: ref(false) })
  sidebar.startHealthPolling()
  await vi.advanceTimersByTimeAsync(0)
  expect(sidebar.runtimeHealth.value.text).toBe('健康检查未响应')
  window.dispatchEvent(new CustomEvent('xcagi:api-reachable', { detail: { source: 'voice-transcribe' } }))
  await vi.advanceTimersByTimeAsync(0)
  expect(sidebar.runtimeHealth.value.tone).not.toBe('offline')
  sidebar.stopHealthPolling()
})

it('does not re-probe health when an API success arrives while health is already confirmed', async () => {
  vi.useFakeTimers()
  const fetchMock = vi.fn().mockResolvedValue({ ok: true, json: async () => ({ status: 'healthy', version: '1.0.0.7' }) })
  vi.stubGlobal('fetch', fetchMock)
  const sidebar = useSidebarAppVersion({ shouldShowAdminDeployStatus: ref(false) })
  sidebar.startHealthPolling()
  await vi.advanceTimersByTimeAsync(0)
  expect(fetchMock).toHaveBeenCalledTimes(1)
  window.dispatchEvent(new CustomEvent('xcagi:api-reachable', { detail: { source: 'api' } }))
  await vi.advanceTimersByTimeAsync(0)
  expect(fetchMock).toHaveBeenCalledTimes(1)
  expect(sidebar.runtimeHealth.value.text).toBe('系统正常')
  sidebar.stopHealthPolling()
})

it('a successful voice API cannot certify overall health while health checks fail', async () => {
  vi.useFakeTimers()
  vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new TypeError('health unavailable')))
  const sidebar = useSidebarAppVersion({ shouldShowAdminDeployStatus: ref(false) })
  sidebar.startHealthPolling()
  await vi.advanceTimersByTimeAsync(0)
  window.dispatchEvent(new CustomEvent('xcagi:api-reachable'))
  await vi.advanceTimersByTimeAsync(0)
  expect(sidebar.runtimeHealth.value.tone).toBe('pending')
  expect(sidebar.runtimeHealth.value.text).toContain('状态待确认')
  sidebar.stopHealthPolling()
})

it('does not repeatedly probe unavailable health on ordinary API responses', async () => {
  vi.useFakeTimers()
  vi.setSystemTime(new Date('2026-10-21T01:00:00Z'))
  vi.spyOn(document, 'hidden', 'get').mockReturnValue(false)
  const fetchMock = vi.fn()
    .mockRejectedValueOnce(new Error('initial health unavailable'))
    .mockRejectedValueOnce(new Error('health still unavailable'))
    .mockResolvedValue({ ok: true, json: async () => ({ status: 'healthy' }) })
  vi.stubGlobal('fetch', fetchMock)
  const sidebar = useSidebarAppVersion({ shouldShowAdminDeployStatus: ref(true) })
  try {
    sidebar.startHealthPolling()
    await vi.advanceTimersByTimeAsync(0)
    expect(sidebar.runtimeHealth.value.text).toBe('健康检查未响应')
    window.dispatchEvent(new CustomEvent('xcagi:api-reachable'))
    await vi.advanceTimersByTimeAsync(0)
    expect(fetchMock).toHaveBeenCalledTimes(2)
    expect(sidebar.runtimeHealth.value.text).toBe('服务可连接，状态待确认')
    for (let i = 0; i < 5; i++) {
      window.dispatchEvent(new CustomEvent('xcagi:api-reachable'))
      await vi.advanceTimersByTimeAsync(1_000)
    }
    expect(fetchMock).toHaveBeenCalledTimes(2)
    expect(sidebar.runtimeHealth.value.tone).toBe('pending')
    await vi.advanceTimersByTimeAsync(55_000)
    expect(fetchMock).toHaveBeenCalledTimes(3)
    expect(sidebar.runtimeHealth.value.text).toBe('系统正常')
  } finally {
    sidebar.stopHealthPolling()
  }
})

it('releases a stuck health body and ignores late confirmation after a new check', async () => {
  vi.useFakeTimers()
  let complete!: (body: unknown) => void
  const fetchMock = vi.fn()
    .mockResolvedValueOnce({ ok: true, json: () => new Promise(resolve => { complete = resolve }) })
    .mockResolvedValueOnce({ ok: true, json: async () => ({ status: 'degraded' }) })
  vi.stubGlobal('fetch', fetchMock)
  const sidebar = useSidebarAppVersion({ shouldShowAdminDeployStatus: ref(true) })
  const pending = sidebar.refreshHealthAppVersion()
  await vi.advanceTimersByTimeAsync(8_000)
  await pending
  expect(sidebar.runtimeHealth.value.tone).toBe('offline')
  await sidebar.refreshHealthAppVersion()
  complete({ status: 'healthy' })
  await vi.advanceTimersByTimeAsync(0)
  expect(sidebar.runtimeHealth.value.tone).toBe('warning')
  sidebar.stopHealthPolling()
})

it('does not keep a healthy badge for an unstructured gateway 503', async () => {
  vi.useFakeTimers()
  const fetchMock = vi.fn()
    .mockResolvedValueOnce({ ok: true, json: async () => ({ status: 'healthy' }) })
    .mockResolvedValueOnce(new Response('Service unavailable', { status: 503 }))
  vi.stubGlobal('fetch', fetchMock)
  const sidebar = useSidebarAppVersion({ shouldShowAdminDeployStatus: ref(true) })
  await sidebar.refreshHealthAppVersion()
  await sidebar.refreshHealthAppVersion()
  expect(sidebar.runtimeHealth.value.tone).toBe('offline')
  sidebar.stopHealthPolling()
})

it('rechecks an unconfirmed but reachable service after 15 seconds without promoting arbitrary API replies', async () => {
  vi.useFakeTimers()
  vi.spyOn(document, 'hidden', 'get').mockReturnValue(false)
  const fetchMock = vi.fn()
    .mockResolvedValueOnce({ ok: true, json: async () => ({ status: 'healthy' }) })
    .mockRejectedValueOnce(new Error('offline'))
    .mockRejectedValueOnce(new Error('offline'))
    .mockResolvedValue({ ok: true, json: async () => ({ status: 'healthy' }) })
  vi.stubGlobal('fetch', fetchMock)
  const sidebar = useSidebarAppVersion({ shouldShowAdminDeployStatus: ref(true) })
  await sidebar.refreshHealthAppVersion()
  sidebar.markApiReachable()
  await sidebar.refreshHealthAppVersion()
  await vi.advanceTimersByTimeAsync(8_000)
  expect(sidebar.runtimeHealth.value.tone).toBe('pending')
  await vi.advanceTimersByTimeAsync(14_999)
  expect(fetchMock).toHaveBeenCalledTimes(3)
  await vi.advanceTimersByTimeAsync(1)
  expect(sidebar.runtimeHealth.value.text).toBe('系统正常')
  sidebar.stopHealthPolling()
})

it('retries a slow startup probe when another API succeeds and waits for the health result', async () => {
  vi.useFakeTimers()
  vi.spyOn(document, 'hidden', 'get').mockReturnValue(false)
  const fetchMock = vi.fn()
    .mockImplementationOnce(() => new Promise(() => {}))
    .mockImplementationOnce(() => new Promise(resolve => setTimeout(() => {
      resolve({ ok: true, json: async () => ({ status: 'healthy' }) })
    }, 11_550)))
  vi.stubGlobal('fetch', fetchMock)
  const sidebar = useSidebarAppVersion({ shouldShowAdminDeployStatus: ref(true) })
  try {
    sidebar.startHealthPolling()
    await vi.advanceTimersByTimeAsync(4_000)
    window.dispatchEvent(new CustomEvent('xcagi:api-reachable'))
    await vi.advanceTimersByTimeAsync(4_000)
    expect(sidebar.runtimeHealth.value.text).toBe('服务可连接，状态待确认')
    await vi.advanceTimersByTimeAsync(15_000)
    expect(fetchMock).toHaveBeenCalledTimes(2)
    await vi.advanceTimersByTimeAsync(11_549)
    expect(sidebar.runtimeHealth.value.tone).toBe('pending')
    await vi.advanceTimersByTimeAsync(1)
    expect(sidebar.runtimeHealth.value.text).toBe('系统正常')
    expect(fetchMock).toHaveBeenCalledTimes(2)
  } finally {
    sidebar.stopHealthPolling()
  }
})

it('still aborts a stalled reachable probe at 15s and expires the longer deadline', async () => {
  vi.useFakeTimers()
  vi.spyOn(document, 'hidden', 'get').mockReturnValue(true)
  const signals: AbortSignal[] = []
  vi.stubGlobal('fetch', vi.fn((_url, options) => {
    signals.push(options.signal)
    return new Promise(() => {})
  }))
  const sidebar = useSidebarAppVersion({ shouldShowAdminDeployStatus: ref(true) })
  try {
    sidebar.markApiReachable()
    const slow = sidebar.refreshHealthAppVersion()
    await vi.advanceTimersByTimeAsync(14_999)
    expect(signals[0].aborted).toBe(false)
    await vi.advanceTimersByTimeAsync(1)
    await slow
    expect(signals[0].aborted).toBe(true)
    expect(sidebar.runtimeHealth.value.tone).toBe('pending')
    await vi.advanceTimersByTimeAsync(15_001)
    const expired = sidebar.refreshHealthAppVersion()
    await vi.advanceTimersByTimeAsync(8_000)
    await expired
    expect(signals[1].aborted).toBe(true)
    expect(sidebar.runtimeHealth.value.tone).toBe('offline')
  } finally {
    sidebar.stopHealthPolling()
  }
})
