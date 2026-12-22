/**
 * Shared intent detection and real-catalog matching helpers for the
 * converged 「智能对话」 AI market surface.
 *
 * Strictly deterministic and grounded in actual catalog items:
 * never fabricates products, prices, or capabilities.
 */

export type MarketChatIntent = 'make' | 'find'

export interface MarketChatStarter {
  label: string
  prompt: string
  intent: MarketChatIntent
}

export const MARKET_CHAT_STARTERS: readonly MarketChatStarter[] = [
  {
    label: '考勤与人事',
    prompt: '帮我找考勤和人事相关员工',
    intent: 'find',
  },
  {
    label: '单据与表格',
    prompt: '找处理单据和 Excel 报表的员工',
    intent: 'find',
  },
  {
    label: '生产与质量',
    prompt: '找生产质量和设备维护员工',
    intent: 'find',
  },
  {
    label: '制作新员工',
    prompt: '帮我制作一个新的 AI 员工',
    intent: 'make',
  },
] as const

const MAKE_VERB_RE =
  /(?:做|制作|创建|新建|生成|定制|搭建|开发|造|写)(?:一个|个|位|名|套|台)?/
const MAKE_TARGET_RE = /(?:员工|客服|助手|助理|专员|分析师|顾问|机器人|agent)/i

const SYNONYM_GROUPS: readonly (readonly string[])[] = [
  ['考勤', '人事', '排班', '请假', '迟到', '工时', '缺卡', 'hr'],
  ['单据', 'excel', 'xlsx', '表格', '报表', '导出', 'csv', 'word', 'pdf'],
  ['售后', '客服', '退款', '退换', '投诉', '物流', '订单'],
  ['质量', 'spc', '8d', 'iso', 'iso9001', '品控', '良率', '检验', '隐患'],
  ['设备', '维护', '预测性', 'oee', '巡检', '维修', '停机', '生产', 'bom'],
  ['销售', '客户', '跟进', '报价', '询盘', '商机', 'crm'],
  ['财务', '预算', '对账', '发票', '报销', '核算', '成本', '税务'],
  ['库存', '仓库', '出入库', '盘点', '采购', '供应商', '进销存'],
]

const STOP_WORDS = [
  '帮我找',
  '帮我查',
  '帮我推荐',
  '帮我',
  '我想找',
  '想找',
  '有没有',
  '找一下',
  '查一下',
  '推荐',
  '相关',
  '的',
  '员工',
  '助手',
  '助理',
  '模块',
  '一个',
  '一下',
  '处理',
  '管理',
  '和',
  '与',
  '及',
  '或',
]

export function detectMarketChatIntent(raw: string): MarketChatIntent {
  const text = String(raw || '').trim()
  if (!text) return 'find'
  if (MAKE_VERB_RE.test(text) && MAKE_TARGET_RE.test(text)) {
    // Exclude "帮我找..." or "帮我查..." queries that merely contain "助手/员工".
    if (/^(?:帮我|请)?(?:找|查|搜|推荐)/.test(text) && !/(?:做|制作|创建|新建|生成|定制|搭建)/.test(text)) {
      return 'find'
    }
    return 'make'
  }
  return 'find'
}

export function extractCatalogTerms(raw: string): string[] {
  let cleaned = String(raw || '').toLowerCase().trim()
  if (!cleaned) return []
  for (const w of STOP_WORDS) {
    cleaned = cleaned.split(w).join(' ')
  }
  const tokens = cleaned
    .split(/[\s,，。、；;：:!?！？/|+]+/)
    .map((s) => s.trim())
    .filter((s) => s.length >= 2 || /^[a-z0-9]$/i.test(s))

  const expanded = new Set<string>(tokens)
  for (const tok of tokens) {
    for (const group of SYNONYM_GROUPS) {
      if (group.some((kw) => tok.includes(kw) || kw.includes(tok))) {
        for (const kw of group) expanded.add(kw)
      }
    }
  }
  return Array.from(expanded)
}

export interface SearchableCatalogItem {
  id?: string | number
  pkg_id?: string
  name?: string
  description?: string
  industry?: string
}

export function rankMarketCatalogMatches<T extends SearchableCatalogItem>(
  rawQuery: string,
  items: readonly T[],
  limit = 6,
): { matches: T[]; total: number; terms: string[] } {
  const query = String(rawQuery || '').trim().toLowerCase()
  if (!query || !items.length) return { matches: [], total: 0, terms: [] }

  const terms = extractCatalogTerms(query)
  const rawTokens = query
    .split(/[\s,，。、；;：:!?！？/|+]+/)
    .map((s) => s.trim())
    .filter(Boolean)

  const scored: Array<{ item: T; score: number }> = []
  for (const item of items) {
    const name = String(item.name || '').toLowerCase()
    const desc = String(item.description || '').toLowerCase()
    const ind = String(item.industry || '').toLowerCase()
    const pkg = String(item.pkg_id || '').toLowerCase()
    let score = 0

    if (name.includes(query)) score += 40
    else if (desc.includes(query) || pkg.includes(query)) score += 20

    for (const tok of rawTokens) {
      if (tok.length < 2) continue
      if (name.includes(tok)) score += 16
      if (ind.includes(tok)) score += 10
      if (pkg.includes(tok)) score += 8
      if (desc.includes(tok)) score += 6
    }

    for (const term of terms) {
      if (name.includes(term)) score += 6
      if (ind.includes(term)) score += 4
      if (desc.includes(term)) score += 3
      if (pkg.includes(term)) score += 2
    }

    if (score > 0) scored.push({ item, score })
  }

  scored.sort((a, b) => b.score - a.score)
  const ordered = scored.map((row) => row.item)
  return {
    matches: ordered.slice(0, Math.max(1, limit)),
    total: ordered.length,
    terms,
  }
}

export function buildMakeEmployeeBrief(raw: string): string {
  const text = String(raw || '').trim()
  if (!text) return ''
  if (text === '帮我制作一个新的 AI 员工') return ''
  return text.slice(0, 2000)
}

const CONSULT_QUESTION_RE =
  /(?:多少钱|价格|收费|费用|免费|怎么|如何|推荐|区别|对比|适合|支持|能做|可以|吗|为什么|是什么|请问|咨询|方案|买断|体验|？|\?)/

export function shouldAskAssistant(raw: string, matchCount: number): boolean {
  const text = String(raw || '').trim()
  if (!text) return false
  if (matchCount === 0) return true
  return CONSULT_QUESTION_RE.test(text)
}
