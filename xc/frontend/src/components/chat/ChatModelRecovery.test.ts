import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { enableAutoUnmount, flushPromises, mount } from '@vue/test-utils'
import { defineComponent, h, KeepAlive, ref } from 'vue'
import ChatModelRecovery from './ChatModelRecovery.vue'
import { PLATFORM_MODEL_CHANGED_EVENT } from '@/api/platformModel'
import { productReadAccountEpoch } from '@/utils/productReadAccountScope'
import { invalidateEnterpriseSessionCache } from '@/utils/authSessionCache'

const { resolveRoute, followPlatform } = vi.hoisted(() => ({ resolveRoute: vi.fn(), followPlatform: vi.fn() }))
vi.mock('@/api/chat', () => ({ default: { getModelStatus: resolveRoute, followPlatformModel: followPlatform } }))
const preferenceError = (code = 'INVALID_CHAT_PREFERENCE') => ({ status: 400, data: { detail: { code } } })
enableAutoUnmount(afterEach)
beforeEach(() => { resolveRoute.mockReset(); followPlatform.mockReset(); productReadAccountEpoch.value++ })

it('renders nothing while checking or when the account has a usable preference', async () => {
  let finish!: (value: unknown) => void
  resolveRoute.mockReturnValue(new Promise(resolve => { finish = resolve }))
  const wrapper = mount(ChatModelRecovery)
  expect(wrapper.text()).toBe('')
  expect(wrapper.find('button').exists()).toBe(false)
  finish({ ok: true, provider: 'private-provider', model: 'private-model', config_revision: 'private-revision' })
  await flushPromises()
  expect(wrapper.text()).toBe('')
  expect(wrapper.find('[role=alert]').exists()).toBe(false)
  expect(followPlatform).not.toHaveBeenCalled()
})

it.each(['INVALID_CHAT_PREFERENCE', 'NO_BYOK_CHAT_MODEL'])('offers an explicit preference recovery only for %s', async code => {
  resolveRoute.mockRejectedValue(preferenceError(code))
  const wrapper = mount(ChatModelRecovery)
  await flushPromises()
  expect(wrapper.get('button').text()).toBe('恢复平台默认模型')
  expect(wrapper.text()).not.toMatch(/模型信息|凭据|配置版本|BYOK|provider/)
  expect(followPlatform).not.toHaveBeenCalled()
  followPlatform.mockResolvedValue({ ok: true })
  await wrapper.get('button').trigger('click'); await flushPromises()
  expect(followPlatform).toHaveBeenCalledTimes(1)
  expect(wrapper.text()).toBe('')
})

it.each([400, 401, 503])('does not replace the removed diagnostics with a status-query failure (%s)', async status => {
  resolveRoute.mockRejectedValue({ status, data: { code: 'UNRELATED', message: 'private-query-detail' } })
  const wrapper = mount(ChatModelRecovery)
  await flushPromises()
  expect(wrapper.text()).toBe('')
  expect(wrapper.find('button').exists()).toBe(false)
})

it('prevents duplicate recovery and keeps an unconfirmed save safe to retry explicitly', async () => {
  resolveRoute.mockRejectedValue(preferenceError())
  const wrapper = mount(ChatModelRecovery)
  await flushPromises()
  let finish!: (value: unknown) => void
  followPlatform.mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
  const button = wrapper.get('button')
  await button.trigger('click'); await button.trigger('click')
  expect(followPlatform).toHaveBeenCalledTimes(1)
  expect(button.attributes('disabled')).toBeDefined()
  finish({ ok: false }); await flushPromises()
  expect(wrapper.text()).toContain('恢复未确认')
  expect(button.attributes('disabled')).toBeUndefined()
  followPlatform.mockRejectedValueOnce(new Error('private-save-detail'))
  await button.trigger('click'); await flushPromises()
  expect(wrapper.text()).not.toContain('private-save-detail')
  followPlatform.mockResolvedValueOnce({ ok: true })
  await button.trigger('click'); await flushPromises()
  expect(followPlatform).toHaveBeenCalledTimes(3)
  expect(wrapper.text()).toBe('')
})

it('invalidates runtime qualification only after the current account model preference is saved', async () => {
  resolveRoute.mockRejectedValue(preferenceError())
  followPlatform.mockResolvedValueOnce({ ok: false }).mockResolvedValueOnce({ ok: true })
  const changed = vi.fn()
  window.addEventListener(PLATFORM_MODEL_CHANGED_EVENT, changed)
  try {
    const wrapper = mount(ChatModelRecovery)
    await flushPromises()
    await wrapper.get('button').trigger('click'); await flushPromises()
    expect(changed).not.toHaveBeenCalled()
    await wrapper.get('button').trigger('click'); await flushPromises()
    expect(changed).toHaveBeenCalledOnce()
  } finally { window.removeEventListener(PLATFORM_MODEL_CHANGED_EVENT, changed) }
})

it.each(['account', 'auth', 'session', 'mod'])('ignores a stale %s query failure', async scope => {
  let rejectOld!: (error: unknown) => void
  resolveRoute.mockReturnValueOnce(new Promise((_resolve, reject) => { rejectOld = reject }))
  const wrapper = mount(ChatModelRecovery, { props: { scopeKey: 'session-a/mod-a' } })
  resolveRoute.mockResolvedValue({ ok: true })
  if (scope === 'account') productReadAccountEpoch.value++
  else if (scope === 'auth') invalidateEnterpriseSessionCache()
  else await wrapper.setProps({ scopeKey: scope === 'session' ? 'session-b/mod-a' : 'session-a/mod-b' })
  await flushPromises()
  rejectOld(preferenceError()); await flushPromises()
  expect(resolveRoute).toHaveBeenCalledTimes(2)
  expect(wrapper.text()).toBe('')
})

it.each(['account', 'auth', 'session', 'mod'])('does not apply a previous %s recovery acknowledgement to a new scope', async scope => {
  resolveRoute.mockRejectedValue(preferenceError())
  const wrapper = mount(ChatModelRecovery, { props: { scopeKey: 'session-a/mod-a' } })
  await flushPromises()
  let finish!: (value: unknown) => void
  followPlatform.mockReturnValue(new Promise(resolve => { finish = resolve }))
  await wrapper.get('button').trigger('click')
  if (scope === 'account') productReadAccountEpoch.value++
  else if (scope === 'auth') invalidateEnterpriseSessionCache()
  else await wrapper.setProps({ scopeKey: scope === 'session' ? 'session-b/mod-a' : 'session-a/mod-b' })
  await flushPromises()
  finish({ ok: true }); await flushPromises()
  expect(wrapper.get('button').text()).toBe('恢复平台默认模型')
  expect(wrapper.get('button').attributes('disabled')).toBeUndefined()
  expect(followPlatform).toHaveBeenCalledTimes(1)
})

it('retires a deactivated check and rechecks only the active scope on return', async () => {
  const visible = ref(true)
  let rejectOld!: (error: unknown) => void
  resolveRoute.mockReturnValueOnce(new Promise((_resolve, reject) => { rejectOld = reject }))
  const wrapper = mount(defineComponent({ setup: () => () => h(KeepAlive, null, { default: () => visible.value ? h(ChatModelRecovery) : null }) }))
  visible.value = false; await flushPromises()
  rejectOld(preferenceError()); await flushPromises()
  resolveRoute.mockResolvedValue({ ok: true })
  visible.value = true; await flushPromises()
  expect(resolveRoute).toHaveBeenCalledTimes(2)
  expect(wrapper.text()).toBe('')
  wrapper.unmount()
  window.dispatchEvent(new Event(PLATFORM_MODEL_CHANGED_EVENT))
  await flushPromises()
  expect(resolveRoute).toHaveBeenCalledTimes(2)
})

it('releases a stalled recovery and ignores its late acknowledgement', async () => {
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
  const changed = vi.fn()
  window.addEventListener(PLATFORM_MODEL_CHANGED_EVENT, changed)
  try {
    resolveRoute.mockRejectedValue(preferenceError())
    let finish!: (value: unknown) => void
    followPlatform.mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
    const wrapper = mount(ChatModelRecovery)
    await flushPromises()
    await wrapper.get('button').trigger('click')
    await vi.advanceTimersByTimeAsync(30_000)
    expect(wrapper.text()).toContain('恢复未确认')
    expect(wrapper.get('button').attributes('disabled')).toBeUndefined()
    expect(followPlatform.mock.calls[0][0].aborted).toBe(true)
    finish({ ok: true })
    await flushPromises()
    expect(changed).not.toHaveBeenCalled()
    expect(wrapper.text()).toContain('恢复未确认')
    expect(followPlatform).toHaveBeenCalledOnce()
  } finally {
    window.removeEventListener(PLATFORM_MODEL_CHANGED_EVENT, changed)
    vi.useRealTimers()
  }
})

it('keeps recovery available for a malformed acknowledgement', async () => {
  resolveRoute.mockRejectedValue(preferenceError())
  followPlatform.mockResolvedValue({ ok: 'false' })
  const wrapper = mount(ChatModelRecovery)
  await flushPromises()
  await wrapper.get('button').trigger('click')
  await flushPromises()
  expect(wrapper.text()).toContain('恢复未确认')
})

it('cancels pending recovery when the chat scope changes', async () => {
  resolveRoute.mockRejectedValue(preferenceError())
  followPlatform.mockReturnValue(new Promise(() => {}))
  const wrapper = mount(ChatModelRecovery)
  await flushPromises()
  await wrapper.get('button').trigger('click')
  await wrapper.setProps({ scopeKey: 'another-chat' })
  await flushPromises()
  expect(followPlatform.mock.calls[0][0].aborted).toBe(true)
  expect(wrapper.get('button').attributes('disabled')).toBeUndefined()
})

const platform = { ok: true, provider: 'vendor', model: 'chat', route_source: 'platform_default', key_source: 'managed' }

it('checks the effective route after losing the save receipt without resending the preference', async () => {
  resolveRoute.mockRejectedValueOnce(preferenceError()).mockResolvedValue(platform)
  followPlatform.mockRejectedValueOnce(new Error('offline'))
  const wrapper = mount(ChatModelRecovery)
  await flushPromises()
  await wrapper.get('button').trigger('click')
  await flushPromises()
  expect(resolveRoute).toHaveBeenCalledTimes(2)
  expect(wrapper.text()).toBe('')
  expect(followPlatform).toHaveBeenCalledOnce()
})

it.each([
  { ...platform, degraded: true },
  { ok: true },
  { ...platform, route_state: 'failed' },
  { ...platform, route_source: 'user_preference' },
])(
  'keeps an inconclusive readback read-only until the route is usable (%j)', async result => {
    resolveRoute.mockRejectedValueOnce(preferenceError()).mockResolvedValueOnce(result).mockResolvedValue(platform)
    followPlatform.mockResolvedValueOnce({})
    const wrapper = mount(ChatModelRecovery)
    await flushPromises()
    await wrapper.get('button').trigger('click')
    await flushPromises()
    expect(wrapper.get('button').text()).toContain('核对')
    await wrapper.get('button').trigger('click')
    await flushPromises()
    expect(followPlatform).toHaveBeenCalledOnce()
    expect(wrapper.text()).toBe('')
  },
)

it('bounds the verification read and ignores a late error', async () => {
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
  try {
    let fail!: (error: unknown) => void
    resolveRoute.mockRejectedValueOnce(preferenceError())
      .mockReturnValueOnce(new Promise((_, reject) => { fail = reject })).mockResolvedValue(platform)
    followPlatform.mockRejectedValueOnce(new Error('offline'))
    const wrapper = mount(ChatModelRecovery)
    await flushPromises()
    await wrapper.get('button').trigger('click')
    await vi.advanceTimersByTimeAsync(20_000)
    expect(wrapper.get('button').text()).toContain('核对')
    await wrapper.get('button').trigger('click')
    await flushPromises()
    fail(preferenceError())
    await flushPromises()
    expect(wrapper.text()).toBe('')
    expect(followPlatform).toHaveBeenCalledOnce()
  } finally { vi.useRealTimers() }
})
