import { beforeEach, describe, expect, it, vi } from 'vitest'

const core = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }))
vi.mock('@/api/core', () => ({ default: core }))

beforeEach(() => {
  vi.resetModules()
  core.get.mockReset().mockResolvedValue({ ok: true })
  core.post.mockReset().mockResolvedValue({ success: true })
})

describe('original admin duty read adapter', () => {
  it.each(['Status', 'Manifest'] as const)('preserves the default %s GET contract', async resource => {
    const { default: api } = await import('../../../admin-console/src/api/xcmaxMarketProxy')
    await api[`getEmployee${resource}`]('emp/one')
    expect(core.get.mock.calls).toEqual([
      ['/api/xcmax/local/duty-graph/health'],
      [`/api/xcmax/local/employees/emp%2Fone/${resource.toLowerCase()}`],
    ])
  })

  it.each(['Status', 'Manifest'] as const)('passes the same %s signal in request options, not query parameters', async resource => {
    const { default: api } = await import('../../../admin-console/src/api/xcmaxMarketProxy')
    const options = { signal: new AbortController().signal }
    await api[`getEmployee${resource}`]('emp/one', options)
    expect(core.get).toHaveBeenLastCalledWith(
      `/api/xcmax/local/employees/emp%2Fone/${resource.toLowerCase()}`, {}, options,
    )
    expect(core.get.mock.calls.at(-1)?.[2]).toBe(options)
  })

  it.each(['Status', 'Manifest'] as const)('preserves %s cancellation as a failed observation', async resource => {
    const { default: api } = await import('../../../admin-console/src/api/xcmaxMarketProxy')
    const failure = new DOMException('Observation stopped', 'AbortError')
    core.get.mockResolvedValueOnce({ ok: true }).mockRejectedValueOnce(failure)
    await expect(api[`getEmployee${resource}`]('emp-one', { signal: new AbortController().signal })).rejects.toBe(failure)
  })

  it.each(['Status', 'Manifest'] as const)('does not read %s after an unavailable local runtime', async resource => {
    const { default: api } = await import('../../../admin-console/src/api/xcmaxMarketProxy')
    core.get.mockRejectedValueOnce({ status: 404 })
    await expect(api[`getEmployee${resource}`]('emp-one')).rejects.toThrow('运行时不可用')
    expect(core.get).toHaveBeenCalledTimes(1)
  })

  it('keeps business submissions on the original authenticated POST path', async () => {
    const { default: api } = await import('../../../admin-console/src/api/xcmaxMarketProxy')
    await api.executeEmployeeTask('emp/one', 'original action', { record: 7 })
    expect(core.post).toHaveBeenCalledWith('/api/xcmax/market-proxy/employees/emp%2Fone/execute', {
      task: 'original action', input_data: { record: 7 },
    }, expect.objectContaining({ retry: false, authRetried: true }))
  })
})
