/** 宿主 API 基址：生产走同源 /fhd-api 反代，开发可经 VITE_HOST_API_BASE 指定。 */
export function hostApiBase(): string {
  const explicit = String((import.meta.env.VITE_HOST_API_BASE as string | undefined) || '').trim()
  if (explicit) return explicit
  return import.meta.env.PROD ? '/fhd-api' : ''
}

/**
 * 统一账户体系：市场端登录/注册成功后，同步建立宿主（FHD）会话 Cookie，
 * 使市场域名下的宿主同源页面（ChatView、员工空间、设置）可直接调用 /fhd-api 接口。
 */
export async function establishHostSession(username: string, password: string): Promise<void> {
  const base = hostApiBase()
  if (!base || typeof fetch === 'undefined' || !username || !password) return
  try {
    await fetch(`${base}/api/auth/login`, {
      method: 'POST',
      credentials: 'include',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ username, password, account_kind: 'enterprise' }),
    })
  } catch {
    /* 宿主会话同步失败不影响市场端已成功的登录，后续以接口鉴权结果为准 */
  }
}

/** 邮箱验证码登录同步宿主会话：宿主提供对应接口时自动建立 Cookie，未提供（404）时静默跳过。 */
export async function establishHostSessionWithCode(email: string, code: string): Promise<void> {
  const base = hostApiBase()
  if (!base || typeof fetch === 'undefined' || !email || !code) return
  try {
    const res = await fetch(`${base}/api/auth/login-with-code`, {
      method: 'POST',
      credentials: 'include',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ email, code }),
    })
    if (!res.ok) return
  } catch {
    /* 宿主会话同步失败不影响市场端已成功的登录 */
  }
}
