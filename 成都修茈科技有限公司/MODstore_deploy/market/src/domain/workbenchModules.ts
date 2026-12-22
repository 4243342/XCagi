/**
 * 市场端工作台功能模块注册表：侧栏导航与功能入口统一从本模块导入，
 * 缺失功能以独立模块方式接入（懒加载视图 + 路由元数据），避免在各处重复配置。
 */
export type WorkbenchModuleKey =
  | 'chat'
  | 'market'
  | 'employee-maker'
  | 'module-maker'
  | 'employees'
  | 'deliveries'

export interface WorkbenchModuleRoute {
  name: string
  query?: Record<string, string>
}

export interface WorkbenchModule {
  key: WorkbenchModuleKey
  label: string
  route: WorkbenchModuleRoute
  /** 模块入口视图，按需导入 */
  loadView: () => Promise<unknown>
}

export const WORKBENCH_MODULES: readonly WorkbenchModule[] = Object.freeze([
  {
    key: 'chat',
    label: '智能对话',
    route: { name: 'workbench-home' },
    loadView: () => import('@host/views/ChatView.vue'),
  },
  {
    key: 'market',
    label: 'AI 市场',
    route: { name: 'ai-store' },
    loadView: () => import('../views/AiStoreView.vue'),
  },
  {
    key: 'employee-maker',
    label: 'AI 员工制作',
    route: { name: 'workbench-unified', query: { focus: 'employee' } },
    loadView: () => import('../views/UnifiedWorkbenchView.vue'),
  },
  {
    key: 'module-maker',
    label: '模块制作',
    route: { name: 'workbench-unified', query: { focus: 'modules' } },
    loadView: () => import('../views/UnifiedWorkbenchView.vue'),
  },
  {
    key: 'employees',
    label: '我的员工',
    route: { name: 'workbench-employees' },
    loadView: () => import('@host/views/EmployeeWorkspaceView.vue'),
  },
  {
    key: 'deliveries',
    label: '我的交付',
    route: { name: 'customer-deliveries' },
    loadView: () => import('../views/CustomerDeliveriesView.vue'),
  },
] as WorkbenchModule[])

export function isWorkbenchModuleActive(
  module: WorkbenchModule,
  routeName: string,
  routeQuery: Record<string, unknown> = {},
): boolean {
  if (routeName !== module.route.name) return false
  if (module.route.name !== 'workbench-unified') return true
  return String(routeQuery.focus || '') === String(module.route.query?.focus || '')
}
