import { computed, ref } from 'vue'

export type MarketLocale = 'zh-CN' | 'en-US'
export type MarketCurrency = 'CNY' | 'USD'

const LOCALE_KEY = 'xcagi_locale'
const CURRENCY_KEY = 'xcagi_currency'
const DEFAULT_CNY_PER_USD = 7.2

function normalizeLocale(raw: unknown): MarketLocale | null {
  const val = String(raw || '').trim().toLowerCase()
  if (val === 'en' || val === 'en-us' || val === 'en_us') return 'en-US'
  if (val === 'zh' || val === 'zh-cn' || val === 'zh_cn') return 'zh-CN'
  return null
}

function normalizeCurrency(raw: unknown): MarketCurrency | null {
  const val = String(raw || '').trim().toUpperCase()
  if (val === 'USD') return 'USD'
  if (val === 'CNY' || val === 'RMB') return 'CNY'
  return null
}

export function detectMarketLocale(): MarketLocale {
  if (typeof window === 'undefined') return 'zh-CN'
  try {
    const params = new URLSearchParams(window.location.search || '')
    const fromQuery = normalizeLocale(params.get('lang') || params.get('locale'))
    if (fromQuery) {
      window.localStorage.setItem(LOCALE_KEY, fromQuery)
      return fromQuery
    }
    const stored = normalizeLocale(window.localStorage.getItem(LOCALE_KEY))
    if (stored) return stored
  } catch {
    // ignore storage/URL errors in restricted contexts
  }
  return 'zh-CN'
}

export function detectMarketCurrency(locale?: MarketLocale): MarketCurrency {
  if (typeof window !== 'undefined') {
    try {
      const params = new URLSearchParams(window.location.search || '')
      const fromQuery = normalizeCurrency(params.get('currency'))
      if (fromQuery) {
        window.localStorage.setItem(CURRENCY_KEY, fromQuery)
        return fromQuery
      }
      const stored = normalizeCurrency(window.localStorage.getItem(CURRENCY_KEY))
      if (stored) return stored
    } catch {
      // ignore
    }
  }
  return (locale || detectMarketLocale()) === 'en-US' ? 'USD' : 'CNY'
}

const currentLocale = ref<MarketLocale>(detectMarketLocale())
const currentCurrency = ref<MarketCurrency>(detectMarketCurrency(currentLocale.value))

export function setMarketLocale(locale: MarketLocale, currency?: MarketCurrency): void {
  currentLocale.value = locale
  if (currency) currentCurrency.value = currency
  else currentCurrency.value = locale === 'en-US' ? 'USD' : 'CNY'
  if (typeof window !== 'undefined') {
    try {
      window.localStorage.setItem(LOCALE_KEY, locale)
      window.localStorage.setItem(CURRENCY_KEY, currentCurrency.value)
    } catch {
      // ignore
    }
  }
}

export function cnyToUsdAmount(cny: number): number {
  if (!Number.isFinite(cny) || cny <= 0) return 0
  const raw = cny / DEFAULT_CNY_PER_USD
  return raw >= 10 ? Math.round(raw) : Math.round(raw * 100) / 100
}

export function formatMoneyFromCny(cnyAmount: number, currency: MarketCurrency = currentCurrency.value): string {
  const num = Number(cnyAmount || 0)
  if (!Number.isFinite(num) || num <= 0) {
    return currentLocale.value === 'en-US' ? 'Free' : '免费'
  }
  if (currency === 'USD') {
    const usd = cnyToUsdAmount(num)
    return Number.isInteger(usd) ? `$${usd}` : `$${usd.toFixed(2)}`
  }
  return `¥${num.toFixed(2)}`
}

export function useMarketLocale() {
  const isEn = computed(() => currentLocale.value === 'en-US')
  const isUsd = computed(() => currentCurrency.value === 'USD')
  const t = (zh: string, en: string) => (isEn.value ? en : zh)
  return {
    locale: currentLocale,
    currency: currentCurrency,
    isEn,
    isUsd,
    t,
    setLocale: setMarketLocale,
    formatMoneyFromCny,
  }
}
