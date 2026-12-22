import { flushPromises, mount } from '@vue/test-utils'
import { createPinia } from 'pinia'
import { expect, it, vi } from 'vitest'
import { useAuthStore } from '../stores/auth'
import { wallet } from '../api/wallet'
import { createMemoryHistory, createRouter } from 'vue-router'
import WalletLayoutView from './WalletLayoutView.vue'
import WalletEarningsView from './WalletEarningsView.vue'

it('isolates late receipts and retries the same earnings page without calculating a payout', async () => {
  const pinia = createPinia(), auth = useAuthStore(pinia)
  const sale = { id: 1, author_id: 2, order_id: 'PAID', item_id: 8, gross: '100', net: '63.45', status: 'pending', created_at: null }
  const data = { ok: true, total: 2, page_size: 1, items: [sale], pending_net: 63.45 }
  let finish!: (r: typeof data) => void
  const read = vi.spyOn(wallet, 'authorEarnings').mockImplementationOnce(() => new Promise(resolve => { finish = resolve }))
    .mockResolvedValueOnce(data).mockRejectedValueOnce(Error()).mockResolvedValueOnce({ ...data, items: [{ ...sale, status: 'settled' }] })
  auth.user = { id: 1, username: 'first' }
  const empty = { render: () => null }
  const router = createRouter({ history: createMemoryHistory(), routes: [
    { path: '/', name: 'wallet', component: empty },
    { path: '/purchased', name: 'wallet-purchased', component: empty },
    { path: '/wallet/earnings', component: WalletEarningsView },
  ] })
  await router.push('/')
  const view = mount(WalletLayoutView, { global: { plugins: [pinia, router] } })
  expect(view.get('.wallet-tabs').text()).toContain('资金与记录已购资产上架分成')
  await view.get('a[href="/wallet/earnings"]').trigger('click')
  await flushPromises()
  auth.user = { id: 2, username: 'second' }
  await flushPromises()
  finish({ ...data, items: [{ ...sale, author_id: 1, order_id: 'PRIVATE' }] })
  await flushPromises()
  expect(view.text()).not.toContain('PRIVATE')
  expect(view.get('article').text()).toContain('分成 ¥63.45')
  await view.findAll('button').at(-1)!.trigger('click')
  await flushPromises()
  expect(view.get('[role=alert]').text()).toContain('重试')
  await view.get('button').trigger('click')
  await flushPromises()
  expect(read).toHaveBeenLastCalledWith(2)
  expect(view.text()).toContain('已结算')
  auth.user = null
  await flushPromises()
  expect(view.text()).not.toContain('PAID')
  view.unmount()
  read.mockRestore()
})
