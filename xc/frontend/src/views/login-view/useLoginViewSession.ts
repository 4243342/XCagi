import type { Router } from 'vue-router'
import { authApi } from '@/api/auth'
import { applyMarketTokensAfterFhdLogin, LS_MARKET_ACCESS_TOKEN, LS_MARKET_REFRESH_TOKEN, LS_MARKET_USER_JSON } from '@/api/marketAccount'
import { invalidateEnterpriseSessionCache, rememberEnterpriseSessionValid } from '@/utils/authSessionCache'
import { productReadAccountEpoch } from '@/utils/productReadAccountScope'
import { useAccountProfileStore } from '@/stores/accountProfile'
import { DESKTOP_ADMIN_FORBIDDEN_MESSAGE, isAdminConsoleSpa } from '@/utils/adminConsoleUrl'
import { isDesktopShell } from '@/utils/desktopShell'
import { ADMIN_OPERATOR_HOME_ROUTE } from '@/constants/adminOperatorNav'
import { clearHostPackSkippedSession } from '@/utils/hostPackOnboardingGate'
import type { LoginViewState } from './useLoginViewState'

import { apiFetch } from '@/utils/apiBase'
import { showAppToast } from '@/composables/useAppToast'

export async function installRedeemedPlan(raw: Record<string, unknown>, current: () => boolean) {
  const data = raw.data && typeof raw.data === 'object' ? raw.data as Record<string, unknown> : raw
  const order = data.enterprise_solution_work_order
  const digest = data.enterprise_solution_digest
  if (!current() || typeof order !== 'string' || !order || typeof digest !== 'string' || !/^[a-f0-9]{64}$/.test(digest)) return
  showAppToast('正在安装方案中的已授权模块', 'info')
  try {
    const response = await apiFetch('/api/workspace/enterprise-solutions/' + encodeURIComponent(order) + '/apply', {
      method: 'POST', cache: 'no-store', headers: { 'If-Match': '"' + digest + '"' }, signal: AbortSignal.timeout(90000),
    })
    if (!response.ok || !current()) throw new Error()
    const receipt = await response.json()
    if (receipt.work_order_no !== order || receipt.approval_digest !== digest || !receipt.items?.length || receipt.reported !== true) throw new Error()
    const { useModsStore } = await import('@/stores/mods')
    if (!current()) return
    const mods = useModsStore()
    await mods.refresh()
    if (!mods.isLoaded || mods.loadError) throw new Error()
    if (!current()) return
    const installed = receipt.items.filter((item: {status: string}) => item.status === 'verified').length
    const done = installed === receipt.items.length
    showAppToast('方案已核验 ' + installed + '/' + receipt.items.length + ' 项' + (done ? '' : '，剩余项请查看企业方案'), done ? 'success' : 'warning')
  } catch {
    if (current()) showAppToast('方案安装结果待核对，请在企业方案中复核本机配置', 'warning')
  }
}

let latestLoginAttempt = 0
export function useLoginViewSession(state: LoginViewState, options: { router: Router }) {
  const { username, errorMessage, isEnterpriseEdition, redirectPath } = state
  const { router } = options
  const accountProfileStore = useAccountProfileStore()

  async function completeLoginSuccess(raw: Record<string, unknown>) {
    clearHostPackSkippedSession()
    const attempt = ++latestLoginAttempt
    rememberEnterpriseSessionValid()
    const hydration = accountProfileStore.applyFromLoginPayload(raw)
    if (isEnterpriseEdition.value) {
      void import('@/stores/mods').then(async ({ readEntitledModIdsFromAuthPayload, useModsStore }) => {
        const loginUser = raw?.data && typeof raw.data === 'object' && !Array.isArray(raw.data) ? (raw.data as Record<string, unknown>) : raw
        const entitled = readEntitledModIdsFromAuthPayload(raw)
        await useModsStore().initialize(true, {
          entitledModIds: entitled,
          forceFromEntitlements: entitled.length > 0,
          accountUsername: String(loginUser?.username || username.value || '').trim(),
        })
      }).catch((modErr) => {
        console.warn('[Login] mods refresh after auth:', modErr)
      })
    }
    const epoch = productReadAccountEpoch.value
    const currentAttempt = () => attempt === latestLoginAttempt && epoch === productReadAccountEpoch.value
    try {
      await hydration
    } catch (error) {
      if (!currentAttempt()) return
      // Only discard this attempt's client bootstrap. A remote logout could
      // arrive after a retry and clear its new cookie. Router readiness gates
      // still require strict hydration if the authenticated cookie survives.
      invalidateEnterpriseSessionCache()
      accountProfileStore.clear(false)
      try {
        for (const key of [LS_MARKET_ACCESS_TOKEN, LS_MARKET_REFRESH_TOKEN, LS_MARKET_USER_JSON]) localStorage.removeItem(key)
      } catch { /* private mode */ }
      console.error('[Login] workspace hydration failed:', error instanceof Error ? error.message : String(error))
      errorMessage.value = '工作空间资料加载失败，请检查网络后重新登录。'
      return
    }
    if (!currentAttempt()) return
    rememberEnterpriseSessionValid()
    // SSOT：桌面壳禁止管理员会话（派生 account_kind=admin 时拒入）。
    // 管理端 SPA（:5011）本身就是网页运维台，不得套用桌面禁令。
    if (!isAdminConsoleSpa() && isDesktopShell() && accountProfileStore.isAdminAccount) {
      try {
        await authApi.logout().catch(() => undefined)
      } catch {
        /* ignore */
      }
      errorMessage.value = DESKTOP_ADMIN_FORBIDDEN_MESSAGE
      return
    }
    await router.replace(
      isAdminConsoleSpa() && (redirectPath.value === '/' || !redirectPath.value) ? { name: ADMIN_OPERATOR_HOME_ROUTE } : redirectPath.value,
    )
    if (!currentAttempt()) return
    if (isEnterpriseEdition.value) void installRedeemedPlan(raw, currentAttempt)
    // The login payload does not include effective RBAC permissions.
    void accountProfileStore.refreshFromServer({ keepVisible: true })

    // Token handoff and MOD discovery are optional post-login bootstrap work.
    // They must never hold the login button in "正在登录" or delay the first
    // usable ERP screen when the market/MOD service is slow or offline.
    void applyMarketTokensAfterFhdLogin(raw).catch((marketErr) => {
      console.warn('[Login] market token handoff after auth:', marketErr)
    })
  }

  return { completeLoginSuccess }
}
