/**
 * 太阳鸟企业壳独立 Vite 配置：base=/sunbird/，产物 templates/sunbird-vue-dist。
 */
import { defineConfig } from 'vite'
import { materializeMediaAssets } from '../scripts/dev/materialize_media_assets.mjs'
import vue from '@vitejs/plugin-vue'
import AutoImport from 'unplugin-auto-import/vite'
import Components from 'unplugin-vue-components/vite'
import { ElementPlusResolver } from 'unplugin-vue-components/resolvers'
import path from 'path'
import { modViewsDir } from './vite.shared-alias.js'
import { fileURLToPath } from 'url'

const __dirname = path.dirname(fileURLToPath(import.meta.url))
materializeMediaAssets('frontend')
const hostRoot = __dirname
const sunbirdRoot = path.resolve(hostRoot, '../sunbird-console')
const sunbirdSrc = path.join(sunbirdRoot, 'src')
const hostSrc = path.join(hostRoot, 'src')
const hostConstants = path.join(hostSrc, 'constants')

const API_BASE = process.env.VITE_API_BASE || 'http://127.0.0.1:5000'
const devPort = Number(process.env.VITE_DEV_PORT || 5012)

const adminSrc = path.join(sunbirdRoot, '../admin-console/src')

const sunbirdModuleAliases = [
  'constants/accountModBinding.ts',
  'constants/genericModPack.ts',
  'constants/erpDomainMod.ts',
  'constants/personnelModApi.ts',
  'constants/protectedMods.ts',
  'utils/erpDomainPaths.ts',
  'utils/modPrimaryWorkflow.ts',
  'composables/useServiceBridgeInstance.ts',
].flatMap((sub) => {
  const full = path.join(sunbirdSrc, sub)
  const base = sub.replace(/\.(ts|vue)$/, '')
  return [
    { find: `@/${sub}`, replacement: full },
    { find: `@/${base}`, replacement: full },
  ]
})

function buildDevProxy(apiBase) {
  return {
    '/api': { target: apiBase, changeOrigin: true },
    '/health': { target: apiBase, changeOrigin: true },
    '/xcmax-dashboard': { target: apiBase, changeOrigin: true },
  }
}

export default defineConfig(() => ({
  root: sunbirdRoot,
  plugins: [
    vue(),
    AutoImport({ resolvers: [ElementPlusResolver()], dts: false }),
    Components({ resolvers: [ElementPlusResolver({ importStyle: 'css' })], dts: false }),
  ],
  define: {
    'import.meta.env.VITE_XCMAX_SUNBIRD_CONSOLE': JSON.stringify('1'),
    'import.meta.env.VITE_XCMAX_ADMIN_CONSOLE': JSON.stringify(''),
  },
  base: '/sunbird/',
  resolve: {
    alias: [
      ...sunbirdModuleAliases,
      {
        find: '@/components/contract/ContractEsignPanel.vue',
        replacement: path.join(adminSrc, 'components/contract/ContractEsignPanel.vue'),
      },
      {
        find: '@/api/contractLifecycle',
        replacement: path.join(adminSrc, 'api/contractLifecycle.ts'),
      },
      {
        find: '@/api/contractLifecycle.ts',
        replacement: path.join(adminSrc, 'api/contractLifecycle.ts'),
      },
      {
        find: '@/api/financeLedger',
        replacement: path.join(adminSrc, 'api/financeLedger.ts'),
      },
      {
        find: '@/api/financeLedger.ts',
        replacement: path.join(adminSrc, 'api/financeLedger.ts'),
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
      { find: '@host', replacement: hostSrc },
      { find: '@', replacement: hostSrc },
      {
        find: '@mod-views/taiyangniao-pro',
        replacement: modViewsDir(hostRoot, 'taiyangniao-pro'),
      },
      {
        find: '@mod-views/xcagi-lan-license-bridge',
        replacement: modViewsDir(hostRoot, 'xcagi-lan-license-bridge'),
      },
      {
        find: '@mod-views/xcagi-customer-service-bridge',
        replacement: modViewsDir(hostRoot, 'xcagi-customer-service-bridge'),
      },
      {
        find: '@mod-frontend/xcagi-customer-service-bridge',
        replacement: path.resolve(__dirname, '../mods/bridge/xcagi-customer-service-bridge/frontend'),
      },
      {
        find: '@mod-views/xcagi-approval-bridge',
        replacement: modViewsDir(hostRoot, 'xcagi-approval-bridge'),
      },
      {
        find: '@mod-views/xcagi-planner-bridge',
        replacement: modViewsDir(hostRoot, 'xcagi-planner-bridge'),
      },
      {
        find: '@mod-views/xcagi-model-payment-bridge',
        replacement: modViewsDir(hostRoot, 'xcagi-model-payment-bridge'),
      },
      {
        find: '@mod-views/xcagi-erp-domain-bridge',
        replacement: modViewsDir(hostRoot, 'xcagi-erp-domain-bridge'),
      },
      {
        find: '@mod-views/xcagi-office-employee-pack-bridge',
        replacement: modViewsDir(hostRoot, 'xcagi-office-employee-pack-bridge'),
      },
      {
        find: '@mod-views/xcagi-workflow-visualization-bridge',
        replacement: modViewsDir(hostRoot, 'xcagi-workflow-visualization-bridge'),
      },
      {
        find: '@mod-views/xcagi-core-workflow-employees',
        replacement: modViewsDir(hostRoot, 'xcagi-workflow-visualization-bridge'),
      },
      {
        find: '@admin-console-inject/adminHostRoutes',
        replacement: path.join(hostSrc, 'router/adminHostRoutes.stub.ts'),
      },
      {
        find: '@admin-console-inject/views/DutyRosterGraphView.vue',
        replacement: path.join(hostSrc, 'views/adminDutyRosterGraphView.stub.vue'),
      },
      {
        find: '@admin-console-inject/workflow/DutyRosterWorkflowLoopView.vue',
        replacement: path.join(hostSrc, 'components/workflow/DutyRosterWorkflowLoopView.vue'),
      },
      {
        find: '@admin-console-inject/workflow/SelfEvolutionLoopRuntimePanel.vue',
        replacement: path.join(hostSrc, 'components/workflow/SelfEvolutionLoopRuntimePanel.vue'),
      },
      {
        find: '@admin-console-inject/employeeWorkspace/EmployeeWorkspaceLoopConsole.vue',
        replacement: path.join(hostSrc, 'components/employeeWorkspace/EmployeeWorkspaceLoopConsole.vue'),
      },
      { find: 'vue', replacement: path.join(hostRoot, 'node_modules/vue') },
      {
        find: /^@vue-office\/docx$/,
        replacement: path.join(hostRoot, 'node_modules/@vue-office/docx'),
      },
      {
        find: /^@vue-office\/pptx$/,
        replacement: path.join(hostRoot, 'node_modules/@vue-office/pptx'),
      },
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
    fs: { allow: [sunbirdRoot, hostRoot, path.resolve(hostRoot, '..')] },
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
  worker: { format: 'es' },
  optimizeDeps: {
    include: ['vue'],
    exclude: ['mermaid', '@mermaid-js/parser'],
    esbuildOptions: {
      target: 'esnext',
    },
  },
  build: {
    target: 'esnext',
    outDir: path.resolve(hostRoot, '../templates/sunbird-vue-dist'),
    emptyOutDir: true,
    assetsDir: 'assets',
    rollupOptions: {
      output: {
        chunkFileNames: 'assets/js/[name]-[hash].js',
        entryFileNames: 'assets/js/[name]-[hash].js',
      },
    },
  },
}))
