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

function getStorage(): Storage | null {
  return typeof localStorage === 'undefined' ? null : localStorage
}

export function getAccessToken(): string {
  return getStorage()?.getItem(ACCESS_TOKEN_KEY) || ''
}

export function getRefreshToken(): string {
  return getStorage()?.getItem(REFRESH_TOKEN_KEY) || ''
}

export function setAuthTokens(tokens: { access_token?: string; refresh_token?: string } | null | undefined, sameSession = false): void {
  const storage = getStorage()
  if (!storage) return
  if (!sameSession && (tokens?.access_token || tokens?.refresh_token)) invalidateCorpReceptionOwner()
  if (tokens?.access_token) storage.setItem(ACCESS_TOKEN_KEY, tokens.access_token)
  if (tokens?.refresh_token) storage.setItem(REFRESH_TOKEN_KEY, tokens.refresh_token)
}

export function clearAuthTokens(): void {
  clearSignupSecret()
  const storage = getStorage()
  if (!storage) return
  if (getAccessToken() || getRefreshToken()) invalidateCorpReceptionOwner()
  storage.removeItem(ACCESS_TOKEN_KEY)
  storage.removeItem(REFRESH_TOKEN_KEY)
}
