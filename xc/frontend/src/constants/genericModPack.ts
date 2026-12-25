import navigationCatalog from '../../../config/core_navigation.json'
/** 通用宿主发行包：安装后建议自动进入平台壳模式 */
/** 客户 Mod 双轨策略优先 GET /api/system/host-profile → client_mod_policies */

import { clientModPolicies } from '@/stores/hostConfig'
import { getWorkflowEmployeeModIds } from '@/constants/workflowEmployeeMods'
import { isHostBridgeModId, isEmployeePackListingModId, resolveMarketCollection, type MarketCatalogRow } from './marketCatalogClassification'
export {
  isHostBridgeModId, isEmployeePackListingModId, isAuxEmployeePackModId, isHostFoundationEmployeePackId,
  HOST_FOUNDATION_EMPLOYEE_PACK_ID, AUX_EMPLOYEE_PACK_MOD_IDS, STORE_COLLECTION_HOST_FOUNDATION,
  STORE_COLLECTION_WORKFLOW_EMPLOYEE, STORE_COLLECTION_OFFICE_EMPLOYEE, STORE_COLLECTION_OFFICE_AUX,
  STORE_COLLECTION_INDUSTRY_MOD,
} from './marketCatalogClassification'

/** 空壳发行（里程碑 Q）：对话 + NeuroBus + 办公 pack，无 ERP/审批等行业 Mod */
export const MINIMAL_HOST_MOD_IDS = ['xcagi-planner-bridge', 'xcagi-neuro-bus-bridge', 'xcagi-office-employee-pack-bridge'] as const

/** 完整通用行业包（里程碑 I） */
export const GENERIC_HOST_MOD_IDS = [
  'xcagi-planner-bridge',
  'xcagi-erp-domain-bridge',
  'xcagi-workflow-visualization-bridge',
  'xcagi-approval-bridge',
  'xcagi-lan-license-bridge',
  'xcagi-model-payment-bridge',
  'xcagi-neuro-bus-bridge',
  'xcagi-office-employee-pack-bridge',
  'xcagi-customer-service-bridge',
] as const

/** 客户专属 Mod；存在时且未装通用 ERP 门面则保留完整 ERP 侧栏 */
export const CLIENT_PRIMARY_ERP_MOD_ID = 'attendance-industry'

export type HostEdition = 'minimal' | 'generic' | 'full'

export function readBuildEdition(): HostEdition {
  const raw = String(import.meta.env.VITE_XCAGI_EDITION || '')
    .trim()
    .toLowerCase()
  if (raw === 'minimal') return 'minimal'
  if (raw === 'generic') return 'generic'
  return 'full'
}

function installedSet(installedModIds: string[]): Set<string> {
  return new Set(installedModIds.map((x) => String(x || '').trim()).filter(Boolean))
}

export function hasInstalledClientPrimaryErpMod(installedModIds: Iterable<string>): boolean {
  const ids = installedSet(Array.from(installedModIds))
  const pol = clientModPolicies.value
  const primary = String(pol?.client_primary_erp_mod_id || CLIENT_PRIMARY_ERP_MOD_ID).trim()
  return Boolean(primary && ids.has(primary))
}

/** 已装任一行业扩展包（非宿主 bridge） */
export function hasInstalledSelectableExtensionMod(installedModIds: Iterable<string>): boolean {
  return Array.from(installedModIds).some((id) => isSelectableExtensionModId(String(id || '').trim()))
}

/**
 * 客户 ERP / 考勤侧栏：隐藏与宿主重复的 bridge Mod 入口。
 * 除「已装主 ERP」外，当前选中行业扩展包或「扩展 + 无通用 ERP 门面」亦视为该场景。
 */
export function isClientErpSidebarContext(installedModIds: Iterable<string>, activeModId?: string | null): boolean {
  const ids = installedSet(Array.from(installedModIds))
  if (hasInstalledClientPrimaryErpMod(ids)) return true
  if (shouldRespectClientFullErp(ids)) return true
  const active = String(activeModId || '').trim()
  const pol = clientModPolicies.value
  const primary = String(pol?.client_primary_erp_mod_id || CLIENT_PRIMARY_ERP_MOD_ID).trim()
  if (primary && active === primary) return true
  if (isSelectableExtensionModId(active)) return true
  if (hasInstalledSelectableExtensionMod(ids) && !ids.has('xcagi-erp-domain-bridge')) return true
  return false
}

/** Planner bridge 侧栏项与宿主「智能对话 / 智能生态」重复，客户 ERP 场景不展示 */
export const REDUNDANT_PLANNER_BRIDGE_MENU_IDS = new Set(['mod-planner-chat', 'mod-planner-ai-ecosystem'])

/**
 * 已装客户主 ERP（太阳鸟等）时，宿主 bridge 的 Mod 侧栏入口与 core/trailing 重复，一律不展示。
 */
export const CLIENT_ERP_SUPPRESSED_MOD_MENU_IDS = new Set([
  ...REDUNDANT_PLANNER_BRIDGE_MENU_IDS,
  'mod-workflow-visualization',
  'mod-approval-hub',
  'mod-enterprise-customer-service',
  'mod-internal-customer-service',
  'mod-erp-products',
  'mod-erp-purchase',
  'mod-erp-customers',
  'mod-erp-orders',
  'mod-erp-shipment-records',
  'mod-erp-materials',
  'mod-erp-traditional-mode',
  'mod-erp-business-docking',
  'mod-erp-data-sources',
  'mod-erp-print',
  'mod-erp-printer-list',
  'mod-erp-template-preview',
  'mod-office-tools',
  'mod-office-other-tools',
  'mod-kitten-finance',
  'mod-lan-gate',
])

/** 完整宿主 ERP 侧栏（非平台壳）下与 core/bridge 重复的 Mod 入口，始终不展示 */
export const FULL_HOST_SIDEBAR_SUPPRESSED_MOD_MENU_IDS = new Set([
  ...REDUNDANT_PLANNER_BRIDGE_MENU_IDS,
  'mod-workflow-visualization',
  'mod-kitten-finance',
  'mod-lan-gate',
  /** 员工包上架项：仅商店安装，不进主侧栏（与 bridge mod-lan-gate 一致） */
  'mod-lan-gate-ai-employee-entry',
  'lan-gate-ai-employee-entry',
  /** 小X直播仅在管理端提供，不进默认企业端侧栏 */
  'mod-x-live-studio',
  'x-live-studio',
])

function isSandboxSidebarMode(): boolean {
  if (typeof window === 'undefined') return false
  try {
    return new URLSearchParams(window.location.search).has('sandbox')
  } catch {
    return false
  }
}

function isPlatformShellSidebarMode(): boolean {
  return false
}

/** 企业完整侧栏：流程可视化等由宿主页承担，不重复挂 Mod 入口 */
export function shouldSuppressRedundantModMenuInFullHostSidebar(menuId: string): boolean {
  if (isPlatformShellSidebarMode() || isSandboxSidebarMode()) return false
  const id = normalizeModSidebarNavKey(String(menuId || '').trim())
  return FULL_HOST_SIDEBAR_SUPPRESSED_MOD_MENU_IDS.has(id)
}

export function shouldSuppressClientErpModMenuId(menuId: string, installedModIds: Iterable<string>, activeModId?: string | null): boolean {
  if (shouldSuppressRedundantModMenuInFullHostSidebar(menuId)) return true
  if (!isClientErpSidebarContext(installedModIds, activeModId)) return false
  const id = normalizeModSidebarNavKey(String(menuId || '').trim())
  return CLIENT_ERP_SUPPRESSED_MOD_MENU_IDS.has(id)
}

/**
 * bridge 的 menu_overrides 会隐藏宿主槽位（如 chat），以便改由 Mod 路由展示。
 * 当对应 Mod 侧栏项已被抑制时，应保留宿主入口，避免「智能对话」等完全消失。
 */
export function keepHostNavKeyVisibleWhenModSidebarFacetSuppressed(
  hostNavKey: string,
  installedModIds: Iterable<string>,
  activeModId?: string | null,
): boolean {
  const key = String(hostNavKey || '').trim()
  if (!key) return false
  for (const [modMenuId, mappedKey] of Object.entries(MOD_MENU_ID_TO_HOST_NAV_KEY)) {
    if (mappedKey !== key) continue
    if (
      shouldSuppressClientErpModMenuId(modMenuId, installedModIds, activeModId) ||
      shouldSuppressRedundantModMenuInFullHostSidebar(modMenuId)
    ) {
      return true
    }
  }
  return false
}

/** Mod 菜单 id → 宿主 core/trailing 槽位（已占用则不再插入重复项） */
export const MOD_MENU_ID_TO_HOST_NAV_KEY: Readonly<Record<string, string>> = navigationCatalog.mod_aliases

/** 归一化侧栏 key（兼容历史错误的 mod-mod- 双前缀） */
export function normalizeModSidebarNavKey(key: string): string {
  const k = String(key || '').trim()
  return k.replace(/^mod-mod-/, 'mod-')
}

/**
 * 通用叠加能力 Mod：与任意行业扩展包共存，不随当前 active 行业被挤掉。
 * 考勤是「可与任意客户所属行业组合使用」的通用能力（见 mod 描述），
 * 企业用户无论选中涂料/饰品还是其它行业，侧栏都应常驻考勤工作区入口。
 */
export const UNIVERSAL_OVERLAY_MOD_IDS = [CLIENT_PRIMARY_ERP_MOD_ID] as const

export function isUniversalOverlayModId(modId: string): boolean {
  return (UNIVERSAL_OVERLAY_MOD_IDS as readonly string[]).includes(String(modId || '').trim())
}

/** 账号定制 Mod（侧栏菜单应在企业端展示）。太阳鸟已归并到 attendance-industry。 */
export const ACCOUNT_CUSTOM_MOD_IDS = ['sz-qsm-pro'] as const

export function hasInstalledAccountCustomMod(installedModIds: Iterable<string>): boolean {
  const ids = installedSet(Array.from(installedModIds))
  return ACCOUNT_CUSTOM_MOD_IDS.some((mid) => ids.has(mid))
}

/** 账号定制 Mod 侧栏入口（企业端须保留，与行业包占位菜单区分） */
export const ACCOUNT_CUSTOM_SIDEBAR_MENU_KEYS = new Set(['qsm-pro-home', 'mod-qsm-pro-home', 'sz-qsm-pro-home', 'mod-sz-qsm-pro-home'])

/** 考勤 Mod 侧栏入口（manifest.menu.id 与 mod- 前缀 key 两种形态） */
export const ATTENDANCE_MOD_SIDEBAR_MENU_KEYS = new Set([
  'attendance-industry-workspace',
  'mod-attendance-industry-workspace',
  'attendance-industry-personnel',
  'mod-attendance-industry-personnel',
  'attendance-industry-departments',
  'mod-attendance-industry-departments',
  'attendance-industry-schedules',
  'mod-attendance-industry-schedules',
  'attendance-industry-records',
  'mod-attendance-industry-records',
  'attendance-industry-home',
  'mod-attendance-industry-home',
  'attendance-industry-settings',
  'mod-attendance-industry-settings',
])

const RETIRED_SUNBIRD_SIDEBAR_MENU_KEYS = new Set([
  'taiyangniao-pro-home',
  'mod-taiyangniao-pro-home',
  'taiyangniao-pro-settings',
  'mod-taiyangniao-pro-settings',
])

/** 企业端展示统一考勤入口；仅管理端隐藏业务行业菜单。 */
export function shouldHideAttendanceModSidebarMenu(menuKey: string): boolean {
  const key = normalizeModSidebarNavKey(String(menuKey || '').trim())
  if (RETIRED_SUNBIRD_SIDEBAR_MENU_KEYS.has(key)) return true
  if (String(import.meta.env.VITE_XCMAX_SUNBIRD_CONSOLE || '').trim() === '1') return false
  if (ACCOUNT_CUSTOM_SIDEBAR_MENU_KEYS.has(key)) return false
  if (!ATTENDANCE_MOD_SIDEBAR_MENU_KEYS.has(key)) return false
  const sku = String(import.meta.env.VITE_XCAGI_PRODUCT_SKU || '')
    .trim()
    .toLowerCase()
  if (sku === 'enterprise') return false
  if (String(import.meta.env.VITE_XCMAX_ADMIN_CONSOLE || '').trim() === '1') return true
  return false
}

/**
 * 员工包 / bridge 复用宿主路由的 menu.path（如 /wechat-contacts、/chat），非 /mod/{id}/ 前缀。
 */
export function isHostMountedModMenuPath(path: string, proEntryPath?: string | null): boolean {
  const p = String(path || '').trim()
  if (!p) return false
  const pro = String(proEntryPath || '').trim()
  if (pro && (p === pro || p.startsWith(`${pro}/`))) return true
  for (const hostKey of Object.values(MOD_MENU_ID_TO_HOST_NAV_KEY)) {
    if (p === `/${hostKey}` || p.startsWith(`/${hostKey}/`)) return true
  }
  return false
}

export function shouldRespectClientFullErp(ids: Set<string>): boolean {
  const pol = clientModPolicies.value
  const primary = String(pol?.client_primary_erp_mod_id || CLIENT_PRIMARY_ERP_MOD_ID).trim()
  const suppress = pol?.suppress_generic_shell_mod_ids || [CLIENT_PRIMARY_ERP_MOD_ID]
  if (!ids.has(primary)) return false
  if (suppress.some((mid) => ids.has(String(mid).trim()) && !ids.has('xcagi-erp-domain-bridge'))) {
    return ids.has(primary) && !ids.has('xcagi-erp-domain-bridge')
  }
  return ids.has(primary) && !ids.has('xcagi-erp-domain-bridge')
}

export function shouldAutoEnableMinimalPlatformShell(installedModIds: string[]): boolean {
  const ids = installedSet(installedModIds)
  if (shouldRespectClientFullErp(ids)) return false
  return MINIMAL_HOST_MOD_IDS.every((mid) => ids.has(mid))
}

export function shouldAutoEnablePlatformShell(installedModIds: string[]): boolean {
  const ids = installedSet(installedModIds)
  if (shouldRespectClientFullErp(ids)) return false
  return GENERIC_HOST_MOD_IDS.every((mid) => ids.has(mid))
}

export function shouldAutoEnableEditionPlatformShell(installedModIds: string[]): boolean {
  const edition = readBuildEdition()
  if (edition === 'minimal') return shouldAutoEnableMinimalPlatformShell(installedModIds)
  if (edition === 'generic') return shouldAutoEnablePlatformShell(installedModIds)
  return shouldAutoEnableMinimalPlatformShell(installedModIds) || shouldAutoEnablePlatformShell(installedModIds)
}

/** 工作流单员工 Mod：由商店按需安装，不在「行业扩展包」单选里展示。 */
export function isWorkflowEmployeeModId(modId: string): boolean {
  const id = String(modId || '').trim()
  if (/^xcagi-workflow-employee-/.test(id)) return true
  return (getWorkflowEmployeeModIds() as readonly string[]).includes(id)
}

export function isSelectableExtensionModId(modId: string): boolean {
  const id = String(modId || '').trim()
  if (!id) return false
  if (isHostBridgeModId(id)) return false
  if (isWorkflowEmployeeModId(id)) return false
  if (isEmployeePackListingModId(id)) return false
  return true
}

export function expectedHostBridgeModIds(): readonly string[] {
  const edition = readBuildEdition()
  if (edition === 'minimal') return MINIMAL_HOST_MOD_IDS
  return GENERIC_HOST_MOD_IDS
}

// 保留运行时工作流员工名单的覆盖；公开市场与桌面共享同一纯目录分类。
export function catalogStoreCollection(row: MarketCatalogRow): string {
  return resolveMarketCollection(row, isWorkflowEmployeeModId)
}
