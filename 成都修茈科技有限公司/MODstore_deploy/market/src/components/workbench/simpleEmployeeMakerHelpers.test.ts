import { describe, expect, it } from 'vitest'
import { buildEmployeeBrief, parseMemorySuggestions } from './simpleEmployeeMakerHelpers'

describe('simpleEmployeeMakerHelpers', () => {
  it('builds a brief with attachments and enabled foundational memories only', () => {
    const brief = buildEmployeeBrief(
      '做一个售后客服',
      [{ name: 'faq.txt', text: '七天无理由退换' }],
      [
        { id: '1', title: '退款规则', category: '规则', content: '退款必须转人工', enabled: true },
        { id: '2', title: '无效', category: '事实', content: '不要带上', enabled: false },
      ],
    )
    expect(brief).toContain('做一个售后客服')
    expect(brief).toContain('【附件：faq.txt】')
    expect(brief).toContain('七天无理由退换')
    expect(brief).toContain('基础记忆')
    expect(brief).toContain('退款规则（规则）：退款必须转人工')
    expect(brief).not.toContain('不要带上')
  })

  it('parses fenced JSON memory suggestions', () => {
    const raw = '```json\n[{"title":"发货时效","category":"事实","content":"48 小时内发货"}]\n```'
    expect(parseMemorySuggestions(raw)).toEqual([
      { title: '发货时效', category: '事实', content: '48 小时内发货' },
    ])
  })

  it('parses object-wrapped suggestions and falls back to raw text', () => {
    expect(parseMemorySuggestions('{"memories":[{"name":"话术","type":"话术","text":"您好，请稍等"}]}')).toEqual([
      { title: '话术', category: '话术', content: '您好，请稍等' },
    ])
    expect(parseMemorySuggestions('这是一条无法解析的记忆')[0].content).toContain('这是一条无法解析的记忆')
  })
})
