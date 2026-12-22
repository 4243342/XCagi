import { captureBrowserHandoff } from './infrastructure/storage/fhdMarketHandoff'
import { createApp } from 'vue'
import { createPinia } from 'pinia'
import App from './App.vue'
import router from './router/index.ts'
import { createModstoreI18n } from './i18n'
import hostI18n from '@host/i18n'
import './style.css'
import './interaction-surfaces.css'
import './host-styles'
import { bootstrapHostConfig } from './stores/hostConfig'
import { bootstrapWorkbenchThemeFromStorage } from './utils/personalSettings'

// 宿主同源页面（ChatView / 员工空间 / 设置）统一走宿主 API 前缀；市场端自有接口仍走同源 /api
const HOST_API_BASE = String((import.meta.env.VITE_HOST_API_BASE as string | undefined) || '').trim() || (import.meta.env.PROD ? '/fhd-api' : '')
if (HOST_API_BASE && typeof window !== 'undefined' && !(window as Window & { __XCMAX_API_BASE__?: string }).__XCMAX_API_BASE__) {
  ;(window as Window & { __XCMAX_API_BASE__?: string }).__XCMAX_API_BASE__ = HOST_API_BASE
}

captureBrowserHandoff()
bootstrapWorkbenchThemeFromStorage()
void bootstrapHostConfig()

const app = createApp(App)
app.use(createPinia())
app.use(router)
app.use(createModstoreI18n())
app.use(hostI18n)
app.mount('#app')
