import { createI18n } from 'vue-i18n'
import { enUSMessages, zhCNMessages } from './locales/messages'

const LOCALE_KEY = 'xcagi_locale'

export function detectLocale(): 'zh-CN' | 'en-US' {
  if (typeof window === 'undefined') return 'zh-CN'
  try {
    const params = new URLSearchParams(window.location.search || '')
    const rawParam = (params.get('lang') || params.get('locale') || '').trim().toLowerCase()
    if (rawParam === 'en' || rawParam === 'en-us' || rawParam === 'en_us') {
      window.localStorage.setItem(LOCALE_KEY, 'en-US')
      return 'en-US'
    }
    if (rawParam === 'zh' || rawParam === 'zh-cn' || rawParam === 'zh_cn') {
      window.localStorage.setItem(LOCALE_KEY, 'zh-CN')
      return 'zh-CN'
    }
  } catch {
    // ignore URL/storage access errors
  }
  const stored = window.localStorage.getItem(LOCALE_KEY)
  if (stored === 'en-US' || stored === 'zh-CN') return stored
  // XCAGI 桌面端以中文业务模块为主。不要仅因操作系统是英文就把通用控件
  // 自动切成英文，否则会出现中文业务内容 + 英文按钮的割裂体验。
  // 用户仍可在设置中显式切换并持久化英文（或通过 ?lang=en-US 链接直达）。
  return 'zh-CN'
}

export const i18n = createI18n({
  legacy: false,
  locale: detectLocale(),
  fallbackLocale: 'zh-CN',
  messages: {
    'zh-CN': zhCNMessages,
    'en-US': enUSMessages,
  },
})

export function setAppLocale(locale: 'zh-CN' | 'en-US') {
  i18n.global.locale.value = locale
  if (typeof window !== 'undefined') {
    window.localStorage.setItem(LOCALE_KEY, locale)
  }
}

export default i18n
