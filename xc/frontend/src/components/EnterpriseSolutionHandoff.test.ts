import { flushPromises, mount } from '@vue/test-utils'
import { ref } from 'vue'
import { beforeEach, expect, it, vi } from 'vitest'
import EnterpriseSolutionHandoff from './EnterpriseSolutionHandoff.vue'
import EnterpriseSolutionManifest from './EnterpriseSolutionManifest.vue'
import { apiFetch } from '@/utils/apiBase'
import { productReadAccountEpoch } from '@/utils/productReadAccountScope'

vi.mock('@/utils/apiBase', () => ({ apiFetch: vi.fn() }))
vi.mock('@/utils/productReadAccountScope', () => ({ productReadAccountEpoch: ref(0) }))
vi.mock('@/utils/authSessionCache', () => ({
  captureAuthSession: () => {
    const epoch = productReadAccountEpoch.value
    return () => epoch === productReadAccountEpoch.value
  },
  getAuthSessionEpoch: () => 0,
}))

const row = { work_order_no: 'WO-demo', summary: '先核对每笔入库单', delivery_scope: '库管复核异常项', pricing_status: 'pending_quote', acceptance_criteria: '验收原始单据的三条异常' }
const ok = () => new Response(JSON.stringify({ plans: [row] }))

beforeEach(() => { vi.resetAllMocks() })

it('reads on request and lets the owner place an approved plan into an empty composer', async () => {
  vi.mocked(apiFetch).mockResolvedValue(ok())
  const panel = mount(EnterpriseSolutionHandoff, { props: { composerBusy: false } })
  expect(apiFetch).not.toHaveBeenCalled()
  Object.defineProperty(panel.get('details').element, 'open', { value: true })
  await panel.get('details').trigger('toggle')
  await flushPromises()
  expect(panel.text()).toContain(row.delivery_scope)
  expect(panel.text()).toContain('报价待确认')
  expect(panel.text()).toContain(row.summary)
  expect(panel.emitted('use')).toBeUndefined()
  const [prepare, execute] = panel.findAll('article button')
  await prepare.trigger('click')
  expect(panel.emitted('use')?.[0][0]).toContain('梳理')
  await execute.trigger('click')
  expect(panel.emitted('use')?.[0][0]).toContain(row.work_order_no)
  expect(panel.emitted('use')?.[0][0]).toContain(row.acceptance_criteria)
  expect(panel.emitted('use')?.[1][0]).toContain('已授权范围内执行')
  await panel.setProps({ composerBusy: true })
  expect(panel.get('button').attributes('disabled')).toBeDefined()
  productReadAccountEpoch.value++
  await flushPromises()
  expect(panel.text()).not.toContain(row.summary)
  panel.unmount()
})

it('discards a late response after an account switch', async () => {
  let finish!: (value: Response) => void
  vi.mocked(apiFetch).mockReturnValue(new Promise(resolve => { finish = resolve }))
  const panel = mount(EnterpriseSolutionHandoff, { props: { composerBusy: false } })
  Object.defineProperty(panel.get('details').element, 'open', { value: true })
  await panel.get('details').trigger('toggle')
  productReadAccountEpoch.value++
  finish(ok())
  await flushPromises()
  expect(panel.find('article').exists()).toBe(false)
  expect(panel.text()).toContain('重新读取')
  vi.mocked(apiFetch).mockResolvedValueOnce(Response.json({ plans: [{ ...row, summary: '新企业方案' }] }))
  await panel.get('button').trigger('click')
  await flushPromises()
  expect(panel.text()).toContain('新企业方案')
  expect(panel.text()).not.toContain(row.summary)
  panel.unmount()
})

it('applies only on request and independently rechecks the current installation', async () => {
  const manifest = { steps: [{ action: '核对入库单', items: [{
    kind: 'system', status: 'ready', name: '库存', package_id: 'inventory', version: '1.0', sha256: 'a'.repeat(64),
  }] }] }
  const approved = { ...row, manifest, approval_digest: 'b'.repeat(64) }
  const checked = { work_order_no: row.work_order_no, approval_digest: approved.approval_digest,
    items: [{ step_index: 0, item_index: 0, status: 'verified', detail: '本机运行已核验' }] }
  vi.mocked(apiFetch)
    .mockResolvedValueOnce(new Response(JSON.stringify({ plans: [approved] })))
    .mockResolvedValueOnce(new Response(JSON.stringify({ ...checked, reported: false })))
    .mockResolvedValueOnce(new Response(JSON.stringify(checked)))
  const panel = mount(EnterpriseSolutionHandoff, { props: { composerBusy: false } })
  Object.defineProperty(panel.get('details').element, 'open', { value: true })
  await panel.get('details').trigger('toggle')
  await flushPromises()
  expect(panel.text()).toContain('inventory')
  expect(apiFetch).toHaveBeenCalledTimes(1)
  const [apply, verify] = panel.findAll('article button')
  await apply.trigger('click')
  await flushPromises()
  expect(apiFetch).toHaveBeenLastCalledWith('/api/workspace/enterprise-solutions/WO-demo/apply', expect.objectContaining({ method: 'POST', cache: 'no-store', headers: { 'If-Match': '"' + approved.approval_digest + '"' } }))
  expect(panel.text()).toContain('原工单回执尚未确认')
  await verify.trigger('click')
  await flushPromises()
  expect(apiFetch).toHaveBeenLastCalledWith('/api/workspace/enterprise-solutions/WO-demo/verification', expect.objectContaining({ method: 'GET', cache: 'no-store', headers: { 'If-Match': '"' + approved.approval_digest + '"' } }))
  expect(panel.text()).toContain('已根据本机当前安装文件和运行状态复核')
  panel.unmount()
})

it('preserves verified custom items and reads legacy pending receipts as scope to confirm', () => {
  const panel = mount(EnterpriseSolutionManifest, { props: {
    manifest: { steps: [{ action: '核对标签', items: [
      { kind: 'custom', status: 'ready', name: '标签打印', package_id: 'labels', version: '1' },
      { kind: 'custom', status: 'pending_custom', name: '客户指定格式' },
    ] }] },
    receipt: { items: [{ step_index: 0, item_index: 1, status: 'pending_custom', detail: '待定制交付签名版本。' }] },
  } })
  expect(panel.text()).toContain('定制 Mod · 标签打印')
  expect(panel.text()).toContain('实施范围 · 客户指定格式')
  expect(panel.text()).toContain('覆盖方式待确认')
  expect(panel.text()).not.toContain('待定制')
  panel.unmount()
})

const plan = {
  ...row, approval_digest: 'c'.repeat(64),
  manifest: { steps: [{ action: '安装', items: [{ kind: 'system', status: 'ready', name: '库存', package_id: 'stock', version: '1' }] }] },
}
const receipt = {
  work_order_no: row.work_order_no, approval_digest: plan.approval_digest,
  items: [{ step_index: 0, item_index: 0, status: 'verified', detail: '本次已核对' }],
}
const stalled = () => ({ ok: true, json: () => new Promise(() => {}) }) as Response
async function openPanel() {
  const panel = mount(EnterpriseSolutionHandoff, { props: { composerBusy: false } })
  Object.defineProperty(panel.get('details').element, 'open', { value: true, writable: true })
  await panel.get('details').trigger('toggle')
  await flushPromises()
  return panel
}

it('releases a stalled plan body and lets the user read again', async () => {
  vi.useFakeTimers()
  try {
    vi.mocked(apiFetch).mockResolvedValueOnce(stalled()).mockResolvedValueOnce(ok())
    const panel = await openPanel()
    await vi.advanceTimersByTimeAsync(20_001)
    expect(panel.text()).toContain('重新读取')
    await panel.get('button').trigger('click')
    await flushPromises()
    expect(panel.text()).toContain(row.summary)
    panel.unmount()
  } finally { vi.useRealTimers() }
})

it.each([true, false])('releases a stalled configuration response and rechecks without replay, apply=%s', async apply => {
  vi.useFakeTimers()
  try {
    vi.mocked(apiFetch).mockResolvedValueOnce(Response.json({ plans: [plan] }))
      .mockResolvedValueOnce(stalled()).mockResolvedValueOnce(Response.json(receipt))
    const panel = await openPanel()
    const [install, verify] = panel.findAll('article button')
    await (apply ? install : verify).trigger('click')
    await vi.advanceTimersByTimeAsync(apply ? 90_001 : 20_001)
    expect(verify.attributes('disabled')).toBeUndefined()
    expect(panel.text()).toContain('尚未确认')
    if (apply) expect(install.attributes('disabled')).toBeDefined()
    await verify.trigger('click')
    await flushPromises()
    expect(panel.text()).toContain('本次已核对')
    expect(install.attributes('disabled')).toBeUndefined()
    expect(vi.mocked(apiFetch).mock.calls.filter(([, init]) => init?.method === 'POST')).toHaveLength(apply ? 1 : 0)
    panel.unmount()
  } finally { vi.useRealTimers() }
})

it('requires a fresh plan after the approved version changes', async () => {
  vi.mocked(apiFetch).mockResolvedValueOnce(Response.json({ plans: [plan] }))
    .mockResolvedValueOnce(new Response(null, { status: 412 }))
  const panel = await openPanel()
  await panel.get('article button').trigger('click')
  await flushPromises()
  expect(panel.text()).toContain('方案已更新')
  expect(panel.text()).toContain('重新读取')
  expect(panel.find('article').exists()).toBe(false)
  panel.unmount()
})

it('aborts outstanding body reads on account switch', async () => {
  vi.mocked(apiFetch).mockResolvedValueOnce(stalled())
  const panel = await openPanel()
  productReadAccountEpoch.value++
  expect(vi.mocked(apiFetch).mock.calls[0][1]?.signal?.aborted).toBe(true)
  expect(panel.text()).not.toContain(row.summary)
  panel.unmount()
})

it('keeps an interrupted apply read-only across reopening until a complete check', async () => {
  let finish!: (value: Response) => void
  vi.mocked(apiFetch).mockResolvedValueOnce(Response.json({ plans: [plan] }))
    .mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
    .mockResolvedValueOnce(Response.json({ plans: [plan] }))
    .mockResolvedValueOnce(Response.json({ ...receipt, items: [] }))
    .mockResolvedValueOnce(Response.json(receipt))
  const panel = await openPanel()
  await panel.get('article button').trigger('click')
  const details = panel.get('details')
  Object.defineProperty(details.element, 'open', { value: false })
  await details.trigger('toggle')
  Object.defineProperty(details.element, 'open', { value: true })
  await details.trigger('toggle')
  finish(Response.json({ ...receipt, reported: true }))
  await flushPromises()
  const [apply, verify] = panel.findAll('article button')
  expect(apply.attributes('disabled')).toBeDefined()
  expect(panel.text()).not.toContain('已回传原工单')
  await verify.trigger('click')
  await flushPromises()
  expect(panel.text()).toContain('尚未确认')
  expect(apply.attributes('disabled')).toBeDefined()
  await verify.trigger('click')
  await flushPromises()
  expect(panel.text()).toContain('本次已核对')
  expect(apply.attributes('disabled')).toBeUndefined()
  expect(vi.mocked(apiFetch).mock.calls.filter(([, init]) => init?.method === 'POST')).toHaveLength(1)
  panel.unmount()
})

it('does not present a receipt for a previous approval as a current installation', async () => {
  const stale = { ...receipt, approval_digest: 'e'.repeat(64) }
  vi.mocked(apiFetch).mockResolvedValueOnce(Response.json({ plans: [{ ...plan, configuration_receipt: stale }] }))
  const panel = await openPanel()
  expect(panel.text()).toContain(row.summary)
  expect(panel.text()).not.toContain('本次已核对')
  panel.unmount()
})

it('keeps an uncertain apply across remounts without presenting a previous receipt or preparing a second execution', async () => {
  const list = () => Response.json({ plans: [{ ...plan, configuration_receipt: receipt }] })
  vi.mocked(apiFetch).mockResolvedValueOnce(list()).mockResolvedValueOnce(stalled())
    .mockResolvedValueOnce(list()).mockResolvedValueOnce(Response.json(receipt))
  const first = await openPanel()
  await first.get('article button').trigger('click')
  first.unmount()
  const next = await openPanel()
  const [apply, verify, prepare, execute] = next.findAll('article button')
  expect(apply.attributes('disabled')).toBeDefined()
  expect(execute.attributes('disabled')).toBeDefined()
  expect(next.text()).not.toContain('本次已核对')
  await prepare.trigger('click')
  expect(next.emitted('use')).toHaveLength(1)
  await verify.trigger('click')
  await flushPromises()
  expect(next.text()).toContain('本次已核对')
  expect(execute.attributes('disabled')).toBeUndefined()
  expect(apply.attributes('disabled')).toBeUndefined()
  next.unmount()
})

it('retires pending applications even when the account changes between mounts', async () => {
  const list = () => Response.json({ plans: [plan] })
  vi.mocked(apiFetch).mockResolvedValueOnce(list()).mockResolvedValueOnce(stalled()).mockResolvedValueOnce(list())
  const first = await openPanel()
  await first.get('article button').trigger('click')
  first.unmount()
  productReadAccountEpoch.value++
  const next = await openPanel()
  expect(next.get('article button').attributes('disabled')).toBeUndefined()
  next.unmount()
})

it('does not let a verification started in another panel before apply unlock that attempt', async () => {
  let finish!: (value: Response) => void
  const list = () => Response.json({ plans: [plan] })
  vi.mocked(apiFetch).mockResolvedValueOnce(list()).mockResolvedValueOnce(list())
    .mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
    .mockResolvedValueOnce(stalled())
  const first = await openPanel()
  const second = await openPanel()
  await first.findAll('article button')[1].trigger('click')
  await second.get('article button').trigger('click')
  second.unmount()
  finish(Response.json(receipt))
  await flushPromises()
  expect(first.text()).not.toContain('本次已核对')
  expect(first.get('article button').attributes('disabled')).toBeDefined()
  expect(first.findAll('article button')[1].attributes('disabled')).toBeUndefined()
  first.unmount()
  productReadAccountEpoch.value++
})

it.each([true, false])('checks the work order after an unconfirmed report without resending configuration, reported=%s', async reported => {
  vi.mocked(apiFetch).mockResolvedValueOnce(Response.json({ plans: [plan] }))
    .mockResolvedValueOnce(Response.json({ ...receipt, reported: false }))
    .mockResolvedValueOnce(Response.json({ ...receipt, reported }))
  const panel = await openPanel()
  const [apply, verify, , execute] = panel.findAll('article button')
  await apply.trigger('click')
  await flushPromises()
  expect(apply.attributes('disabled')).toBeDefined()
  expect(execute.attributes('disabled')).toBeDefined()
  expect(panel.text()).not.toContain('重新应用以回传')
  await verify.trigger('click')
  await flushPromises()
  expect(panel.text()).toContain(reported ? '原工单回执与本机一致' : '原工单尚无与本机一致的回执')
  expect(apply.attributes('disabled')).toBeUndefined()
  expect(vi.mocked(apiFetch).mock.calls.map(([, init]) => init?.method)).toEqual(['GET', 'POST', 'GET'])
  panel.unmount()
})
