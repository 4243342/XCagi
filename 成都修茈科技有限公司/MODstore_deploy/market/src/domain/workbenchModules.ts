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
  /** 宿主 FontAwesome 图标类，用于对齐产品端侧栏菜单 */
  iconClass: string
  route: WorkbenchModuleRoute
  /** 模块入口视图，按需导入 */
  loadView: () => Promise<unknown>
}

export const WORKBENCH_MODULES: readonly WorkbenchModule[] = Object.freeze([
  {
    key: 'chat',
    label: '智能对话',
    iconClass: 'fa-comments',
    route: { name: 'workbench-home' },
    loadView: () => import('@host/views/ChatView.vue'),
  },
  {
    key: 'market',
    label: 'AI 市场',
    iconClass: 'fa-shopping-bag',
    route: { name: 'ai-store' },
    loadView: () => import('../views/AiStoreView.vue'),
  },
  {
    key: 'employee-maker',
    label: 'AI 员工制作',
    iconClass: 'fa-user-plus',
    route: { name: 'workbench-employee' },
    loadView: () => import('../views/EmployeeMakerView.vue'),
  },
  {
    key: 'module-maker',
    label: '模块制作',
    iconClass: 'fa-cube',
    route: { name: 'workbench-modules' },
    loadView: () => import('../views/ModuleMakerView.vue'),
  },
  {
    key: 'employees',
    label: '我的员工',
    iconClass: 'fa-users',
    route: { name: 'workbench-employees' },
    loadView: () => import('@host/views/EmployeeWorkspaceView.vue'),
  },
  {
    key: 'deliveries',
    label: '我的交付',
    iconClass: 'fa-truck',
    route: { name: 'customer-deliveries' },
    loadView: () => import('../views/CustomerDeliveriesView.vue'),
  },
] as WorkbenchModule[])

export function isWorkbenchModuleActive(module: WorkbenchModule, routeName: string): boolean {
  return routeName === module.route.name
}
