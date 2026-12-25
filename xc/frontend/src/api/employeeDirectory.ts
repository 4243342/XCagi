import { readWithDeadline } from '@/utils/readDeadline'
import { apiFetch, getActiveExtensionModHeaders, getClientModsUiOffHeader } from '@/utils/apiBase'
import { hasKnownEnterpriseSession } from '@/utils/authSessionCache'
import { productReadScopeKey } from '@/utils/productReadAccountScope'

/** 统一员工目录行：后端按当前会话与 manifest 可见性返回的可用员工。 */
export type DirectoryEmployee = {
  pack_id: string
  label: string
  description: string
  /** manifest identity.area，如 craft-workshop */
  area: string
  /** 区域中文名，如「制作车间」；无映射时为空 */
  department: string
  enterprise_layer?: string
  runtime_ok: boolean
  /** 仅提示词、无本地 Python 运行时的对话型员工 */
  prompt_only: boolean
  runtime_kind: 'direct_python' | 'prompt_only'
  management_employee?: boolean
  management_skills?: { id: string; label: string }[]
  handlers: string[]
}

let cached: { scope: string; rows: DirectoryEmployee[] } | null = null
let requestGeneration = 0
let pending: { scope: string; promise: Promise<DirectoryEmployee[]> } | null = null

export function employeeDirectoryScope(): string {
  return productReadScopeKey(JSON.stringify([getActiveExtensionModHeaders(), getClientModsUiOffHeader()]))
}

// Keep the deadline through body consumption. An abandoned reader must never update the cache.
async function readDirectory(): Promise<{ success?: boolean; data?: { employees?: DirectoryEmployee[]; count?: number } }> {
  return readWithDeadline(async signal => {
    const res = await apiFetch('/api/platform-shell/employee-directory', { cache: 'no-store', signal })
    if (!res.ok) throw new Error(`employee-directory HTTP ${res.status}`)
    return res.json()
  }, 10_000, '读取员工目录超时，请重新同步')
}

function usableEmployee(row: DirectoryEmployee): boolean {
  return typeof row?.pack_id === 'string' && !!row.pack_id && row.pack_id === row.pack_id.trim()
    && typeof row.label === 'string' && !!row.label.trim()
    && (row.runtime_ok === undefined || typeof row.runtime_ok === 'boolean')
    && (row.prompt_only === undefined || typeof row.prompt_only === 'boolean')
    && !(row.runtime_ok && (row.prompt_only || row.runtime_kind === 'prompt_only'))
    && (row.management_skills === undefined || (Array.isArray(row.management_skills)
      && row.management_skills.every(skill => typeof skill?.id === 'string' && !!skill.id.trim()
        && typeof skill.label === 'string' && !!skill.label.trim())))
}

/** 拉取统一员工目录；智能对话 / 员工工作台 / 信息形象共用。 */
export async function fetchEmployeeDirectory(options?: { force?: boolean }): Promise<DirectoryEmployee[]> {
  if (!hasKnownEnterpriseSession()) return []
  const scope = employeeDirectoryScope()
  if (cached?.scope === scope && !options?.force) return cached.rows
  if (pending?.scope === scope) return pending.promise
  const generation = ++requestGeneration
  const promise = (async () => {
    const body = await readDirectory()
    if (scope !== employeeDirectoryScope() || generation !== requestGeneration) throw new Error('员工目录上下文已变更，请重试')
    const rows = body?.data?.employees
    const count = body?.data?.count
    if (body?.success !== true || !Array.isArray(rows) || (count !== undefined && count !== rows.length)) {
      throw new Error('员工目录响应无效，请重试')
    }
    // Count all copies before validation so a damaged duplicate cannot decide the target.
    const copies = new Map<string, number>()
    for (const row of rows) {
      if (typeof row?.pack_id !== 'string') continue
      const id = row.pack_id.trim()
      copies.set(id, (copies.get(id) ?? 0) + 1)
    }
    const usable = rows.filter(row => usableEmployee(row) && copies.get(row.pack_id) === 1)
    if (rows.length && !usable.length) throw new Error('员工目录响应无效，请重试')
    cached = usable.length === rows.length ? { scope, rows: usable } : null
    return usable
  })()
  pending = { scope, promise }
  try { return await promise } finally { if (pending?.promise === promise) pending = null }
}

export function invalidateEmployeeDirectoryCache(): void {
  cached = null
  requestGeneration++
  pending = null
}
