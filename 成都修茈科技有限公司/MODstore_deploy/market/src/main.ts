import { installStabilityClient } from '@host/api/sessionRefresh'
import { bootstrapEditionDefaults, bootstrapEnterpriseShellDefaults } from '@host/constants/platformShellMode'
import { mountApplication } from '@host/mountApplication'
import hostRouter from '@host/router'
import './tokens.css'

// 市场端与桌面端/管理端共用同一套宿主前端应用：直接挂载宿主 mountApplication
// 宿主壳使用浅色主题；市场功能页沿用市场语义 token，显式对齐浅色，避免文字与背景同色看不清
document.documentElement.dataset.workbenchTheme = 'light'
const w = window as Window & { __XCMAX_MARKET_HOST__?: boolean; __XCMAX_API_BASE__?: string }
w.__XCMAX_MARKET_HOST__ = true
const HOST_API_BASE =
  String((import.meta.env.VITE_HOST_API_BASE as string | undefined) || '').trim() ||
  (import.meta.env.PROD ? '/fhd-api' : '')
if (HOST_API_BASE && !w.__XCMAX_API_BASE__) w.__XCMAX_API_BASE__ = HOST_API_BASE

bootstrapEditionDefaults()
bootstrapEnterpriseShellDefaults()
installStabilityClient()

// 市场端仅额外挂载三个模块：AI 市场（宿主 ModStore）、AI 员工制作、模块制作
// 游客可先浏览 AI 市场，购买/安装仍需登录，因此市场端口令 /mod-store 公开访问。
hostRouter.addRoute({
  path: '/mod-store',
  name: 'mod-store',
  component: () => import('@host/views/ModStore.vue'),
  meta: { title: 'AI 市场', publicAccess: true },
})
// 市场端根路径进入 AI 市场，游客访问 /market/ 不再被登录守卫拦截。
hostRouter.addRoute({
  path: '/',
  name: 'chat',
  redirect: '/mod-store',
  meta: { title: 'AI 市场', publicAccess: true },
})
hostRouter.addRoute({ path: '/ai-store', name: 'ai-store', redirect: '/mod-store' })
hostRouter.addRoute({
  path: '/dev',
  name: 'developer-portal',
  component: () => import('./views/developer/DeveloperPortalView.vue'),
  meta: { title: '开发者中心' },
})
hostRouter.addRoute({
  path: '/workbench/employee',
  name: 'workbench-employee',
  component: () => import('./views/EmployeeMakerView.vue'),
  meta: { title: 'AI 员工制作' },
})
hostRouter.addRoute({
  path: '/workbench/modules',
  name: 'workbench-modules',
  component: () => import('./views/ModuleMakerView.vue'),
  meta: { title: '模块制作' },
})
hostRouter.addRoute({
  path: '/workbench/shell/:target/:id?',
  name: 'workbench-shell',
  component: () => import('./views/workbench/WorkbenchShell.vue'),
  meta: { title: '工作台' },
})

// 兼容市场旧入口链接/书签，统一落到三个模块
hostRouter.addRoute({ path: '/workbench', redirect: '/mod-store' })
hostRouter.addRoute({ path: '/workbench/home', name: 'workbench-home', redirect: '/mod-store' })
hostRouter.addRoute({ path: '/workbench/materials', redirect: '/mod-store' })
hostRouter.addRoute({ path: '/workbench/employees', redirect: '/workbench/employee' })
hostRouter.addRoute({ path: '/workbench/my-employees', redirect: '/workbench/employee' })
hostRouter.addRoute({
  path: '/workbench/unified',
  redirect: (to) => {
    const focus = String(to.query.focus || '')
    const query = { ...to.query }
    delete query.focus
    return focus === 'employee'
      ? { path: '/workbench/employee', query }
      : { path: '/workbench/modules', query }
  },
})
hostRouter.addRoute({
  path: '/workbench/repository',
  redirect: (to) => ({ path: '/workbench/modules', query: { ...to.query, type: 'repository' } }),
})
hostRouter.addRoute({
  path: '/workbench/workflow',
  redirect: (to) => ({ path: '/workbench/modules', query: { ...to.query, type: 'workflow' } }),
})
hostRouter.addRoute({
  path: '/workbench/integrations',
  redirect: (to) => ({ path: '/workbench/modules', query: { ...to.query, type: 'integrations' } }),
})
hostRouter.addRoute({
  path: '/workflow',
  redirect: { path: '/workbench/modules', query: { type: 'workflow' } },
})
hostRouter.addRoute({
  path: '/script-workflows',
  redirect: { path: '/workbench/modules', query: { type: 'script' } },
})

void mountApplication().catch((error) => {
  console.error('[market] Could not start the host application', error)
})
