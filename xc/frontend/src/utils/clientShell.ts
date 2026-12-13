import { isAdminConsoleSpa } from '@/utils/adminConsoleUrl'

export type ClientShellId = 'admin' | 'enterprise'

/** 与后端 ``X-XCMAX-Client-Shell`` / 分壳 Cookie 对齐 */
export function resolveClientShellId(): ClientShellId {
  return isAdminConsoleSpa() ? 'admin' : 'enterprise'
}

export function clientShellRequestHeaders(): Record<string, string> {
  return { 'X-XCMAX-Client-Shell': resolveClientShellId() }
}

/** Keep a single shell value even when the caller passed a normalized Headers object. */
export function withClientShellHeaders(headers: Record<string, string>): Record<string, string> {
  const result = { ...headers }
  for (const key of Object.keys(result)) {
    if (key.toLowerCase() === 'x-xcmax-client-shell') delete result[key]
  }
  return { ...result, ...clientShellRequestHeaders() }
}
