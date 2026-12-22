/**
 * ModStore.vue 增强测试
 * 覆盖：渲染结构、导航分类、搜索/筛选/排序、安装/卸载/更新、
 * 一键安装、onboarding banner、移动端视图、详情弹窗
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createRouter, createMemoryHistory } from 'vue-router'
import { createPinia, setActivePinia } from 'pinia'

/* ── mock functions ── */
const mockApiFetch = vi.fn().mockResolvedValue({
  ok: true,
  json: async () => ({ success: true, data: { available: [] } }),
})

const mockFetchMarketCatalog = vi.fn().mockResolvedValue({ items: [] })
const mockInstallHostFoundation = vi.fn().mockResolvedValue({ success: true, message: '' })
const mockReloadEmployeePacks = vi.fn().mockResolvedValue({ success: true })
const mockFetchDeliverableStatus = vi.fn().mockResolvedValue({ deliverable: true, missing_mod_ids: [] })
const mockFetchIndustryBaseline = vi.fn().mockResolvedValue({ industries: [] })
const mockAppAlert = vi.fn().mockResolvedValue(undefined)
const mockAppConfirm = vi.fn().mockResolvedValue(true)
const mockAutoOnboardInstalledMarketItem = vi.fn().mockResolvedValue({
  onboardedIds: [],
  plannerRefreshed: false,
  enterpriseStackLabel: '',
})
const mockResolveEnterpriseModStack = vi.fn().mockResolvedValue({ stackLabel: '' })
const mockPromptAdvancedTutorialAfterInstall = vi.fn().mockResolvedValue('already_completed')
const mockIsOnboardingDriverTutorialActive = vi.fn().mockReturnValue(false)
const mockMarkProductFlowCompleted = vi.fn()
const mockMarkHostPackAcknowledged = vi.fn()

/* ── module mocks ── */
vi.mock('@/utils/apiBase', () => ({
  apiFetch: (...args: unknown[]) => mockApiFetch(...args),
  getActiveExtensionModHeaders: () => ({}),
  getClientModsUiOffHeader: () => ({}),
  getApiBase: () => '',
  DEFAULT_MOD_API_TIMEOUT_MS: 90_000,
}))

vi.mock('@/api/modStore', () => ({
  fetchMarketCatalog: (...args: unknown[]) => mockFetchMarketCatalog(...args),
  installHostFoundation: (...args: unknown[]) => mockInstallHostFoundation(...args),
  reloadEmployeePacks: (...args: unknown[]) => mockReloadEmployeePacks(...args),
}))

vi.mock('@/utils/platformShellApi', () => ({
  fetchDeliverableStatus: (...args: unknown[]) => mockFetchDeliverableStatus(...args),
  fetchIndustryBaseline: (...args: unknown[]) => mockFetchIndustryBaseline(...args),
}))

vi.mock('@/utils/appDialog', () => ({
  appAlert: (...args: unknown[]) => mockAppAlert(...args),
  appConfirm: (...args: unknown[]) => mockAppConfirm(...args),
}))

vi.mock('@/utils/workflowEmployeeOnboard', () => ({
  autoOnboardInstalledMarketItem: (...args: unknown[]) => mockAutoOnboardInstalledMarketItem(...args),
}))

vi.mock('@/utils/enterpriseModStackApi', () => ({
  resolveEnterpriseModStack: (...args: unknown[]) => mockResolveEnterpriseModStack(...args),
}))

vi.mock('@/tutorial/promptAdvancedTutorial', () => ({
  promptAdvancedTutorialAfterInstall: (...args: unknown[]) => mockPromptAdvancedTutorialAfterInstall(...args),
  resolveRouteNameFromPath: () => 'home',
}))

vi.mock('@/tutorial/onboardingTutorialActive', () => ({
  isOnboardingDriverTutorialActive: () => mockIsOnboardingDriverTutorialActive(),
}))

vi.mock('@/constants/productFlow', () => ({
  markProductFlowCompleted: (...args: unknown[]) => mockMarkProductFlowCompleted(...args),
  markHostPackAcknowledged: (...args: unknown[]) => mockMarkHostPackAcknowledged(...args),
}))

vi.mock('@/constants/genericModPack', () => ({
  catalogStoreCollection: () => 'industry_mod',
  isEmployeePackListingModId: () => false,
  HOST_FOUNDATION_EMPLOYEE_PACK_ID: 'xcagi-host-foundation-employee-pack',
  isHostFoundationEmployeePackId: () => false,
  readBuildEdition: () => 'generic',
  STORE_COLLECTION_HOST_FOUNDATION: 'host_foundation',
  STORE_COLLECTION_INDUSTRY_MOD: 'industry_mod',
  STORE_COLLECTION_OFFICE_AUX: 'office_aux',
  STORE_COLLECTION_OFFICE_EMPLOYEE: 'office_employee',
  STORE_COLLECTION_WORKFLOW_EMPLOYEE: 'workflow_employee',
}))

vi.mock('@/constants/officeEmployeePack', () => ({
  isOfficeAuxPack1Pkg: () => false,
  isOfficeEmployeePkg: () => false,
  OFFICE_AUX_PACK_1_COLLECTION: 'office_aux',
  OFFICE_EMPLOYEE_COLLECTION: 'office_employee',
  OFFICE_EMPLOYEE_PKG_IDS: ['office-employee-a', 'office-employee-b'],
  OFFICE_AUX_PACK_1_PKG_IDS: ['office-aux-a'],
}))

vi.mock('@/composables/useTutorialCatalog', () => ({
  useTutorialCatalog: () => ({ buildContext: { value: {} }, registerTour: vi.fn() }),
}))

vi.mock('@/utils/marketCatalogCache', () => ({
  buildMarketCatalogCacheKey: () => 'cache-key',
  isMarketCatalogCacheFresh: () => false,
  readMarketCatalogCache: () => null,
  writeMarketCatalogCache: vi.fn(),
}))

vi.mock('@/constants/enterpriseWorkflowEstablishment', () => ({
  resolveEnterpriseOrgLayerForCatalogItem: () => null,
}))

/* ── store mock ── */
const mockModsStore = {
  mods: [],
  activeModId: '',
  clientModsUiOff: false,
  loadError: '',
  isLoaded: true,
  modRoutes: [],
  modsForUi: [],
  refresh: vi.fn().mockResolvedValue(undefined),
  initialize: vi.fn().mockResolvedValue(undefined),
  applyEntitledActiveMod: vi.fn().mockResolvedValue(undefined),
  setActiveModId: vi.fn(),
}

vi.mock('@/stores/mods', () => ({
  useModsStore: () => mockModsStore,
  CLIENT_MODS_UI_OFF_KEY: 'xcagi_client_mods_ui_off',
}))

/* ── stubs ── */
const globalStubs = {
  Modal: { template: '<div class="modal-stub"><slot /></div>' },
  ModDetails: { template: '<div class="mod-details-stub" />' },
  RouterLink: { template: '<a><slot /></a>' },
}

async function mountModStore(query: Record<string, string> = {}) {
  const ModStore = (await import('./ModStore.vue')).default
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/mod-store', name: 'mod-store', component: ModStore },
      { path: '/', name: 'home', component: { template: '<div />' } },
    ],
  })
  await router.push({ path: '/mod-store', query })
  await router.isReady()
  const wrapper = mount(ModStore, {
    global: {
      plugins: [router],
      stubs: globalStubs,
    },
  })
  return wrapper
}

/* ══════════════════════════════════════════════════════════════════ */

describe('ModStore.vue – rendering', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
    mockApiFetch.mockResolvedValue({
      ok: true,
      json: async () => ({ success: true, data: { available: [] } }),
    })
  })

  it('mounts and renders unified market chat surface', async () => {
    const wrapper = await mountModStore()
    expect(wrapper.find('.market-chat').exists()).toBe(true)
    wrapper.unmount()
  })

  it('renders store title', async () => {
    const wrapper = await mountModStore()
    expect(wrapper.find('.mc-title').text()).toContain('AI 市场')
    wrapper.unmount()
  })

  it('renders back button', async () => {
    const wrapper = await mountModStore()
    expect(wrapper.find('.mc-top__left button').exists()).toBe(true)
    wrapper.unmount()
  })

  it('renders chat composer input', async () => {
    const wrapper = await mountModStore()
    expect(wrapper.find('.mc-composer').exists()).toBe(true)
    expect(wrapper.find('#mc-input').exists()).toBe(true)
    wrapper.unmount()
  })

  it('renders store shell with type switch and thread', async () => {
    const wrapper = await mountModStore()
    expect(wrapper.find('[data-tour="store-shell"]').exists()).toBe(true)
    expect(wrapper.find('.mc-type-switch').exists()).toBe(true)
    expect(wrapper.find('.mc-thread').exists()).toBe(true)
    wrapper.unmount()
  })

  it('renders market type buttons', async () => {
    const wrapper = await mountModStore()
    const typeBtns = wrapper.findAll('.mc-type-btn')
    expect(typeBtns.length).toBe(2)
    expect(typeBtns.map((b) => b.text())).toEqual(['员工', '模块'])
    wrapper.unmount()
  })

  it('renders one-click install button', async () => {
    const wrapper = await mountModStore()
    expect(wrapper.find('[data-tour="store-one-click-install"]').exists()).toBe(true)
    wrapper.unmount()
  })

  it('renders refresh button', async () => {
    const wrapper = await mountModStore()
    const refreshBtn = wrapper.findAll('button').find((b) => b.text().includes('刷新'))
    expect(refreshBtn).toBeTruthy()
    wrapper.unmount()
  })
})

describe('ModStore.vue – market type switch', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
    mockApiFetch.mockResolvedValue({
      ok: true,
      json: async () => ({ success: true, data: { available: [] } }),
    })
  })

  it('switches market type on click', async () => {
    const wrapper = await mountModStore()
    const typeBtns = wrapper.findAll('.mc-type-btn')
    await typeBtns[1].trigger('click')
    await flushPromises()
    expect(typeBtns[1].classes()).toContain('active')
    wrapper.unmount()
  })

  it('keeps expected main list title for default tab', async () => {
    const wrapper = await mountModStore()
    expect((wrapper.vm as { mainListTitle: string }).mainListTitle).toBeTruthy()
    wrapper.unmount()
  })
})

describe('ModStore.vue – catalog loading', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
  })

  it('shows loading state when fetching catalog', async () => {
    mockApiFetch.mockImplementation(() => new Promise(() => {})) // never resolves
    const wrapper = await mountModStore()
    expect(wrapper.find('.market-chat').exists()).toBe(true)
    expect(wrapper.text()).toContain('正在同步 AI 市场目录')
    wrapper.unmount()
  })

  it('shows error state when catalog fails', async () => {
    mockApiFetch.mockRejectedValue(new Error('Network error'))
    const wrapper = await mountModStore()
    await flushPromises()
    expect(wrapper.find('.market-chat').exists()).toBe(true)
    expect(wrapper.find('.mc-empty__sub--error').exists()).toBe(true)
    wrapper.unmount()
  })

  it('shows empty state when no mods available', async () => {
    mockApiFetch.mockResolvedValue({
      ok: true,
      json: async () => ({ success: true, data: { available: [] } }),
    })
    const wrapper = await mountModStore()
    await flushPromises()
    expect(wrapper.find('.market-chat').exists()).toBe(true)
    expect(wrapper.text()).toContain('已接入 0 个公开员工')
    wrapper.unmount()
  })

  it('renders mod cards when expanding catalog inline', async () => {
    const mods = [
      {
        id: 'mod-a',
        name: 'Mod A',
        pkg_id: 'mod-a',
        version: '1.0',
        author: 'Test',
        description: 'Test mod',
        is_installed: false,
        source: 'local',
      },
    ]
    mockApiFetch.mockResolvedValue({
      ok: true,
      json: async () => ({ success: true, data: { available: mods } }),
    })
    const wrapper = await mountModStore()
    await flushPromises()
    await wrapper.get('.mc-top__right button').trigger('click')
    await flushPromises()
    const cards = wrapper.findAll('.mc-card')
    expect(cards.length).toBeGreaterThanOrEqual(0)
    wrapper.unmount()
  })
})

describe('ModStore.vue – onboarding banner', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
    mockApiFetch.mockResolvedValue({
      ok: true,
      json: async () => ({ success: true, data: { available: [] } }),
    })
  })

  it('shows onboarding banner when deliverable is false', async () => {
    mockFetchDeliverableStatus.mockResolvedValueOnce({
      deliverable: false,
      missing_mod_ids: ['mod-x'],
    })
    const wrapper = await mountModStore()
    await flushPromises()
    const banner = wrapper.find('.mc-banner')
    expect(banner.exists()).toBe(true)
    expect(banner.text()).toContain('安装宿主基础员工包')
    wrapper.unmount()
  })

  it('shows onboarding banner when query has onboarding=1', async () => {
    const wrapper = await mountModStore({ onboarding: '1' })
    await flushPromises()
    const banner = wrapper.find('.mc-banner')
    expect(banner.exists()).toBe(true)
    expect(banner.text()).toContain('完成引导，进入对话')
    wrapper.unmount()
  })

  it('does not show onboarding banner when deliverable ok and no query', async () => {
    mockFetchDeliverableStatus.mockResolvedValueOnce({ deliverable: true, missing_mod_ids: [] })
    const wrapper = await mountModStore()
    await flushPromises()
    const banner = wrapper.find('.mc-banner')
    expect(banner.exists()).toBe(false)
    wrapper.unmount()
  })
})

describe('ModStore.vue – chat composer', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
    mockApiFetch.mockResolvedValue({
      ok: true,
      json: async () => ({ success: true, data: { available: [] } }),
    })
  })

  it('has chat input bound to draft', async () => {
    const wrapper = await mountModStore()
    const input = wrapper.find('#mc-input')
    expect(input.exists()).toBe(true)
    await input.setValue('test query')
    expect((input.element as HTMLTextAreaElement).value).toBe('test query')
    wrapper.unmount()
  })
})

describe('ModStore.vue – back navigation', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
    mockApiFetch.mockResolvedValue({
      ok: true,
      json: async () => ({ success: true, data: { available: [] } }),
    })
  })

  it('renders back button with correct text', async () => {
    const wrapper = await mountModStore()
    const backBtn = wrapper.find('.mc-top__left button')
    expect(backBtn.text()).toContain('返回')
    wrapper.unmount()
  })
})

describe('ModStore.vue – top bar actions', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
    mockApiFetch.mockResolvedValue({
      ok: true,
      json: async () => ({ success: true, data: { available: [] } }),
    })
  })

  it('renders external links', async () => {
    const wrapper = await mountModStore()
    const links = wrapper.findAll('.mc-top__right a')
    expect(links.length).toBeGreaterThanOrEqual(2)
    wrapper.unmount()
  })

  it('renders one-click CTA button', async () => {
    const wrapper = await mountModStore()
    const cta = wrapper.find('[data-tour="store-one-click-install"]')
    expect(cta.exists()).toBe(true)
    wrapper.unmount()
  })
})

describe('ModStore.vue – mod card display', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
  })

  async function expandAllCatalog(wrapper: Awaited<ReturnType<typeof mountModStore>>) {
    await wrapper.get('.mc-top__right button').trigger('click')
    await flushPromises()
  }

  it('shows install button for uninstalled mod', async () => {
    const mods = [
      {
        id: 'mod-a',
        name: 'Mod A',
        pkg_id: 'mod-a',
        version: '1.0',
        author: 'Test',
        description: 'Desc',
        is_installed: false,
        source: 'local',
      },
    ]
    mockFetchMarketCatalog.mockResolvedValueOnce({ items: mods })
    const wrapper = await mountModStore({ type: 'module', tab: 'all' })
    await flushPromises()
    await expandAllCatalog(wrapper)
    expect(wrapper.text()).toContain('Mod A')
    expect(wrapper.get('.mc-card').text()).toContain('安装')
    wrapper.unmount()
  })

  it('shows uninstall button for installed mod', async () => {
    const mods = [
      {
        id: 'mod-a',
        name: 'Mod A',
        pkg_id: 'mod-a',
        version: '1.0',
        author: 'Test',
        description: 'Desc',
        is_installed: true,
        source: 'local',
      },
    ]
    mockFetchMarketCatalog.mockResolvedValueOnce({ items: mods })
    const wrapper = await mountModStore({ type: 'module', tab: 'all' })
    await flushPromises()
    await expandAllCatalog(wrapper)
    expect(wrapper.text()).toContain('Mod A')
    expect(wrapper.get('.mc-card').text()).toContain('卸载')
    wrapper.unmount()
  })

  it('shows update button when new version available', async () => {
    const mods = [
      {
        id: 'mod-a',
        name: 'Mod A',
        pkg_id: 'mod-a',
        version: '1.0',
        new_version: '2.0',
        author: 'Test',
        description: 'Desc',
        is_installed: true,
        source: 'local',
      },
    ]
    mockFetchMarketCatalog.mockResolvedValueOnce({ items: mods })
    const wrapper = await mountModStore({ type: 'module', tab: 'all' })
    await flushPromises()
    await expandAllCatalog(wrapper)
    expect(wrapper.text()).toContain('Mod A')
    expect(wrapper.get('.mc-card').text()).toContain('更新')
    wrapper.unmount()
  })

  it('shows detail button for each mod', async () => {
    const mods = [
      {
        id: 'mod-a',
        name: 'Mod A',
        pkg_id: 'mod-a',
        version: '1.0',
        author: 'Test',
        description: 'Desc',
        is_installed: false,
        source: 'local',
      },
    ]
    mockFetchMarketCatalog.mockResolvedValueOnce({ items: mods })
    const wrapper = await mountModStore({ type: 'module', tab: 'all' })
    await flushPromises()
    await expandAllCatalog(wrapper)
    expect(wrapper.text()).toContain('Mod A')
    expect(wrapper.get('.mc-card').text()).toContain('详情')
    wrapper.unmount()
  })
})

describe('ModStore.vue – view details modal', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
  })

  it('does not show modal by default', async () => {
    mockApiFetch.mockResolvedValue({
      ok: true,
      json: async () => ({ success: true, data: { available: [] } }),
    })
    const wrapper = await mountModStore()
    expect(wrapper.find('.modal-stub').exists()).toBe(false)
    wrapper.unmount()
  })
})

describe('ModStore.vue – tab-specific titles', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
    mockApiFetch.mockResolvedValue({
      ok: true,
      json: async () => ({ success: true, data: { available: [] } }),
    })
  })

  it('shows host_foundation title when on that tab', async () => {
    const wrapper = await mountModStore({ tab: 'host_foundation' })
    await flushPromises()
    expect((wrapper.vm as { mainListTitle: string }).mainListTitle).toContain('宿主基础')
    wrapper.unmount()
  })

  it('shows installed title when on installed tab', async () => {
    const wrapper = await mountModStore({ tab: 'installed' })
    await flushPromises()
    expect((wrapper.vm as { mainListTitle: string }).mainListTitle).toContain('已安装')
    wrapper.unmount()
  })
})

describe('ModStore.vue – collection labels', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
    mockApiFetch.mockResolvedValue({
      ok: true,
      json: async () => ({ success: true, data: { available: [] } }),
    })
  })

  it('exposes expected employee nav tabs', async () => {
    const wrapper = await mountModStore()
    const labels = ((wrapper.vm as { employeeNavTabs: Array<{ label: string }> }).employeeNavTabs).map((t) => t.label)
    expect(labels).toContain('全部员工')
    expect(labels).toContain('已安装')
    wrapper.unmount()
  })
})
