import { flushPromises, mount } from '@vue/test-utils'
import { reactive } from 'vue'
import { beforeEach, expect, it, vi } from 'vitest'
import EnterpriseSolutionOffers from './EnterpriseSolutionOffers.vue'

const { get, post } = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }))
const account = reactive({ user: { id: 17 } as { id: number } | null })
vi.mock('../api/http', () => ({ get, post }))
vi.mock('../stores/auth', () => ({ useAuthStore: () => account }))
const offer = { landing_contact_id: 8, work_order_no: 'WO-fixture', summary: '销售核对方案', delivery_scope: '测试范围', acceptance_criteria: '同单核对', pricing_status: 'verified_quote', pricing_summary: 'Q-6 · CNY 123.45', approval_digest: 'v1', status: 'authorized' }
beforeEach(() => { vi.resetAllMocks(); account.user = { id: 17 } })

it('requires confirmation of the displayed version before revealing a private code', async () => {
  get.mockResolvedValue({ ok: true, plans: [offer] })
  post.mockResolvedValue({ ok: true, code: 'isolated-test-code', plan: { ...offer, status: 'issued' } })
  const view = mount(EnterpriseSolutionOffers)
  await flushPromises()
  expect(view.text()).toContain(offer.summary)
  expect(view.text()).toContain(offer.pricing_summary)
  expect(view.text()).toContain(offer.acceptance_criteria)
  expect(post).not.toHaveBeenCalled()
  await view.get('button').trigger('click')
  await flushPromises()
  expect(post).toHaveBeenCalledWith('/api/enterprise-solutions/8/accept', { accepted: true, approval_digest: 'v1', replace_code: false })
  expect(view.get('output').text()).toBe('isolated-test-code')
  expect(view.text()).toContain('保存含邀请码的私有报价图')
  account.user = null
  await flushPromises()
  expect(view.text()).not.toContain('isolated-test-code')
  expect(view.text()).not.toContain('保存含邀请码的私有报价图')
  view.unmount()
})

it('discards a late private response when the signed-in account changes', async () => {
  get.mockResolvedValueOnce({ ok: true, plans: [offer] }).mockResolvedValueOnce({ok: true, plans: []})
  let finish: (value: unknown) => void = () => {}
  post.mockImplementation(() => new Promise(resolve => { finish = resolve }))
  const view = mount(EnterpriseSolutionOffers)
  await flushPromises()
  await view.get('button').trigger('click')
  account.user = { id: 18 }
  finish({ ok: true, code: 'stale-code', plan: { ...offer, status: 'issued' } })
  await flushPromises()
  expect(view.text()).not.toContain('stale-code')
  expect(view.text()).not.toContain(offer.summary)
  view.unmount()
})

it('distinguishes verified custom packages from unconfirmed coverage before accepting the whole offer', async () => {
  const plan = { ...offer, package_access: { receiving: true }, package_install_modes: { receiving: 'market_managed' }, manifest: { steps: [{ action: '核对到货单', items: [
    { kind: 'system', status: 'ready', name: '收货管理', package_id: 'receiving', version: '1.2' },
    { kind: 'custom', status: 'pending_custom', name: '供应商专用标签' },
    { kind: 'custom', status: 'ready', name: '已核验标签工具', package_id: 'private-label', version: '2.0' },
  ] }] } }
  get.mockResolvedValue({ ok: true, plans: [plan] })
  const view = mount(EnterpriseSolutionOffers)
  await flushPromises()
  expect(view.text()).toContain('核对到货单')
  expect(view.text()).toContain('receiving · v1.2')
  expect(view.text()).toContain('请在市场「已购资产」管理')
  expect(view.text()).toContain('供应商专用标签')
  expect(view.text()).toContain('实施范围 · 供应商专用标签')
  expect(view.text()).toContain('配置与交付方式待确认')
  expect(view.text()).toContain('定制 Mod · 已核验标签工具')
  expect(view.text()).not.toContain('待定制')
  expect(view.find('output').exists()).toBe(false)
  expect(post).not.toHaveBeenCalled()
  view.unmount()
})

it('maps desktop configuration receipts back to the exact step and item', async () => {
  const item = { kind: 'system', name: '收货管理', status: 'ready', package_id: 'receiving', version: '1.2' }
  get.mockResolvedValue({ ok: true, plans: [{ ...offer, status: 'redeemed',
    manifest: { steps: [{ action: '收货', items: [item] }, { action: '报送', items: [item] }] },
    configuration_receipt: { items: [
      { step_index: 1, item_index: 0, status: 'failed' }, { step_index: 0, item_index: 0, status: 'verified' },
    ] },
  }] })
  const view = mount(EnterpriseSolutionOffers)
  await flushPromises()
  const rows = view.findAll('ol > li')
  expect(rows[0].text()).toContain('桌面已核验配置')
  expect(rows[1].text()).toContain('配置失败')
  expect(view.find('button').exists()).toBe(false)
  view.unmount()
})
