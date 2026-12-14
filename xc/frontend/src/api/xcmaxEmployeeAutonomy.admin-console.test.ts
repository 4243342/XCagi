import { beforeEach, describe, expect, it, vi } from 'vitest'

const { mockApi } = vi.hoisted(() => ({
  mockApi: {
    get: vi.fn(),
    post: vi.fn(),
  },
}))

vi.mock('@/api/core', () => ({ default: mockApi }))

import { xcmaxEmployeeAutonomyApi } from '../../../admin-console/src/api/xcmaxEmployeeAutonomy'

describe('admin employee autonomy API', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  it('uses the backend batch review contract', async () => {
    mockApi.post.mockResolvedValue({ ok: true })

    await xcmaxEmployeeAutonomyApi.batchReview({
      ids: [11, 12],
      action: 'approve',
      dispatch_now: true,
    })

    expect(mockApi.post).toHaveBeenCalledWith(
      '/api/xcmax/market-proxy/admin/employee-autonomy/suggestions/batch-review',
      { ids: [11, 12], action: 'approve', dispatch_now: true },
    )
  })

  it('loads execution coverage through the authenticated market proxy', async () => {
    mockApi.get.mockResolvedValue({ ok: true })

    await xcmaxEmployeeAutonomyApi.executionCoverage({ window_hours: 24 })

    expect(mockApi.get).toHaveBeenCalledWith(
      '/api/xcmax/market-proxy/admin/employee-autonomy/execution-coverage',
      { window_hours: 24 },
    )
  })

  it('reads only the management ledger and does not fall back to the market on a 404', async () => {
    const controller = new AbortController()
    const missing = Object.assign(new Error('missing'), { status: 404 })
    mockApi.get.mockRejectedValueOnce(missing)
    await expect(xcmaxEmployeeAutonomyApi.localExecutionCoverage(controller.signal)).rejects.toBe(missing)
    expect(mockApi.get).toHaveBeenCalledExactlyOnceWith(
      '/api/xcmax/local/employees/execution-coverage', {},
      { signal: controller.signal, quiet: true, retry: false, cache: 'no-store' },
    )
    expect(mockApi.post).not.toHaveBeenCalled()
  })

  it('loads scheduler runtime and falls back only on a missing proxy route', async () => {
    mockApi.get
      .mockRejectedValueOnce(Object.assign(new Error('not found'), { status: 404 }))
      .mockResolvedValueOnce({ ok: true })

    await xcmaxEmployeeAutonomyApi.runtime()

    expect(mockApi.get).toHaveBeenNthCalledWith(1, '/api/xcmax/market-proxy/scheduler/runtime')
    expect(mockApi.get).toHaveBeenNthCalledWith(2, '/api/scheduler/runtime')
  })

  it('propagates the read deadline through a proxy fallback and never retries an aborted read', async () => {
    const controller = new AbortController()
    const missing = Object.assign(new Error('missing'), { status: 404 })
    mockApi.get.mockRejectedValueOnce(missing).mockResolvedValueOnce({ items: [] })
    await xcmaxEmployeeAutonomyApi.listQuestions({}, controller.signal)
    for (const call of mockApi.get.mock.calls) {
      expect(call[2].signal).toBe(controller.signal)
      expect(call[2].retry).toBe(false)
    }
    mockApi.get.mockImplementationOnce(async () => { controller.abort(); throw missing })
    await expect(xcmaxEmployeeAutonomyApi.runtime(controller.signal)).rejects.toBe(missing)
    expect(mockApi.get).toHaveBeenCalledTimes(3)
  })
})

it('does not send a second write after cancellation and a late proxy 404', async () => {
  mockApi.post.mockReset()
  const ctrl = new AbortController()
  mockApi.post.mockImplementationOnce(async () => {
    ctrl.abort()
    throw Object.assign(new Error('late'), { status: 404 })
  })
  await expect(xcmaxEmployeeAutonomyApi.approveSuggestion(4, ctrl.signal)).rejects.toThrow('late')
  expect(mockApi.post).toHaveBeenCalledExactlyOnceWith(
    '/api/xcmax/market-proxy/admin/employee-autonomy/suggestions/4/approve', {},
    { signal: ctrl.signal, quiet: true, retry: false },
  )
})
