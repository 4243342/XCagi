import { createRouter, createWebHistory, type RouteRecordRaw } from 'vue-router'
import { installAuthGuards } from './guards'
import { useAuthStore } from '../stores/auth'

const routes: RouteRecordRaw[] = [
  {
    path: '/',
    name: 'home',
    redirect: (to) => {
      if (to.hash === '#ai-market') return { name: 'ai-store', hash: '' }
      return { name: useAuthStore().hasToken() ? 'workbench-home' : 'ai-store' }
    },
  },
  {
    path: '/about',
    name: 'about',
    component: () => import('../views/public/HomeView.vue'),
    meta: {
      layout: 'public',
      pageTitle: 'XC AGI 市场 | 智能员工与 AI 工作台',
      pageDescription: '修茈科技 AI 市场：组合 Mod 与 AI 员工，处理单据、流程与报表；支持注册试用与进入工作台。',
    },
  },
  {
    path: '/ai-store',
    name: 'ai-store',
    component: () => import('../views/AiStoreView.vue'),
    meta: {
      pageTitle: 'AI 市场',
      pageDescription: '浏览与选购 AI 员工、模板与能力包。',
    },
  },
  {
    path: '/login',
    name: 'login',
    component: () => import('../views/public/LoginView.vue'),
    meta: { layout: 'public' },
  },
  {
    path: '/login-email',
    name: 'login-email',
    component: () => import('../views/public/LoginByEmailView.vue'),
    meta: { layout: 'public' },
  },
  {
    path: '/forgot-password',
    name: 'forgot-password',
    component: () => import('../views/public/ForgotPasswordView.vue'),
    meta: { layout: 'public' },
  },
  {
    path: '/register',
    name: 'register',
    component: () => import('../views/public/RegisterView.vue'),
    meta: { layout: 'public' },
  },
  { path: '/legacy-login', redirect: { name: 'login' } },
  { path: '/legacy-login-email', redirect: { name: 'login-email' } },
  { path: '/legacy-forgot-password', redirect: { name: 'forgot-password' } },
  { path: '/legacy-register', redirect: { name: 'register' } },
  {
    path: '/catalog/:id',
    name: 'catalog-detail',
    component: () => import('../views/CatalogDetailView.vue'),
  },
  {
    path: '/templates',
    name: 'templates',
    component: () => import('../views/templates/TemplatesView.vue'),
  },
  {
    path: '/templates/:id',
    name: 'template-detail',
    component: () => import('../views/templates/TemplateDetailView.vue'),
  },
  {
    path: '/wallet',
    component: () => import('../views/WalletLayoutView.vue'),
    meta: { auth: true },
    children: [
      { path: 'earnings', name: 'wallet-earnings', component: () => import('../views/WalletEarningsView.vue') },
      { path: '', name: 'wallet', component: () => import('../views/WalletView.vue') },
      {
        path: 'purchased',
        name: 'wallet-purchased',
        component: () => import('../views/MyStoreView.vue'),
      },
    ],
  },
  { path: '/wallet/keys', redirect: { name: 'account', hash: '#api-keys' } },
  { path: '/my-store', redirect: { name: 'wallet-purchased' } },
  {
    path: '/notifications',
    name: 'notifications',
    component: () => import('../views/NotificationCenter.vue'),
    meta: { auth: true },
  },
  {
    path: '/analytics',
    name: 'analytics',
    component: () => import('../views/AnalyticsView.vue'),
    meta: { auth: true },
  },
  {
    path: '/customer-service',
    name: 'customer-service',
    // 旧客服空壳入口清退，兼容历史链接与登录返回。
    redirect: { name: 'workbench-home' },
  },
  {
    path: '/refunds',
    name: 'refunds',
    component: () => import('../views/RefundApplyView.vue'),
    meta: { auth: true },
  },
  {
    path: '/recharge',
    name: 'recharge',
    component: () => import('../views/WalletRechargeView.vue'),
    meta: { auth: true },
  },
  {
    path: '/plans',
    name: 'plans',
    component: () => import('../views/public/PaymentPlansView.vue'),
    meta: {
      layout: 'public',
      pageTitle: '会员方案',
      pageDescription: '查看与购买 XC AGI 会员套餐。',
    },
  },
  {
    path: '/account-plans',
    name: 'account-plans',
    component: () => import('../views/public/AccountLicensePlansView.vue'),
    meta: {
      layout: 'public',
      pageTitle: 'XCAGI 购买与费用',
      pageDescription: '软件永久买断，定制按需求报价，AI 按量付费。',
    },
  },
  {
    path: '/workflow',
    name: 'workflow',
    // 旧版自动化任务页清退，统一进入「模块制作 · Skill 组」。
    redirect: { name: 'workbench-modules', query: { type: 'workflow' } },
  },
  {
    path: '/workflow/v2/:id',
    name: 'workflow-v2-editor',
    redirect: (to) => ({
      name: 'workbench-shell',
      params: { target: 'workflow', id: to.params.id },
    }),
    meta: { auth: true },
  },
  // ===== 脚本即工作流（替代节点图）— 旧路径重定向到 /workbench 下 =====
  {
    path: '/script-workflows',
    redirect: {
      name: 'workbench-modules',
      query: { type: 'script' },
    },
  },
  {
    path: '/script-workflows/new',
    redirect: { name: 'workbench-script-workflow-new' },
  },
  {
    path: '/script-workflows/:id',
    redirect: (to) => ({ name: 'workbench-script-workflow-detail', params: { id: to.params.id } }),
  },
  {
    path: '/script-workflows/:id/edit',
    redirect: (to) => ({ name: 'workbench-script-workflow-edit', params: { id: to.params.id } }),
  },
  {
    path: '/workbench',
    component: () => import('../views/WorkbenchView.vue'),
    meta: { auth: true },
    children: [
      // Default /workbench → 原主界面（三档对话）
      { path: '', redirect: { name: 'workbench-home' } },
      // /workbench/home → 工作台对话页（桌面端智能对话同款）
      {
        path: 'home',
        name: 'workbench-home',
        component: () => import('@host/views/ChatView.vue'),
        props: (to) => ({
          workspaceTaskId: typeof to.query.taskId === 'string' ? to.query.taskId : '',
          workspaceConversationId:
            typeof to.query.taskId === 'string' && to.query.taskId.trim()
              ? String(to.query.conversation || to.query.taskId)
              : '',
        }),
      },
      // /workbench/employee → AI 员工制作（独立模块）
      {
        path: 'employee',
        name: 'workbench-employee',
        component: () => import('../views/EmployeeMakerView.vue'),
      },
      // /workbench/modules → 模块制作（独立模块）
      {
        path: 'modules',
        name: 'workbench-modules',
        component: () => import('../views/ModuleMakerView.vue'),
      },
      // /workbench/unified → 兼容旧链接，按 focus 分流到两个独立模块
      {
        path: 'unified',
        name: 'workbench-unified',
        redirect: (to) => {
          const focus = String(to.query.focus || '')
          const query = { ...to.query }
          delete query.focus
          if (focus === 'employee') return { name: 'workbench-employee', query }
          return { name: 'workbench-modules', query }
        },
      },
      // Legacy sub-paths → 模块制作对应类型
      {
        path: 'repository',
        name: 'workbench-repository',
        redirect: (to) => ({
          name: 'workbench-modules',
          query: { ...to.query, type: 'repository' },
        }),
      },
      {
        path: 'workflow',
        name: 'workbench-workflow',
        redirect: (to) => ({
          name: 'workbench-modules',
          query: { ...to.query, type: 'workflow' },
        }),
      },
      {
        path: 'integrations',
        name: 'workbench-integrations',
        redirect: (to) => ({
          name: 'workbench-modules',
          query: { ...to.query, type: 'integrations' },
        }),
      },
      // Mod authoring still uses its own view for now
      {
        path: 'mod/:modId',
        name: 'mod-authoring',
        component: () => import('../views/ModAuthoringView.vue'),
      },
      {
        path: 'employees',
        name: 'workbench-employees',
        component: () => import('@host/views/EmployeeWorkspaceView.vue'),
      },
      {
        path: 'my-employees',
        name: 'workbench-my-employees',
        redirect: { name: 'workbench-employees' },
      },
      {
        path: 'materials',
        name: 'workbench-materials',
        redirect: { name: 'workbench-home' },
      },
      {
        path: 'change-requests',
        name: 'workbench-change-requests',
        component: () => import('../views/WorkbenchChangeRequestsView.vue'),
        meta: { pageTitle: '变更工单' },
      },
      {
        path: 'my-materials',
        name: 'workbench-my-materials',
        redirect: { name: 'workbench-home' },
      },
      {
        path: 'script-workflows',
        name: 'workbench-script-workflows',
        redirect: {
          name: 'workbench-modules',
          query: { type: 'script' },
        },
      },
      {
        path: 'script-workflows/new',
        name: 'workbench-script-workflow-new',
        component: () => import('../views/ScriptWorkflowComposerView.vue'),
      },
      {
        path: 'script-workflows/:id',
        name: 'workbench-script-workflow-detail',
        component: () => import('../views/ScriptWorkflowDetailView.vue'),
      },
      {
        path: 'script-workflows/:id/edit',
        name: 'workbench-script-workflow-edit',
        component: () => import('../views/ScriptWorkflowComposerView.vue'),
      },
    ],
  },
  // ===== AI-Native WorkbenchShell (三栏 shell) =====
  {
    path: '/workbench/shell/:target?/:id?',
    name: 'workbench-shell',
    component: () => import('../views/workbench/WorkbenchShell.vue'),
    meta: { auth: true },
  },
  { path: '/repository', redirect: '/workbench/repository' },
  {
    path: '/repository/mod/:modId',
    redirect: (to) => ({ name: 'mod-authoring', params: { modId: to.params.modId } }),
  },
  { path: '/admin', redirect: '/admin/overview', meta: { auth: true, admin: true } },
  {
    path: '/admin/overview',
    name: 'admin-overview',
    component: () => import('../views/AdminOverviewView.vue'),
    meta: { auth: true, admin: true },
  },
  {
    path: '/admin/database',
    name: 'admin-database',
    component: () => import('../views/AdminDatabaseView.vue'),
    meta: { auth: true, admin: true },
  },
  {
    path: '/admin/duty-employees',
    name: 'admin-duty-employees',
    component: () => import('../views/AdminDutyEmployeesView.vue'),
    meta: { auth: true, admin: true },
  },
  {
    path: '/admin/ops-audit',
    name: 'admin-ops-audit',
    component: () => import('../views/AdminOpsAuditView.vue'),
    meta: { auth: true, admin: true },
  },
  {
    path: '/admin/employee-autonomy',
    name: 'admin-employee-autonomy',
    component: () => import('../views/AdminEmployeeAutonomyView.vue'),
    meta: { auth: true, admin: true },
  },
  {
    path: '/admin/change-requests',
    name: 'admin-change-requests',
    component: () => import('../views/AdminEmployeeChangeRequestsView.vue'),
    meta: { auth: true, admin: true },
  },
  {
    path: '/admin/yuangon-onboard',
    name: 'admin-yuangon-onboard',
    component: () => import('../views/AdminYuangonOnboardView.vue'),
    meta: { auth: true, admin: true },
  },
  {
    path: '/admin/orchestrate-jobs',
    name: 'admin-orchestrate-jobs',
    component: () => import('../views/AdminOrchestrateJobsView.vue'),
    meta: { auth: true, admin: true },
  },
  {
    path: '/admin/customer-service',
    name: 'admin-customer-service',
    component: () => import('../views/AdminCustomerServiceView.vue'),
    meta: { auth: true, admin: true },
  },
  {
    path: '/admin/butler-skills',
    name: 'admin-butler-skills',
    component: () => import('../components/floating-agent/AdminAgentSkillMarket.vue'),
    meta: { auth: true, admin: true },
  },
  {
    path: '/admin/ai-accounts',
    name: 'admin-ai-accounts',
    component: () => import('../views/AdminAiAccountsView.vue'),
    meta: { auth: true, admin: true },
  },
  {
    path: '/checkout/:orderId',
    name: 'checkout',
    component: () => import('../views/PaymentCheckoutView.vue'),
    meta: { auth: true },
  },
  {
    path: '/order/:orderId',
    name: 'order-detail',
    component: () => import('../views/OrderDetailView.vue'),
    meta: { auth: true },
  },
  {
    path: '/orders',
    name: 'orders',
    component: () => import('../views/OrderListView.vue'),
    meta: { auth: true },
  },
  {
    path: '/account',
    name: 'account',
    component: () => import('@host/views/SettingsView.vue'),
    meta: { auth: true },
  },
  {
    path: '/deliveries',
    name: 'customer-deliveries',
    component: () => import('../views/CustomerDeliveriesView.vue'),
    meta: { auth: true },
  },
  {
    path: '/knowledge',
    name: 'knowledge',
    // 前台知识库管理入口清退；后端知识库与员工知识绑定能力保留。
    redirect: { name: 'workbench-home' },
  },
  {
    path: '/ai-test',
    component: () => import('../views/AiTestLayout.vue'),
    meta: { auth: true },
    children: [
      { path: '', redirect: { name: 'ai-test-sandbox' } },
      {
        path: 'sandbox',
        name: 'ai-test-sandbox',
        component: () => import('../views/SandboxView.vue'),
        meta: { auth: true },
      },
      {
        path: 'exam',
        name: 'ai-test-exam',
        component: () => import('../views/EmployeeExamView.vue'),
        meta: { auth: true },
      },
    ],
  },
  { path: '/sandbox', name: 'sandbox', redirect: { name: 'ai-test-sandbox' } },
  {
    path: '/dev',
    name: 'developer-portal',
    component: () => import('../views/developer/DeveloperPortalView.vue'),
    meta: { auth: true },
  },
  {
    path: '/:pathMatch(.*)*',
    name: 'not-found',
    component: () => import('../views/NotFoundView.vue'),
  },
]

const router = createRouter({
  history: createWebHistory(import.meta.env.BASE_URL),
  routes,
  scrollBehavior(to, _from, savedPosition) {
    if (savedPosition) return savedPosition
    if (to.hash) return { el: to.hash, behavior: 'smooth' }
    return { top: 0 }
  },
})

installAuthGuards(router)

router.afterEach((to) => {
  const meta = to.meta || {}
  const rawTitle = (meta.pageTitle as string) || (meta.title as string) || ''
  if (rawTitle) {
    document.title = rawTitle.includes('XC AGI') || rawTitle.includes('修茈') ? rawTitle : `${rawTitle} | XC AGI`
  }
  const desc = meta.pageDescription as string | undefined
  if (desc) {
    let el = document.querySelector('meta[name="description"]')
    if (!el) {
      el = document.createElement('meta')
      el.setAttribute('name', 'description')
      document.head.appendChild(el)
    }
    el.setAttribute('content', desc)
  }
})

/** 部署后 index 与 assets 哈希不一致时，懒加载 chunk 404 会导致 router.push 静默失败。 */
function isChunkLoadError(err: unknown): boolean {
  const msg = String((err as Error)?.message || err || '')
  return (
    msg.includes('Failed to fetch dynamically imported module') ||
    msg.includes('Importing a module script failed') ||
    msg.includes('Loading chunk') ||
    msg.includes('Loading CSS chunk')
  )
}

function appLocationHref(to: { fullPath?: string; path?: string; name?: string | symbol | null }): string {
  try {
    return router.resolve(to.fullPath || to.path || '/').href
  } catch {
    const base = import.meta.env.BASE_URL || '/'
    const p = to.fullPath || to.path || '/'
    const normalized = p.startsWith('/') ? p : `/${p}`
    return `${base.replace(/\/$/, '')}${normalized}`
  }
}

router.onError((err, to) => {
  if (!isChunkLoadError(err)) return
  const href = appLocationHref(to)
  const key = `vite-chunk-reload:${href}`
  try {
    if (!sessionStorage.getItem(key)) {
      sessionStorage.setItem(key, '1')
      window.location.assign(href)
      return
    }
    sessionStorage.removeItem(key)
  } catch {
    window.location.assign(href)
  }
})

export default router
