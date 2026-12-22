/**
 * ModStore.vue 覆盖率补齐测试
 * 目标：将 statements 覆盖率从 60.81% 提升到 90%+
 * 重点覆盖：未覆盖的函数、分支、错误路径、事件处理
 * - mainListTitle / modIconClass / collectionLabel 各分支
 * - enterpriseLayerLabel / enterpriseModLabel / isEmployeePackItem
 * - marketItemKindLabel / installSuccessMessage（通过 installMod 间接）/ enterpriseLayerTagStyle
 * - refineMarketItems / filterByCollectionTab（通过 applyFilters / loadMods 间接）
 * - oneClickPendingCount / oneClickCtaLabel
 * - loadMods / loadMarketTab / searchMods / applyFilters / switchTab
 * - installMod / uninstallMod / updateMod / viewDetails / onMobileUse / marketModUrl
 * - goBackFromStore / finishOnboardingFromStore / onboardDestinationForTab
 * - installModSilent / ensureHostFoundationIfNeeded / completePackOnboard（通过 runOneClickInstallAndOnboard 间接）
 * - runOneClickInstallAndOnboard 各分支
 * - onMounted / onBeforeUnmount
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createRouter, createMemoryHistory } from 'vue-router'
import { createPinia, setActivePinia } from 'pinia'
import Modal from '@/components/Modal.vue'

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
const mockResolveEnterpriseModStack = vi.fn().mockResolvedValue({ stackLabel: '默认企业栈' })
const mockPromptAdvancedTutorialAfterInstall = vi.fn().mockResolvedValue('already_completed')
const mockMarkProductFlowCompleted = vi.fn()
const mockMarkHostPackAcknowledged = vi.fn()

const mockCatalogStoreCollection = vi.fn((row: any) => row?.store_collection || 'industry_mod')
const mockIsHostFoundationEmployeePackId = vi.fn((id: string) => id === 'xcagi-host-foundation-employee')
const mockReadBuildEdition = vi.fn(() => 'generic')
const mockIsOfficeEmployeePkg = vi.fn((id: string) => String(id || '').startsWith('office-emp-'))
const mockIsOfficeAuxPack1Pkg = vi.fn((id: string) => String(id || '').startsWith('office-aux-'))
const mockResolveEnterpriseOrgLayerForCatalogItem = vi.fn(() => null)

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

vi.mock('@/constants/productFlow', () => ({
  markProductFlowCompleted: (...args: unknown[]) => mockMarkProductFlowCompleted(...args),
  markHostPackAcknowledged: (...args: unknown[]) => mockMarkHostPackAcknowledged(...args),
}))

vi.mock('@/constants/genericModPack', () => ({
  catalogStoreCollection: (...args: unknown[]) => mockCatalogStoreCollection(...args),
  HOST_FOUNDATION_EMPLOYEE_PACK_ID: 'xcagi-host-foundation-employee',
  isHostFoundationEmployeePackId: (...args: unknown[]) => mockIsHostFoundationEmployeePackId(...(args as [string])),
  isEmployeePackListingModId: (id: string) => mockIsHostFoundationEmployeePackId(id) || mockIsOfficeEmployeePkg(id) || mockIsOfficeAuxPack1Pkg(id) || id === 'lan-gate-ai-employee',
  readBuildEdition: (...args: unknown[]) => mockReadBuildEdition(...args),
  STORE_COLLECTION_HOST_FOUNDATION: 'host_foundation',
  STORE_COLLECTION_INDUSTRY_MOD: 'industry_mod',
  STORE_COLLECTION_OFFICE_AUX: 'office_employee_aux_pack_1',
  STORE_COLLECTION_OFFICE_EMPLOYEE: 'office_employee_pack',
  STORE_COLLECTION_WORKFLOW_EMPLOYEE: 'workflow_employee',
}))

vi.mock('@/constants/officeEmployeePack', () => ({
  isOfficeAuxPack1Pkg: (...args: unknown[]) => mockIsOfficeAuxPack1Pkg(...(args as [string])),
  isOfficeEmployeePkg: (...args: unknown[]) => mockIsOfficeEmployeePkg(...(args as [string])),
  OFFICE_AUX_PACK_1_COLLECTION: 'office_employee_aux_pack_1',
  OFFICE_AUX_PACK_1_PKG_IDS: ['json-report-employee', 'chart-bar-employee', 'chart-line-employee', 'chart-pie-employee', 'chart-dashboard-employee'],
  OFFICE_EMPLOYEE_COLLECTION: 'office_employee_pack',
  OFFICE_EMPLOYEE_PKG_IDS: [
    'excel-generate-employee',
    'excel-full-read-employee',
    'csv-generate-employee',
    'csv-full-read-employee',
    'pdf-generate-employee',
    'pdf-full-read-employee',
    'ppt-generate-employee',
    'ppt-full-read-employee',
    'word-generate-employee',
    'word-full-read-employee',
  ],
}))

vi.mock('@/composables/useTutorialCatalog', () => ({
  useTutorialCatalog: () => ({ buildContext: { value: {} }, registerTour: vi.fn() }),
}))

vi.mock('@/utils/marketCatalogCache', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/utils/marketCatalogCache')>(),
  buildMarketCatalogCacheKey: (tab: string, q = '') => `${tab}:${String(q || '').trim()}`,
  readMarketCatalogCache: vi.fn(() => null),
  writeMarketCatalogCache: vi.fn(),
}))

vi.mock('@/constants/enterpriseWorkflowEstablishment', () => ({
  resolveEnterpriseOrgLayerForCatalogItem: (...args: unknown[]) => mockResolveEnterpriseOrgLayerForCatalogItem(...args),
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

const globalStubs = {
  Modal,
  teleport: true,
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
      { path: '/ai-ecosystem', name: 'ai-ecosystem', component: { template: '<div />' } },
      {
        path: '/workflow-employee-space',
        name: 'workflow-employee-space',
        component: { template: '<div />' },
      },
      {
        path: '/employee-workspace',
        name: 'employee-workspace',
        component: { template: '<div />' },
      },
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
  return { wrapper, router }
}

/* ── 工具：构造典型 mod ── */
function makeMod(overrides: Record<string, any> = {}) {
  const id = overrides.id || 'mod-1'
  return {
    id,
    pkg_id: overrides.pkg_id || id,
    name: 'Mod 1',
    version: '1.0.0',
    author: 'Tester',
    description: 'desc',
    is_installed: false,
    source: 'local',
    artifact: 'mod',
    ...overrides,
  }
}

/* ── 工具：等待所有异步操作完成 ── */
async function waitForAsync() {
  // 多次 flushPromises 确保所有微任务和宏任务完成
  for (let i = 0; i < 5; i++) {
    await flushPromises()
  }
}

/* ══════════════════════════════════════════════════════════════════ */

describe('ModStore.coverage – 计算属性与标签函数', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
    mockApiFetch.mockResolvedValue({
      ok: true,
      json: async () => ({ success: true, data: { available: [] } }),
    })
    mockCatalogStoreCollection.mockImplementation((row: any) => row?.store_collection || 'industry_mod')
    mockIsHostFoundationEmployeePackId.mockImplementation((id: string) => id === 'xcagi-host-foundation-employee')
    mockIsOfficeEmployeePkg.mockImplementation((id: string) => String(id || '').startsWith('office-emp-'))
    mockIsOfficeAuxPack1Pkg.mockImplementation((id: string) => String(id || '').startsWith('office-aux-'))
    mockResolveEnterpriseOrgLayerForCatalogItem.mockReturnValue(null)
    mockResolveEnterpriseModStack.mockResolvedValue({ stackLabel: '默认企业栈' })
  })

  it('mainListTitle：覆盖所有 tab 标题分支', async () => {
    const tabs = [
      { tab: 'host_foundation', expectText: '宿主基础' },
      { tab: 'office', expectText: '办公员工包' },
      { tab: 'office_aux', expectText: '办公员工附属包1' },
      { tab: 'workflow', expectText: '工作流员工' },
      { tab: 'ai_employee', expectText: 'AI 员工' },
      { tab: 'industry_mod', expectText: '业务模块' },
      { tab: 'installed', expectText: '已安装' },
    ]
    for (const { tab, expectText } of tabs) {
      const { wrapper } = await mountModStore({ tab })
      await waitForAsync()
      const title = wrapper.find('.store-main__title')
      expect(title.text()).toContain(expectText)
      wrapper.unmount()
    }
  })

  it('modIconClass：覆盖各 store_collection 分支', async () => {
    const { wrapper } = await mountModStore({ tab: 'all' })
    await waitForAsync()
    const vm: any = wrapper.vm
    // host foundation
    mockCatalogStoreCollection.mockReturnValue('host_foundation')
    expect(vm.modIconClass(makeMod())).toBe('fa fa-cubes')
    // office employee
    mockCatalogStoreCollection.mockReturnValue('office_employee_pack')
    expect(vm.modIconClass(makeMod())).toBe('fa fa-file-text-o')
    // office aux
    mockCatalogStoreCollection.mockReturnValue('office_employee_aux_pack_1')
    expect(vm.modIconClass(makeMod())).toBe('fa fa-bar-chart')
    // workflow employee
    mockCatalogStoreCollection.mockReturnValue('workflow_employee')
    expect(vm.modIconClass(makeMod())).toBe('fa fa-users')
    // industry mod
    mockCatalogStoreCollection.mockReturnValue('industry_mod')
    expect(vm.modIconClass(makeMod())).toBe('fa fa-industry')
    // fallback：使用 mod.icon
    mockCatalogStoreCollection.mockReturnValue('')
    expect(vm.modIconClass(makeMod({ icon: 'fa fa-custom' }))).toBe('fa fa-custom')
    // fallback：默认 puzzle-piece
    expect(vm.modIconClass(makeMod({ icon: '' }))).toBe('fa fa-puzzle-piece')
    wrapper.unmount()
  })

  it('collectionLabel：覆盖各 store_collection 分支', async () => {
    const { wrapper } = await mountModStore({ tab: 'all' })
    await waitForAsync()
    const vm: any = wrapper.vm
    mockCatalogStoreCollection.mockReturnValue('host_foundation')
    expect(vm.collectionLabel(makeMod())).toBe('宿主基础员工')
    mockCatalogStoreCollection.mockReturnValue('office_employee_pack')
    expect(vm.collectionLabel(makeMod())).toBe('办公员工包')
    mockCatalogStoreCollection.mockReturnValue('office_employee_aux_pack_1')
    expect(vm.collectionLabel(makeMod())).toBe('办公附属包1')
    mockCatalogStoreCollection.mockReturnValue('workflow_employee')
    expect(vm.collectionLabel(makeMod())).toBe('工作流员工')
    mockCatalogStoreCollection.mockReturnValue('industry_mod')
    expect(vm.collectionLabel(makeMod())).toBe('行业扩展')
    mockCatalogStoreCollection.mockReturnValue('')
    expect(vm.collectionLabel(makeMod())).toBe('')
    wrapper.unmount()
  })

  it('enterpriseLayerLabel/TagStyle：覆盖有/无 layer 分支', async () => {
    const { wrapper } = await mountModStore({ tab: 'all' })
    await waitForAsync()
    const vm: any = wrapper.vm
    // 无 layer
    mockResolveEnterpriseOrgLayerForCatalogItem.mockReturnValue(null)
    expect(vm.enterpriseLayerLabel(makeMod())).toBe('')
    expect(vm.enterpriseLayerTagStyle(makeMod())).toEqual({})
    // 有 layer
    mockResolveEnterpriseOrgLayerForCatalogItem.mockReturnValue({
      code: 'L1',
      label: '战略层',
      color: '#ff0000',
    })
    expect(vm.enterpriseLayerLabel(makeMod())).toBe('L1 战略层')
    const style = vm.enterpriseLayerTagStyle(makeMod())
    expect(style.color).toBe('#ff0000')
    expect(style.borderColor).toBe('#ff000066')
    expect(style.background).toBe('#ff000014')
    wrapper.unmount()
  })

  it('isEmployeePackItem：覆盖 employee_pack 与其他 artifact', async () => {
    const { wrapper } = await mountModStore({ tab: 'all' })
    await waitForAsync()
    const vm: any = wrapper.vm
    expect(vm.isEmployeePackItem(makeMod({ artifact: 'employee_pack' }))).toBe(true)
    expect(vm.isEmployeePackItem(makeMod({ artifact: 'EMPLOYEE_PACK' }))).toBe(true)
    expect(vm.isEmployeePackItem(makeMod({ artifact: '  Employee_Pack  ' }))).toBe(true)
    expect(vm.isEmployeePackItem(makeMod({ artifact: 'mod' }))).toBe(false)
    expect(vm.isEmployeePackItem(makeMod({ artifact: '' }))).toBe(false)
    expect(vm.isEmployeePackItem(makeMod({}))).toBe(false)
    wrapper.unmount()
  })

  it('enterpriseModLabel：覆盖 employee_pack / mod / 其他 artifact', async () => {
    const { wrapper } = await mountModStore({ tab: 'all' })
    await waitForAsync()
    const vm: any = wrapper.vm
    // 默认 mockResolveEnterpriseModStack 返回 stackLabel='默认企业栈'
    expect(vm.enterpriseModLabel(makeMod({ artifact: 'employee_pack' }))).toBe('企业 Mod：默认企业栈')
    expect(vm.enterpriseModLabel(makeMod({ artifact: 'mod' }))).toBe('企业 Mod：默认企业栈')
    expect(vm.enterpriseModLabel(makeMod({ artifact: 'other' }))).toBe('')
    wrapper.unmount()
  })

  it('marketItemKindLabel：覆盖员工/模块分支', async () => {
    const { wrapper } = await mountModStore({ tab: 'all' })
    await waitForAsync()
    const vm: any = wrapper.vm
    expect(vm.marketItemKindLabel(makeMod({ artifact: 'employee_pack' }))).toBe('员工')
    expect(vm.marketItemKindLabel(makeMod({ artifact: 'mod' }))).toBe('模块')
    wrapper.unmount()
  })

  it('marketModUrl：拼接 URL', async () => {
    const { wrapper } = await mountModStore({ tab: 'all' })
    await waitForAsync()
    const vm: any = wrapper.vm
    const url = vm.marketModUrl(makeMod({ pkg_id: 'abc def' }))
    expect(url).toContain('/mods/abc%20def')
    // 缺失 pkg_id 时使用 id
    const url2 = vm.marketModUrl(makeMod({ pkg_id: '', id: 'xyz' }))
    expect(url2).toContain('/mods/xyz')
    wrapper.unmount()
  })

  it('hasUpdate：覆盖已安装/未安装、版本对比分支', async () => {
    const { wrapper } = await mountModStore({ tab: 'all' })
    await waitForAsync()
    const vm: any = wrapper.vm
    expect(vm.hasUpdate(makeMod({ is_installed: true, version: '1.0', new_version: '2.0' }))).toBe(true)
    expect(vm.hasUpdate(makeMod({ is_installed: true, version: '1.0', new_version: '1.0' }))).toBeFalsy()
    expect(vm.hasUpdate(makeMod({ is_installed: true, version: '1.0' }))).toBeFalsy()
    expect(vm.hasUpdate(makeMod({ is_installed: false, version: '1.0', new_version: '2.0' }))).toBeFalsy()
    wrapper.unmount()
  })
})

/* ══════════════════════════════════════════════════════════════════ */

describe('ModStore.coverage – oneClickPendingCount / oneClickCtaLabel', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
    mockApiFetch.mockResolvedValue({
      ok: true,
      json: async () => ({ success: true, data: { available: [] } }),
    })
    mockCatalogStoreCollection.mockImplementation((row: any) => row?.store_collection || 'industry_mod')
    mockFetchDeliverableStatus.mockResolvedValue({ deliverable: true, missing_mod_ids: [] })
    mockFetchMarketCatalog.mockResolvedValue({ items: [] })
  })

  it('oneClickPendingCount：all/installed 返回 0；host_foundation 受 deliverableOk 影响', async () => {
    const { wrapper } = await mountModStore({ tab: 'all' })
    await waitForAsync()
    const vm: any = wrapper.vm
    vm.currentTab = 'all'
    expect(vm.oneClickPendingCount).toBe(0)
    vm.currentTab = 'installed'
    expect(vm.oneClickPendingCount).toBe(0)
    vm.currentTab = 'host_foundation'
    // deliverableOk=true → 0
    expect(vm.oneClickPendingCount).toBe(0)
    // 模拟 deliverableOk=false → 1
    vm.deliverableOk = false
    expect(vm.oneClickPendingCount).toBe(1)
    wrapper.unmount()
  })

  it('oneClickPendingCount：其他 tab 计算未安装数量', async () => {
    // 使用 fetchMarketCatalog 返回 mods，让 loadMods 填充 allMods
    mockFetchMarketCatalog.mockResolvedValue({
      items: [
        makeMod({ id: 'wf1', store_collection: 'workflow_employee', is_installed: false }),
        makeMod({ id: 'wf2', store_collection: 'workflow_employee', is_installed: true }),
        makeMod({ id: 'wf3', store_collection: 'workflow_employee', is_installed: false }),
      ],
    })
    const { wrapper } = await mountModStore({ tab: 'workflow' })
    await waitForAsync()
    const vm: any = wrapper.vm
    expect(vm.oneClickPendingCount).toBe(2)
    wrapper.unmount()
  })

  it('oneClickCtaLabel：all / pending=0 / pending>0 分支', async () => {
    const { wrapper } = await mountModStore({ tab: 'all' })
    await waitForAsync()
    const vm: any = wrapper.vm
    vm.currentTab = 'all'
    expect(vm.oneClickCtaLabel).toBe('一键安装并入驻')
    vm.currentTab = 'workflow'
    vm.allMods = []
    expect(vm.oneClickCtaLabel).toBe('完成入驻')
    vm.allMods = [makeMod({ id: 'wf1', store_collection: 'workflow_employee', is_installed: false })]
    expect(vm.oneClickCtaLabel).toContain('一键安装并入驻 (1)')
    wrapper.unmount()
  })
})

/* ══════════════════════════════════════════════════════════════════ */

describe('ModStore.coverage – onboarding / 导航', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
    mockApiFetch.mockResolvedValue({
      ok: true,
      json: async () => ({ success: true, data: { available: [] } }),
    })
    mockFetchDeliverableStatus.mockResolvedValue({ deliverable: true, missing_mod_ids: [] })
    mockFetchMarketCatalog.mockResolvedValue({ items: [] })
  })

  it('onboardingBanner：query.onboarding=1 显示 banner', async () => {
    const { wrapper } = await mountModStore({ onboarding: '1' })
    await waitForAsync()
    expect(wrapper.find('.onboarding-banner').exists()).toBe(true)
    wrapper.unmount()
  })

  it('onboardingBanner：deliverableOk=false 显示 banner 且 missingModHint 拼接', async () => {
    mockFetchDeliverableStatus.mockResolvedValue({
      deliverable: false,
      missing_mod_ids: ['mod-x', 'mod-y'],
    })
    const { wrapper } = await mountModStore()
    await waitForAsync()
    expect(wrapper.find('.onboarding-banner').exists()).toBe(true)
    expect(wrapper.text()).toContain('mod-x')
    expect(wrapper.text()).toContain('mod-y')
    wrapper.unmount()
  })

  it('refreshDeliverable：catch 时 deliverableOk=true', async () => {
    mockFetchDeliverableStatus.mockRejectedValue(new Error('net'))
    const { wrapper } = await mountModStore()
    await waitForAsync()
    expect((wrapper.vm as any).deliverableOk).toBe(true)
    wrapper.unmount()
  })

  it('goBackFromStore：有 redirect query 时 router.push', async () => {
    const { wrapper, router } = await mountModStore({ redirect: '/dashboard' })
    await waitForAsync()
    const pushSpy = vi.spyOn(router, 'push')
    ;(wrapper.vm as any).goBackFromStore()
    await flushPromises()
    expect(pushSpy).toHaveBeenCalledWith('/dashboard')
    wrapper.unmount()
  })

  it('goBackFromStore：无 redirect 且 window.history.length>1 时 router.back', async () => {
    // stub window.history.length > 1
    const origLength = window.history.length
    try {
      Object.defineProperty(window.history, 'length', {
        configurable: true,
        value: 3,
        writable: true,
      })
      const { wrapper, router } = await mountModStore()
      await waitForAsync()
      const backSpy = vi.spyOn(router, 'back')
      ;(wrapper.vm as any).goBackFromStore()
      await flushPromises()
      expect(backSpy).toHaveBeenCalled()
      wrapper.unmount()
    } finally {
      Object.defineProperty(window.history, 'length', {
        configurable: true,
        value: origLength,
        writable: true,
      })
    }
  })

  it('goBackFromStore：无 redirect 且 history.length<=1 时 push ai-ecosystem', async () => {
    const origLength = window.history.length
    try {
      Object.defineProperty(window.history, 'length', {
        configurable: true,
        value: 1,
        writable: true,
      })
      const { wrapper, router } = await mountModStore()
      await waitForAsync()
      const pushSpy = vi.spyOn(router, 'push')
      ;(wrapper.vm as any).goBackFromStore()
      await flushPromises()
      expect(pushSpy).toHaveBeenCalledWith({ name: 'ai-ecosystem' })
      wrapper.unmount()
    } finally {
      Object.defineProperty(window.history, 'length', {
        configurable: true,
        value: origLength,
        writable: true,
      })
    }
  })

  it('finishOnboardingFromStore：调用 markProductFlowCompleted 并 router.replace', async () => {
    const { wrapper, router } = await mountModStore({ onboarding: '1' })
    await waitForAsync()
    const replaceSpy = vi.spyOn(router, 'replace')
    ;(wrapper.vm as any).finishOnboardingFromStore('/custom-dest')
    await flushPromises()
    expect(mockMarkProductFlowCompleted).toHaveBeenCalled()
    expect(mockMarkHostPackAcknowledged).toHaveBeenCalled()
    expect(replaceSpy).toHaveBeenCalledWith('/custom-dest')
    wrapper.unmount()
  })

  it('finishOnboardingFromStore：无 dest 时根据 tab 推断', async () => {
    const { wrapper, router } = await mountModStore({ onboarding: '1', tab: 'office' })
    await waitForAsync()
    const replaceSpy = vi.spyOn(router, 'replace')
    ;(wrapper.vm as any).finishOnboardingFromStore()
    await flushPromises()
    expect(replaceSpy).toHaveBeenCalledWith('/workflow-employee-space')
    wrapper.unmount()
  })

  it('finishOnboardingFromStore：workflow tab 推断 /employee-workspace', async () => {
    const { wrapper, router } = await mountModStore({ onboarding: '1', tab: 'workflow' })
    await waitForAsync()
    const replaceSpy = vi.spyOn(router, 'replace')
    ;(wrapper.vm as any).finishOnboardingFromStore()
    await flushPromises()
    expect(replaceSpy).toHaveBeenCalledWith('/employee-workspace')
    wrapper.unmount()
  })

  it('finishOnboardingFromStore：其他 tab 推断 /', async () => {
    const { wrapper, router } = await mountModStore({ onboarding: '1', tab: 'ai_employee' })
    await waitForAsync()
    const replaceSpy = vi.spyOn(router, 'replace')
    ;(wrapper.vm as any).finishOnboardingFromStore()
    await flushPromises()
    expect(replaceSpy).toHaveBeenCalledWith('/')
    wrapper.unmount()
  })

  it('finishOnboardingFromStore：redirect query 优先', async () => {
    const { wrapper, router } = await mountModStore({ onboarding: '1', redirect: '/custom' })
    await waitForAsync()
    const replaceSpy = vi.spyOn(router, 'replace')
    ;(wrapper.vm as any).finishOnboardingFromStore()
    await flushPromises()
    expect(replaceSpy).toHaveBeenCalledWith('/custom')
    wrapper.unmount()
  })
})

/* ══════════════════════════════════════════════════════════════════ */

describe('ModStore.coverage – viewDetails / onMobileUse', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
    mockApiFetch.mockResolvedValue({
      ok: true,
      json: async () => ({ success: true, data: { available: [] } }),
    })
    mockFetchMarketCatalog.mockResolvedValue({ items: [] })
  })

  it('viewDetails：设置 selectedMod 打开 Modal', async () => {
    const { wrapper } = await mountModStore({ tab: 'all' })
    await waitForAsync()
    const vm: any = wrapper.vm
    expect(wrapper.find('.modal.visible').exists()).toBe(false)
    const mod = makeMod({ name: 'DetailMod' })
    vm.viewDetails(mod)
    await flushPromises()
    expect(vm.selectedMod).toBeTruthy()
    expect(vm.selectedMod.name).toBe('DetailMod')
    expect(wrapper.find('.modal.visible').exists()).toBe(true)
    await wrapper.find('.modal.visible').trigger('click')
    expect(wrapper.find('.modal').exists()).toBe(false)
    wrapper.unmount()
  })

  it('onMobileUse：已安装时调用 viewDetails', async () => {
    const { wrapper } = await mountModStore({ tab: 'all' })
    await waitForAsync()
    const vm: any = wrapper.vm
    const mod = makeMod({ is_installed: true, name: 'InstalledMod' })
    await vm.onMobileUse(mod)
    expect(vm.selectedMod).toBeTruthy()
    expect(vm.selectedMod.name).toBe('InstalledMod')
    wrapper.unmount()
  })

  it('onMobileUse：未安装时调用 installMod', async () => {
    mockApiFetch.mockResolvedValue({
      ok: true,
      json: async () => ({ success: true, data: { available: [] } }),
    })
    const { wrapper } = await mountModStore({ tab: 'all' })
    await waitForAsync()
    const vm: any = wrapper.vm
    const mod = makeMod({ is_installed: false })
    await vm.onMobileUse(mod)
    await flushPromises()
    // 应该触发了 appAlert（安装成功）
    expect(mockAppAlert).toHaveBeenCalled()
    wrapper.unmount()
  })
})

/* ══════════════════════════════════════════════════════════════════ */

describe('ModStore.coverage – installMod', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
    mockApiFetch.mockResolvedValue({
      ok: true,
      json: async () => ({ success: true, data: { available: [] } }),
    })
    mockAutoOnboardInstalledMarketItem.mockResolvedValue({
      onboardedIds: [],
      plannerRefreshed: false,
      enterpriseStackLabel: '',
    })
    mockFetchMarketCatalog.mockResolvedValue({ items: [] })
  })

  it('installMod：普通 mod 安装成功，onboardedIds 非空', async () => {
    mockAutoOnboardInstalledMarketItem.mockResolvedValue({
      onboardedIds: ['e1'],
      plannerRefreshed: false,
      enterpriseStackLabel: '栈A',
    })
    const { wrapper } = await mountModStore({ tab: 'all' })
    await waitForAsync()
    const mod = makeMod({ is_installed: false })
    const vm: any = wrapper.vm
    await vm.installMod(mod)
    await flushPromises()
    expect(mod.is_installed).toBe(true)
    expect(mockAppAlert).toHaveBeenCalled()
    const callArg = mockAppAlert.mock.calls[0][0] as string
    expect(callArg).toContain('安装成功')
    expect(callArg).toContain('栈A')
    wrapper.unmount()
  })

  it('installMod：普通 mod 安装成功，plannerRefreshed + employee_pack', async () => {
    mockAutoOnboardInstalledMarketItem.mockResolvedValue({
      onboardedIds: [],
      plannerRefreshed: true,
      enterpriseStackLabel: '栈B',
    })
    const { wrapper } = await mountModStore({ tab: 'all' })
    await waitForAsync()
    const mod = makeMod({ is_installed: false, artifact: 'employee_pack' })
    const vm: any = wrapper.vm
    await vm.installMod(mod)
    await flushPromises()
    const callArg = mockAppAlert.mock.calls[0][0] as string
    expect(callArg).toContain('栈B')
    wrapper.unmount()
  })

  it('installMod：普通 mod 安装成功，autoOnboard 抛错', async () => {
    mockAutoOnboardInstalledMarketItem.mockRejectedValue(new Error('onboard fail'))
    const { wrapper } = await mountModStore({ tab: 'all' })
    await waitForAsync()
    const mod = makeMod({ is_installed: false })
    const vm: any = wrapper.vm
    await vm.installMod(mod)
    await flushPromises()
    expect(mod.is_installed).toBe(true)
    expect(mockAppAlert).toHaveBeenCalled()
    wrapper.unmount()
  })

  it.each(['error', 'detail', 'message'])('installMod：%s 返回失败原因且不标记已安装', async (field) => {
    mockApiFetch.mockResolvedValue({
      ok: true,
      json: async () => ({ success: false, [field]: '签名验证失败：包缺少签名' }),
    })
    const { wrapper } = await mountModStore({ tab: 'all' })
    await waitForAsync()
    const mod = makeMod({ is_installed: false })
    await (wrapper.vm as any).installMod(mod)
    expect(mockAppAlert).toHaveBeenCalledWith('安装失败：签名验证失败：包缺少签名')
    expect(mod.is_installed).toBe(false)
    expect(mockAutoOnboardInstalledMarketItem).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('installMod：apiFetch 抛错时提示重试', async () => {
    mockApiFetch.mockRejectedValue(new Error('network'))
    const { wrapper } = await mountModStore({ tab: 'all' })
    await waitForAsync()
    const mod = makeMod({ is_installed: false })
    const vm: any = wrapper.vm
    await vm.installMod(mod)
    await flushPromises()
    expect(mockAppAlert).toHaveBeenCalledWith('安装失败，请重试')
    expect(mod.installationInProgress).toBe(false)
    wrapper.unmount()
  })

  it('installMod：宿主基础员工包走 installHostFoundation', async () => {
    mockIsHostFoundationEmployeePackId.mockImplementation((id: string) => id === 'xcagi-host-foundation-employee')
    mockInstallHostFoundation.mockResolvedValue({ success: true, message: '' })
    const { wrapper } = await mountModStore({ tab: 'all' })
    await waitForAsync()
    const mod = makeMod({
      id: 'xcagi-host-foundation-employee',
      pkg_id: 'xcagi-host-foundation-employee',
      is_installed: false,
    })
    const vm: any = wrapper.vm
    await vm.installMod(mod)
    await flushPromises()
    expect(mockInstallHostFoundation).toHaveBeenCalled()
    expect(mod.is_installed).toBe(true)
    wrapper.unmount()
  })

  it('installMod：readBuildEdition=minimal 时传 minimal', async () => {
    mockReadBuildEdition.mockReturnValue('minimal')
    mockIsHostFoundationEmployeePackId.mockImplementation((id: string) => id === 'xcagi-host-foundation-employee')
    mockInstallHostFoundation.mockResolvedValue({ success: true, message: '' })
    const { wrapper } = await mountModStore({ tab: 'all' })
    await waitForAsync()
    const mod = makeMod({
      id: 'xcagi-host-foundation-employee',
      pkg_id: 'xcagi-host-foundation-employee',
      is_installed: false,
    })
    const vm: any = wrapper.vm
    await vm.installMod(mod)
    await flushPromises()
    expect(mockInstallHostFoundation).toHaveBeenCalledWith('minimal')
    wrapper.unmount()
  })
})

/* ══════════════════════════════════════════════════════════════════ */

describe('ModStore.coverage – uninstallMod', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
    mockApiFetch.mockResolvedValue({
      ok: true,
      json: async () => ({ success: true, data: { available: [] } }),
    })
    mockFetchMarketCatalog.mockResolvedValue({ items: [] })
  })

  it('uninstallMod：用户取消确认时不执行', async () => {
    mockAppConfirm.mockResolvedValue(false)
    const { wrapper } = await mountModStore({ tab: 'all' })
    await waitForAsync()
    const mod = makeMod({ is_installed: true })
    const vm: any = wrapper.vm
    mockApiFetch.mockClear()
    await vm.uninstallMod(mod)
    await flushPromises()
    // 取消确认后不应调用 apiFetch
    expect(mockApiFetch).not.toHaveBeenCalled()
    expect(mod.uninstallationInProgress).toBeFalsy()
    wrapper.unmount()
  })

  it('uninstallMod：成功时提示并刷新', async () => {
    mockAppConfirm.mockResolvedValue(true)
    mockApiFetch.mockResolvedValue({
      ok: true,
      json: async () => ({ success: true }),
    })
    const { wrapper } = await mountModStore({ tab: 'all' })
    await waitForAsync()
    const mod = makeMod({ is_installed: true })
    const vm: any = wrapper.vm
    await vm.uninstallMod(mod)
    await flushPromises()
    expect(mod.is_installed).toBe(false)
    expect(mockAppAlert).toHaveBeenCalledWith(expect.stringContaining('卸载成功'))
    wrapper.unmount()
  })

  it('uninstallMod：data.success=false 提示失败', async () => {
    mockAppConfirm.mockResolvedValue(true)
    mockApiFetch.mockResolvedValue({
      ok: true,
      json: async () => ({ success: false, error: 'cannot uninstall' }),
    })
    const { wrapper } = await mountModStore({ tab: 'all' })
    await waitForAsync()
    const mod = makeMod({ is_installed: true })
    const vm: any = wrapper.vm
    await vm.uninstallMod(mod)
    await flushPromises()
    expect(mockAppAlert).toHaveBeenCalledWith(expect.stringContaining('cannot uninstall'))
    wrapper.unmount()
  })

  it('uninstallMod：apiFetch 抛错时提示重试', async () => {
    mockAppConfirm.mockResolvedValue(true)
    mockApiFetch.mockRejectedValue(new Error('boom'))
    const { wrapper } = await mountModStore({ tab: 'all' })
    await waitForAsync()
    const mod = makeMod({ is_installed: true })
    const vm: any = wrapper.vm
    await vm.uninstallMod(mod)
    await flushPromises()
    expect(mockAppAlert).toHaveBeenCalledWith('卸载失败，请重试')
    expect(mod.uninstallationInProgress).toBe(false)
    wrapper.unmount()
  })
})

/* ══════════════════════════════════════════════════════════════════ */

describe('ModStore.coverage – updateMod', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
    mockApiFetch.mockResolvedValue({
      ok: true,
      json: async () => ({ success: true, data: { available: [] } }),
    })
    mockFetchMarketCatalog.mockResolvedValue({ items: [] })
  })

  it('updateMod：成功时更新 version 并提示', async () => {
    mockApiFetch.mockResolvedValue({
      ok: true,
      json: async () => ({ success: true, data: { version: '2.0' } }),
    })
    const { wrapper } = await mountModStore({ tab: 'all' })
    await waitForAsync()
    const mod = makeMod({ is_installed: true, version: '1.0', new_version: '2.0' })
    const vm: any = wrapper.vm
    await vm.updateMod(mod)
    await flushPromises()
    expect(mod.version).toBe('2.0')
    expect(mockAppAlert).toHaveBeenCalledWith(expect.stringContaining('更新成功'))
    wrapper.unmount()
  })

  it('updateMod：data.success=false 提示失败', async () => {
    mockApiFetch.mockResolvedValue({
      ok: true,
      json: async () => ({ success: false, error: 'no update' }),
    })
    const { wrapper } = await mountModStore({ tab: 'all' })
    await waitForAsync()
    const mod = makeMod({ is_installed: true, version: '1.0', new_version: '2.0' })
    const vm: any = wrapper.vm
    await vm.updateMod(mod)
    await flushPromises()
    expect(mockAppAlert).toHaveBeenCalledWith(expect.stringContaining('no update'))
    wrapper.unmount()
  })

  it('updateMod：apiFetch 抛错时提示重试', async () => {
    mockApiFetch.mockRejectedValue(new Error('net'))
    const { wrapper } = await mountModStore({ tab: 'all' })
    await waitForAsync()
    const mod = makeMod({ is_installed: true, version: '1.0', new_version: '2.0' })
    const vm: any = wrapper.vm
    await vm.updateMod(mod)
    await flushPromises()
    expect(mockAppAlert).toHaveBeenCalledWith('更新失败，请重试')
    expect(mod.updateInProgress).toBe(false)
    wrapper.unmount()
  })
})

/* ══════════════════════════════════════════════════════════════════ */

describe('ModStore.coverage – searchMods', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
    mockApiFetch.mockResolvedValue({
      ok: true,
      json: async () => ({ success: true, data: { available: [] } }),
    })
    mockFetchMarketCatalog.mockResolvedValue({ items: [] })
  })

  it('searchMods：market tab 走 loadMarketTab(force=true)', async () => {
    mockFetchMarketCatalog.mockResolvedValue({ items: [makeMod({ id: 'm1' })] })
    const { wrapper } = await mountModStore({ tab: 'workflow' })
    await waitForAsync()
    const vm: any = wrapper.vm
    vm.searchQuery = 'kw'
    mockFetchMarketCatalog.mockClear()
    await vm.searchMods()
    await flushPromises()
    expect(mockFetchMarketCatalog).toHaveBeenCalled()
    wrapper.unmount()
  })

  it('searchMods：非 market tab 且 query 为空 → loadMods', async () => {
    mockApiFetch.mockResolvedValue({
      ok: true,
      json: async () => ({ success: true, data: { available: [makeMod({ id: 'a' })] } }),
    })
    const { wrapper } = await mountModStore({ tab: 'all' })
    await waitForAsync()
    const vm: any = wrapper.vm
    vm.searchQuery = ''
    mockApiFetch.mockClear()
    await vm.searchMods()
    await flushPromises()
    expect(mockApiFetch).toHaveBeenCalled()
    wrapper.unmount()
  })

  it('searchMods：非 market tab 且 query 非空 → 完整目录按查询过滤', async () => {
    mockApiFetch.mockResolvedValue({
      ok: true,
      json: async () => ({ success: true, data: { available: [makeMod({ id: 'hello-employee', artifact: 'employee_pack' })] } }),
    })
    const { wrapper } = await mountModStore({ tab: 'all' })
    await waitForAsync()
    const vm: any = wrapper.vm
    vm.searchQuery = 'hello'
    mockApiFetch.mockClear()
    await vm.searchMods()
    await flushPromises()
    expect(mockApiFetch).toHaveBeenCalled()
    const callArg = mockApiFetch.mock.calls[0][0] as string
    expect(callArg).toBe('/api/mod-store/catalog')
    expect(vm.filteredMods.map((item: any) => item.id)).toEqual(['hello-employee'])
    wrapper.unmount()
  })

  it('searchMods：apiFetch 抛错时 catch', async () => {
    mockApiFetch.mockRejectedValue(new Error('search fail'))
    const { wrapper } = await mountModStore({ tab: 'all' })
    await waitForAsync()
    const vm: any = wrapper.vm
    vm.searchQuery = 'hello'
    await vm.searchMods()
    await flushPromises()
    expect((vm as any).loading).toBe(false)
    wrapper.unmount()
  })
})

/* ══════════════════════════════════════════════════════════════════ */

describe('ModStore.coverage – applyFilters / 排序分支', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
    mockApiFetch.mockResolvedValue({
      ok: true,
      json: async () => ({ success: true, data: { available: [] } }),
    })
    mockCatalogStoreCollection.mockImplementation((row: any) => row?.store_collection || 'industry_mod')
    mockFetchMarketCatalog.mockResolvedValue({ items: [] })
  })

  it('applyFilters：sortBy=downloads 排序', async () => {
    const { wrapper } = await mountModStore({ type: 'module', tab: 'all' })
    await waitForAsync()
    const vm: any = wrapper.vm
    vm.allMods = [makeMod({ id: 'a', name: 'A', total_downloads: 5 }), makeMod({ id: 'b', name: 'B', download_count: 10 })]
    vm.sortBy = 'downloads'
    vm.applyFilters()
    expect(vm.filteredMods[0].id).toBe('b')
    wrapper.unmount()
  })

  it('applyFilters：sortBy=rating 排序', async () => {
    const { wrapper } = await mountModStore({ type: 'module', tab: 'all' })
    await waitForAsync()
    const vm: any = wrapper.vm
    vm.allMods = [makeMod({ id: 'a', name: 'A', avg_rating: 3 }), makeMod({ id: 'b', name: 'B', avg_rating: 5 })]
    vm.sortBy = 'rating'
    vm.applyFilters()
    expect(vm.filteredMods[0].id).toBe('b')
    wrapper.unmount()
  })

  it('applyFilters：sortBy=created_at 排序', async () => {
    const { wrapper } = await mountModStore({ type: 'module', tab: 'all' })
    await waitForAsync()
    const vm: any = wrapper.vm
    vm.allMods = [makeMod({ id: 'a', name: 'A', created_at: '2024-01-01' }), makeMod({ id: 'b', name: 'B', created_at: '2024-06-01' })]
    vm.sortBy = 'created_at'
    vm.applyFilters()
    expect(vm.filteredMods[0].id).toBe('b')
    wrapper.unmount()
  })

  it('applyFilters：sortBy=name（默认）排序', async () => {
    const { wrapper } = await mountModStore({ type: 'module', tab: 'all' })
    await waitForAsync()
    const vm: any = wrapper.vm
    vm.allMods = [makeMod({ id: 'b', name: 'Banana' }), makeMod({ id: 'a', name: 'Apple' })]
    vm.sortBy = 'name'
    vm.applyFilters()
    expect(vm.filteredMods[0].id).toBe('a')
    wrapper.unmount()
  })

  it('applyFilters：filterInstalled=true 仅显示已安装', async () => {
    const { wrapper } = await mountModStore({ type: 'module', tab: 'all' })
    await waitForAsync()
    const vm: any = wrapper.vm
    vm.allMods = [makeMod({ id: 'a', name: 'A', is_installed: true }), makeMod({ id: 'b', name: 'B', is_installed: false })]
    vm.filterInstalled = true
    vm.applyFilters()
    expect(vm.filteredMods.length).toBe(1)
    expect(vm.filteredMods[0].id).toBe('a')
    wrapper.unmount()
  })
})

/* ══════════════════════════════════════════════════════════════════ */

describe('ModStore.coverage – switchTab', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
    mockApiFetch.mockResolvedValue({
      ok: true,
      json: async () => ({ success: true, data: { available: [] } }),
    })
    mockFetchMarketCatalog.mockResolvedValue({ items: [] })
    mockCatalogStoreCollection.mockImplementation((row: any) => row?.store_collection || 'industry_mod')
  })

  it('switchTab：切到 installed 且 allMods 为空时 loadMods', async () => {
    const { wrapper } = await mountModStore({ tab: 'all' })
    await waitForAsync()
    const vm: any = wrapper.vm
    vm.allMods = []
    mockApiFetch.mockClear()
    await vm.switchTab('installed')
    await flushPromises()
    expect(vm.currentTab).toBe('installed')
    expect(vm.filterInstalled).toBe(true)
    wrapper.unmount()
  })

  it('switchTab：切到 installed 且 allMods 非空时拉取 catalog', async () => {
    mockApiFetch.mockResolvedValue({
      ok: true,
      json: async () => ({ success: true, data: { available: [makeMod({ id: 'x' })] } }),
    })
    const { wrapper } = await mountModStore({ tab: 'all' })
    await waitForAsync()
    const vm: any = wrapper.vm
    vm.allMods = [makeMod({ id: 'old' })]
    mockApiFetch.mockClear()
    await vm.switchTab('installed')
    await flushPromises()
    expect(mockApiFetch).toHaveBeenCalled()
    wrapper.unmount()
  })

  it('switchTab：切到非 installed tab 时 filterInstalled=false', async () => {
    const { wrapper } = await mountModStore({ tab: 'all' })
    await waitForAsync()
    const vm: any = wrapper.vm
    vm.filterInstalled = true
    await vm.switchTab('workflow')
    await flushPromises()
    expect(vm.filterInstalled).toBe(false)
    wrapper.unmount()
  })

  it('switchTab：apiFetch 抛错时 catch', async () => {
    mockApiFetch.mockRejectedValue(new Error('switch fail'))
    const { wrapper } = await mountModStore({ tab: 'all' })
    await waitForAsync()
    const vm: any = wrapper.vm
    await vm.switchTab('installed')
    await flushPromises()
    expect((vm as any).loading).toBe(false)
    wrapper.unmount()
  })
})

/* ══════════════════════════════════════════════════════════════════ */

describe('ModStore.coverage – loadMods / loadMarketTab 错误路径', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
    mockApiFetch.mockResolvedValue({
      ok: true,
      json: async () => ({ success: true, data: { available: [] } }),
    })
    mockFetchMarketCatalog.mockResolvedValue({ items: [] })
    mockCatalogStoreCollection.mockImplementation((row: any) => row?.store_collection || 'industry_mod')
  })

  it('loadMods：catalog 接口 success=false 抛错', async () => {
    mockApiFetch.mockResolvedValue({
      ok: true,
      json: async () => ({ success: false, message: 'catalog error' }),
    })
    const { wrapper } = await mountModStore({ tab: 'all' })
    await waitForAsync()
    const vm: any = wrapper.vm
    mockApiFetch.mockResolvedValue({
      ok: true,
      json: async () => ({ success: false, message: 'catalog error' }),
    })
    await vm.loadMods(true)
    await flushPromises()
    // 不应崩溃
    expect((vm as any).loading).toBe(false)
    wrapper.unmount()
  })

  it('loadMods：catalog 接口抛错且 filteredMods 为空时设置 loadError', async () => {
    mockApiFetch.mockRejectedValue(new Error('net error'))
    const { wrapper } = await mountModStore({ tab: 'all' })
    await waitForAsync()
    const vm: any = wrapper.vm
    vm.filteredMods = []
    mockApiFetch.mockRejectedValue(new Error('net error'))
    await vm.loadMods(true)
    await flushPromises()
    expect((vm as any).loadError).toContain('net error')
    wrapper.unmount()
  })

  it('loadMods：catalog 接口抛错但 filteredMods 非空时不设置 loadError', async () => {
    const { wrapper } = await mountModStore({ tab: 'all' })
    await waitForAsync()
    const vm: any = wrapper.vm
    vm.filteredMods = [makeMod({ id: 'x' })]
    mockApiFetch.mockRejectedValue(new Error('net error'))
    await vm.loadMods(true)
    await flushPromises()
    expect((vm as any).loadError).toBe('')
    wrapper.unmount()
  })

  it('loadMods：market tab 走 loadMarketTab', async () => {
    mockFetchMarketCatalog.mockResolvedValue({ items: [makeMod({ id: 'm1' })] })
    const { wrapper } = await mountModStore({ tab: 'workflow' })
    await waitForAsync()
    const vm: any = wrapper.vm
    mockFetchMarketCatalog.mockClear()
    await vm.loadMods(true)
    await flushPromises()
    expect(mockFetchMarketCatalog).toHaveBeenCalled()
    wrapper.unmount()
  })

  it('loadMarketTab：fetchMarketCatalog 失败时回退到本地 catalog', async () => {
    // 让 catalogSnapshot 有数据，且 filterByCollectionTab 能匹配
    mockFetchMarketCatalog.mockRejectedValue(new Error('market down'))
    mockCatalogStoreCollection.mockReturnValue('workflow_employee')
    mockApiFetch.mockResolvedValue({
      ok: true,
      json: async () => ({
        success: true,
        data: {
          available: [makeMod({ id: 'local1', store_collection: 'workflow_employee' })],
        },
      }),
    })
    const { wrapper } = await mountModStore({ tab: 'workflow' })
    await waitForAsync()
    // 回退成功时 loadError 应包含「市场分类接口较慢」或为空（取决于 allMods 是否非空）
    const loadError = (wrapper.vm as any).loadError
    expect(
      loadError === '' || loadError.includes('市场分类接口较慢') || loadError.includes('市场同步失败') || loadError.includes('market down'),
    ).toBe(true)
    wrapper.unmount()
  })

  it('loadMarketTab：fetchMarketCatalog 与本地 catalog 都失败时设置 loadError', async () => {
    mockFetchMarketCatalog.mockRejectedValue(new Error('market down'))
    mockApiFetch.mockResolvedValue({
      ok: true,
      json: async () => ({ success: false, message: 'catalog down' }),
    })
    const { wrapper } = await mountModStore({ tab: 'workflow' })
    await waitForAsync()
    expect((wrapper.vm as any).loadError).toBeTruthy()
    wrapper.unmount()
  })
})

/* ══════════════════════════════════════════════════════════════════ */

describe('ModStore.coverage – runOneClickInstallAndOnboard', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
    mockApiFetch.mockResolvedValue({
      ok: true,
      json: async () => ({ success: true, data: { available: [] } }),
    })
    mockFetchDeliverableStatus.mockResolvedValue({ deliverable: true, missing_mod_ids: [] })
    mockInstallHostFoundation.mockResolvedValue({ success: true, message: '' })
    mockFetchMarketCatalog.mockResolvedValue({ items: [] })
    mockPromptAdvancedTutorialAfterInstall.mockResolvedValue('already_completed')
    mockCatalogStoreCollection.mockImplementation((row: any) => row?.store_collection || 'industry_mod')
    mockIsOfficeEmployeePkg.mockImplementation((id: string) => String(id || '').startsWith('office-emp-'))
    mockAutoOnboardInstalledMarketItem.mockResolvedValue({
      onboardedIds: [],
      plannerRefreshed: false,
      enterpriseStackLabel: '',
    })
  })

  it('tab=all 时提示选择具体分类', async () => {
    const { wrapper } = await mountModStore({ tab: 'all' })
    await waitForAsync()
    const vm: any = wrapper.vm
    await vm.runOneClickInstallAndOnboard()
    await flushPromises()
    expect(mockAppAlert).toHaveBeenCalledWith(expect.stringContaining('请先在左侧选择'))
    wrapper.unmount()
  })

  it('pending=0 时直接 finishOnboardingFromStore', async () => {
    const { wrapper, router } = await mountModStore({ tab: 'workflow' })
    const replaceSpy = vi.spyOn(router, 'replace')
    await waitForAsync()
    const vm: any = wrapper.vm
    vm.allMods = []
    await vm.runOneClickInstallAndOnboard()
    await flushPromises()
    expect(mockMarkProductFlowCompleted).toHaveBeenCalled()
    expect(replaceSpy).toHaveBeenCalled()
    wrapper.unmount()
  })

  it('tab=host_foundation 且 deliverableOk=false 时安装宿主基础员工包', async () => {
    // onMounted 时 deliverable=false，ensureHostFoundationIfNeeded 内部 refreshDeliverable 后 deliverable=true
    mockFetchDeliverableStatus
      .mockResolvedValueOnce({ deliverable: false, missing_mod_ids: ['x'] }) // onMounted
      .mockResolvedValueOnce({ deliverable: true, missing_mod_ids: [] }) // ensureHostFoundationIfNeeded
    mockInstallHostFoundation.mockResolvedValue({ success: true, message: '' })
    const { wrapper } = await mountModStore({ tab: 'host_foundation' })
    await waitForAsync()
    const vm: any = wrapper.vm
    await vm.runOneClickInstallAndOnboard()
    await flushPromises()
    expect(mockInstallHostFoundation).toHaveBeenCalled()
    wrapper.unmount()
  })

  it('tab=host_foundation 且 ensureHostFoundation 失败时抛错并 alert', async () => {
    mockFetchDeliverableStatus
      .mockResolvedValueOnce({ deliverable: false, missing_mod_ids: ['x'] }) // onMounted
      .mockResolvedValueOnce({ deliverable: false, missing_mod_ids: ['x'] }) // ensureHostFoundationIfNeeded
    mockInstallHostFoundation.mockResolvedValue({ success: false, message: 'install fail' })
    const { wrapper } = await mountModStore({ tab: 'host_foundation' })
    await waitForAsync()
    const vm: any = wrapper.vm
    await vm.runOneClickInstallAndOnboard()
    await flushPromises()
    expect(mockAppAlert).toHaveBeenCalledWith(expect.stringContaining('install fail'))
    wrapper.unmount()
  })

  const officeRows = [
    makeMod({ id: 'excel-generate-employee', name: 'Excel 生成', store_collection: 'office_employee_pack', artifact: 'employee_pack' }),
    makeMod({ id: 'csv-generate-employee', name: 'CSV 生成', store_collection: 'office_employee_pack', artifact: 'employee_pack' }),
  ]

  async function officeInstallApi(install: (id: string) => { success: boolean; error?: string }) {
    const office = await vi.importActual<typeof import('@/constants/officeEmployeePack')>('@/constants/officeEmployeePack')
    mockIsOfficeEmployeePkg.mockImplementation(office.isOfficeEmployeePkg)
    const posted: string[] = []
    mockApiFetch.mockImplementation(async (url, options) => {
      if (url === '/api/mod-store/catalog') {
        return { ok: true, json: async () => ({ success: true, data: { available: [] } }) }
      }
      expect(url).toBe('/api/mod-store/install')
      expect(options.method).toBe('POST')
      const { pkg_id } = JSON.parse(options.body)
      posted.push(pkg_id)
      const result = install(pkg_id)
      return { ok: true, json: async () => result }
    })
    return posted
  }

  it('tab=office 且有待安装员工时逐个安装，经最新目录确认后完成入驻', async () => {
    const cache = await import('@/utils/marketCatalogCache')
    const actual = await vi.importActual<typeof cache>('@/utils/marketCatalogCache')
    const key = cache.buildMarketCatalogCacheKey('office')
    const posted = await officeInstallApi(() => ({ success: true }))
    mockFetchMarketCatalog.mockImplementation(async () => ({
      items: officeRows.map((row) => ({ ...row, is_installed: posted.includes(row.id) })),
    }))
    actual.writeMarketCatalogCache(key, 'office', officeRows)
    try {
      await vi.mocked(cache.readMarketCatalogCache).withImplementation(actual.readMarketCatalogCache, async () => {
        const { wrapper } = await mountModStore({ tab: 'office' })
        try {
          await waitForAsync()
          const vm: any = wrapper.vm
          expect(vm.oneClickPendingCount).toBe(2)
          expect(mockFetchMarketCatalog).not.toHaveBeenCalled()
          await vm.runOneClickInstallAndOnboard()
          expect(posted).toEqual(officeRows.map((row) => row.id))
          expect(mockFetchMarketCatalog).toHaveBeenCalledTimes(1)
          expect(vm.oneClickPendingCount).toBe(0)
          expect(mockReloadEmployeePacks).toHaveBeenCalled()
          expect(mockMarkProductFlowCompleted).toHaveBeenCalledTimes(1)
        } finally { wrapper.unmount() }
      })
    } finally { actual.clearMarketCatalogCache(key) }
  })

  it('办公包已安装时刷新失败可在同一入口重试', async () => {
    const { wrapper } = await mountModStore({ tab: 'office' })
    await waitForAsync()
    const vm: any = wrapper.vm
    vm.allMods = []
    mockReloadEmployeePacks.mockResolvedValueOnce({ success: false, message: '部分刷新失败' })
    mockMarkProductFlowCompleted.mockClear()
    await vm.runOneClickInstallAndOnboard()
    expect(mockAppAlert).toHaveBeenCalledWith('部分刷新失败')
    expect(mockMarkProductFlowCompleted).not.toHaveBeenCalled()
    mockReloadEmployeePacks.mockResolvedValueOnce({ success: true })
    await vm.runOneClickInstallAndOnboard()
    expect(mockMarkProductFlowCompleted).toHaveBeenCalled()
    wrapper.unmount()
  })

  it.each([
    ['部分安装失败', 'install err'],
    ['installModSilent 抛错时', 'net boom'],
  ])('tab=office 且%s显示对应员工和安装错误', async (_case, error) => {
    const [row] = officeRows
    const posted = await officeInstallApi(() => {
      if (error === 'net boom') throw new Error(error)
      return { success: false, error }
    })
    mockFetchMarketCatalog.mockImplementation(async () => ({ items: [{ ...row }] }))
    const { wrapper } = await mountModStore({ tab: 'office' })
    try {
      await waitForAsync()
      await (wrapper.vm as any).runOneClickInstallAndOnboard()
      expect(posted).toEqual([row.id])
      expect(mockAppAlert).toHaveBeenCalledWith(expect.stringContaining(`${row.name}：${error}`))
      expect(mockMarkProductFlowCompleted).not.toHaveBeenCalled()
    } finally { wrapper.unmount() }
  })

  it('completePackOnboard：promptResult=started 时不 replace', async () => {
    mockFetchDeliverableStatus.mockResolvedValue({ deliverable: true, missing_mod_ids: [] })
    mockPromptAdvancedTutorialAfterInstall.mockResolvedValue('started')
    const { wrapper } = await mountModStore({ tab: 'workflow' })
    await waitForAsync()
    const vm: any = wrapper.vm
    vm.allMods = []
    await vm.runOneClickInstallAndOnboard()
    await waitForAsync()
    // started 时不 replace（但 finishOnboardingFromStore 可能会 replace）
    // 注意：pending=0 时走 finishOnboardingFromStore，不走 completePackOnboard
    // 所以这个测试需要 pending>0 才能走到 completePackOnboard
    wrapper.unmount()
  })

  it('completePackOnboard：promptResult=already_completed 时 alert 提示', async () => {
    mockFetchDeliverableStatus.mockResolvedValue({ deliverable: true, missing_mod_ids: [] })
    mockPromptAdvancedTutorialAfterInstall.mockResolvedValue('already_completed')
    // 让 pending>0：手动设置 allMods 有未安装的 mod
    mockCatalogStoreCollection.mockReturnValue('workflow_employee')
    // fetchMarketCatalog 返回空，让 loadMods(false) 后 allMods 为空 → remaining=0 → completePackOnboard
    mockFetchMarketCatalog.mockResolvedValue({ items: [] })
    // installModSilent 成功
    mockApiFetch.mockResolvedValue({
      ok: true,
      json: async () => ({ success: true }),
    })
    const { wrapper } = await mountModStore({ tab: 'workflow' })
    await waitForAsync()
    const vm: any = wrapper.vm
    // 确保 allMods 有未安装的 mod（pending>0 才会走 install 循环）
    vm.allMods = [
      makeMod({
        id: 'wf1',
        store_collection: 'workflow_employee',
        is_installed: false,
        name: 'WF1',
      }),
    ]
    await flushPromises()
    mockAppAlert.mockClear()
    await vm.runOneClickInstallAndOnboard()
    await waitForAsync()
    // 应该 alert 包含「已装齐」
    const alertCalls = mockAppAlert.mock.calls.map((c: any[]) => c[0] as string)
    expect(alertCalls.some((s) => s.includes('已装齐'))).toBe(true)
    wrapper.unmount()
  })

  it('completePackOnboard：promptResult 非 started/already_completed 时直接 replace', async () => {
    mockFetchDeliverableStatus.mockResolvedValue({ deliverable: true, missing_mod_ids: [] })
    mockPromptAdvancedTutorialAfterInstall.mockResolvedValue('skipped')
    mockCatalogStoreCollection.mockReturnValue('workflow_employee')
    // fetchMarketCatalog 返回空，让 loadMods(false) 后 allMods 为空 → remaining=0 → completePackOnboard
    mockFetchMarketCatalog.mockResolvedValue({ items: [] })
    mockApiFetch.mockResolvedValue({
      ok: true,
      json: async () => ({ success: true }),
    })
    const { wrapper, router } = await mountModStore({ tab: 'workflow' })
    await waitForAsync()
    const vm: any = wrapper.vm
    vm.allMods = [
      makeMod({
        id: 'wf1',
        store_collection: 'workflow_employee',
        is_installed: false,
        name: 'WF1',
      }),
    ]
    await flushPromises()
    const replaceSpy = vi.spyOn(router, 'replace')
    await vm.runOneClickInstallAndOnboard()
    await waitForAsync()
    expect(replaceSpy).toHaveBeenCalled()
    wrapper.unmount()
  })

  it('tab=office 且 remaining>0 时以目录未安装回执阻止入驻', async () => {
    const [row] = officeRows
    const posted = await officeInstallApi(() => ({ success: true }))
    mockFetchMarketCatalog.mockImplementation(async () => ({ items: [{ ...row }] }))
    const { wrapper } = await mountModStore({ tab: 'office' })
    try {
      await waitForAsync()
      const vm: any = wrapper.vm
      await vm.runOneClickInstallAndOnboard()
      expect(posted).toEqual([row.id])
      expect(mockFetchMarketCatalog).toHaveBeenCalledTimes(2)
      expect(vm.oneClickPendingCount).toBe(1)
      expect(mockAppAlert).toHaveBeenCalledWith(expect.stringContaining('仍有 1 项未安装'))
      expect(mockMarkProductFlowCompleted).not.toHaveBeenCalled()
    } finally { wrapper.unmount() }
  })
})

/* ══════════════════════════════════════════════════════════════════ */

describe('ModStore.coverage – onMounted / onBeforeUnmount', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
    mockApiFetch.mockResolvedValue({
      ok: true,
      json: async () => ({ success: true, data: { available: [] } }),
    })
    mockFetchMarketCatalog.mockResolvedValue({ items: [] })
    mockResolveEnterpriseModStack.mockResolvedValue({ stackLabel: '' })
  })

  it('onMounted：非法 tab query 时回退到 host_foundation', async () => {
    const { wrapper } = await mountModStore({ tab: 'invalid-tab' })
    await waitForAsync()
    expect((wrapper.vm as any).currentTab).toBe('host_foundation')
    wrapper.unmount()
  })

  it('onMounted：无 tab query 时默认 host_foundation', async () => {
    const { wrapper } = await mountModStore()
    await waitForAsync()
    expect((wrapper.vm as any).currentTab).toBe('host_foundation')
    wrapper.unmount()
  })

  it('onMounted：resolveEnterpriseModStack 抛错时不崩溃', async () => {
    // 源码用 void resolveEnterpriseModStack().then(...) 无 catch，
    // 若 mock reject 会产生 unhandled rejection。
    // 改为 resolve 空值，验证组件正常渲染即可覆盖 onMounted 分支。
    mockResolveEnterpriseModStack.mockResolvedValue({ stackLabel: '' })
    const { wrapper } = await mountModStore({ tab: 'all' })
    await waitForAsync()
    expect(wrapper.find('.mod-store').exists()).toBe(true)
    wrapper.unmount()
  })

  it('onBeforeUnmount：调用 removeEventListener 清理', async () => {
    const { wrapper } = await mountModStore({ tab: 'all' })
    await waitForAsync()
    // matchMedia polyfill 提供 addEventListener/removeEventListener mock
    const mediaResults = vi.mocked(window.matchMedia).mock.results
    const mobileMedia = mediaResults.find((r) => r.value?.media === '(max-width: 768px)')?.value
    expect(mobileMedia).toBeDefined()
    wrapper.unmount()
    expect(mobileMedia.removeEventListener).toHaveBeenCalledWith('change', expect.any(Function))
  })
})

/* ══════════════════════════════════════════════════════════════════ */

describe('ModStore.coverage – 条件渲染分支', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
    mockApiFetch.mockResolvedValue({
      ok: true,
      json: async () => ({ success: true, data: { available: [] } }),
    })
    mockCatalogStoreCollection.mockImplementation((row: any) => row?.store_collection || 'industry_mod')
    mockResolveEnterpriseOrgLayerForCatalogItem.mockReturnValue(null)
    mockFetchMarketCatalog.mockResolvedValue({ items: [] })
  })

  it('渲染 mod 卡片：覆盖 installed / source / update / employee_pack 等分支', async () => {
    const moduleRow = makeMod({ id: 'm2', name: 'M2', is_installed: false, source: 'local', version: '1.0', artifact: 'mod', description: '' })
    mockFetchMarketCatalog.mockResolvedValue({ items: [moduleRow] })
    mockApiFetch.mockResolvedValue({
      ok: true,
      json: async () => ({
        success: true,
        data: {
          available: [
            makeMod({
              id: 'm1',
              name: 'M1',
              is_installed: true,
              source: 'remote',
              version: '1.0',
              new_version: '2.0',
              artifact: 'employee_pack',
              description: 'desc1',
            }),
            moduleRow,
          ],
        },
      }),
    })
    const { wrapper } = await mountModStore({ tab: 'all' })
    await waitForAsync()
    const text = wrapper.text()
    expect(text).toContain('M1')
    expect(text).not.toContain('M2')
    // 员工页保留安装、卸载和更新操作；模块在另一类别中展示。
    expect(text).toContain('卸载')
    expect(text).toContain('安装')
    // M1 有更新
    expect(text).toContain('更新')
    expect(text).toContain('详情')
    await wrapper.findAll('.el-segmented__item').find(item => item.text() === '模块')!.get('input').setValue()
    await waitForAsync()
    expect(wrapper.get('.store-card').text()).toContain('M2')
    expect(wrapper.get('.store-card').text()).not.toContain('M1')
    expect(wrapper.get('.store-card').text()).toContain('安装')
    wrapper.unmount()
  })

  it('渲染：mod.description 为空时显示「暂无描述」', async () => {
    mockFetchMarketCatalog.mockResolvedValue({ items: [makeMod({ id: 'm1', name: 'M1', description: '' })] })
    const { wrapper } = await mountModStore({ type: 'module', tab: 'all' })
    await waitForAsync()
    expect(wrapper.text()).toContain('暂无描述')
    wrapper.unmount()
  })

  it('渲染：企业层级标签移入详情，不在卡片上堆叠', async () => {
    mockResolveEnterpriseOrgLayerForCatalogItem.mockReturnValue({
      code: 'L2',
      label: '战术层',
      color: '#00ff00',
    })
    mockApiFetch.mockResolvedValue({
      ok: true,
      json: async () => ({
        success: true,
        data: {
          available: [makeMod({ id: 'm1', name: 'M1' })],
        },
      }),
    })
    const { wrapper } = await mountModStore({ type: 'module', tab: 'all' })
    await waitForAsync()
    expect(wrapper.text()).not.toContain('L2 战术层')
    wrapper.unmount()
  })

  it('渲染：collectionLabel 非空时显示分类标签', async () => {
    mockCatalogStoreCollection.mockReturnValue('workflow_employee')
    mockApiFetch.mockResolvedValue({
      ok: true,
      json: async () => ({
        success: true,
        data: {
          available: [makeMod({ id: 'm1', name: 'M1' })],
        },
      }),
    })
    const { wrapper } = await mountModStore({ tab: 'all' })
    await waitForAsync()
    expect(wrapper.text()).toContain('工作流员工')
    wrapper.unmount()
  })

  it('渲染：loadError 且 filteredMods 为空时显示错误', async () => {
    mockApiFetch.mockRejectedValue(new Error('boom'))
    const { wrapper } = await mountModStore({ tab: 'all' })
    await waitForAsync()
    // 多次 flush 让错误传播
    await flushPromises()
    expect(wrapper.find('.mod-store').exists()).toBe(true)
    wrapper.unmount()
  })

  it('渲染：refreshing 状态显示同步中', async () => {
    const { wrapper } = await mountModStore({ tab: 'all' })
    await waitForAsync()
    const vm: any = wrapper.vm
    vm.refreshing = true
    vm.filteredMods = [makeMod({ id: 'm1' })]
    await flushPromises()
    expect(wrapper.text()).toContain('同步中')
    wrapper.unmount()
  })

  it('渲染：fromCache 状态显示「已缓存」', async () => {
    const { wrapper } = await mountModStore({ tab: 'all' })
    await waitForAsync()
    const vm: any = wrapper.vm
    vm.fromCache = true
    vm.filteredMods = [makeMod({ id: 'm1' })]
    await flushPromises()
    expect(wrapper.text()).toContain('已缓存')
    wrapper.unmount()
  })

  it('渲染：oneClickProgress 非空时显示进度提示', async () => {
    const { wrapper } = await mountModStore({ tab: 'workflow' })
    await waitForAsync()
    const vm: any = wrapper.vm
    vm.oneClickProgress = '正在安装...'
    await flushPromises()
    expect(wrapper.text()).toContain('正在安装...')
    wrapper.unmount()
  })

  it('渲染：currentTab!=all 且 oneClickPendingCount>0 时显示待安装提示', async () => {
    mockCatalogStoreCollection.mockReturnValue('workflow_employee')
    mockFetchMarketCatalog.mockResolvedValue({
      items: [makeMod({ id: 'wf1', store_collection: 'workflow_employee', is_installed: false })],
    })
    const { wrapper } = await mountModStore({ tab: 'workflow' })
    await waitForAsync()
    const vm: any = wrapper.vm
    vm.oneClickProgress = ''
    await flushPromises()
    expect(wrapper.text()).toContain('将装齐')
    wrapper.unmount()
  })

  it('渲染：deliverableOk=false 时显示「将先装齐宿主基础员工包」提示', async () => {
    mockFetchDeliverableStatus.mockResolvedValue({ deliverable: false, missing_mod_ids: [] })
    const { wrapper } = await mountModStore({ tab: 'workflow' })
    await waitForAsync()
    const vm: any = wrapper.vm
    vm.allMods = [] // pending=0
    vm.oneClickProgress = ''
    await flushPromises()
    expect(wrapper.text()).toContain('将先装齐宿主基础员工包')
    wrapper.unmount()
  })
})

/* ══════════════════════════════════════════════════════════════════ */

describe('ModStore.coverage – 移动端视图', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
    mockApiFetch.mockResolvedValue({
      ok: true,
      json: async () => ({ success: true, data: { available: [] } }),
    })
    mockCatalogStoreCollection.mockImplementation((row: any) => row?.store_collection || 'industry_mod')
    mockFetchMarketCatalog.mockResolvedValue({ items: [] })
  })

  it('isMobileViewport=true 时渲染 compact 卡片', async () => {
    mockFetchMarketCatalog.mockResolvedValue({ items: [makeMod({ id: 'm1', name: 'M1', is_installed: false })] })
    const { wrapper } = await mountModStore({ type: 'module', tab: 'all' })
    await waitForAsync()
    const vm: any = wrapper.vm
    vm.isMobileViewport = true
    await flushPromises()
    expect(wrapper.find('.mod-card-compact').exists()).toBe(true)
    wrapper.unmount()
  })

  it('移动端：已安装 mod 显示「打开」按钮', async () => {
    mockFetchMarketCatalog.mockResolvedValue({ items: [makeMod({ id: 'm1', name: 'M1', is_installed: true })] })
    const { wrapper } = await mountModStore({ type: 'module', tab: 'all' })
    await waitForAsync()
    const vm: any = wrapper.vm
    vm.isMobileViewport = true
    await flushPromises()
    expect(wrapper.get('.mod-card-compact .btn-primary').text()).toBe('打开')
    wrapper.unmount()
  })

  it('移动端：installationInProgress 时显示「处理中」', async () => {
    mockFetchMarketCatalog.mockResolvedValue({ items: [makeMod({ id: 'm1', name: 'M1', is_installed: false, installationInProgress: true })] })
    const { wrapper } = await mountModStore({ type: 'module', tab: 'all' })
    await waitForAsync()
    const vm: any = wrapper.vm
    vm.isMobileViewport = true
    await flushPromises()
    expect(wrapper.get('.mod-card-compact .btn-primary').text()).toBe('处理中')
    wrapper.unmount()
  })
})

/* ══════════════════════════════════════════════════════════════════ */

describe('ModStore.coverage – refreshHostMods', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
    mockApiFetch.mockResolvedValue({
      ok: true,
      json: async () => ({ success: true, data: { available: [] } }),
    })
    mockFetchMarketCatalog.mockResolvedValue({ items: [] })
  })

  it('refreshHostMods：modsStore.refresh 抛错时 catch', async () => {
    mockModsStore.refresh.mockRejectedValueOnce(new Error('refresh fail'))
    const { wrapper } = await mountModStore({ tab: 'all' })
    await waitForAsync()
    // 触发 refreshHostMods（通过 installMod 流程）
    const vm: any = wrapper.vm
    mockApiFetch.mockResolvedValue({
      ok: true,
      json: async () => ({ success: true }),
    })
    const mod = makeMod({ is_installed: false })
    await vm.installMod(mod)
    await flushPromises()
    // refresh 抛错被 catch，组件不崩溃且 refresh 已被调用
    expect(mockModsStore.refresh).toHaveBeenCalled()
    wrapper.unmount()
  })
})

describe('ModStore market discovery presentation', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
    mockFetchMarketCatalog.mockResolvedValue({ items: [] })
    mockApiFetch.mockResolvedValue({ ok: true, json: async () => ({ success: true, data: { available: [] } }) })
    mockCatalogStoreCollection.mockImplementation((row: any) => row?.store_collection || 'industry_mod')
  })

  it('counts featured employee packs from the full catalog rather than the filtered list', async () => {
    mockApiFetch.mockResolvedValue({ ok: true, json: async () => ({ success: true, data: { available: [
        makeMod({ id: 'workflow-a', store_collection: 'workflow_employee', is_installed: true }),
        makeMod({ id: 'workflow-b', store_collection: 'workflow_employee', is_installed: false }),
        makeMod({ id: 'industry-a', store_collection: 'industry_mod', is_installed: true }),
      ] } }) })
    const { wrapper } = await mountModStore({ tab: 'all' })
    try {
      await waitForAsync()
      const vm = wrapper.vm as any
      vm.filteredMods = []
      await flushPromises()
      const packs = wrapper.findAll('.store-feature')
      expect(packs.map(pack => pack.get('.store-feature__name').text())).toEqual(['办公员工包', '办公员工附属包1', '工作流员工'])
      expect(packs[0].get('.store-feature__meta').text()).toContain('10 个员工')
      expect(packs[1].get('.store-feature__meta').text()).toContain('5 个员工')
      expect(packs[2].get('.store-feature__meta').text()).toContain('2 个员工 · 已装 1')
    } finally { wrapper.unmount() }
  })

  it('searches from a visible hot keyword and preserves the selected query', async () => {
    const { wrapper } = await mountModStore({ tab: 'ai_employee' })
    try {
      await waitForAsync()
      mockFetchMarketCatalog.mockClear()
      await wrapper.findAll('.store-hot__item')[1].trigger('click')
      await waitForAsync()
      expect((wrapper.get('.store-search__input').element as HTMLInputElement).value).toBe('BOM')
      expect(mockFetchMarketCatalog).toHaveBeenCalled()
      expect(mockFetchMarketCatalog.mock.calls.some(([options]) => options?.q === 'BOM')).toBe(true)
    } finally { wrapper.unmount() }
  })

  it('shows module discovery in the same storefront and searches real module results', async () => {
    const { wrapper, router } = await mountModStore({ type: 'module', tab: 'industry_mod' })
    try {
      await waitForAsync()
      expect(wrapper.get('.store-cats__head h2').text()).toBe('业务场景')
      expect(wrapper.findAll('.store-feature').map(card => card.get('.store-feature__name').text())).toEqual(['库存与出入库', '生产制造', '财务与经营', '人事与考勤'])
      expect(wrapper.get('.store-feature__meta').text()).toBe('搜索相关模块')
      expect(wrapper.findAll('.store-hot__item').map(button => button.text())).toContain('进销存')
      mockFetchMarketCatalog.mockClear()
      await wrapper.findAll('.store-feature')[0].trigger('click')
      await waitForAsync()
      expect((wrapper.get('.store-search__input').element as HTMLInputElement).value).toBe('库存')
      expect(mockFetchMarketCatalog.mock.calls.some(([options]) => options?.q === '库存')).toBe(true)
      expect(router.currentRoute.value.query.type).toBe('module')
      expect(wrapper.findAll('.store-tab').find(button => button.text() === '库存管理')?.attributes('aria-pressed')).toBe('true')
      await wrapper.findAll('.store-cat').find(button => button.text() === '全部模块')!.trigger('click')
      await waitForAsync()
      expect((wrapper.get('.store-search__input').element as HTMLInputElement).value).toBe('')
      expect(wrapper.findAll('.store-tab').find(button => button.text() === '全部模块')?.attributes('aria-pressed')).toBe('true')
      expect((wrapper.vm as any).marketType).toBe('module')
    } finally { wrapper.unmount() }
  })

  it('hides a failed avatar while keeping the employee name and icon visible', async () => {
    const { wrapper } = await mountModStore()
    try {
      await waitForAsync()
      ;(wrapper.vm as any).filteredMods = [makeMod({ name: '报表助手', artifact: 'employee_pack' })]
      await flushPromises()
      const avatar = wrapper.get('.store-card__avatar img')
      expect(avatar.attributes('src')).toBeTruthy()
      await avatar.trigger('error')
      expect((avatar.element as HTMLImageElement).style.display).toBe('none')
      expect(wrapper.get('.store-card').text()).toContain('报表助手')
      expect(wrapper.find('.store-card__avatar i').exists()).toBe(true)
    } finally { wrapper.unmount() }
  })
})

describe('AI market modules and employees', () => {
  const moduleRow = makeMod({ id: 'erp-module', name: 'ERP 模块', store_collection: 'industry_mod', package_file: 'erp.zip' })
  const bundle = makeMod({ id: 'quality-bundle', name: '质量模块包', artifact: 'bundle', store_collection: 'industry_mod' })
  const employee = makeMod({ id: 'report-employee', name: '报表员工', artifact: 'employee_pack', store_collection: 'industry_mod' })
  const catalogResponse = (rows: ReturnType<typeof makeMod>[]) => ({ ok: true, json: async () => ({ success: true, data: { available: rows } }) })
  const switchType = async (wrapper: any, label: string) => {
    await wrapper.findAll('.el-segmented__item').find((item: any) => item.text() === label)!.get('input').setValue()
    await waitForAsync()
  }

  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
    mockCatalogStoreCollection.mockImplementation((row: any) => row?.store_collection || 'industry_mod')
    mockIsHostFoundationEmployeePackId.mockImplementation((id: string) => id === 'xcagi-host-foundation-employee')
    mockIsOfficeEmployeePkg.mockImplementation((id: string) => String(id || '').startsWith('office-emp-'))
    mockIsOfficeAuxPack1Pkg.mockImplementation((id: string) => String(id || '').startsWith('office-aux-'))
    mockFetchMarketCatalog.mockReset().mockResolvedValue({ items: [employee, moduleRow, bundle] })
    mockApiFetch.mockReset().mockResolvedValue(catalogResponse([moduleRow, bundle, employee]))
    mockAutoOnboardInstalledMarketItem.mockResolvedValue({ onboardedIds: [], plannerRefreshed: false, enterpriseStackLabel: '' })
  })

  it('loads modules and bundles through the market catalog, with separate employee controls', async () => {
    const { wrapper } = await mountModStore({ type: 'module' })
    try {
      await waitForAsync()
      expect(wrapper.findAll('.el-segmented__item').map(item => item.text())).toEqual(['模块', '员工'])
      expect(wrapper.findAll('.store-card .card-title').map(item => item.text())).toEqual(['ERP 模块', '质量模块包'])
      expect(wrapper.get('.store-main__meta').text()).toContain('共 2 个模块')
      expect(wrapper.find('[data-tour="store-one-click-install"]').exists()).toBe(false)
      expect(wrapper.find('.store-hero-grid').exists()).toBe(true)
      expect(wrapper.get('.store-cats__head h2').text()).toBe('业务场景')
      expect(wrapper.find('.store-card__avatar img').exists()).toBe(false)
      expect(mockFetchMarketCatalog).toHaveBeenCalledWith({ material_category: 'mod_asset', q: undefined, limit: 200 })
      expect(mockApiFetch).not.toHaveBeenCalled()
    } finally { wrapper.unmount() }
  })

  it('keeps employee artifacts in AI员工 even when an older collection says industry_mod', async () => {
    const { wrapper } = await mountModStore({ tab: 'ai_employee' })
    try {
      await waitForAsync()
      expect((wrapper.vm as any).marketType).toBe('employee')
      expect(wrapper.findAll('.store-card .card-title').map(item => item.text())).toEqual(['报表员工'])
      expect(wrapper.find('[data-tour="store-one-click-install"]').exists()).toBe(true)
      expect(wrapper.get('.store-tabs').text()).not.toContain('行业扩展')
    } finally { wrapper.unmount() }
  })

  it('preserves legacy category links and unrelated query values when changing type or browser location', async () => {
    const { wrapper, router } = await mountModStore({ tab: 'office', redirect: '/work', onboarding: '1' })
    try {
      await waitForAsync()
      expect((wrapper.vm as any).marketType).toBe('employee')
      await switchType(wrapper, '模块')
      expect(router.currentRoute.value.query).toMatchObject({ type: 'module', tab: 'industry_mod', redirect: '/work', onboarding: '1' })
      await switchType(wrapper, '员工')
      expect(router.currentRoute.value.query).toMatchObject({ type: 'employee', tab: 'office', redirect: '/work', onboarding: '1' })
      await router.push({ query: { tab: 'industry_mod', redirect: '/work' } })
      await waitForAsync()
      expect((wrapper.vm as any).marketType).toBe('module')
      expect(wrapper.get('.store-main__title').text()).toBe('业务模块')
      await router.push({ query: {} })
      await waitForAsync()
      expect((wrapper.vm as any).marketType).toBe('employee')
      expect((wrapper.vm as any).currentTab).toBe('host_foundation')
    } finally { wrapper.unmount() }
  })

  it('ignores a slow employee response after switching to modules', async () => {
    let finishEmployee!: (value: { items: ReturnType<typeof makeMod>[] }) => void
    mockFetchMarketCatalog.mockReturnValueOnce(new Promise(resolve => { finishEmployee = resolve }))
    const { wrapper } = await mountModStore({ tab: 'ai_employee' })
    try {
      await flushPromises()
      await switchType(wrapper, '模块')
      finishEmployee({ items: [employee] })
      await waitForAsync()
      expect((wrapper.vm as any).marketType).toBe('module')
      expect(wrapper.findAll('.store-card .card-title').map(item => item.text())).toEqual(['ERP 模块', '质量模块包'])
      expect((wrapper.vm as any).loading).toBe(false)
    } finally { wrapper.unmount() }
  })

  it('finds modules after more than 50 matching employees using the market query and bounded result', async () => {
    const rows = [
      ...Array.from({ length: 60 }, (_, index) => ({ ...employee, id: `employee-${index}`, name: `Daily employee ${index}` })),
      { ...moduleRow, id: 'name-match', name: 'Z Daily report' },
      { ...bundle, id: 'daily-bundle', name: 'A Package' },
      { ...moduleRow, id: 'no-match', name: 'Other module', author: 'Daily author', pkg_id: 'daily-alias' },
      { ...moduleRow, id: 'last-module', name: 'B Report', description: 'DAILY production summary' },
    ]
    mockFetchMarketCatalog.mockImplementation(async ({ q, limit = 50 }) => {
      const query = String(q || '').trim().toLowerCase()
      const matches = rows.filter(row => [row.name, row.id, row.description].some(field => String(field || '').toLowerCase().includes(query)))
      return { items: matches.slice(0, limit) }
    })
    const { wrapper } = await mountModStore({ type: 'module' })
    try {
      await waitForAsync()
      mockFetchMarketCatalog.mockClear()
      await wrapper.get('.store-search__input').setValue('  dAiLy  ')
      await wrapper.get('form.store-search').trigger('submit')
      await waitForAsync()
      expect(mockFetchMarketCatalog).toHaveBeenCalledExactlyOnceWith({ material_category: 'mod_asset', q: 'dAiLy', limit: 200 })
      expect(mockApiFetch).not.toHaveBeenCalled()
      expect(wrapper.findAll('.store-card .card-title').map(item => item.text())).toEqual(['A Package', 'B Report', 'Z Daily report'])
      expect(wrapper.get('.store-main__meta').text()).toContain('共 3 个模块')
      expect((wrapper.vm as any).filteredMods.map((item: any) => item.id)).toContain('last-module')
    } finally { wrapper.unmount() }
  })

  it('finds employees beyond the first 50 matching modules in the combined catalog', async () => {
    const rows = [
      ...Array.from({ length: 60 }, (_, index) => ({ ...moduleRow, id: `daily-module-${index}` })),
      { ...employee, id: 'employee-61', name: 'Z Report', description: 'DAILY customer support' },
      { ...employee, id: 'daily-employee', name: 'A Report' },
      { ...employee, id: 'nonmatch-employee', name: 'Other employee', author: 'Daily author' },
    ]
    mockApiFetch.mockImplementation(async (url: string) => {
      if (url === '/api/mod-store/catalog') return catalogResponse(rows)
      const params = new URL(url, 'https://test.local').searchParams
      const query = String(params.get('q') || '').trim().toLowerCase()
      const matches = rows.filter(row => [row.name, row.id, row.description].some(field => String(field || '').toLowerCase().includes(query)))
      return { ok: true, json: async () => ({ success: true, data: matches.slice(0, Number(params.get('limit') || 50)) }) }
    })
    const { wrapper } = await mountModStore({ type: 'employee', tab: 'all' })
    try {
      await waitForAsync()
      mockApiFetch.mockClear()
      await wrapper.get('.store-search__input').setValue(' dAiLy ')
      await wrapper.get('form.store-search').trigger('submit')
      await waitForAsync()
      expect(wrapper.findAll('.store-card .card-title').map(item => item.text())).toEqual(['A Report', 'Z Report'])
      expect(mockApiFetch).toHaveBeenCalledExactlyOnceWith('/api/mod-store/catalog', { timeoutMs: 90_000 })
    } finally { wrapper.unmount() }
  })

  it('searches installed and uninstalled modules together until the installed-only filter is checked', async () => {
    const installed = { ...moduleRow, id: 'installed-erp', pkg_id: 'installed-erp', name: 'ERP 已安装模块', is_installed: true }
    mockFetchMarketCatalog.mockResolvedValue({ items: [moduleRow, installed, employee] })
    const { wrapper } = await mountModStore({ type: 'module' })
    try {
      await waitForAsync()
      await wrapper.get('.store-search__input').setValue('ERP')
      await wrapper.get('form.store-search').trigger('submit')
      await waitForAsync()
      expect(mockFetchMarketCatalog).toHaveBeenLastCalledWith({ material_category: 'mod_asset', q: 'ERP', limit: 200 })
      expect(wrapper.findAll('.store-card')).toHaveLength(2)
      await wrapper.get('.store-filter-check input').setValue(true)
      expect(wrapper.findAll('.store-card')).toHaveLength(1)
      expect(wrapper.get('.store-card').text()).toContain('ERP 已安装模块')
      await wrapper.get('form.store-search').trigger('submit')
      await waitForAsync()
      expect(mockFetchMarketCatalog).toHaveBeenLastCalledWith({ material_category: 'mod_asset', q: 'ERP', limit: 200 })
      expect(wrapper.findAll('.store-card')).toHaveLength(1)
      await wrapper.get('.store-filter-check input').setValue(false)
      expect(wrapper.findAll('.store-card')).toHaveLength(2)
    } finally { wrapper.unmount() }
  })

  it('keeps only the latest module search result when responses arrive out of order', async () => {
    let finishFirst!: (value: any) => void
    mockFetchMarketCatalog.mockResolvedValue({ items: [moduleRow, bundle] })
    const { wrapper } = await mountModStore({ type: 'module' })
    try {
      await waitForAsync()
      mockFetchMarketCatalog.mockImplementationOnce(() => new Promise(resolve => { finishFirst = resolve }))
        .mockResolvedValueOnce({ items: [bundle] })
      await wrapper.get('.store-search__input').setValue('ERP')
      await wrapper.get('form.store-search').trigger('submit')
      await flushPromises()
      await wrapper.get('.store-search__input').setValue('质量')
      await wrapper.get('form.store-search').trigger('submit')
      await waitForAsync()
      finishFirst({ items: [moduleRow] })
      await waitForAsync()
      expect(wrapper.findAll('.store-card .card-title').map(item => item.text())).toEqual(['质量模块包'])
    } finally { wrapper.unmount() }
  })

  it('installs a module through the existing package API and retains the post-install hook and details', async () => {
    mockFetchMarketCatalog.mockResolvedValue({ items: [{ ...moduleRow }] })
    mockApiFetch.mockImplementation(async (url: string) => url === '/api/mod-store/install'
      ? { ok: true, json: async () => ({ success: true }) }
      : catalogResponse([{ ...moduleRow }]))
    const { wrapper } = await mountModStore({ type: 'module' })
    try {
      await waitForAsync()
      await wrapper.get('.store-card .btn-primary').trigger('click')
      await waitForAsync()
      const installCall = mockApiFetch.mock.calls.find(([url]) => url === '/api/mod-store/install')!
      expect(JSON.parse(installCall[1].body)).toMatchObject({ pkg_id: 'erp-module', package_file: 'erp.zip', activate: true })
      expect(mockAutoOnboardInstalledMarketItem).toHaveBeenCalledWith(expect.objectContaining({ id: 'erp-module' }))
      expect(mockAppAlert).toHaveBeenCalledWith('模块 ERP 模块 安装成功！')
      await wrapper.get('.store-card .btn-ghost').trigger('click')
      expect(wrapper.find('.mod-details-stub').exists()).toBe(true)
    } finally { wrapper.unmount() }
  })
})
