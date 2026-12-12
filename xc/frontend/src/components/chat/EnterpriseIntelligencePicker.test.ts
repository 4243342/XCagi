// @vitest-environment jsdom
import { flushPromises, mount } from '@vue/test-utils'
import type { API } from 'nouislider'
import { beforeEach, describe, expect, it, onTestFinished, vi } from 'vitest'
import { nextTick, reactive } from 'vue'
import EnterpriseIntelligencePicker from './EnterpriseIntelligencePicker.vue'

const { apiFetch, create, platformGet, platformPut, confirm } = vi.hoisted(() => ({
  apiFetch: vi.fn<(_path: string, options?: RequestInit) => Promise<Response>>(),
  create: vi.fn(),
  platformGet: vi.fn(),
  platformPut: vi.fn(),
  confirm: vi.fn(),
}))

const profile = reactive({
  loaded: true,
  localUserId: 7,
  tenantIsOwner: true,
  personalPlan: false,
  tenantId: 42,
  isAdminAccount: false,
  isImpersonating: false,
  accountKind: 'enterprise',
  userRole: 'tenant:owner',
})

vi.mock('@/api/core', () => ({ default: { get: platformGet, put: platformPut } }))
vi.mock('element-plus', () => ({ ElMessageBox: { confirm } }))
vi.mock('@/stores/accountProfile', () => ({ useAccountProfileStore: () => profile }))
vi.mock('@/utils/apiBase', () => ({ apiFetch, DEFAULT_MOD_API_TIMEOUT_MS: 15000 }))
vi.mock('nouislider', () => ({ create, PipsMode: { Steps: 'steps' } }))

function mockSlider() {
  let position = 2
  const listeners = new Map<string, Parameters<API['on']>[1]>()
  const slider = {
    on: vi.fn<API['on']>((event, callback) => { listeners.set(event, callback) }),
    get: vi.fn(() => position),
    set: vi.fn((level: number) => { position = level }),
    disable: vi.fn(),
    enable: vi.fn(),
    destroy: vi.fn(),
  }
  create.mockReturnValue(slider)
  return {
    slider,
    emit(event: 'update' | 'change', level: number) {
      position = level
      const listener = listeners.get(event)
      if (!listener) throw new Error(`Missing noUiSlider ${event} listener`)
      const instance = slider as unknown as API
      listener.call(instance, [String(level)], 0, [level], false, [(level - 1) * 20], instance)
    },
  }
}

function enterpriseLevel(level: number, revision: number, editable = true) {
  return Response.json({ owner_id: `tenant:${profile.tenantId}`, editable, level, revision,
    effective_autonomy_level: level, authorized_autonomy_level: level })
}

async function openPicker() {
  const wrapper = mount(EnterpriseIntelligencePicker, { attachTo: document.body })
  onTestFinished(() => { wrapper.unmount() })
  await flushPromises()
  const trigger = wrapper.get<HTMLButtonElement>('.enterprise-level-trigger')
  await trigger.trigger('click')
  await flushPromises()
  return trigger
}

describe('EnterpriseIntelligencePicker', () => {
  beforeEach(() => {
    apiFetch.mockReset()
    create.mockReset()
    platformGet.mockReset()
    platformPut.mockReset()
    confirm.mockReset()
    profile.isAdminAccount = false
    profile.tenantId = 42
    profile.personalPlan = false
    profile.accountKind = 'enterprise'
    profile.userRole = 'tenant:owner'
    profile.tenantIsOwner = true
  })

  it('recovers the platform selector using only its authoritative intelligence receipt', async () => {
    profile.isAdminAccount = true
    mockSlider()
    const endpoint = '/api/xcmax/market-proxy/agent/butler/life/intelligence'
    platformGet.mockRejectedValueOnce({ status: 503 }).mockResolvedValueOnce({
      identity_id: 'xcmax:management:xiaoc', revision: 7, level: 3,
    })
    const wrapper = mount(EnterpriseIntelligencePicker, { props: { platform: true }, attachTo: document.body })
    onTestFinished(() => { wrapper.unmount() })
    await flushPromises()
    expect(wrapper.get<HTMLButtonElement>('.enterprise-level-trigger').element.disabled).toBe(true)
    const retry = wrapper.get('button.toolbar-btn')
    expect(retry.text()).toContain('503')
    await retry.trigger('click')
    await flushPromises()
    expect(platformGet).toHaveBeenCalledTimes(2)
    expect(platformGet).toHaveBeenLastCalledWith(endpoint, undefined, expect.objectContaining({ signal: expect.any(AbortSignal), retry: false }))
    expect(wrapper.get<HTMLButtonElement>('.enterprise-level-trigger').element.disabled).toBe(false)
    expect(wrapper.get('.enterprise-level-trigger').text()).toContain('L3')
    expect(apiFetch).not.toHaveBeenCalled()
  })

  it.each(['platform', 'workspace'])('allows a fresh read after a stalled %s snapshot', async kind => {
    vi.useFakeTimers()
    const platform = kind === 'platform'
    profile.isAdminAccount = platform
    let finish!: () => void
    if (platform) {
      platformGet.mockReturnValueOnce(new Promise(resolve => {
        finish = () => resolve({ identity_id: 'original', revision: 1, level: 1 })
      })).mockResolvedValueOnce({ identity_id: 'original', revision: 2, level: 3 })
    } else {
      apiFetch.mockResolvedValueOnce({ ok: true, json: () => new Promise(resolve => {
        finish = () => resolve({ owner_id: 'tenant:42', editable: true, revision: 1, level: 1 })
      }) } as Response).mockResolvedValueOnce(enterpriseLevel(3, 2))
    }
    const wrapper = mount(EnterpriseIntelligencePicker, { props: { platform } })
    try {
      await vi.advanceTimersByTimeAsync(15_000)
      await wrapper.get('button.toolbar-btn').trigger('click')
      await flushPromises()
      finish()
      await flushPromises()
      expect(wrapper.get('.enterprise-level-trigger').text()).toContain('L3')
      expect(platformPut).not.toHaveBeenCalled()
    } finally {
      wrapper.unmount()
      vi.useRealTimers()
    }
  })

  it('reads back a stalled change without repeating it or accepting a late receipt', async () => {
    const { emit } = mockSlider()
    let finish!: (value: Response) => void
    apiFetch.mockResolvedValueOnce(enterpriseLevel(2, 7))
      .mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
      .mockResolvedValueOnce(enterpriseLevel(3, 9))
    const trigger = await openPicker()
    vi.useFakeTimers()
    try {
      emit('change', 4)
      await vi.advanceTimersByTimeAsync(20_000)
      expect(apiFetch).toHaveBeenCalledTimes(3)
      expect(apiFetch.mock.calls.filter(([, options]) => options?.method === 'PUT')).toHaveLength(1)
      finish(enterpriseLevel(4, 8))
      await flushPromises()
      expect(trigger.text()).toContain('L3')
      expect(document.querySelector('.enterprise-level-status')?.textContent).toContain('未确认')
    } finally { vi.useRealTimers() }
  })

  it('offers a read-only retry when verification also stalls', async () => {
    const { emit } = mockSlider()
    apiFetch.mockResolvedValueOnce(enterpriseLevel(2, 7))
      .mockRejectedValueOnce(new Error('offline'))
      .mockReturnValueOnce(new Promise(() => {}))
      .mockResolvedValueOnce(enterpriseLevel(4, 8))
    const wrapper = mount(EnterpriseIntelligencePicker, { attachTo: document.body })
    await flushPromises()
    await wrapper.get('.enterprise-level-trigger').trigger('click')
    await flushPromises()
    vi.useFakeTimers()
    try {
      emit('change', 4)
      await vi.advanceTimersByTimeAsync(15_000)
      await wrapper.get('button.toolbar-btn').trigger('click')
      await flushPromises()
      expect(wrapper.get('.enterprise-level-trigger').text()).toContain('L4')
      expect(apiFetch.mock.calls.filter(([, options]) => options?.method === 'PUT')).toHaveLength(1)
    } finally {
      wrapper.unmount()
      vi.useRealTimers()
    }
  })

  it('does not save a platform selection confirmed after leaving the view', async () => {
    profile.isAdminAccount = true
    const { emit } = mockSlider()
    platformGet.mockResolvedValue({ identity_id: 'original', revision: 1, level: 2 })
    let finish!: () => void
    confirm.mockReturnValueOnce(new Promise<void>(resolve => { finish = resolve }))
    const wrapper = mount(EnterpriseIntelligencePicker, { props: { platform: true }, attachTo: document.body })
    await flushPromises()
    await wrapper.get('.enterprise-level-trigger').trigger('click')
    await flushPromises()
    emit('change', 3)
    wrapper.unmount()
    finish()
    await flushPromises()
    expect(platformPut).not.toHaveBeenCalled()
  })

  it('rejects malformed platform state instead of inventing an intelligence level', async () => {
    profile.isAdminAccount = true
    platformGet.mockResolvedValueOnce({ identity_id: 'xcmax:management:xiaoc', revision: 7, level: 9 })
    const wrapper = mount(EnterpriseIntelligencePicker, { props: { platform: true } })
    onTestFinished(() => { wrapper.unmount() })
    await flushPromises()
    expect(wrapper.get<HTMLButtonElement>('.enterprise-level-trigger').element.disabled).toBe(true)
    expect(wrapper.get('button.toolbar-btn').text()).toContain('等级回执无效')
  })

  it('previews drag updates and saves one enterprise-scoped change on release', async () => {
    const { slider, emit } = mockSlider()
    let resolveSave!: (response: Response) => void
    const save = new Promise<Response>(resolve => { resolveSave = resolve })
    apiFetch.mockResolvedValueOnce(enterpriseLevel(2, 7)).mockReturnValueOnce(save)
    const trigger = await openPicker()
    expect(trigger.attributes('aria-label')).toBe('本企业智能等级 L2 · 执行智能')

    expect(create).toHaveBeenCalledWith(expect.any(HTMLElement), expect.objectContaining({ behaviour: 'tap-smooth-steps' }))
    emit('update', 3.1)
    emit('update', 3.8)
    await nextTick()
    expect(document.querySelector('.enterprise-level-preview strong')?.textContent).toBe('自治智能')
    const track = document.querySelector<HTMLElement>('.enterprise-level-track')
    expect(Number(track?.style.getPropertyValue('--level-progress'))).toBeCloseTo(0.56)
    expect(apiFetch).toHaveBeenCalledTimes(1)

    emit('change', 4)
    emit('change', 5)
    await nextTick()
    expect(apiFetch).toHaveBeenCalledTimes(2)
    expect(apiFetch).toHaveBeenLastCalledWith('/api/workspace/intelligence', expect.objectContaining({
      method: 'PUT',
      body: JSON.stringify({ level: 4, expected_owner_id: 'tenant:42', expected_revision: 7 }),
    }))
    expect(slider.disable).toHaveBeenCalledOnce()
    expect(trigger.attributes('aria-label')).toBe('本企业智能等级 L2 · 执行智能')

    resolveSave(enterpriseLevel(4, 8))
    await flushPromises()
    expect(trigger.attributes('aria-label')).toBe('本企业智能等级 L4 · 自治智能')
  })

  it('confirms an old selection at the same level and shows the effective grant independently of its assessment', async () => {
    mockSlider()
    const legacy = { owner_id: 'tenant:42', editable: true, level: 6, revision: 8,
      authorized_autonomy_level: null, effective_autonomy_level: null, verified_autonomy_level: 2 }
    apiFetch.mockResolvedValueOnce(Response.json(legacy)).mockResolvedValueOnce(Response.json({
      ...legacy, revision: 9, authorized_autonomy_level: 6, effective_autonomy_level: 6,
    }))
    const trigger = await openPicker()
    expect(trigger.text()).toContain('待授权')
    expect(document.querySelector('.enterprise-level-facts')?.textContent).toContain('尚无生效的自治授权')
    const confirm = document.querySelector<HTMLButtonElement>('.enterprise-level-panel button')!
    expect(confirm.textContent).toBe('授权 L6')
    confirm.click()
    await flushPromises()
    expect(apiFetch).toHaveBeenCalledTimes(2)
    expect(apiFetch).toHaveBeenLastCalledWith('/api/workspace/intelligence', expect.objectContaining({
      method: 'PUT', body: JSON.stringify({ level: 6, expected_owner_id: 'tenant:42', expected_revision: 8 }),
    }))
    expect(document.querySelector('.enterprise-level-facts')?.textContent).toContain('当前生效 L6')
    expect(document.querySelector('.enterprise-level-facts')?.textContent).toContain('独立评估 L2')
    expect(trigger.text()).not.toContain('待授权')
    const revoke = document.querySelector<HTMLButtonElement>('.enterprise-level-panel button')!
    expect(revoke.textContent).toBe('撤销授权')
    apiFetch.mockResolvedValueOnce(Response.json({ ...legacy, level: null, revision: 10 }))
    revoke.click()
    await flushPromises()
    expect(apiFetch).toHaveBeenLastCalledWith('/api/workspace/intelligence', expect.objectContaining({
      method: 'PUT', body: JSON.stringify({ level: null, expected_owner_id: 'tenant:42', expected_revision: 9 }),
    }))
    expect(document.querySelector('.enterprise-level-facts')?.textContent).toContain('尚无生效的自治授权')
    expect(trigger.text()).not.toContain('L6')
    expect(document.querySelector('.enterprise-level-panel button')?.textContent).not.toContain('撤销')
  })

  it('reads back a failed same-level grant without treating the old selection as authorization', async () => {
    mockSlider()
    const old = { owner_id: 'tenant:42', editable: true, level: 5, revision: 2,
      authorized_autonomy_level: null, effective_autonomy_level: null }
    apiFetch.mockResolvedValueOnce(Response.json(old))
      .mockResolvedValueOnce(Response.json({ ...old, revision: 3 }))
      .mockResolvedValueOnce(Response.json({ ...old, revision: 3 }))
    const trigger = await openPicker()
    document.querySelector<HTMLButtonElement>('.enterprise-level-panel button')!.click()
    await flushPromises()
    expect(apiFetch).toHaveBeenCalledTimes(3)
    expect(trigger.text()).toContain('待授权')
    expect(document.querySelector('.enterprise-level-status')?.textContent).toContain('档位未确认')
  })

  it('uses the personal account receipt and refuses a level above its entitlement', async () => {
    profile.personalPlan = true
    const { emit } = mockSlider()
    const receipt = { owner_id: 'session:7', editable: true, level: 1, revision: 0, entitled_autonomy_level: 3 }
    apiFetch.mockResolvedValueOnce(Response.json(receipt))
    const trigger = await openPicker()
    expect(trigger.attributes('aria-label')).toBe('个人智能等级 L1 · 辅助智能')
    emit('change', 4)
    await flushPromises()
    expect(apiFetch).toHaveBeenCalledTimes(1)
    expect(document.querySelector('.enterprise-level-status')?.textContent).toBe('当前授权最高可选 L3')
    apiFetch.mockResolvedValueOnce(Response.json({ ...receipt, level: 2, revision: 1 }))
    emit('change', 2)
    await flushPromises()
    expect(apiFetch).toHaveBeenLastCalledWith('/api/workspace/intelligence', expect.objectContaining({
      method: 'PUT', body: JSON.stringify({ level: 2, expected_owner_id: 'session:7', expected_revision: 0 }),
    }))
  })

  it('marks an expired selection as unavailable until the owner chooses an entitled level', async () => {
    profile.personalPlan = true
    const { emit } = mockSlider()
    const receipt = { owner_id: 'session:7', editable: true, level: 3, revision: 1, entitled_autonomy_level: 1 }
    apiFetch.mockResolvedValueOnce(Response.json(receipt))
    const trigger = await openPicker()
    expect(trigger.attributes('aria-label')).toBe('个人智能等级 L3 · 工作智能（当前不可用）')
    expect(document.querySelector('.enterprise-level-status')?.textContent).toContain('原选 L3 已超出当前权益')
    expect(apiFetch).toHaveBeenCalledTimes(1)
    apiFetch.mockResolvedValueOnce(Response.json({ ...receipt, level: 1, revision: 2 }))
    emit('change', 1)
    await flushPromises()
    expect(trigger.attributes('aria-label')).toBe('个人智能等级 L1 · 辅助智能')
  })

  it('displays a personal-tier company member’s own tenant as read-only', async () => {
    profile.accountKind = 'personal'
    profile.userRole = 'user'
    profile.tenantIsOwner = false
    const { emit } = mockSlider()
    apiFetch.mockResolvedValueOnce(enterpriseLevel(2, 7, false))
    const trigger = await openPicker()
    expect(trigger.attributes('aria-label')).toBe('本企业智能等级 L2 · 执行智能')
    expect(document.querySelector('.enterprise-level-status')?.textContent).toBe('仅企业主账号可修改')
    emit('change', 3)
    await flushPromises()
    expect(apiFetch).toHaveBeenCalledTimes(1)
  })

  it.each(['session:8', 'tenant:99'])('rejects a receipt from a different owner %s', async (foreignOwner) => {
    profile.accountKind = 'personal'
    profile.userRole = 'user'
    profile.tenantIsOwner = false
    apiFetch.mockResolvedValueOnce(Response.json({ owner_id: foreignOwner, editable: true, level: 6, revision: 1 }))
    const wrapper = mount(EnterpriseIntelligencePicker)
    onTestFinished(() => { wrapper.unmount() })
    await flushPromises()
    expect(wrapper.get<HTMLButtonElement>('.enterprise-level-trigger').element.disabled).toBe(true)
    expect(wrapper.text()).not.toContain('经营智能')
    expect(apiFetch).toHaveBeenCalledTimes(1)
  })

  it('keeps the current level read-only when the account lacks edit access', async () => {
    const { slider, emit } = mockSlider()
    apiFetch.mockResolvedValueOnce(enterpriseLevel(2, 7, false))
    const trigger = await openPicker()
    expect(slider.disable).toHaveBeenCalledOnce()
    expect(document.querySelector('.enterprise-level-status')?.textContent).toBe('仅企业主账号可修改')

    emit('change', 3)
    await flushPromises()
    expect(apiFetch).toHaveBeenCalledTimes(1)
    expect(trigger.attributes('aria-label')).toBe('本企业智能等级 L2 · 执行智能')
  })
})
