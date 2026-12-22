import { describe, expect, it } from 'vitest'
import {
  buildMakeEmployeeBrief,
  detectMarketChatIntent,
  extractCatalogTerms,
  rankMarketCatalogMatches,
  shouldAskAssistant,
} from './marketChatHelpers'

const SAMPLE_ITEMS = [
  { id: 1, pkg_id: 'attendance-helper', name: '考勤整理专员', description: '整理每日考勤与请假异常', industry: '人事' },
  { id: 2, pkg_id: 'excel-reconcile', name: 'Excel 对账核对员', description: '读取出货单并核对金额差异', industry: '财务' },
  { id: 3, pkg_id: 'spc-inspector', name: 'SPC 质量分析员', description: '分析良率波动和 8D 报告', industry: '制造' },
  { id: 4, pkg_id: 'budget-tracker', name: '预算执行员', description: '跟踪预算执行与偏差', industry: '财务' },
]

describe('detectMarketChatIntent', () => {
  it('classifies creation requests as make', () => {
    expect(detectMarketChatIntent('帮我制作一个新的 AI 员工')).toBe('make')
    expect(detectMarketChatIntent('做一个电商售后客服')).toBe('make')
    expect(detectMarketChatIntent('定制一个报价核对助手')).toBe('make')
  })

  it('classifies search and lookup requests as find', () => {
    expect(detectMarketChatIntent('帮我找考勤相关员工')).toBe('find')
    expect(detectMarketChatIntent('预算执行')).toBe('find')
    expect(detectMarketChatIntent('帮我查售后客服')).toBe('find')
  })
})

describe('extractCatalogTerms', () => {
  it('expands domain synonyms without losing original keywords', () => {
    const terms = extractCatalogTerms('帮我找考勤和人事相关员工')
    expect(terms).toContain('考勤')
    expect(terms).toContain('排班')
    expect(terms).toContain('请假')
  })
})

describe('rankMarketCatalogMatches', () => {
  it('matches real items using direct text and synonyms', () => {
    const att = rankMarketCatalogMatches('帮我找考勤和人事相关员工', SAMPLE_ITEMS)
    expect(att.total).toBeGreaterThanOrEqual(1)
    expect(att.matches[0]?.id).toBe(1)

    const excel = rankMarketCatalogMatches('找处理表格和单据的员工', SAMPLE_ITEMS)
    expect(excel.matches.some((x) => x.id === 2)).toBe(true)
  })

  it('returns empty matches when catalog has no relevant item', () => {
    const res = rankMarketCatalogMatches('火星气象预报', SAMPLE_ITEMS)
    expect(res.total).toBe(0)
    expect(res.matches).toEqual([])
  })

  it('respects limit while reporting full total count', () => {
    const res = rankMarketCatalogMatches('财务 预算 对账', SAMPLE_ITEMS, 1)
    expect(res.matches).toHaveLength(1)
    expect(res.total).toBe(2)
  })
})

describe('buildMakeEmployeeBrief', () => {
  it('clears the generic starter chip prompt', () => {
    expect(buildMakeEmployeeBrief('帮我制作一个新的 AI 员工')).toBe('')
    expect(buildMakeEmployeeBrief('做一个退款客服')).toBe('做一个退款客服')
  })
})

describe('shouldAskAssistant', () => {
  it('asks assistant when zero catalog matches or consultative phrasing is used', () => {
    expect(shouldAskAssistant('火星气象预报', 0)).toBe(true)
    expect(shouldAskAssistant('考勤助手多少钱', 2)).toBe(true)
    expect(shouldAskAssistant('帮我推荐一套方案？', 3)).toBe(true)
    expect(shouldAskAssistant('考勤', 2)).toBe(false)
    expect(shouldAskAssistant('', 0)).toBe(false)
  })
})
