import { defineConfig } from 'vitest/config'
import vue from '@vitejs/plugin-vue'
import path from 'node:path'
import { existsSync, statSync } from 'node:fs'
import { fileURLToPath } from 'node:url'

const __dirname = path.dirname(fileURLToPath(import.meta.url))
const HOST_FRONTEND_SRC = path.resolve(__dirname, '../../../xc/frontend/src')
const AT_ALIAS_EXTS = ['.ts', '.tsx', '.vue', '.js', '.mjs', '.json']
function resolveAtAliasFile(basePath: string): string | null {
  if (existsSync(basePath) && statSync(basePath).isFile()) return basePath
  for (const ext of AT_ALIAS_EXTS) {
    const withExt = basePath + ext
    if (existsSync(withExt)) return withExt
  }
  for (const ext of AT_ALIAS_EXTS) {
    const indexFile = path.join(basePath, `index${ext}`)
    if (existsSync(indexFile)) return indexFile
  }
  return null
}

export default defineConfig({
  plugins: [vue()],
  server: {
    fs: {
      allow: [
        __dirname,
        HOST_FRONTEND_SRC,
        path.resolve(__dirname, '../../../xc/frontend/src/assets/avatars/employees'),
        path.resolve(__dirname, '../../../xc/frontend/src/assets/system-mod-icons'),
        path.resolve(__dirname, '../../../xc/frontend/public/ai-butler-female-avatar-v1.png'),
        path.resolve(__dirname, '../../../xc/frontend/public/ai-butler-female-avatar-v1.png?url'),
        path.resolve(__dirname, '../../../xc/frontend/public/ai-butler-male-avatar-v1.jpg'),
        path.resolve(__dirname, '../../../xc/frontend/public/ai-butler-male-avatar-v1.jpg?url'),
      ],
    },
  },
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
      { find: '@host', replacement: HOST_FRONTEND_SRC },
    ],
  },
  test: {
    environment: 'happy-dom',
    server: { deps: { inline: [/vue-element-plus-x/, /x-sender/, /reka-ui/, /xc\/frontend/, /xc\/mods/] } },
    globals: true,
    setupFiles: ['./src/test/setup.ts'],
    include: ['src/**/*.test.ts', 'src/**/*.spec.ts'],
    exclude: ['src/e2e/**', 'dist/**', 'node_modules/**'],
    coverage: {
      provider: 'v8',
      reporter: ['text', 'html', 'json-summary'],
      reportsDirectory: './coverage',
      include: ['src/**/*.{ts,vue}'],
      exclude: [
        'src/main.ts',
        'src/**/*.d.ts',
        'src/test/**',
        'src/e2e/**',
        // 独立的“客来来”React/Electron 工作区自带 package.json 与测试配置，
        // 不属于 Market 的 Vite 产物，不能混入 Market 覆盖率分母。
        'src/domain/客来来/**',
        'src/**/*.test.ts',
        'src/**/*.spec.ts',
      ],
      // 全量行为测试拉到基线后，用整数下限锁住回归。
      // 2026-09-02 实测（大文件拆分 +482 函数摊薄后回落，分支覆盖在 56.99–57.01 间抖动）：
      // 73.76–73.79 / 56.99–57.01 / 65.66 / 76.36–76.40，
      // 按整数下限重设为 73 / 56 / 65 / 76，只升不降。
      thresholds: {
        statements: 73,
        branches: 56,
        functions: 65,
        lines: 76,
        'src/application/paymentApi.ts': {
          statements: 80,
          branches: 70,
          functions: 80,
          lines: 80,
        },
      },
    },
  },
})
