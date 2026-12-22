/**
 * 统一工作台收敛为两个制作入口：AI 员工制作 / 模块制作。
 * 旧的 focus（repository / skill / workflow / code_skill / integrations / script）
 * 统一归并到「模块制作」下的模块类型，保留旧链接可用并自动规范化为新参数。
 */

export type CreatorMode = 'employee' | 'modules'
export type ModuleType = 'script' | 'code_skill' | 'integrations' | 'workflow' | 'repository'

export const CREATOR_TABS: ReadonlyArray<{ mode: CreatorMode; label: string; shortLabel: string }> = [
  { mode: 'employee', label: 'AI 员工制作', shortLabel: '员工制作' },
  { mode: 'modules', label: '模块制作', shortLabel: '模块制作' },
]

export const MODULE_TYPE_TABS: ReadonlyArray<{ type: ModuleType; label: string }> = [
  { type: 'script', label: '脚本工作流' },
  { type: 'code_skill', label: '代码技能' },
  { type: 'integrations', label: 'API 连接器' },
  { type: 'workflow', label: 'Skill 组' },
  { type: 'repository', label: 'Mod 库' },
]

export const DEFAULT_MODULE_TYPE: ModuleType = 'repository'

const MODULE_TYPES = new Set<string>(MODULE_TYPE_TABS.map((t) => t.type))

const LEGACY_FOCUS_TO_MODULE_TYPE: Record<string, ModuleType> = {
  repository: 'repository',
  workflow: 'workflow',
  skill: 'workflow',
  code_skill: 'code_skill',
  integrations: 'integrations',
  script: 'script',
}

export function isModuleType(raw: unknown): raw is ModuleType {
  return typeof raw === 'string' && MODULE_TYPES.has(raw)
}

export type CreatorQueryState = {
  mode: CreatorMode
  moduleType: ModuleType
  /** 当前 query 不是规范参数，需要 replace 为 focus=employee 或 focus=modules&type=... */
  needsCanonicalRedirect: boolean
}

export function normalizeCreatorQuery(query: Record<string, unknown>): CreatorQueryState {
  const rawFocus = String(query.focus ?? '')
    .trim()
    .toLowerCase()
  const rawType = String(query.type ?? query.moduleType ?? '')
    .trim()
    .toLowerCase()

  if (rawFocus === 'employee') {
    return { mode: 'employee', moduleType: DEFAULT_MODULE_TYPE, needsCanonicalRedirect: rawType !== '' }
  }
  if (rawFocus === 'hybrid') {
    return { mode: 'employee', moduleType: DEFAULT_MODULE_TYPE, needsCanonicalRedirect: true }
  }
  if (rawFocus === 'modules') {
    if (isModuleType(rawType)) {
      return { mode: 'modules', moduleType: rawType, needsCanonicalRedirect: false }
    }
    return { mode: 'modules', moduleType: DEFAULT_MODULE_TYPE, needsCanonicalRedirect: rawType !== '' }
  }
  const legacyType = LEGACY_FOCUS_TO_MODULE_TYPE[rawFocus]
  if (legacyType) {
    return { mode: 'modules', moduleType: legacyType, needsCanonicalRedirect: true }
  }
  if (rawFocus === 'module' || rawFocus === '') {
    const t = isModuleType(rawType) ? rawType : DEFAULT_MODULE_TYPE
    return { mode: 'modules', moduleType: t, needsCanonicalRedirect: true }
  }
  // 未知 focus 回落到模块制作默认类型
  return { mode: 'modules', moduleType: DEFAULT_MODULE_TYPE, needsCanonicalRedirect: true }
}
