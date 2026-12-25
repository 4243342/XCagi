import type { RouteRecordRaw } from 'vue-router'
import { modView } from '@/router/modViews'

/** 管理端运维宿主页。路由守卫先完成重定向，页面组件按需加载以缩小首屏入口包。 */
export const ADMIN_HOST_ROUTE_RECORDS: RouteRecordRaw[] = [
  {
    path: '/xcmax-admin',
    name: 'xcmax-admin',
    component: () => import('./views/XCmaxAdminView.vue'),
    meta: { title: '服务器后台总览', requiresAdminAccount: true, hostAdmin: true },
  },
  {
    path: '/customer-service-tickets',
    name: 'customer-service-tickets',
    component: () => import('./views/CustomerServiceTicketsView.vue'),
    meta: { title: '客服工单 · 客户反馈', requiresAdminAccount: true, hostAdmin: true },
  },
  {
    // 详情可直达（刷新、分享链接）；侧栏仍高亮「客服工单」
    path: '/customer-service-tickets/:ticketId(\\d+)',
    name: 'customer-service-ticket-detail',
    component: () => import('./views/CustomerServiceTicketDetailView.vue'),
    meta: { title: '客服工单详情', requiresAdminAccount: true, hostAdmin: true },
  },
  {
    path: '/delivery-center',
    name: 'delivery-center',
    component: () => import('./views/DeliveryCenterView.vue'),
    meta: { title: '客户交付中心', requiresAdminAccount: true, hostAdmin: true },
  },
  {
    path: '/market-overview',
    name: 'market-overview',
    component: () => import('./views/MarketOverviewView.vue'),
    meta: { title: '市场总览', requiresAdminAccount: true, hostAdmin: true },
  },
  {
    path: '/founder-autonomy',
    name: 'founder-autonomy',
    component: () => import('./views/FounderAutonomyView.vue'),
    meta: { title: '创始人状态', requiresAdminAccount: true, hostAdmin: true },
  },
  // #53：自动化方针仅保留总览页签；旧侧栏/直达路径重定向，避免重复入口
  {
    path: '/automation-policy',
    name: 'automation-policy',
    redirect: { name: 'xcmax-admin', query: { tab: 'automation-policy' } },
  },
  {
    path: '/implementation-goals',
    name: 'implementation-goals',
    redirect: { name: 'xcmax-admin', query: { tab: 'implementation-goals' } },
  },
  {
    path: '/duty-time-architecture',
    name: 'duty-time-architecture',
    redirect: { name: 'xcmax-admin', query: { tab: 'overview' } },
  },
  {
    path: '/duty-roster-graph',
    name: 'duty-roster-graph',
    component: () => import('./views/DutyRosterGraphView.vue'),
    meta: { title: '员工可视化', requiresAdminAccount: true, hostAdmin: true },
  },
  {
    path: '/server-functions',
    name: 'server-functions',
    component: () => import('./views/ServerFunctionsView.vue'),
    meta: { title: '每日摘要', requiresAdminAccount: true, hostAdmin: true },
  },
  {
    path: '/live-studio',
    name: 'live-studio',
    component: modView('x-live-studio', 'LiveStudioView.vue'),
    meta: { title: '小X直播', requiresAdminAccount: true, hostAdmin: true },
  },
  // 常见手输地址：/admin/users → 用户管理（admin-entitlements，原守卫不变）
  { path: '/users', redirect: { name: 'admin-entitlements' } },
  // 菜单 key 仍为 approval-hub；path 避开企业端 ERP /approval-hub 冲突
  {
    path: '/autonomy-approval-hub',
    name: 'autonomy-approval-hub',
    component: () => import('./views/ApprovalHubView.vue'),
    meta: { title: '自治审批中心', requiresAdminAccount: true, hostAdmin: true },
  },
  {
    path: '/employee-autonomy',
    name: 'employee-autonomy',
    component: () => import('./views/EmployeeAutonomyView.vue'),
    meta: { title: '员工自治', requiresAdminAccount: true, hostAdmin: true },
  },
]
