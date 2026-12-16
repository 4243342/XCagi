/**
 * XCMAX 管理端独立 Vite 配置：base=/admin/，产物 templates/admin-vue-dist。
 * 入口：admin-console/index.html → admin-console/src/main.ts
 */
import { materializeMediaAssets } from '../scripts/dev/materialize_media_assets.mjs'
import { createVitePlugins } from '../frontend/vite/plugins.js'
import path from 'path'
import { fileURLToPath } from 'url'
import { createAdminConsoleAtAliasPlugin, createWorkflowComponentsAliasPlugin, modViewsDir } from '../frontend/vite.shared-alias.js'
import { resolveViteGitSha } from '../frontend/vite/build.js'
import { resolveApiBase } from '../frontend/vite/resolveApiBase.js'

const adminRoot = path.dirname(fileURLToPath(import.meta.url))
materializeMediaAssets('frontend')
const hostRoot = path.resolve(adminRoot, '../frontend')
const adminSrc = path.join(adminRoot, 'src')
const hostSrc = path.join(hostRoot, 'src')
const hostConstants = path.join(hostSrc, 'constants')

const configuredBase = process.env.VITE_API_BASE || (process.env.ADMIN_API_PORT && `http://127.0.0.1:${process.env.ADMIN_API_PORT}`)
const API_BASE = resolveApiBase(configuredBase, { portFile: 'admin-api.port', defaultPort: 42422 })
const devPort = Number(process.env.VITE_DEV_PORT || 5011)

const editableModViewsDir = modId => modViewsDir(hostRoot, modId, { installedFallback: false })

const adminModuleAliases = [
  'constants/adminOperatorNav.ts',
  'constants/personnelModApi.ts',
  'views/XCmaxAdminView.vue',
  'views/DutyRosterGraphView.vue',
  'views/ServerFunctionsView.vue',
  'views/ApprovalHubView.vue',
  'views/EmployeeAutonomyView.vue',
  'components/workflow/DutyRosterGraphPanel.vue',
  'components/workflow/SelfEvolutionLoopRuntimePanel.vue',
  'components/admin/XCmaxAdminAutonomyTab.vue',
  'components/contract/ContractEsignPanel.vue',
  'api/xcmaxAdmin.ts',
  'api/xcmaxOps.ts',
  'api/xcmaxMarketProxy.ts',
  'api/xcmaxEmployeeAutonomy.ts',
  'api/financeLedger.ts',
  'api/contractLifecycle.ts',
  'utils/dutyRosterEmployeeList.ts',
  'utils/automationPolicyLines.ts',
  'components/admin/AutomationPolicyPanel.vue',
].flatMap((sub) => {
  const full = path.join(adminSrc, sub)
  const base = sub.replace(/\.(ts|vue)$/, '')
  return [
    { find: `@/${sub}`, replacement: full },
    { find: `@/${base}`, replacement: full },
  ]
})

function buildDevProxy(apiBase) {
  const forwardHost = (proxy) => {
    proxy.on('proxyReq', (proxyReq, req) => {
      const origHost = req.headers['host'] || ''
      if (origHost) {
        proxyReq.setHeader('X-Forwarded-Host', origHost)
      }
    })
  }
  return {
    '/api': {
      target: apiBase,
      changeOrigin: true,
      // AIOPEN 虚拟光标走 /api/aiopen/ws，管理端 dev 也必须代理 WebSocket 升级
      ws: true,
      configure: forwardHost,
    },
    '/ws': { target: apiBase, changeOrigin: true, ws: true },
    '/health': { target: apiBase, changeOrigin: true },
    '/xcmax-dashboard': { target: apiBase, changeOrigin: true },
  }
}

export default ({ command }) => ({
  root: adminRoot,
  // 管理端与主前端共用 node_modules；必须分开依赖缓存，否则两个 Vite 实例会互相
  // 让对方的 optimize 结果失效，页面反复重载并出现 ERR_ABORTED / 504 Outdated Optimize Dep。
  cacheDir: path.join(hostRoot, 'node_modules', '.vite-admin'),
  plugins: [
    createAdminConsoleAtAliasPlugin(hostRoot),
    createWorkflowComponentsAliasPlugin(hostRoot),
    ...createVitePlugins({ i18nInclude: path.join(hostSrc, 'i18n/locales/**/*.json') }),
  ],
  define: {
    'import.meta.env.VITE_XCAGI_GIT_SHA': JSON.stringify(resolveViteGitSha(process.env.VITE_XCAGI_GIT_SHA)),
    'import.meta.env.VITE_XCMAX_ADMIN_CONSOLE': JSON.stringify('1'),
    'import.meta.env.VITE_XCMAX_SUNBIRD_CONSOLE': JSON.stringify(''),
    // 仅 dev（:5011）：虚拟光标 WS 直连后端，避免代理层改写 Host 后断长连接；构建产物保持同源
    'import.meta.env.VITE_XCMAX_DEV_WS_BASE': JSON.stringify(command === 'serve' ? API_BASE : ''),
  },
  base: '/admin/',
  resolve: {
    alias: [
      ...adminModuleAliases,
      {
        find: '@/components/admin',
        replacement: path.join(adminSrc, 'components/admin'),
      },
      {
        find: '@/constants/hostViewGlob',
        replacement: path.join(hostConstants, 'hostViewGlob.full.ts'),
      },
      {
        find: '@/constants/modPhysicalViewGlob',
        replacement: path.join(hostConstants, 'modPhysicalViewGlob.full.ts'),
      },
      {
        find: '@/constants/modRouteGlob',
        replacement: path.join(hostConstants, 'modRouteGlob.full.ts'),
      },
      {
        find: '@/data/workflow-employee-docs.json',
        replacement: path.join(hostRoot, 'src/data/workflow-employee-docs.json'),
      },
      {
        find: '@/data/workflow-employees.json',
        replacement: path.join(hostRoot, 'src/data/workflow-employees.json'),
      },
      {
        find: '@admin-console-inject/adminHostRoutes',
        replacement: path.join(adminSrc, 'adminHostRoutes.ts'),
      },
      {
        find: '@admin-console-inject/views/DutyRosterGraphView.vue',
        replacement: path.join(adminSrc, 'views/DutyRosterGraphView.vue'),
      },
      {
        find: '@admin-console-inject/workflow/DutyRosterWorkflowLoopView.vue',
        replacement: path.join(hostSrc, 'components/workflow/DutyRosterWorkflowLoopView.vue'),
      },
      {
        find: '@admin-console-inject/workflow/SelfEvolutionLoopRuntimePanel.vue',
        replacement: path.join(adminSrc, 'components/workflow/SelfEvolutionLoopRuntimePanel.vue'),
      },
      {
        find: '@admin-console-inject/employeeWorkspace/EmployeeWorkspaceLoopConsole.vue',
        replacement: path.join(adminSrc, 'components/workflow/GithubEmployeeWorkspace.vue'),
      },
      {
        find: /^@vue-office\/docx$/,
        replacement: path.join(hostRoot, 'node_modules/@vue-office/docx/lib/v3/index.js'),
      },
      {
        find: /^@vue-office\/pptx$/,
        replacement: path.join(hostRoot, 'node_modules/@vue-office/pptx/lib/v3/index.js'),
      },
      { find: '@host', replacement: hostSrc },
      { find: '@', replacement: hostSrc },
      {
        // 客服桥接 Mod 自有组件/composable 别名（与主 frontend/vite.config.js 保持一致）
        find: '@mod-frontend/xcagi-customer-service-bridge',
        replacement: path.resolve(hostRoot, '../mods/bridge/xcagi-customer-service-bridge/frontend'),
      },
      {
        find: '@mod-views/xcagi-lan-license-bridge',
        replacement: editableModViewsDir('xcagi-lan-license-bridge'),
      },
      {
        find: '@mod-views/xcagi-customer-service-bridge',
        replacement: editableModViewsDir('xcagi-customer-service-bridge'),
      },
      {
        find: '@mod-views/xcagi-approval-bridge',
        replacement: editableModViewsDir('xcagi-approval-bridge'),
      },
      {
        find: '@mod-views/xcagi-planner-bridge',
        replacement: editableModViewsDir('xcagi-planner-bridge'),
      },
      {
        find: '@mod-views/xcagi-model-payment-bridge',
        replacement: editableModViewsDir('xcagi-model-payment-bridge'),
      },
      {
        find: '@mod-views/xcagi-erp-domain-bridge',
        replacement: editableModViewsDir('xcagi-erp-domain-bridge'),
      },
      {
        find: '@mod-views/xcagi-office-employee-pack-bridge',
        replacement: editableModViewsDir('xcagi-office-employee-pack-bridge'),
      },
      {
        find: '@mod-views/xcagi-workflow-visualization-bridge',
        replacement: editableModViewsDir('xcagi-workflow-visualization-bridge'),
      },
      {
        find: '@mod-views/xcagi-core-workflow-employees',
        replacement: editableModViewsDir('xcagi-workflow-visualization-bridge'),
      },
      { find: 'vue', replacement: path.join(hostRoot, 'node_modules/vue') },
      { find: 'xlsx', replacement: path.join(hostRoot, 'node_modules/xlsx') },
      {
        find: '@vue-flow/core',
        replacement: path.join(hostRoot, 'node_modules/@vue-flow/core'),
      },
      {
        find: '@vue-flow/background',
        replacement: path.join(hostRoot, 'node_modules/@vue-flow/background'),
      },
      {
        find: '@vue-flow/controls',
        replacement: path.join(hostRoot, 'node_modules/@vue-flow/controls'),
      },
      {
        find: '@vue-flow/minimap',
        replacement: path.join(hostRoot, 'node_modules/@vue-flow/minimap'),
      },
      {
        find: '@dagrejs/dagre',
        replacement: path.join(hostRoot, 'node_modules/@dagrejs/dagre'),
      },
      { find: 'mermaid', replacement: path.join(hostRoot, 'node_modules/mermaid') },
      { find: 'vue-router', replacement: path.join(hostRoot, 'node_modules/vue-router') },
      { find: 'pinia', replacement: path.join(hostRoot, 'node_modules/pinia') },
      { find: 'element-plus', replacement: path.join(hostRoot, 'node_modules/element-plus') },
    ],
    dedupe: ['vue', 'vue-router', 'pinia', 'element-plus', 'xlsx'],
  },
  server: {
    host: '0.0.0.0',
    port: devPort,
    proxy: buildDevProxy(API_BASE),
    fs: { allow: [adminRoot, hostRoot, path.resolve(hostRoot, '..')] },
  },
  preview: {
    host: '0.0.0.0',
    port: devPort,
    proxy: buildDevProxy(API_BASE),
  },
  publicDir: path.join(hostRoot, 'public'),
  esbuild: {
    target: 'esnext',
  },
  worker: {
    format: 'es',
  },
  optimizeDeps: {
    include: ['vue'],
    // mermaid@11 parser uses modern destructuring that breaks chrome87 prebundle target
    exclude: ['mermaid', '@mermaid-js/parser', 'vue-router'],
    esbuildOptions: {
      target: 'esnext',
    },
  },
  build: {
    target: 'esnext',
    outDir: path.resolve(hostRoot, '../templates/admin-vue-dist'),
    emptyOutDir: true,
    assetsDir: 'assets',
    // Keep the 15 KB sprite sheet in the lazy office chunk, including across rolling deploys.
    assetsInlineLimit: file => file.endsWith('/third_party/pixel-agents/atlas.png') ? true : undefined,
    rollupOptions: {
      output: {
        // Group the static startup graph only. A cold admin load should not depend
        // on dozens of independent module downloads. Page imports remain lazy.
        codeSplitting: {
          groups: [{ name: 'admin-shell', test: /\/admin-console\/src\/main\.ts$/ }],
        },
        chunkFileNames: 'assets/js/[name]-[hash].js',
        entryFileNames: 'assets/js/[name]-[hash].js',
      },
    },
  },
})
