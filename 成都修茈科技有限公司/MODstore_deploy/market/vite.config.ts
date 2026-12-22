import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'
import path from 'node:path'
import { copyFileSync, cpSync, existsSync, mkdirSync, rmSync, statSync } from 'node:fs'
import { fileURLToPath } from 'node:url'

const __dirname = path.dirname(fileURLToPath(import.meta.url))

const ORT_WASM_FILES = ['ort-wasm-simd-threaded.asyncify.wasm', 'ort-wasm-simd-threaded.asyncify.mjs'] as const

/** 桌面端/管理端共用的宿主前端源码目录：市场端通过同源模块导入复用同一套页面与组件。 */
const HOST_FRONTEND_SRC = path.resolve(__dirname, '../../../xc/frontend/src')
const HOST_FRONTEND_PUBLIC = path.resolve(__dirname, '../../../xc/frontend/public')
const AT_ALIAS_EXTS = ['.ts', '.tsx', '.vue', '.js', '.mjs', '.json'] as const

function resolveAtAliasFile(basePath: string): string | null {
  if (existsSync(basePath) && statSync(basePath).isFile()) return basePath
  for (const ext of AT_ALIAS_EXTS) {
    const withExt = `${basePath}${ext}`
    if (existsSync(withExt)) return withExt
  }
  for (const ext of AT_ALIAS_EXTS) {
    const indexFile = path.join(basePath, `index${ext}`)
    if (existsSync(indexFile)) return indexFile
  }
  return null
}

/** 复制 ONNX Runtime WASM 到 dist/asr-ort/，供 Whisper Worker 用固定 URL 加载（避免 hash 文件名 404） */
function copyOrtWasmAssets() {
  return {
    name: 'copy-ort-wasm-assets',
    closeBundle() {
      const srcDir = path.resolve(__dirname, 'node_modules/onnxruntime-web/dist')
      const destDir = path.resolve(__dirname, 'dist/asr-ort')
      try {
        rmSync(destDir, { recursive: true, force: true })
      } catch {
        /* ignore */
      }
      mkdirSync(destDir, { recursive: true })
      for (const name of ORT_WASM_FILES) {
        const src = path.join(srcDir, name)
        if (!existsSync(src)) {
          console.warn(`[copy-ort-wasm] missing ${src}`)
          continue
        }
        const dest = path.join(destDir, name)
        try {
          copyFileSync(src, dest)
        } catch (err) {
          console.warn(`[copy-ort-wasm] copy failed ${name}:`, err)
        }
      }
    },
  }
}

/** 宿主 FontAwesome 样式里的字体地址是站点根绝对路径；市场端部署在 /market/ 下，改为宿主 public 相对路径交由 Vite 按 base 重写并打包。 */
function rewriteHostFontAwesomeUrls() {
  return {
    name: 'rewrite-host-font-awesome-urls',
    enforce: 'pre' as const,
    transform(code: string, id: string) {
      const cleanId = id.split('?')[0].replace(/\\/g, '/')
      if (!cleanId.endsWith('/xc/frontend/src/styles/font-awesome.bundle.css')) return null
      return {
        code: code.replaceAll("url('/font-awesome/fonts/", "url('../../public/font-awesome/fonts/"),
        map: null,
      }
    },
  }
}

/** 宿主 public 静态资源（小C头像、品牌图、启动资源等）随市场站点发布，避免 /market/ 下 404。 */
function copyHostPublicAssets() {
  return {
    name: 'copy-host-public-assets',
    closeBundle() {
      if (!existsSync(HOST_FRONTEND_PUBLIC)) return
      cpSync(HOST_FRONTEND_PUBLIC, path.resolve(__dirname, 'dist'), { recursive: true, force: true })
    },
  }
}

const apiProxyTarget = (process.env.VITE_API_PROXY_TARGET || 'http://127.0.0.1:8765').trim() || 'http://127.0.0.1:8765'
/** 宿主（桌面端/管理端）API 前缀：本地联调时可指向宿主后端；未配置时沿用市场端后端。 */
const hostApiProxyTarget = (process.env.VITE_HOST_API_PROXY_TARGET || '').trim()
const HOST_API_PREFIXES = ['/api/conversation', '/api/conversations', '/api/agent', '/api/voice', '/api/mods', '/api/workspace', '/api/planner', '/api/settings'] as const
function buildHostApiProxy() {
  if (!hostApiProxyTarget) return {}
  return {
    '/fhd-api': {
      target: hostApiProxyTarget,
      changeOrigin: true,
      ws: true,
      rewrite: (reqPath: string) => reqPath.replace(/^\/fhd-api/, '') || '/',
    },
    ...Object.fromEntries(
      HOST_API_PREFIXES.map((prefix) => [prefix, { target: hostApiProxyTarget, changeOrigin: true, ws: true }]),
    ),
  }
}

export function normalizeBase(raw: string | undefined): string {
  const t = (raw || '').trim()
  if (!t) return '/'
  const withSlash = t.endsWith('/') ? t : `${t}/`
  return withSlash.startsWith('/') ? withSlash : `/${withSlash}`
}

export default defineConfig(({ command }) => {
  const envRaw = (process.env.VITE_PUBLIC_BASE || '').trim()
  const base = command === 'build' ? normalizeBase(envRaw || '/market/') : envRaw ? normalizeBase(envRaw) : '/'

  return {
    plugins: [rewriteHostFontAwesomeUrls(), vue(), copyOrtWasmAssets(), copyHostPublicAssets()],
    base,
    assetsInclude: ['**/*.wasm'],
    resolve: {
      dedupe: ['vue', 'element-plus'],
      alias: [
        {
          find: /^@\//,
          replacement: '',
          customResolver(_updatedId: string, importer?: string) {
            const id = _updatedId.startsWith('/') ? _updatedId.slice(1) : _updatedId
            const imp = importer ? importer.replace(/\\/g, '/') : ''
            const isHostImporter = imp.includes('/xc/frontend/src/') || imp.includes('/xc/mods/')
            const base = isHostImporter ? HOST_FRONTEND_SRC : path.resolve(__dirname, 'src')
            return resolveAtAliasFile(path.join(base, id))
          },
        },
        { find: '@/constants/hostViewGlob', replacement: path.join(HOST_FRONTEND_SRC, 'constants/hostViewGlob.full.ts') },
        { find: '@/constants/modPhysicalViewGlob', replacement: path.join(HOST_FRONTEND_SRC, 'constants/modPhysicalViewGlob.full.ts') },
        { find: '@/constants/modRouteGlob', replacement: path.join(HOST_FRONTEND_SRC, 'constants/modRouteGlob.full.ts') },
        { find: '@admin-console-inject/adminHostRoutes', replacement: path.join(HOST_FRONTEND_SRC, 'router/adminHostRoutes.stub.ts') },
        { find: '@admin-console-inject/views/DutyRosterGraphView.vue', replacement: path.join(HOST_FRONTEND_SRC, 'views/adminDutyRosterGraphView.stub.vue') },
        { find: '@admin-console-inject/workflow/DutyRosterWorkflowLoopView.vue', replacement: path.join(HOST_FRONTEND_SRC, 'components/adminOnlyStub.vue') },
        { find: '@admin-console-inject/workflow/SelfEvolutionLoopRuntimePanel.vue', replacement: path.join(HOST_FRONTEND_SRC, 'components/adminOnlyStub.vue') },
        { find: '@admin-console-inject/employeeWorkspace/EmployeeWorkspaceLoopConsole.vue', replacement: path.join(HOST_FRONTEND_SRC, 'components/adminOnlyStub.vue') },
        { find: '@host', replacement: HOST_FRONTEND_SRC },
        { find: 'font-awesome/css/font-awesome.min.css', replacement: path.join(HOST_FRONTEND_SRC, 'styles/font-awesome.bundle.css') },
        { find: '@/styles', replacement: path.join(HOST_FRONTEND_SRC, 'styles') },
        { find: '@/assets', replacement: path.join(HOST_FRONTEND_SRC, 'assets') },
        { find: /^@vue-office\/docx$/, replacement: path.join(__dirname, 'node_modules/@vue-office/docx/lib/v3/index.js') },
        { find: /^@vue-office\/pptx$/, replacement: path.join(__dirname, 'node_modules/@vue-office/pptx/lib/v3/index.js') },
        { find: '@mod-frontend/xcagi-customer-service-bridge', replacement: path.resolve(__dirname, '../../../xc/mods/bridge/xcagi-customer-service-bridge/frontend') },
        { find: '@mod-views/xcagi-lan-license-bridge', replacement: path.resolve(__dirname, '../../../xc/mods/bridge/xcagi-lan-license-bridge/frontend/views') },
        { find: '@mod-views/xcagi-customer-service-bridge', replacement: path.resolve(__dirname, '../../../xc/mods/bridge/xcagi-customer-service-bridge/frontend/views') },
        { find: '@mod-views/xcagi-approval-bridge', replacement: path.resolve(__dirname, '../../../xc/mods/bridge/xcagi-approval-bridge/frontend/views') },
        { find: '@mod-views/xcagi-planner-bridge', replacement: path.resolve(__dirname, '../../../xc/mods/bridge/xcagi-planner-bridge/frontend/views') },
        { find: '@mod-views/xcagi-model-payment-bridge', replacement: path.resolve(__dirname, '../../../xc/mods/bridge/xcagi-model-payment-bridge/frontend/views') },
        { find: '@mod-views/xcagi-erp-domain-bridge', replacement: path.resolve(__dirname, '../../../xc/mods/bridge/xcagi-erp-domain-bridge/frontend/views') },
        { find: '@mod-views/xcagi-office-employee-pack-bridge', replacement: path.resolve(__dirname, '../../../xc/mods/bridge/xcagi-office-employee-pack-bridge/frontend/views') },
        { find: '@mod-views/xcagi-workflow-visualization-bridge', replacement: path.resolve(__dirname, '../../../xc/mods/bridge/xcagi-workflow-visualization-bridge/frontend/views') },
        { find: '@mod-views/xcagi-core-workflow-employees', replacement: path.resolve(__dirname, '../../../xc/mods/bridge/xcagi-workflow-visualization-bridge/frontend/views') },
        { find: /^vue-router$/, replacement: path.join(__dirname, 'node_modules/vue-router') },
        { find: /^pinia$/, replacement: path.join(__dirname, 'node_modules/pinia') },
        { find: /^element-plus$/, replacement: path.join(__dirname, 'node_modules/element-plus') },
        { find: /^vue-i18n$/, replacement: path.join(__dirname, 'node_modules/vue-i18n') },
        { find: /^xlsx$/, replacement: path.join(__dirname, 'node_modules/xlsx') },
        { find: /^@vue-flow\/core$/, replacement: path.join(__dirname, 'node_modules/@vue-flow/core') },
        { find: /^@vue-flow\/background$/, replacement: path.join(__dirname, 'node_modules/@vue-flow/background') },
        { find: /^@vue-flow\/controls$/, replacement: path.join(__dirname, 'node_modules/@vue-flow/controls') },
        { find: /^@vue-flow\/minimap$/, replacement: path.join(__dirname, 'node_modules/@vue-flow/minimap') },
      ],
    },
    build: {
      emptyOutDir: true,
      assetsInlineLimit: 0,
      // Most >500 kB chunks are lazy-loaded diagram/rendering libraries
      // (mermaid/cytoscape/katex/html2canvas). Keep deploy logs focused on
      // unexpected regressions rather than known on-demand payloads.
      chunkSizeWarningLimit: 900,
      rollupOptions: {
        output: {
          manualChunks(id: string): string | undefined {
            if (id.includes('node_modules')) {
              if (id.includes('/vue/') || id.includes('/vue-router/') || id.includes('/pinia/')) {
                return 'vue-vendor'
              }
              if (id.includes('/@vue-flow/')) {
                return 'vue-flow'
              }
              if (id.includes('/cytoscape/')) {
                return 'diagram-cytoscape'
              }
              if (id.includes('/katex/')) {
                return 'diagram-katex'
              }
              if (id.includes('/html2canvas/')) {
                return 'capture-html2canvas'
              }
              if (id.includes('/@dagrejs/dagre/')) {
                return 'layout-dagre'
              }
              if (id.includes('/lodash-es/') || id.includes('/lodash/')) {
                return 'lodash-vendor'
              }
              if (id.includes('/@huggingface/') || id.includes('/onnxruntime-web/')) {
                return 'asr-whisper'
              }
            }
            return undefined
          },
        },
      },
    },
    server: {
      fs: { allow: [__dirname, HOST_FRONTEND_SRC, HOST_FRONTEND_PUBLIC, path.resolve(__dirname, '../../../xc/mods')] },
      port: 5176,
      proxy: {
        ...buildHostApiProxy(),
        '/api': {
          target: apiProxyTarget,
          changeOrigin: true,
          ws: true,
        },
        '/v1': {
          target: apiProxyTarget,
          changeOrigin: true,
        },
        '/dev-docs': {
          target: apiProxyTarget,
          changeOrigin: true,
        },
        '/hf-hub': {
          target: 'https://huggingface.co',
          changeOrigin: true,
          rewrite: (p) => p.replace(/^\/market\/hf-hub|^\/hf-hub/, ''),
        },
      },
    },
  }
})
