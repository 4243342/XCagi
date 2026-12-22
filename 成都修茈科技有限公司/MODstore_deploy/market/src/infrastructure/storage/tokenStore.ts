import { invalidateCorpReceptionOwner } from './corpReceptionBoundary'

import { shallowRef } from 'vue'

// Limited to this signup tab. Never serialize initial passwords into browser storage.
export const signupSecret = shallowRef<{ owner: number; password: string } | null>(null)
let expires: ReturnType<typeof setTimeout> | undefined
export function clearSignupSecret() {
  clearTimeout(expires)
  signupSecret.value = null
}
export function rememberSignupSecret(owner: number, password: string) {
  clearSignupSecret()
  if (!Number.isSafeInteger(owner) || owner <= 0) return
  signupSecret.value = { owner, password }
  expires = setTimeout(clearSignupSecret, 15 * 60_000)
}

export const ACCESS_TOKEN_KEY = 'modstore_token'
export const REFRESH_TOKEN_KEY = 'modstore_refresh_token'
/** 桌面端（xc/frontend）使用的同一套市场会话键：两端共享同一登录态，避免各自维护一份令牌。 */
export const DESKTOP_MARKET_ACCESS_TOKEN_KEY = 'xcagi_market_access_token'
export const DESKTOP_MARKET_REFRESH_TOKEN_KEY = 'xcagi_market_refresh_token'
export const MARKET_USER_JSON_KEY = 'xcagi_market_user_json'
export const MARKET_TOKEN_OWNER_KEY = 'xcagi_market_token_owner'

function getStorage(): Storage | null {
  return typeof localStorage === 'undefined' ? null : localStorage
}

export function getAccessToken(): string {
  const storage = getStorage()
  if (!storage) return ''
  return storage.getItem(DESKTOP_MARKET_ACCESS_TOKEN_KEY) || storage.getItem(ACCESS_TOKEN_KEY) || ''
}

export function getRefreshToken(): string {
  const storage = getStorage()
  if (!storage) return ''
  return storage.getItem(DESKTOP_MARKET_REFRESH_TOKEN_KEY) || storage.getItem(REFRESH_TOKEN_KEY) || ''
}

export function setAuthTokens(tokens: { access_token?: string; refresh_token?: string } | null | undefined, sameSession = false): void {
  const storage = getStorage()
  if (!storage) return
  if (!sameSession && (tokens?.access_token || tokens?.refresh_token)) invalidateCorpReceptionOwner()
  if (tokens?.access_token) {
    storage.setItem(ACCESS_TOKEN_KEY, tokens.access_token)
    storage.setItem(DESKTOP_MARKET_ACCESS_TOKEN_KEY, tokens.access_token)
  }
  if (tokens?.refresh_token) {
    storage.setItem(REFRESH_TOKEN_KEY, tokens.refresh_token)
    storage.setItem(DESKTOP_MARKET_REFRESH_TOKEN_KEY, tokens.refresh_token)
  }
}

/** 与桌面端 marketAccountOwner() 一致的归属键：同一市场账号在两端得到相同 owner。 */
export function marketSessionOwner(user: { id?: number | string | null; username?: string | null; is_admin?: boolean } | null | undefined): string {
  const id = user?.id === null || user?.id === undefined ? null : String(user.id).trim() || null
  const username = typeof user?.username === 'string' ? user.username.trim() : ''
  const accountKind = user?.is_admin ? 'admin' : 'enterprise'
  return JSON.stringify([accountKind, null, id, null, username])
}

/** 登录/刷新后写入统一账号快照，供桌面端读取同一登录态。 */
export function persistMarketSessionUser(
  user: { id?: number | string | null; username?: string | null; email?: string | null; is_admin?: boolean } | null | undefined,
): void {
  const storage = getStorage()
  if (!storage || !user) return
  try {
    storage.setItem(MARKET_USER_JSON_KEY, JSON.stringify(user))
    if (getAccessToken()) storage.setItem(MARKET_TOKEN_OWNER_KEY, marketSessionOwner(user))
  } catch {
    /* 私有模式下存储可能不可用，不阻塞登录态 */
  }
}

export function clearAuthTokens(): void {
  clearSignupSecret()
  const storage = getStorage()
  if (!storage) return
  if (getAccessToken() || getRefreshToken()) invalidateCorpReceptionOwner()
  storage.removeItem(ACCESS_TOKEN_KEY)
  storage.removeItem(REFRESH_TOKEN_KEY)
  storage.removeItem(DESKTOP_MARKET_ACCESS_TOKEN_KEY)
  storage.removeItem(DESKTOP_MARKET_REFRESH_TOKEN_KEY)
  storage.removeItem(MARKET_USER_JSON_KEY)
  storage.removeItem(MARKET_TOKEN_OWNER_KEY)
}
