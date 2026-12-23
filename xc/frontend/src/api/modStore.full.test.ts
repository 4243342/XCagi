import { describe, it, expect, vi, beforeEach } from 'vitest'

vi.mock('@/utils/apiBase', () => ({
  apiFetch: vi.fn(),
  DEFAULT_MOD_API_TIMEOUT_MS: 30000,
}))
vi.mock('@/utils/platformShellApi', () => ({
  clearDeliverableStatusCache: vi.fn(),
}))
vi.mock('@/constants/officeEmployeePack', () => ({
  OFFICE_EMPLOYEE_PKG_IDS: ['office-1', 'office-2'],
}))

import { apiFetch } from '@/utils/apiBase'
import * as modStore from './modStore'

const mockFetch = vi.mocked(apiFetch)

function okJson(data: unknown, extra: Record<string, unknown> = {}) {
  return { ok: true, json: async () => ({ success: true, data, ...extra }) } as Response
}
function failJson(error = 'boom') {
  return { ok: true, json: async () => ({ success: false, error }) } as Response
}
function notOk(body: Record<string, unknown> = {}) {
  return { ok: false, statusText: 'Server Error', json: async () => body } as Response
}

describe('modStore api full surface', () => {
  beforeEach(() => {
    mockFetch.mockReset()
  })

  it('getModCatalog success and failure', async () => {
    mockFetch.mockResolvedValueOnce(okJson({ installed: [], available: [], indexed_count: 0 }))
    expect(await modStore.getModCatalog()).toEqual({
      installed: [],
      available: [],
      indexed_count: 0,
    })
    mockFetch.mockResolvedValueOnce(failJson('cat fail'))
    await expect(modStore.getModCatalog()).rejects.toThrow('cat fail')
  })

  it('searchMods builds query and parses', async () => {
    mockFetch.mockResolvedValueOnce(okJson({ data: [], count: 0 }))
    await modStore.searchMods('q', 'auth', true, 20)
    const url = mockFetch.mock.calls[0][0] as string
    expect(url).toContain('q=q')
    expect(url).toContain('author=auth')
    expect(url).toContain('installed=true')
    mockFetch.mockResolvedValueOnce(failJson())
    await expect(modStore.searchMods()).rejects.toThrow()
  })

  it('getPopularMods / getRecentMods / getModDetails', async () => {
    mockFetch.mockResolvedValueOnce(okJson([{ id: 'a' }]))
    expect(await modStore.getPopularMods(5)).toHaveLength(1)
    mockFetch.mockResolvedValueOnce(okJson([{ id: 'b' }]))
    expect(await modStore.getRecentMods()).toHaveLength(1)
    mockFetch.mockResolvedValueOnce(okJson({ id: 'm', name: 'M' }))
    expect((await modStore.getModDetails('m')).id).toBe('m')
  })

  it('uploadModPackage success and failure', async () => {
    mockFetch.mockResolvedValueOnce({
      ok: true,
      json: async () => ({ success: true, data: { id: 'x' } }),
    } as Response)
    const f = new File(['x'], 'mod.zip')
    expect((await modStore.uploadModPackage(f, true)).success).toBe(true)
    mockFetch.mockResolvedValueOnce({
      ok: true,
      json: async () => ({ success: false, detail: 'bad' }),
    } as Response)
    await expect(modStore.uploadModPackage(f)).rejects.toThrow('bad')
    mockFetch.mockResolvedValueOnce({
      ok: true,
      json: async () => ({ success: false, message: '员工包 demo 安装失败原因' }),
    } as Response)
    await expect(modStore.uploadModPackage(f)).rejects.toThrow('员工包 demo 安装失败原因')
  })

  it('installMod string and object variants', async () => {
    mockFetch.mockResolvedValueOnce({
      ok: true,
      json: async () => ({ success: true, message: 'ok', data: {} }),
    } as Response)
    await modStore.installMod('pkg.zip')
    let body = JSON.parse((mockFetch.mock.calls[0][1] as RequestInit).body as string)
    expect(body.package_file).toBe('pkg.zip')
    mockFetch.mockResolvedValueOnce({
      ok: true,
      json: async () => ({ success: true, message: 'ok', data: {} }),
    } as Response)
    await modStore.installMod({ id: 'i', pkg_id: 'p', version: '1', package_file: 'f' })
    body = JSON.parse((mockFetch.mock.calls[1][1] as RequestInit).body as string)
    expect(body.pkg_id).toBe('p')
    mockFetch.mockResolvedValueOnce({
      ok: true,
      json: async () => ({ success: false, error: 'fail' }),
    } as Response)
    await expect(modStore.installMod('z')).rejects.toThrow('fail')
  })

  it('installs a customer Mod through the account-scoped private library and preserves rejection', async () => {
    mockFetch.mockResolvedValueOnce({ ok: true, json: async () => ({ success: true }) } as Response)
    await modStore.installPrivateMod('taiyangniao-pro')
    expect(mockFetch).toHaveBeenCalledWith('/api/mod-store/private-mod/update', expect.objectContaining({ body: JSON.stringify({ mod_id: 'taiyangniao-pro' }) }))
    mockFetch.mockResolvedValueOnce({ ok: false, json: async () => ({ detail: '当前账号未授权该客户私有 Mod' }) } as Response)
    await expect(modStore.installPrivateMod('taiyangniao-pro')).rejects.toThrow('当前账号未授权')
  })

  it('uninstallMod / updateMod / rateMod', async () => {
    mockFetch.mockResolvedValueOnce({
      ok: true,
      json: async () => ({ success: true, message: 'ok' }),
    } as Response)
    expect((await modStore.uninstallMod('m1')).success).toBe(true)
    mockFetch.mockResolvedValueOnce({
      ok: true,
      json: async () => ({ success: true, message: 'ok', data: {} }),
    } as Response)
    await modStore.updateMod('m1', 'f.zip')
    mockFetch.mockResolvedValueOnce({
      ok: true,
      json: async () => ({ success: false, detail: 'rate fail' }),
    } as Response)
    await expect(modStore.rateMod('m1', 5)).rejects.toThrow('rate fail')
  })

  it('checkUpdates / resolveDependencies success and failure', async () => {
    mockFetch.mockResolvedValueOnce(okJson({ updates_available: [], count: 0 }))
    expect((await modStore.checkUpdates()).count).toBe(0)
    mockFetch.mockResolvedValueOnce(failJson())
    await expect(modStore.checkUpdates()).rejects.toThrow()
    mockFetch.mockResolvedValueOnce(okJson({ mod_id: 'm', dependencies: [], satisfied: [], missing: [], can_install: true }))
    expect((await modStore.resolveDependencies('f')).can_install).toBe(true)
  })

  it('downloadModPackage ok and not ok', async () => {
    mockFetch.mockResolvedValueOnce({
      ok: true,
      blob: async () => new Blob(['x']),
    } as unknown as Response)
    expect(await modStore.downloadModPackage('f')).toBeInstanceOf(Blob)
    mockFetch.mockResolvedValueOnce({ ok: false } as Response)
    await expect(modStore.downloadModPackage('f')).rejects.toThrow('下载失败')
  })

  it('deleteModPackage / rebuildIndex', async () => {
    mockFetch.mockResolvedValueOnce({
      ok: true,
      json: async () => ({ success: true, message: 'ok' }),
    } as Response)
    expect((await modStore.deleteModPackage('f')).success).toBe(true)
    mockFetch.mockResolvedValueOnce(okJson({ indexed: 1, failed: 0 }, { message: 'ok' }))
    expect((await modStore.rebuildIndex()).success).toBe(true)
  })

  it('syncModstoreLibraryFromRemote ok and not ok', async () => {
    mockFetch.mockResolvedValueOnce({
      ok: true,
      json: async () => ({ success: true, data: { installed: [], errors: [] } }),
    } as Response)
    expect((await modStore.syncModstoreLibraryFromRemote({ token: 't' })).success).toBe(true)
    mockFetch.mockResolvedValueOnce(notOk({ detail: 'remote bad' }))
    await expect(modStore.syncModstoreLibraryFromRemote({ token: 't' })).rejects.toThrow('remote bad')
  })

  it('installHostFoundation ok, not-ok, non-json', async () => {
    mockFetch.mockResolvedValueOnce({
      ok: true,
      json: async () => ({ success: true, message: 'done' }),
    } as Response)
    expect((await modStore.installHostFoundation('full')).success).toBe(true)
    mockFetch.mockResolvedValueOnce(notOk({ message: 'hf bad' }))
    await expect(modStore.installHostFoundation()).rejects.toThrow('hf bad')
    mockFetch.mockResolvedValueOnce({
      ok: true,
      json: async () => {
        throw new Error('not json')
      },
    } as unknown as Response)
    expect((await modStore.installHostFoundation()).message).toBe('安装完成')
  })

  it('installIndustrySeed ok and not ok', async () => {
    mockFetch.mockResolvedValueOnce({
      ok: true,
      json: async () => ({ success: true, data: { x: 1 } }),
    } as Response)
    expect((await modStore.installIndustrySeed('ind')).success).toBe(true)
    mockFetch.mockResolvedValueOnce(notOk({ error: 'seed bad' }))
    await expect(modStore.installIndustrySeed('ind')).rejects.toThrow('seed bad')
  })

  it('bootstrapEditionPack / reloadEmployeePacks', async () => {
    mockFetch.mockResolvedValueOnce({
      ok: true,
      json: async () => ({ success: true }),
    } as Response)
    expect((await modStore.bootstrapEditionPack('minimal')).success).toBe(true)
    mockFetch.mockResolvedValueOnce(notOk({ detail: 'boot bad' }))
    await expect(modStore.bootstrapEditionPack()).rejects.toThrow('boot bad')
    mockFetch.mockResolvedValueOnce({
      ok: true,
      json: async () => ({ success: true, message: 'reloaded' }),
    } as Response)
    expect((await modStore.reloadEmployeePacks('p')).message).toBe('reloaded')
  })

  it('installOfficeEmployeePack installs available targets', async () => {
    const onProgress = vi.fn()
    mockFetch.mockResolvedValueOnce({
      ok: true,
      json: async () => ({
        data: { available: [{ pkg_id: 'office-1', name: 'O1', is_installed: false }] },
      }),
    } as Response)
    mockFetch.mockResolvedValueOnce({
      ok: true,
      json: async () => ({ success: true, message: 'ok', data: {} }),
    } as Response)
    mockFetch.mockResolvedValueOnce({
      ok: true,
      json: async () => ({ success: true, message: 'reloaded' }),
    } as Response)
    const r = await modStore.installOfficeEmployeePack({ onProgress })
    expect(r.success).toBe(true)
    expect(onProgress).toHaveBeenCalled()
  })
})

describe('modStore request contracts and error fallbacks', () => {
  beforeEach(() => { mockFetch.mockReset() })
  const file = new File(['package'], 'test.zip')
  it.each([
    ['catalog', () => modStore.getModCatalog(), '获取 MOD 目录失败'],
    ['market', () => modStore.fetchMarketCatalog(), '获取 AI 市场目录失败'],
    ['search', () => modStore.searchMods(), '搜索失败'],
    ['popular', () => modStore.getPopularMods(), '获取热门 MOD 失败'],
    ['recent', () => modStore.getRecentMods(), '获取最新 MOD 失败'],
    ['details', () => modStore.getModDetails('mod'), '获取 MOD 详情失败'],
    ['upload', () => modStore.uploadModPackage(file), '上传失败'],
    ['install', () => modStore.installMod('mod.zip'), '安装失败'],
    ['uninstall', () => modStore.uninstallMod('mod'), '卸载失败'],
    ['update', () => modStore.updateMod('mod', 'new.zip'), '更新失败'],
    ['updates', () => modStore.checkUpdates(), '检查更新失败'],
    ['dependencies', () => modStore.resolveDependencies('mod.zip'), '依赖解析失败'],
    ['rate', () => modStore.rateMod('mod', 4), '评分失败'],
    ['delete', () => modStore.deleteModPackage('mod.zip'), '删除失败'],
    ['index', () => modStore.rebuildIndex(), '重建索引失败'],
  ] as const)('%s surfaces server errors and provides an action-specific fallback', async (_label, request, fallback) => {
    mockFetch.mockResolvedValueOnce(failJson('server denied')).mockResolvedValueOnce(failJson(''))
    await expect(request()).rejects.toThrow('server denied')
    await expect(request()).rejects.toThrow(fallback)
  })
  it('encodes all marketplace filters and respects zero-valued pagination', async () => {
    const data = { items: [], total: 0, collection: 'office' }
    mockFetch.mockResolvedValueOnce(okJson(data))
    expect(await modStore.fetchMarketCatalog({ q: 'a & b', collection: 'office', artifact: 'employee', material_category: 'csv', limit: 0, offset: 0 })).toEqual(data)
    expect(mockFetch).toHaveBeenCalledWith('/api/mod-store/market-catalog?limit=0&offset=0&q=a+%26+b&collection=office&artifact=employee&material_category=csv', { timeoutMs: 120_000 })
    mockFetch.mockResolvedValueOnce({ ok: false, json: async () => ({ message: 'market unavailable' }) } as Response)
    await expect(modStore.fetchMarketCatalog()).rejects.toThrow('market unavailable')
  })
  it.each(['', 'retail'])('installs a customer delivery seed with industry %s', async (industry) => {
    mockFetch.mockResolvedValueOnce(okJson({ id: 'seed' }))
    expect((await modStore.installCustomerDeliverySeed('customer', industry)).data).toEqual({ id: 'seed' })
    expect(mockFetch).toHaveBeenCalledWith('/api/mod-store/install-customer-delivery-seed', expect.objectContaining({ body: JSON.stringify({ mod_id: 'customer', industry_id: industry }) }))
  })
  it('encodes deletion paths, forms upload/rating requests and keeps their responses', async () => {
    mockFetch.mockResolvedValue(okJson({ id: 'mod' }, { message: 'saved' }))
    await modStore.uploadModPackage(file)
    const upload = mockFetch.mock.calls.at(-1)![1]!.body as FormData
    expect(upload.get('file')).toBe(file); expect(upload.get('activate')).toBe('false')
    expect((await modStore.rateMod('mod', 5, 'great', 'user')).message).toBe('saved')
    const rating = mockFetch.mock.calls.at(-1)![1]!.body as FormData
    expect(Object.fromEntries(rating)).toEqual({ rating: '5', comment: 'great', user_id: 'user' })
    await modStore.deleteModPackage('a/b c.zip')
    expect(mockFetch).toHaveBeenLastCalledWith('/api/mod-store/package/a%2Fb%20c.zip', { method: 'DELETE' })
  })
  it.each([
    ['sync', () => modStore.syncModstoreLibraryFromRemote({ token: 'test-token' })],
    ['bootstrap', () => modStore.bootstrapEditionPack()],
    ['reload', () => modStore.reloadEmployeePacks()],
  ] as const)('%s preserves structured detail and status-text fallback errors', async (_label, request) => {
    mockFetch.mockResolvedValueOnce(notOk({ detail: { reason: 'denied' } })).mockResolvedValueOnce(notOk())
    await expect(request()).rejects.toThrow('{"reason":"denied"}')
    await expect(request()).rejects.toThrow('Server Error')
  })
  it('keeps installing other office packages after an install error and reports reload errors', async () => {
    const progress = vi.fn()
    mockFetch.mockResolvedValueOnce({ ok: true, json: async () => ({ available: [
      { id: 'office-1', name: 'Ready', is_installed: true }, { id: 'office-2', package_file: 'two.zip' },
    ] }) } as Response)
    mockFetch.mockRejectedValueOnce('install transport failure').mockRejectedValueOnce('reload transport failure')
    expect(await modStore.installOfficeEmployeePack({ onProgress: progress })).toEqual({ success: false, errors: ['office-2：安装失败', '刷新员工工具注册表失败'] })
    expect(progress.mock.calls).toEqual([['正在安装办公员工 1/2：Ready'], ['正在安装办公员工 2/2：office-2']])
    expect(mockFetch).toHaveBeenCalledTimes(3)
    expect(JSON.parse(mockFetch.mock.calls[1][1]!.body as string).pkg_id).toBe('office-2')
  })
  it('reports precise office install and reload failures while tolerating an empty catalog', async () => {
    mockFetch.mockResolvedValueOnce(okJson({ available: [{ id: 'office-1', name: 'Writer' }] }))
    mockFetch.mockRejectedValueOnce(new Error('install denied')).mockRejectedValueOnce(new Error('reload denied'))
    expect(await modStore.installOfficeEmployeePack()).toEqual({ success: false, errors: ['Writer：install denied', 'reload denied'] })
    mockFetch.mockResolvedValueOnce(okJson({})).mockResolvedValueOnce(okJson({}, { success: false, message: '部分刷新失败' }))
    expect(await modStore.installOfficeEmployeePack()).toEqual({ success: false, errors: ['部分刷新失败'] })
    mockFetch.mockResolvedValueOnce(okJson({})).mockResolvedValueOnce(okJson({}))
    expect(await modStore.installOfficeEmployeePack()).toEqual({ success: true, errors: [] })
    expect(JSON.parse(mockFetch.mock.calls.at(-1)![1]!.body as string)).toEqual({})
  })
})
