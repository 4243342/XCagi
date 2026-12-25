import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { productReadAccountEpoch } from '@/utils/productReadAccountScope'
import { setRuntimeTenantStorageScopeInput } from '@/utils/tenantStorageScopeRuntime'
import { fetchEmployeeDirectory, invalidateEmployeeDirectoryCache } from './employeeDirectory'

const request = vi.hoisted(() => ({ fetch: vi.fn(), modId: '' }))
const session = vi.hoisted(() => ({ known: true }))
vi.mock('@/utils/apiBase', () => ({
  apiFetch: request.fetch,
  getActiveExtensionModHeaders: () => ({ 'X-XCAGI-Active-Mod-Id': request.modId }),
  getClientModsUiOffHeader: () => ({}),
}))
vi.mock('@/utils/authSessionCache', () => ({
  hasKnownEnterpriseSession: () => session.known,
}))

function response(id: string) {
  return new Response(JSON.stringify({ success: true, data: { employees: [{ pack_id: id, label: id }] } }))
}
function account(id: string) {
  setRuntimeTenantStorageScopeInput({ tenantId: 1, localUserId: id })
  productReadAccountEpoch.value++
}

describe('employee directory ownership and recovery', () => {
  beforeEach(() => {
    request.fetch.mockReset()
    request.modId = ''
    session.known = true
    invalidateEmployeeDirectoryCache()
    account('a')
  })

  it('returns an empty directory without requesting the API before login', async () => {
    session.known = false
    expect(await fetchEmployeeDirectory()).toEqual([])
    expect(request.fetch).not.toHaveBeenCalled()
  })
  afterEach(() => setRuntimeTenantStorageScopeInput(null))

  it('expires a stalled response body, releases the shared read and discards late rows after retry', async () => {
    vi.useFakeTimers()
    try {
      let finish!: (value: unknown) => void
      request.fetch.mockResolvedValueOnce({ ok: true, json: () => new Promise(resolve => { finish = resolve }) })
      const first = expect(fetchEmployeeDirectory()).rejects.toThrow('读取员工目录超时')
      const second = expect(fetchEmployeeDirectory()).rejects.toThrow('读取员工目录超时')
      expect(request.fetch).toHaveBeenCalledOnce()
      await vi.advanceTimersByTimeAsync(10_000)
      await Promise.all([first, second])
      expect(request.fetch.mock.calls[0][1].signal.aborted).toBe(true)
      request.fetch.mockResolvedValueOnce(response('current'))
      const current = await fetchEmployeeDirectory()
      expect(current[0].pack_id).toBe('current')
      finish({ success: true, data: { employees: [{ pack_id: 'late' }] } })
      await vi.advanceTimersByTimeAsync(0)
      expect(await fetchEmployeeDirectory()).toBe(current)
      expect(request.fetch).toHaveBeenCalledTimes(2)
    } finally {
      vi.useRealTimers()
    }
  })

  it('isolates broken and ambiguous employees without caching a partial directory', async () => {
    const good = { pack_id: 'ready', label: '可用员工', runtime_ok: true }
    const duplicate = { ...good, pack_id: 'duplicate' }
    const employees = [
      null, good, duplicate, { ...duplicate, runtime_ok: false },
      { ...good, pack_id: 'broken', runtime_ok: 'false' },
      { ...good, pack_id: 'skills', management_skills: [null] },
      { ...good, pack_id: '   ' },
    ]
    request.fetch.mockResolvedValueOnce(response('before'))
    await fetchEmployeeDirectory()
    request.fetch.mockResolvedValueOnce(new Response(JSON.stringify({ success: true, data: { employees } })))
    expect(await fetchEmployeeDirectory({ force: true })).toEqual([good])
    request.fetch.mockResolvedValueOnce(response('recovered'))
    expect((await fetchEmployeeDirectory())[0].pack_id).toBe('recovered')
  })

  it.each([
    { employees: [null] },
    { employees: [], count: 2 },
    { employees: [{ pack_id: 'bad', label: '异常', runtime_ok: true, prompt_only: true }] },
  ])('rejects an unreadable directory and allows a genuine empty response %#', async data => {
    request.fetch.mockResolvedValueOnce(new Response(JSON.stringify({ success: true, data })))
    await expect(fetchEmployeeDirectory()).rejects.toThrow('响应无效')
    request.fetch.mockResolvedValueOnce(new Response(JSON.stringify({ success: true, data: { employees: [], count: 0 } })))
    expect(await fetchEmployeeDirectory()).toEqual([])
  })

  it('retains the current account cache after a failed refresh without presenting success', async () => {
    request.fetch.mockResolvedValueOnce(response('employee-a'))
    const rows = await fetchEmployeeDirectory()
    request.fetch.mockRejectedValueOnce(new Error('offline'))
    await expect(fetchEmployeeDirectory({ force: true })).rejects.toThrow('offline')
    expect(await fetchEmployeeDirectory()).toBe(rows)
    request.fetch.mockResolvedValueOnce(new Response(JSON.stringify({ success: false })))
    await expect(fetchEmployeeDirectory({ force: true })).rejects.toThrow('响应无效')
    expect(await fetchEmployeeDirectory()).toBe(rows)
  })

  it('does not reuse a directory for a different user in the same tenant', async () => {
    request.fetch.mockResolvedValueOnce(response('employee-a'))
    await fetchEmployeeDirectory()
    account('b')
    request.fetch.mockResolvedValueOnce(response('employee-b'))
    expect((await fetchEmployeeDirectory())[0].pack_id).toBe('employee-b')
    expect(request.fetch).toHaveBeenCalledTimes(2)
  })

  it('rejects an old A response even after switching A → B → A', async () => {
    let complete!: (value: Response) => void
    request.fetch.mockReturnValueOnce(new Promise(resolve => { complete = resolve }))
    const pending = fetchEmployeeDirectory()
    account('b')
    account('a')
    request.fetch.mockResolvedValueOnce(response('fresh-a'))
    const current = await fetchEmployeeDirectory()
    complete(response('stale-a'))
    await expect(pending).rejects.toThrow('上下文已变更')
    expect(await fetchEmployeeDirectory()).toBe(current)
  })

  it('shares simultaneous reads in one scope and retires them after a mod switch', async () => {
    let complete!: (value: Response) => void
    request.fetch.mockReturnValueOnce(new Promise(resolve => { complete = resolve }))
    const first = fetchEmployeeDirectory({ force: true })
    const second = fetchEmployeeDirectory({ force: true })
    expect(request.fetch).toHaveBeenCalledTimes(1)
    request.modId = 'another-authorized-mod'
    complete(response('old-mod'))
    await expect(first).rejects.toThrow('上下文已变更')
    await expect(second).rejects.toThrow('上下文已变更')
  })
})
