import { enableAutoUnmount, mount } from '@vue/test-utils'
import { afterEach, describe, expect, it, vi } from 'vitest'

import PaymentCheckoutView from './PaymentCheckoutView.vue'

const checkout = vi.hoisted(() => ({
  order: { status: 'paid', plan_id: 'saas-trial-30', out_trade_no: 'TEST-ORDER' },
  isAccountLicenseOrder: true,
  isCustomDeliveryOrder: false,
}))
vi.mock('vue-router', () => ({ useRoute: () => ({}), useRouter: () => ({}) }))
vi.mock('./payment-checkout/usePaymentCheckout', () => ({
  usePaymentCheckout: () => ({
    ...checkout,
    statusText: () => '',
    payTypeLabel: () => '',
    planSelectionRoute: '/account-plans',
  }),
}))
enableAutoUnmount(afterEach)

function openCheckout(status: string, license: boolean, custom = false) {
  checkout.order.status = status
  checkout.isAccountLicenseOrder = license
  checkout.isCustomDeliveryOrder = custom
  return mount(PaymentCheckoutView, { global: { stubs: { RouterLink: true } } })
}

describe('PaymentCheckoutView enterprise first-use handoff', () => {
  it('opens the official download center after a confirmed enterprise payment', () => {
    const wrapper = openCheckout('paid', true)
    expect(wrapper.get('.success-actions a[href="/download"]').text()).toBe('下载 XCAGI 企业版')
    expect(wrapper.get('.success-desc').text()).toContain('使用本次下单账号登录')
  })

  it.each([
    ['pending', true, false],
    ['paid', false, false],
    ['paid', true, true],
  ] as const)('does not offer the enterprise installer for status=%s license=%s custom=%s', (status, license, custom) => {
    expect(openCheckout(status, license, custom).find('a[href="/download"]').exists()).toBe(false)
  })
})
