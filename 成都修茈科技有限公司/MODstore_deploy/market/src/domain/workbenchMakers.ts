/**
 * 统一工作台收敛为两个制作入口：AI 员工制作 / 模块制作。
 * 旧的 focus（repository / skill / workflow / code_skill / integrations / script）
 * 统一归并到「模块制作」，旧链接自动规范化为新参数。
 */

export type CreatorMode = 'employee' | 'modules'

export const CREATOR_TABS: ReadonlyArray<{ mode: CreatorMode; label: string; shortLabel: string }> = [
  { mode: 'employee', label: 'AI 员工制作', shortLabel: '员工制作' },
  { mode: 'modules', label: '模块制作', shortLabel: '模块制作' },
]

export type CreatorQueryState = {
  mode: CreatorMode
  /** 当前 query 不是规范参数，需要 replace 为 focus=employee 或 focus=modules */
  needsCanonicalRedirect: boolean
}

export function normalizeCreatorQuery(query: Record<string, unknown>): CreatorQueryState {
  const rawFocus = String(query.focus ?? '')
    .trim()
    .toLowerCase()
  const hasLegacyModuleParams = ['type', 'moduleType', 'module'].some(
    (key) => query[key] !== undefined && String(query[key] ?? '').trim() !== '',
  )

  if (rawFocus === 'employee') {
    return { mode: 'employee', needsCanonicalRedirect: hasLegacyModuleParams }
  }
  if (rawFocus === 'hybrid') {
    return { mode: 'employee', needsCanonicalRedirect: true }
  }
  if (rawFocus === 'modules') {
    return { mode: 'modules', needsCanonicalRedirect: hasLegacyModuleParams }
  }
  // 旧分类 focus 及空值/未知值统一归并到「模块制作」
  return { mode: 'modules', needsCanonicalRedirect: true }
}
