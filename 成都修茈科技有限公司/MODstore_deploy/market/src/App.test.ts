import { mount, flushPromises, enableAutoUnmount } from '@vue/test-utils'
import { describe, expect, it, vi, beforeEach, afterEach } from 'vitest'
import { createMemoryHistory, createRouter } from 'vue-router'
import { createPinia, setActivePinia } from 'pinia'
import App from './App.vue'
import { createModstoreI18n } from './i18n'
import { ACCESS_TOKEN_KEY } from './infrastructure/storage/tokenStore'
import marketRouter from './router'
import { installAuthGuards } from './router/guards'
import { useAuthStore } from './stores/auth'

vi.mock('./realtimeClient', () => ({
  connectRealtime: vi.fn(),
  disconnectRealtime: vi.fn(),
}))

vi.mock('./api', () => ({
  api: {
    me: vi.fn(),
    balance: vi.fn(),
    notificationsList: vi.fn(),
    paymentMyPlan: vi.fn(),
    listButlerSkills: vi.fn().mockResolvedValue([]),
    agentButlerChat: vi.fn().mockResolvedValue({ text: '', tool_calls: [], conversation_id: null }),
  },
  clearAuthTokens: vi.fn(),
}))

vi.mock('./components/floating-agent/FloatingAgentRoot.vue', () => ({
  default: {
    props: { publicReceptionLabel: Boolean },
    template: '<div class="butler-stub" :data-public-reception="String(publicReceptionLabel)" />',
  },
}))

vi.mock('./corp-butler/CorpButlerRoot.vue', () => ({
  default: { template: '<div class="guest-butler-stub" />' },
}))

vi.mock('./composables/asr/micPreflight', () => ({
  requestMicInUserGesture: vi.fn(),
}))

vi.mock('./composables/useDangerConfirm', () => ({
  confirmDanger: vi.fn(async () => true),
  resolveDangerConfirm: vi.fn(),
  useDangerConfirmState: () => ({
    open: { value: false },
    options: { value: {} },
  }),
}))

import { api } from './api'

enableAutoUnmount(afterEach)

const Stub = { template: '<div class="stub-view" />' }

function createTestRouter() {
  return createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/', name: 'home', component: Stub },
      { path: '/about', name: 'about', component: Stub },
      { path: '/workbench/home', name: 'workbench-home', component: Stub },
      { path: '/workbench/unified', name: 'workbench-unified', component: Stub },
      { path: '/workbench/employee', name: 'workbench-employee', component: Stub },
      { path: '/workbench/employees', name: 'workbench-employees', component: Stub },
      { path: '/workbench/mod/:id?', name: 'workbench-mod', component: Stub },
      { path: '/plans', name: 'plans', component: Stub },
      { path: '/ai-store', name: 'ai-store', component: Stub },
      { path: '/wallet', name: 'wallet', component: Stub },
      { path: '/customer-service', name: 'customer-service', component: Stub },
      { path: '/deliveries', name: 'customer-deliveries', component: Stub },
      { path: '/notifications', name: 'notifications', component: Stub },
      { path: '/account', name: 'account', component: Stub },
      { path: '/login', name: 'login', component: Stub },
      { path: '/register', name: 'register', component: Stub },
      {
        path: '/ai-test',
        component: Stub,
        children: [
          { path: '', redirect: { name: 'ai-test-sandbox' } },
          { path: 'sandbox', name: 'ai-test-sandbox', component: Stub },
          { path: 'exam', name: 'ai-test-exam', component: Stub },
        ],
      },
      { path: '/sandbox', name: 'sandbox', redirect: { name: 'ai-test-sandbox' } },
      { path: '/recharge', name: 'recharge', component: Stub },
      { path: '/workbench/shell/:target?/:id?', name: 'workbench-shell', component: Stub },
    ],
  })
}

describe('App shell', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    setActivePinia(createPinia())
    Object.defineProperty(window, 'matchMedia', {
      configurable: true,
      writable: true,
      value: vi.fn().mockImplementation(() => ({
        matches: false,
        media: '',
        onchange: null,
        addListener: vi.fn(),
        removeListener: vi.fn(),
        addEventListener: vi.fn(),
        removeEventListener: vi.fn(),
        dispatchEvent: vi.fn(),
      })),
    })
    delete (window as Window & { __XCAGI_CLIENT__?: string }).__XCAGI_CLIENT__
    document.documentElement.classList.remove('xcagi-client-android', 'xcagi-embedded-android')
    vi.mocked(api.me).mockResolvedValue({
      id: 1,
      username: 'admin',
      is_admin: true,
    })
    vi.mocked(api.balance).mockResolvedValue({ balance: 10 })
    vi.mocked(api.notificationsList).mockResolvedValue({ items: [], unread_count: 0 })
    vi.mocked(api.paymentMyPlan).mockResolvedValue({
      plan: null,
      membership: { tier: 'free', label: '普通用户', is_member: false },
    })
    localStorage.setItem(ACCESS_TOKEN_KEY, 'tok')
  })

  it('renders main navigation with landmark and client nav labels', async () => {
    const router = createTestRouter()
    const pinia = createPinia()
    const wrapper = mount(App, {
      global: {
        plugins: [pinia, router, createModstoreI18n('zh-CN')],
        stubs: { RouterView: { template: '<div class="rv" />' } },
      },
    })

    await router.isReady()
    await router.push('/plans')
    await flushPromises()

    const nav = wrapper.get('#wb-sidebar')
    expect(nav.attributes('role')).toBe('navigation')
    expect(nav.attributes('aria-label')).toBe('工作台侧边栏')
    expect(wrapper.text()).toContain('新对话')
    expect(nav.text()).not.toContain('AI 客服')
    expect(nav.find('a[href*="customer-service"]').exists()).toBe(false)
    expect(wrapper.text()).toContain('AI 市场')
    expect(wrapper.text()).toContain('我的交付')
    await wrapper.get('.wb-user-menu__trigger').trigger('click')
    expect(wrapper.text()).toContain('会员')
    expect(wrapper.text()).toContain('AI 测试')
    expect(wrapper.text()).toContain('¥10.00')
    expect(wrapper.find('.app-legacy-nav-compat').exists()).toBe(false)
  })

  it('keeps one appropriate assistant across public market navigation and sign-in', async () => {
    localStorage.removeItem(ACCESS_TOKEN_KEY)
    const pinia = createPinia()
    setActivePinia(pinia)
    const router = createRouter({
      history: createMemoryHistory(),
      routes: marketRouter.options.routes.map(record =>
        record.component ? { ...record, component: Stub } : record,
      ),
    })
    installAuthGuards(router)
    await router.push('/about')
    const wrapper = mount(App, {
      global: {
        plugins: [pinia, router, createModstoreI18n('zh-CN')],
        stubs: { RouterView: true, Teleport: true },
      },
    })
    const assistants = () =>
      wrapper.findAll('.guest-butler-stub, .butler-stub').map(node => node.attributes('class'))

    for (const path of [
      '/about', '/catalog/7', '/templates', '/templates/3',
      '/plans', '/account-plans?source=official-pricing-page',
    ]) {
      await router.push(path)
      await flushPromises()
      expect(assistants(), path).toEqual(['guest-butler-stub'])
    }

    await router.push('/ai-store')
    await flushPromises()
    expect(assistants(), '/ai-store').toEqual([])

    for (const path of ['/login', '/login-email', '/register', '/forgot-password', '/missing-page']) {
      await router.push(path)
      await flushPromises()
      expect(assistants(), path).toEqual([])
    }
    await router.push('/wallet')
    expect(router.currentRoute.value.name).toBe('login')
    expect(assistants()).toEqual([])
    await router.push('/about')
    await flushPromises()
    expect(assistants()).toEqual(['guest-butler-stub'])

    localStorage.setItem(ACCESS_TOKEN_KEY, 'tok')
    await useAuthStore(pinia).refreshSession(true)
    await flushPromises()
    expect(assistants()).toEqual(['butler-stub'])
    expect(wrapper.get('.butler-stub').attributes('data-public-reception')).toBe('true')
    await router.push('/ai-store')
    await flushPromises()
    expect(assistants(), '/ai-store').toEqual([])
    for (const path of ['/catalog/7', '/templates', '/plans', '/account-plans']) {
      await router.push(path)
      await flushPromises()
      expect(assistants(), path).toEqual(['butler-stub'])
      expect(wrapper.get('.butler-stub').attributes('data-public-reception'), path).toBe('true')
    }
    await router.push('/workbench/home')
    await flushPromises()
    expect(assistants()).toEqual(['butler-stub'])
    expect(wrapper.get('.butler-stub').attributes('data-public-reception')).toBe('false')
  })

  it('keeps deliveries customer-only even for a previously unlocked administrator', async () => {
    const router = createTestRouter()
    const pinia = createPinia()
    setActivePinia(pinia)
    const wrapper = mount(App, {
      global: {
        plugins: [pinia, router, createModstoreI18n('zh-CN')],
        stubs: { RouterView: { template: '<div class="rv" />' } },
      },
    })

    await router.isReady()
    await router.push('/plans')
    await flushPromises()

    const { useAuthStore } = await import('./stores/auth')
    useAuthStore(pinia).setAdminDigestUnlock(new Date(Date.now() + 60_000).toISOString())
    await flushPromises()

    await router.push('/deliveries')
    await flushPromises()
    expect(useAuthStore(pinia).isAdmin).toBe(true)
    await wrapper.get('.wb-user-menu__trigger').trigger('click')
    expect(wrapper.text()).toContain('我的交付')
    expect(wrapper.text()).not.toContain('管理端')
    expect(wrapper.find('.wb-sidebar-admin-nav').exists()).toBe(false)
    expect(document.body.querySelector('[aria-label="管理端解锁"]')).toBeNull()
    expect(wrapper.find('.nav-self-credit-btn').exists()).toBe(false)
    expect(router.currentRoute.value.name).toBe('customer-deliveries')
  })

  it('drives sidebar mode and conversation gestures', async () => {
    const router = createTestRouter()
    const pinia = createPinia()
    setActivePinia(pinia)
    const wrapper = mount(App, {
      global: {
        plugins: [pinia, router, createModstoreI18n('zh-CN')],
        stubs: { RouterView: { template: '<div class="rv" />' } },
      },
    })

    await router.isReady()
    await router.push('/workbench/home')
    await flushPromises()

    const { useWorkbenchSidebarStore } = await import('./stores/workbenchSidebar')
    const wbSidebar = useWorkbenchSidebarStore(pinia)
    wbSidebar.setConversations([
      {
        id: 'c1',
        title: '第一轮',
        createdAt: Date.now(),
        updatedAt: Date.now(),
        pinned: false,
        messages: [],
      },
      {
        id: 'c2',
        title: '第二轮',
        createdAt: Date.now(),
        updatedAt: Date.now() - 120_000,
        pinned: false,
        messages: [],
      },
    ])
    wbSidebar.setActiveConversationId('c1')
    await wrapper.vm.$nextTick()

    const vm = wrapper.vm as UnsafeTestValue
    expect(vm.formatConvTime(Date.now())).toBe('刚刚')
    expect(vm.formatConvTime(Date.now() - 90_000)).toContain('分钟前')
    expect(vm.formatConvTime(Date.now() - 3_600_000 * 2)).toContain('小时前')
    expect(vm.formatConvTime(Date.now() - 86_400_000 * 2)).toContain('天前')
    expect(vm.formatConvTime(Date.now() - 8 * 86_400_000)).toContain('/')

    await router.push('/deliveries')
    await flushPromises()

    vm.handleModeClick('voice')
    await flushPromises()
    expect(wbSidebar.activeMode).toBe('voice')
    expect(router.currentRoute.value.name).toBe('workbench-home')

    const dispatchSpy = vi.spyOn(window, 'dispatchEvent')
    vm.handleNewChat()
    vm.handleSidebarSettings()
    expect(dispatchSpy).toHaveBeenCalled()

    vm.onConvTouchStart({ touches: [{ clientX: 120 }] }, 'c1')
    vm.onConvTouchMove({ touches: [{ clientX: 20 }] }, 'c1')
    vm.onConvTouchEnd('c1')
    expect(vm.convSwipeOffset.c1).toBe(56)
    vm.handlePickConversation('c1')
    expect(vm.convJustSwiped).toBe(false)
    vm.handlePickConversation('c1')
    expect(vm.convSwipeOffset.c1).toBe(0)
    vm.handlePickConversation('c2')
    expect(wbSidebar.activeConversationId).toBe('c2')

    vm.onConvMouseDown({ clientX: 120 }, 'c2')
    vm.onConvMouseMove({ clientX: 40 })
    vm.onConvMouseUp()
    expect(vm.convSwipeOffset.c2).toBe(56)

    await vm.doLogout()
    await flushPromises()
    expect(router.currentRoute.value.name).toBe('login')
  })

  it('covers mobile shell controls and conversation deletion boundaries', async () => {
    vi.mocked(window.matchMedia).mockImplementation(() => ({
      matches: true,
      media: '(max-width: 768px)',
      onchange: null,
      addListener: vi.fn(),
      removeListener: vi.fn(),
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      dispatchEvent: vi.fn(),
    }))
    const { confirmDanger } = await import('./composables/useDangerConfirm')
    const router = createTestRouter()
    const pinia = createPinia()
    setActivePinia(pinia)
    const wrapper = mount(App, {
      global: {
        plugins: [pinia, router, createModstoreI18n('zh-CN')],
        stubs: { RouterView: { template: '<div class="rv" />' } },
      },
    })

    await router.isReady()
    await router.push('/workbench/home')
    await flushPromises()

    const { useWorkbenchSidebarStore } = await import('./stores/workbenchSidebar')
    setActivePinia(createPinia()) // Another mounted app may refresh during an awaited step.
    const wbSidebar = useWorkbenchSidebarStore(pinia)
    wbSidebar.setConversations([
      {
        id: 'c1',
        title: '第一轮',
        createdAt: Date.now(),
        updatedAt: Date.now(),
        pinned: false,
        messages: [],
      },
      {
        id: 'c2',
        title: '',
        createdAt: Date.now(),
        updatedAt: Date.now() - 10_000,
        pinned: false,
        messages: [],
      },
    ])
    wbSidebar.setActiveConversationId('c1')
    await wrapper.vm.$nextTick()

    const vm = wrapper.vm as UnsafeTestValue
    expect(vm.wbSidebarWidthCss).toBe('0px')
    await wrapper.get('.wb-mobile-hamburger').trigger('click')
    expect(wbSidebar.mobileOpen).toBe(true)
    await wrapper.get('.wb-mobile-overlay').trigger('click')
    expect(wbSidebar.mobileOpen).toBe(false)
    wbSidebar.mobileOpen = true
    await wrapper.vm.$nextTick()
    await wrapper.get('.wb-sidebar-toggle').trigger('click')
    expect(wbSidebar.mobileOpen).toBe(false)

    await wrapper.get('.wb-sidebar-conv-item').trigger('click')
    await wrapper.get('.wb-sidebar-conv-item').trigger('touchstart', { touches: [{ clientX: 100 }] })
    await wrapper.get('.wb-sidebar-conv-item').trigger('touchmove', { touches: [{ clientX: 90 }] })
    await wrapper.get('.wb-sidebar-conv-item').trigger('touchend')
    expect(vm.convSwipeOffset.c1).toBe(0)
    await wrapper.get('.wb-sidebar-conv-item').trigger('mousedown', { clientX: 120 })
    vm.onConvMouseMove({ clientX: 116 })
    vm.onConvMouseUp()
    expect(vm.convSwipeOffset.c1).toBe(0)
    vm.onConvMouseMove({ clientX: 20 })
    vm.onConvMouseUp()

    vm.convSwipeOffset.c2 = 12
    vm.handlePickConversation('c1')
    expect(vm.convSwipeOffset.c2).toBe(0)
    vi.mocked(confirmDanger).mockResolvedValueOnce(false)
    await vm.confirmRemoveConversation('missing')
    expect(wbSidebar.conversations).toHaveLength(2)
    vi.mocked(confirmDanger).mockResolvedValueOnce(true)
    await wrapper.get('.wb-sidebar-conv-delete').trigger('click')
    expect(wbSidebar.conversations.some((c) => c.id === 'c1')).toBe(false)
  })

  it('covers android embedded shell, ai-test route state, and idle refresh scheduling', async () => {
    ;(window as Window & { __XCAGI_CLIENT__?: string }).__XCAGI_CLIENT__ = 'android'
    document.documentElement.classList.add('xcagi-embedded-android')
    const idleCallbacks: Array<() => void> = []
    const originalRequestIdleCallback = window.requestIdleCallback
    const originalCancelIdleCallback = window.cancelIdleCallback
    Object.assign(window, {
      requestIdleCallback: vi.fn((cb: () => void) => {
        idleCallbacks.push(cb)
        return idleCallbacks.length
      }),
      cancelIdleCallback: vi.fn(),
    })
    const nowSpy = vi.spyOn(Date, 'now').mockReturnValue(1000)
    const router = createTestRouter()
    const pinia = createPinia()
    setActivePinia(pinia)
    const wrapper = mount(App, {
      global: {
        plugins: [pinia, router, createModstoreI18n('zh-CN')],
        stubs: { RouterView: { template: '<div class="rv" />' } },
      },
    })

    await router.isReady()
    await router.push('/workbench/mod/demo?embedded=android')
    await flushPromises()

    const vm = wrapper.vm as UnsafeTestValue
    expect(vm.isAndroidEmbeddedShell).toBe(true)
    expect(vm.wbSidebarWidthCss).toBe('0px')
    expect(vm.shouldShowButler).toBe(false)
    expect(vm.shouldShowGuestCorpButler).toBe(false)

    await router.push('/ai-test/exam')
    await flushPromises()
    expect(vm.isAiTestRoute).toBe(true)

    vm._scheduleGlobalRefresh()
    idleCallbacks.splice(0).forEach((cb) => cb())
    await flushPromises()
    vm._scheduleGlobalRefresh()
    expect(window.requestIdleCallback).toHaveBeenCalled()

    nowSpy.mockRestore()
    Object.assign(window, {
      requestIdleCallback: originalRequestIdleCallback,
      cancelIdleCallback: originalCancelIdleCallback,
    })
  })

  it('covers async error branches and off-home workbench shell actions', async () => {
    const { confirmDanger } = await import('./composables/useDangerConfirm')
    const { connectRealtime } = await import('./realtimeClient')

    const router = createTestRouter()
    const pinia = createPinia()
    setActivePinia(pinia)
    const wrapper = mount(App, {
      global: {
        plugins: [pinia, router, createModstoreI18n('zh-CN')],
        stubs: { RouterView: { template: '<div class="rv" />' } },
      },
    })

    await router.isReady()
    await router.push('/plans')
    await flushPromises()

    const vm = wrapper.vm as UnsafeTestValue
    const dispatchSpy = vi.spyOn(window, 'dispatchEvent')
    vm.handleSidebarSettings()
    await flushPromises()
    expect(router.currentRoute.value.name).toBe('workbench-home')
    expect(dispatchSpy).toHaveBeenCalled()
    await router.push('/plans')
    vm.handleNewChat()
    await flushPromises()
    expect(router.currentRoute.value.name).toBe('workbench-home')
    await router.push('/plans')
    vm.handleModeClick('make')
    await flushPromises()
    expect(router.currentRoute.value.name).toBe('workbench-home')
    dispatchSpy.mockRestore()

    const failingDispatch = vi.spyOn(window, 'dispatchEvent').mockImplementation(() => {
      throw new Error('dispatch failed')
    })
    const legacyEvent = { initCustomEvent: vi.fn() }
    const createEventSpy = vi.spyOn(document, 'createEvent').mockReturnValue(legacyEvent as UnsafeTestValue)
    vm.emitWorkbenchModeSwitch('direct')
    expect(createEventSpy).toHaveBeenCalledWith('CustomEvent')
    expect(legacyEvent.initCustomEvent).toHaveBeenCalled()
    failingDispatch.mockRestore()
    createEventSpy.mockRestore()

    const connectCallback = vi.mocked(connectRealtime).mock.calls.find(([cb]) => typeof cb === 'function')?.[0] as (() => void) | undefined
    connectCallback?.()
    vi.mocked(confirmDanger).mockResolvedValueOnce(false)
    await vm.doLogout()
    await flushPromises()
    expect(router.currentRoute.value.name).toBe('workbench-home')
  })
})
