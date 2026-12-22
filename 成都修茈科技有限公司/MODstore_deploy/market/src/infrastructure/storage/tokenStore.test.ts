import { describe, expect, it, vi } from 'vitest'
import {
  ACCESS_TOKEN_KEY,
  DESKTOP_MARKET_ACCESS_TOKEN_KEY,
  DESKTOP_MARKET_REFRESH_TOKEN_KEY,
  MARKET_TOKEN_OWNER_KEY,
  MARKET_USER_JSON_KEY,
  REFRESH_TOKEN_KEY,
  clearAuthTokens,
  getAccessToken,
  getRefreshToken,
  marketSessionOwner,
  persistMarketSessionUser,
  setAuthTokens,
} from './tokenStore'

describe('tokenStore', () => {
  it('stores and clears access and refresh tokens', () => {
    setAuthTokens({ access_token: 'access-1', refresh_token: 'refresh-1' })

    expect(getAccessToken()).toBe('access-1')
    expect(getRefreshToken()).toBe('refresh-1')
    expect(localStorage.getItem(ACCESS_TOKEN_KEY)).toBe('access-1')
    expect(localStorage.getItem(REFRESH_TOKEN_KEY)).toBe('refresh-1')

    clearAuthTokens()

    expect(getAccessToken()).toBe('')
    expect(getRefreshToken()).toBe('')
  })

  it('ignores missing token fields', () => {
    setAuthTokens(null)
    setAuthTokens({})

    expect(getAccessToken()).toBe('')
    expect(getRefreshToken()).toBe('')
  })

  it('only sets access_token when refresh_token is missing', () => {
    clearAuthTokens()
    setAuthTokens({ access_token: 'only-access' })
    expect(getAccessToken()).toBe('only-access')
    expect(getRefreshToken()).toBe('')
  })

  it('only sets refresh_token when access_token is missing', () => {
    clearAuthTokens()
    setAuthTokens({ refresh_token: 'only-refresh' })
    expect(getAccessToken()).toBe('')
    expect(getRefreshToken()).toBe('only-refresh')
  })

  it('does not set empty string tokens', () => {
    clearAuthTokens()
    localStorage.setItem(ACCESS_TOKEN_KEY, 'existing')
    setAuthTokens({ access_token: '', refresh_token: '' })
    expect(getAccessToken()).toBe('existing')
  })

  it('does not set undefined tokens', () => {
    clearAuthTokens()
    setAuthTokens({
      access_token: undefined as UnsafeTestValue,
      refresh_token: undefined as UnsafeTestValue,
    })
    expect(getAccessToken()).toBe('')
    expect(getRefreshToken()).toBe('')
  })

  it('getAccessToken returns empty string when no token', () => {
    clearAuthTokens()
    expect(getAccessToken()).toBe('')
  })

  it('getRefreshToken returns empty string when no token', () => {
    clearAuthTokens()
    expect(getRefreshToken()).toBe('')
  })

  it('mirrors tokens into the desktop shared keys and clears them together', () => {
    clearAuthTokens()
    setAuthTokens({ access_token: 'shared-access', refresh_token: 'shared-refresh' })

    expect(localStorage.getItem(DESKTOP_MARKET_ACCESS_TOKEN_KEY)).toBe('shared-access')
    expect(localStorage.getItem(DESKTOP_MARKET_REFRESH_TOKEN_KEY)).toBe('shared-refresh')

    clearAuthTokens()
    expect(localStorage.getItem(DESKTOP_MARKET_ACCESS_TOKEN_KEY)).toBeNull()
    expect(localStorage.getItem(DESKTOP_MARKET_REFRESH_TOKEN_KEY)).toBeNull()
  })

  it('reads a desktop-login session when only the shared key exists', () => {
    clearAuthTokens()
    localStorage.setItem(DESKTOP_MARKET_ACCESS_TOKEN_KEY, 'desktop-access')
    localStorage.setItem(DESKTOP_MARKET_REFRESH_TOKEN_KEY, 'desktop-refresh')

    expect(getAccessToken()).toBe('desktop-access')
    expect(getRefreshToken()).toBe('desktop-refresh')
    clearAuthTokens()
  })

  it('persists the shared account snapshot and owner key for desktop handoff', () => {
    clearAuthTokens()
    setAuthTokens({ access_token: 'snap-access' })
    persistMarketSessionUser({ id: 7, username: 'alice', email: 'a@example.com', is_admin: false })

    expect(JSON.parse(localStorage.getItem(MARKET_USER_JSON_KEY) || '{}')).toMatchObject({ id: 7, username: 'alice' })
    expect(localStorage.getItem(MARKET_TOKEN_OWNER_KEY)).toBe(marketSessionOwner({ id: 7, username: 'alice', is_admin: false }))
    expect(localStorage.getItem(MARKET_TOKEN_OWNER_KEY)).toBe('["enterprise",null,"7",null,"alice"]')

    clearAuthTokens()
    expect(localStorage.getItem(MARKET_USER_JSON_KEY)).toBeNull()
    expect(localStorage.getItem(MARKET_TOKEN_OWNER_KEY)).toBeNull()
  })

  it('is safe when localStorage is unavailable', () => {
    const descriptor = Object.getOwnPropertyDescriptor(globalThis, 'localStorage')
    vi.stubGlobal('localStorage', undefined)

    expect(getAccessToken()).toBe('')
    expect(getRefreshToken()).toBe('')
    expect(() => setAuthTokens({ access_token: 'access-1', refresh_token: 'refresh-1' })).not.toThrow()
    expect(() => clearAuthTokens()).not.toThrow()

    if (descriptor) {
      Object.defineProperty(globalThis, 'localStorage', descriptor)
    } else {
      vi.unstubAllGlobals()
    }
  })
})
