import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'
import path from 'node:path'
import { copyFileSync, existsSync, mkdirSync, rmSync, statSync } from 'node:fs'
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

/**
 * 宿源源码文件内部使用 `@/...` 指向 xc/frontend/src；市场端自身仍用 `@/` 指向 market/src。
 * 按 importer 是否位于宿主源码目录区分解析，避免两端 `@` 别名冲突。
 */
function hostFrontendAtAliasPlugin() {
  const marker = '/xc/frontend/src/'
  return {
    name: 'xcmax-host-frontend-at-alias',
    enforce: 'pre' as const,
    resolveId(source: string, importer?: string) {
      if (!importer || !source.startsWith('@/')) return null
      if (!importer.replace(/\\/g, '/').includes(marker)) return null
      return resolveAtAliasFile(path.join(HOST_FRONTEND_SRC, source.slice(2)))
    },
  }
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

const apiProxyTarget = (process.env.VITE_API_PROXY_TARGET || 'http://127.0.0.1:8765').trim() || 'http://127.0.0.1:8765'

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
    plugins: [hostFrontendAtAliasPlugin(), vue(), copyOrtWasmAssets()],
    base,
    assetsInclude: ['**/*.wasm'],
    resolve: {
      dedupe: ['vue', 'element-plus'],
      alias: {
        '@/constants/hostViewGlob': path.join(HOST_FRONTEND_SRC, 'constants/hostViewGlob.full.ts'),
        '@/constants/modPhysicalViewGlob': path.join(HOST_FRONTEND_SRC, 'constants/modPhysicalViewGlob.full.ts'),
        '@/constants/modRouteGlob': path.join(HOST_FRONTEND_SRC, 'constants/modRouteGlob.full.ts'),
        '@admin-console-inject/adminHostRoutes': path.join(HOST_FRONTEND_SRC, 'router/adminHostRoutes.stub.ts'),
        '@admin-console-inject/views/DutyRosterGraphView.vue': path.join(HOST_FRONTEND_SRC, 'views/adminDutyRosterGraphView.stub.vue'),
        '@admin-console-inject/workflow/DutyRosterWorkflowLoopView.vue': path.join(HOST_FRONTEND_SRC, 'components/adminOnlyStub.vue'),
        '@admin-console-inject/workflow/SelfEvolutionLoopRuntimePanel.vue': path.join(HOST_FRONTEND_SRC, 'components/adminOnlyStub.vue'),
        '@admin-console-inject/employeeWorkspace/EmployeeWorkspaceLoopConsole.vue': path.join(HOST_FRONTEND_SRC, 'components/adminOnlyStub.vue'),
        '@host': HOST_FRONTEND_SRC,
        '@': path.resolve(__dirname, 'src'),
      },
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
