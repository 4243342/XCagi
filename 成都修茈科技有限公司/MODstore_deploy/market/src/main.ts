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

captureBrowserHandoff()
bootstrapWorkbenchThemeFromStorage()
void bootstrapHostConfig()

const app = createApp(App)
app.use(createPinia())
app.use(router)
app.use(createModstoreI18n())
app.use(hostI18n)
app.mount('#app')
