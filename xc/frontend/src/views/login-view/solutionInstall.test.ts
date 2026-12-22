import { expect, it, vi } from 'vitest'
import { installRedeemedPlan } from './useLoginViewSession'
const { fetch, refresh, toast } = vi.hoisted(() => ({fetch: vi.fn(), refresh: vi.fn(), toast: vi.fn()}))
vi.mock('@/utils/apiBase', () => ({apiFetch: fetch}))
vi.mock('@/stores/mods', () => ({useModsStore: () => ({refresh, isLoaded: true})}))
vi.mock('@/composables/useAppToast', () => ({showAppToast: toast}))
it('installs only the redeemed revision, refreshes modules and reports partial delivery', async () => {
  const digest = 'a'.repeat(64)
  const data = {enterprise_solution_work_order: 'WO-1', enterprise_solution_digest: digest}
  await installRedeemedPlan({}, () => true)
  await installRedeemedPlan(data, () => false)
  expect(fetch).not.toHaveBeenCalled()
  fetch.mockResolvedValueOnce(Response.json({work_order_no:'WO-1', approval_digest:digest, reported:true,
    items:[{status:'verified'}, {status:'pending_custom'}]}))
  await installRedeemedPlan({data}, () => true)
  expect(fetch).toHaveBeenCalledWith('/api/workspace/enterprise-solutions/WO-1/apply',
    expect.objectContaining({method:'POST', headers:{'If-Match':'"' + digest + '"'}}))
  expect(refresh).toHaveBeenCalledTimes(1)
  expect(toast).toHaveBeenLastCalledWith(expect.stringContaining('1/2'), 'warning')
})
