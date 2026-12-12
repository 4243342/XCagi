import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { setActivePinia, createPinia } from 'pinia'
import { useCorpAgentEngine } from './useCorpAgentEngine'
import { useAgentStore } from '../../stores/agent'
import { api } from '../../api'
import { ApiError } from '../../infrastructure/http/client'

vi.mock('../../api', () => ({
  api: {
    agentCorpChat: vi.fn(),
    agentCorpIntakeFill: vi.fn(),
  },
}))

vi.mock('./skills/corpIntakeSkill', () => ({
  matchCorpIntakeIntent: vi.fn(() => null),
  executeCorpIntakeMatch: vi.fn(),
  runIntakeFillFromMessage: vi.fn(),
  runCorpQuickTask: vi.fn(),
  runIntakeQuickTask: vi.fn(),
}))

describe('useCorpAgentEngine', () => {
  beforeEach(async () => {
    setActivePinia(createPinia())
    vi.mocked(api.agentCorpChat).mockReset()
    const intake = await import('./skills/corpIntakeSkill')
    vi.mocked(intake.matchCorpIntakeIntent).mockReturnValue(null)
    vi.mocked(intake.executeCorpIntakeMatch).mockReset()
    vi.stubGlobal('location', {
      pathname: '/index.html',
      search: '',
      origin: 'https://example.com',
    } as Location)
  })

  afterEach(() => {
    delete window.XcContactIntake
    vi.unstubAllGlobals()
  })

  it.each([
    '你们有哪些产品？', 'XCAGI 是什么？能做什么？', 'XCAGI 多少钱？',
    '每天替客户对账花两个小时', '我们用 Excel 对账，最耗时间的是核对差额', '需要下载，另外想了解定制',
    'Can you help our team reconcile orders?',
  ])('sends the complete visitor question to public reception: %s', async (question) => {
    vi.mocked(api.agentCorpChat).mockResolvedValue({ success: true, content: '公开咨询答复' })
    await useCorpAgentEngine().handleInput(question)
    const [request] = vi.mocked(api.agentCorpChat).mock.calls[0]
    expect(request.messages.filter(message => message.content === question)).toHaveLength(1)
    expect(request.page_id).toBe('home')
    expect(useAgentStore().messages.at(-1)?.content).toBe('公开咨询答复')
  })

  it.each(['/solutions.html', '/index.html'])('appends body fragments to the pending reply on %s', async pathname => {
    vi.stubGlobal('location', { pathname, origin: 'https://example.com' } as Location)
    let resolveReply!: (reply: unknown) => void
    let progress!: (message: string) => void
    let content!: (text: string) => void
    vi.mocked(api.agentCorpChat).mockImplementationOnce((_payload, onProgress, onContent) => {
      progress = onProgress!
      content = onContent!
      return new Promise(resolve => { resolveReply = resolve })
    })
    const work = useCorpAgentEngine().handleInput('帮我设计企业方案')
    const store = useAgentStore()
    const pending = store.messages.at(-1)!
    progress('正在分析需求并设计企业方案 · 4 秒')
    expect(pending).toMatchObject({ content: '', progressText: '正在分析需求并设计企业方案 · 4 秒', isLoading: true })
    content('可以先')
    expect(pending.content).toBe('可以先')
    progress('正在核对答复完整性 · 8 秒')
    content('可以先核对订单。')
    expect(store.messages.at(-1)).toMatchObject({ id: pending.id, content: '可以先核对订单。', isLoading: true })
    expect(store.isLoading).toBe(true)
    resolveReply({ success: true, content: '可以先核对订单。再列出差额。' })
    await work
    expect(store.messages).toHaveLength(2)
    expect(store.messages.at(-1)).toMatchObject({ id: pending.id, content: '可以先核对订单。再列出差额。', isLoading: false })
    expect(store.isLoading).toBe(false)
  })

  it('discards the unfinished body on stream failure and excludes it from the next request', async () => {
    vi.mocked(api.agentCorpChat).mockImplementationOnce(async (_payload, _progress, delta) => {
      delta!('未完成的正文')
      throw new ApiError('本轮咨询未完成', 503)
    })
    const engine = useCorpAgentEngine()
    await engine.handleInput('上一次问题')
    const failed = useAgentStore().messages.at(-1)!
    expect(failed.isError).toBe(true)
    expect(failed.content).not.toContain('未完成的正文')
    vi.mocked(api.agentCorpChat).mockResolvedValueOnce({ success: true, content: '已完成。' })
    await engine.handleInput('新问题')
    expect(vi.mocked(api.agentCorpChat).mock.calls[1][0].messages).toEqual([{ role: 'user', content: '新问题' }])
  })

  it('uses only the existing public reception path for guest customer support on solutions', async () => {
    vi.stubGlobal('location', { pathname: '/solutions.html', origin: 'https://example.com' } as Location)
    vi.mocked(api.agentCorpChat).mockResolvedValue({ success: true, content: '公开客服答复' })
    await useCorpAgentEngine({ publicSupport: () => true }).handleInput('我想了解安装流程')
    const [request] = vi.mocked(api.agentCorpChat).mock.calls[0]
    expect(request.page_id).toBe('customer-service')
    expect(request.page_context).toContain('无个人工单权限')
    expect(request.messages).toEqual([{ role: 'user', content: '我想了解安装流程' }])
  })

  it('retains customer-authored workflow scope for the specific reply and rejects substituted advisor prose', async () => {
    vi.stubGlobal('location', { pathname: '/solutions.html', origin: 'https://example.com' } as Location)
    const source = '原客户需求：每天按订单号核对回款'
    const store = useAgentStore()
    const { handleInput } = useCorpAgentEngine()
    vi.mocked(api.agentCorpChat).mockResolvedValueOnce({ success: true, content: '收到需求' })
    await handleInput(source)
    const plan = { success: true, content: '1. 小X建议使用包 X', manifest_draft: { steps: [] }, manifest_requirements: source }
    vi.mocked(api.agentCorpChat).mockResolvedValueOnce(plan)
    await handleInput('列出流程和模块清单')
    expect(store.messages[store.messages.length - 1]).toMatchObject({ content: plan.content, manifestRequirements: source })
    vi.mocked(api.agentCorpChat).mockResolvedValueOnce({ ...plan, manifest_requirements: '顾问自行补充的范围' })
    await handleInput('请再给我模块清单')
    expect(store.messages[store.messages.length - 1].isError).toBe(true)
  })

  // The wire envelope is produced by solution_manifest.semantic_requirements().
  // Keep the expected numbered clauses explicit to catch server/client drift.
  const customerQuestion = '我做服装电商的，有3家网店、20个员工和一个仓库，想让AI帮我管订单、库存、采购、财务和客服。预算1万，你帮我设计一套适合我们公司的方案，需要买哪些模块和AI员工？'
  const action = '能力：库存管理；工作：同步网店库存；输入：订单；产出：库存表；验收：账实一致；前置环节：无；需求依据：1'
  const header = '【小X企业方案草稿 v1】\n客户原始需求（保留供核对）：\n'
  const boundary = '\n【待确认实施步骤】\n'
  const customerClauses = '> 1. 我做服装电商的，有3家网店、20个员工和一个仓库，想让AI帮我管订单、库存、采购、财务和客服。\n> 2. 预算1万，你帮我设计一套适合我们公司的方案，需要买哪些模块和AI员工？'
  const semanticResponse = {
    success: true,
    content: '## 小X设计的企业解决方案\n同步网店库存。',
    answer_source: 'semantic_solution',
    manifest_draft: { steps: [{ action, items: [{ kind: 'custom', status: 'pending_custom', name: '库存同步' }] }] },
    manifest_requirements: header + customerClauses + boundary + action,
  }

  it('accepts the exact semantic handoff returned for the production customer question', async () => {
    vi.stubGlobal('location', { pathname: '/solutions.html', origin: 'https://example.com' } as Location)
    vi.mocked(api.agentCorpChat).mockResolvedValueOnce(semanticResponse)
    await useCorpAgentEngine().handleInput(customerQuestion)
    expect(useAgentStore().messages.at(-1)).toMatchObject({
      content: semanticResponse.content, manifestRequirements: semanticResponse.manifest_requirements,
      isLoading: false,
    })
    expect(useAgentStore().messages.at(-1)?.isError).not.toBe(true)
  })

  it('accepts a semantic handoff with all submitted user turns, including the original need and a later budget revision', async () => {
    vi.stubGlobal('location', { pathname: '/solutions.html', origin: 'https://example.com' } as Location)
    const engine = useCorpAgentEngine()
    const firstRevision = '已有财务软件。\n请保留它。'
    const lastRevision = '预算降到5000元！'
    vi.mocked(api.agentCorpChat)
      .mockResolvedValueOnce(semanticResponse)
      .mockResolvedValueOnce({ success: true, content: '会保留现有财务软件。' })
      .mockResolvedValueOnce({
        ...semanticResponse,
        manifest_requirements: header + customerClauses
          + '\n> 3. 已有财务软件。\n> 4. 请保留它。\n> 5. 预算降到5000元！' + boundary + action,
      })
    await engine.handleInput(customerQuestion)
    await engine.handleInput(firstRevision)
    await engine.handleInput(lastRevision)
    expect(vi.mocked(api.agentCorpChat).mock.calls[2][0].messages.filter(m => m.role === 'user').map(m => m.content))
      .toEqual([customerQuestion, firstRevision, lastRevision])
    expect(useAgentStore().messages.at(-1)?.manifestRequirements).toContain('> 5. 预算降到5000元！')
    expect(useAgentStore().messages.at(-1)?.isError).not.toBe(true)
  })

  it('uses only the current hand-edited business answers and verifies the plan against the submitted snapshot', async () => {
    vi.stubGlobal('location', { pathname: '/solutions.html', origin: 'https://example.com' } as Location)
    const facts = { industry: '食品仓储', budget: '', needMobile: false, email: 'private@example.com' }
    window.XcContactIntake = { applyDraft: vi.fn(), getAdvisorManualFacts: () => facts } as unknown as NonNullable<Window['XcContactIntake']>
    const manual = '【客户当前手填的业务问卷】\n行业：食品仓储\n预算：客户已清空，待确认\n需要手机端：否'
    const question = '帮我设计方案'
    const clauses = [...manual.split('\n'), question].map((text, index) => `> ${index + 1}. ${text}`).join('\n')
    vi.mocked(api.agentCorpChat).mockImplementationOnce(async () => {
      facts.industry = '仓储配送'
      return { ...semanticResponse, manifest_requirements: header + clauses + boundary + action }
    })
    const engine = useCorpAgentEngine()
    await engine.handleInput(question)
    expect(vi.mocked(api.agentCorpChat).mock.calls[0][0].messages).toEqual([
      { role: 'user', content: manual }, { role: 'user', content: question },
    ])
    expect(useAgentStore().messages[0].content).toBe(question)
    expect(useAgentStore().messages.at(-1)?.manifestRequirements).toContain('行业：食品仓储')

    vi.mocked(api.agentCorpChat).mockResolvedValue({ success: true, content: '收到。' })
    await engine.handleInput('再看看')
    const userMessages = vi.mocked(api.agentCorpChat).mock.calls[1][0].messages.filter(m => m.role === 'user')
    expect(userMessages.map(m => m.content)).toEqual([question, manual.replace('食品仓储', '仓储配送'), '再看看'])
    await useCorpAgentEngine({ publicSupport: () => true }).handleInput('怎么下载')
    const support = vi.mocked(api.agentCorpChat).mock.calls[2][0]
    expect(support.messages.some(m => String(m.content).startsWith('【客户当前手填的业务问卷】'))).toBe(false)
  })

  it('accepts the same validated semantic envelope before the answer_source field is deployed', async () => {
    vi.stubGlobal('location', { pathname: '/solutions.html', origin: 'https://example.com' } as Location)
    vi.mocked(api.agentCorpChat).mockResolvedValueOnce({ ...semanticResponse, answer_source: undefined })
    await useCorpAgentEngine().handleInput(customerQuestion)
    expect(useAgentStore().messages.at(-1)?.manifestRequirements).toBe(semanticResponse.manifest_requirements)
  })

  it.each([
    ['substituted customer scope', { ...semanticResponse, manifest_requirements: semanticResponse.manifest_requirements.replace('预算1万', '预算9万') }],
    ['substituted action', { ...semanticResponse, manifest_requirements: semanticResponse.manifest_requirements.replace('工作：同步网店库存', '工作：更换财务软件') }],
    ['missing actions', { ...semanticResponse, manifest_draft: { steps: [] } }],
    ['missing manifest', { ...semanticResponse, manifest_draft: undefined }],
    ['missing requirements', { ...semanticResponse, manifest_requirements: undefined }],
    ['raw text instead of semantic envelope', { ...semanticResponse, manifest_requirements: customerQuestion }],
  ])('rejects an invalid semantic handoff: %s', async (_, response) => {
    vi.stubGlobal('location', { pathname: '/solutions.html', origin: 'https://example.com' } as Location)
    vi.mocked(api.agentCorpChat).mockResolvedValueOnce(response)
    await useCorpAgentEngine().handleInput(customerQuestion)
    expect(useAgentStore().messages.at(-1)).toMatchObject({
      isError: true, content: '本轮方案的交接清单与原需求不一致，请重新生成方案。',
    })
    expect(useAgentStore().messages.at(-1)?.manifestRequirements).toBeUndefined()
  })

  it.each(['quick', 'chat'])('keeps the next turn active after a stopped %s intake finishes', async source => {
    const intake = await import('./skills/corpIntakeSkill')
    vi.stubGlobal('location', { pathname: '/contact.html', origin: 'https://example.com' } as Location)
    const store = useAgentStore()
    const engine = useCorpAgentEngine()
    let resolveOld!: () => void
    let resolveNew!: () => void
    const result = { success: true, message: 'old', assistantReply: 'old' }
    const old = new Promise<typeof result>(resolve => { resolveOld = () => resolve(result) })
    if (source === 'chat') {
      vi.mocked(intake.matchCorpIntakeIntent).mockReturnValueOnce({ kind: 'fill' })
      vi.mocked(intake.executeCorpIntakeMatch).mockReturnValueOnce(old)
    } else vi.mocked(intake.runCorpQuickTask).mockReturnValueOnce(old)
    const first = source === 'chat' ? engine.handleInput('问卷') : engine.runIntakeTask({ label: '问卷', task: 'intake_fill' })
    const signal = source === 'chat' ? vi.mocked(intake.executeCorpIntakeMatch).mock.calls.at(-1)?.[1].signal
      : vi.mocked(intake.runCorpQuickTask).mock.calls.at(-1)?.[1]
    store.stopRequest()
    expect(signal?.aborted).toBe(true)
    vi.mocked(api.agentCorpChat).mockReturnValueOnce(new Promise(resolve => {
      resolveNew = () => resolve({ success: true, content: '新的答复。' })
    }))
    const next = engine.handleInput('介绍一下产品')
    const current = store.requestController
    resolveOld()
    await first
    expect(store.isLoading).toBe(true)
    expect(store.requestController).toBe(current)
    expect(store.messages.some(m => m.content === 'old')).toBe(false)
    resolveNew()
    await next
    expect(store.messages.at(-1)?.content).toBe('新的答复。')
    expect(store.isLoading).toBe(false)
  })

  it('prefers intake skill on contact page when matched', async () => {
    const intake = await import('./skills/corpIntakeSkill')
    vi.mocked(intake.matchCorpIntakeIntent).mockReturnValue({ kind: 'review' })
    vi.mocked(intake.executeCorpIntakeMatch).mockResolvedValue({
      success: true,
      message: 'ok',
      assistantReply: '已跳转核对页',
    })
    vi.stubGlobal('location', {
      pathname: '/contact.html',
      search: '',
      origin: 'https://example.com',
    } as Location)

    const { handleInput } = useCorpAgentEngine()
    await handleInput('提交前核对')
    expect(intake.executeCorpIntakeMatch).toHaveBeenCalled()
    expect(api.agentCorpChat).not.toHaveBeenCalled()
    const store = useAgentStore()
    const last = store.messages[store.messages.length - 1]
    expect(last.content).toBe('已跳转核对页')
  })

  it('falls back when corp LLM fails', async () => {
    vi.mocked(api.agentCorpChat).mockRejectedValue(new Error('503'))
    const { handleInput } = useCorpAgentEngine()
    await handleInput('随便问问')
    const store = useAgentStore()
    const last = store.messages[store.messages.length - 1]
    expect(last.isError).toBe(true)
    expect(last.content).toContain('/pricing.html')
    expect(last.content).not.toContain('503')
  })

  it('reuses the failed turn without duplicating the visitor question', async () => {
    vi.mocked(api.agentCorpChat).mockRejectedValueOnce(new Error('503'))
    const engine = useCorpAgentEngine()
    const store = useAgentStore()
    await engine.handleInput('我的原问题')
    const failed = store.messages.at(-1)!
    store.updateMessage(failed.id, { content: '…', isLoading: true, isError: false })
    vi.mocked(api.agentCorpChat).mockResolvedValueOnce({ success: true, content: '完整答复' })
    await engine.handleInput('我的原问题', { skipUserInsert: true })
    expect(store.messages.map(m => m.content)).toEqual(['我的原问题', '完整答复'])
    expect(vi.mocked(api.agentCorpChat).mock.calls[1][0].messages).toEqual([
      { role: 'user', content: '我的原问题' },
    ])
  })

  it('discards a late answer after the visitor clears the conversation', async () => {
    let resolve!: (value: { success: boolean; content: string }) => void
    vi.mocked(api.agentCorpChat).mockImplementationOnce(() => new Promise(done => { resolve = done }))
    const engine = useCorpAgentEngine()
    const pending = engine.handleInput('已清除的问题')
    const signal = vi.mocked(api.agentCorpChat).mock.calls[0][3]!
    expect(signal.aborted).toBe(false)
    useAgentStore().clearMessages()
    expect(signal.aborted).toBe(true)
    vi.mocked(api.agentCorpChat).mockResolvedValueOnce({ success: true, content: '新的回答' })
    await engine.handleInput('新的问题')
    resolve({ success: true, content: '迟来的旧答复' })
    await pending
    expect(useAgentStore().messages.map(m => m.content)).toEqual(['新的问题', '新的回答'])
  })

  it('keeps each advisor turn once and excludes failed replies from the model history', async () => {
    vi.stubGlobal('location', {
      pathname: '/solutions.html',
      search: '?cs_uid=private-test&cs_t=private-token',
      origin: 'https://example.com',
    } as Location)
    vi.mocked(api.agentCorpChat)
      .mockResolvedValueOnce({ success: true, content: '先了解订单来源。' })
      .mockRejectedValueOnce(new Error('503'))
      .mockResolvedValueOnce({ success: true, content: '可继续讨论库存。' })
    const { handleInput } = useCorpAgentEngine()
    await handleInput('我想优化订单流程')
    await handleInput('每天有一百单')
    const store = useAgentStore()
    expect(store.messages[store.messages.length - 1].isError).toBe(true)
    await handleInput('如何管理库存')
    const request = vi.mocked(api.agentCorpChat).mock.calls[2][0]
    const messages = request.messages
    expect(messages.filter(m => m.content === '如何管理库存')).toHaveLength(1)
    expect(messages.filter(m => m.content === '我想优化订单流程')).toHaveLength(1)
    expect(messages.some(m => m.content === '先了解订单来源。')).toBe(true)
    expect(messages.some(m => m.content === '每天有一百单')).toBe(false)
    expect(messages.some(m => m.content === '咨询暂不可用，请稍后重试，或在本页提交需求。')).toBe(false)
    expect(JSON.stringify(request)).not.toContain('private-token')
    expect(store.messages[store.messages.length - 1].content).toBe('可继续讨论库存。')
  })

  it('relays a known incomplete response and retries the same question once per request', async () => {
    vi.stubGlobal('location', { pathname: '/solutions.html', origin: 'https://example.com' } as Location)
    const detail = '本轮未收到完整答复，请重试。'
    vi.mocked(api.agentCorpChat)
      .mockRejectedValueOnce(new ApiError('HTTP 503', 503, { detail }))
      .mockResolvedValueOnce({ success: true, content: '已完整答复。' })
    const engine = useCorpAgentEngine()
    await engine.handleInput('同一问题')
    expect(useAgentStore().messages.at(-1)).toMatchObject({ content: detail, isError: true })
    await engine.handleInput('同一问题')
    expect(vi.mocked(api.agentCorpChat).mock.calls[1][0].messages).toEqual([{ role: 'user', content: '同一问题' }])
  })

  it('keeps more than four complete turns while respecting the shared text budget', async () => {
    const store = useAgentStore()
    for (let i = 0; i < 12; i++) {
      store.addMessage({ id: 'q' + i, timestamp: i, role: 'user', content: '问题 ' + i })
      store.addMessage({ id: 'r' + i, timestamp: i, role: 'assistant', content: String(i).padEnd(7000, '答') })
    }
    vi.mocked(api.agentCorpChat).mockResolvedValue({ success: true, content: '好。' })
    await useCorpAgentEngine().handleInput('当前问题')
    const messages = vi.mocked(api.agentCorpChat).mock.calls[0][0].messages
    expect(messages).toHaveLength(22)
    expect(messages[0].content).toBe('问题 0')
    expect(messages.filter(m => m.role === 'user').map(m => m.content)).toEqual([
      ...Array.from({ length: 12 }, (_, i) => '问题 ' + i), '当前问题',
    ])
    expect(messages.at(-1)?.content).toBe('当前问题')
    expect(messages.reduce((size, message) => size + String(message.content).length, 0)).toBeLessThanOrEqual(64000)
  })

  it.each([22000, 20])('preserves a revised budget and its exact user text under history limits', async size => {
    const store = useAgentStore()
    const questions = ['帮我设计企业方案，预算1万元。', '预算降到5000元。', '已有财务软件。',
      ...Array.from({ length: size === 20 ? 31 : 0 }, (_, i) => '补充需求' + i + '。')]
    for (const [i, content] of questions.entries()) {
      store.addMessage({ id: 'q'+i, timestamp: i, role: 'user', content })
      store.addMessage({ id: 'a'+i, timestamp: i, role: 'assistant', content: '答'.repeat(size) })
    }
    vi.mocked(api.agentCorpChat).mockResolvedValue({ success: true, content: '完成。' })
    await useCorpAgentEngine().handleInput('重新设计方案。')
    const messages = vi.mocked(api.agentCorpChat).mock.calls[0][0].messages
    expect(messages.length).toBeLessThanOrEqual(30)
    expect(messages.filter(m => m.role === 'user').flatMap(m => String(m.content).split('\n')))
      .toEqual([...questions, '重新设计方案。'])
  })

  it('asks the customer to restate scope when older constraints cannot be recovered', async () => {
    const store = useAgentStore()
    store.addMessage({ id: 'q', role: 'user', content: '旧预算1万元', timestamp: 1, publicHistoryIncomplete: true })
    await useCorpAgentEngine().handleInput('重新设计')
    expect(api.agentCorpChat).not.toHaveBeenCalled()
    expect(store.messages.at(-1)).toMatchObject({ isError: true, content: expect.stringContaining('当前预算上限') })
  })

  it('keeps an assistant answer up to 24K and skips an unverified legacy turn', async () => {
    const store = useAgentStore()
    store.addMessage({ id: 'q1', role: 'user', content: '原始需求', timestamp: 1 })
    store.addMessage({ id: 'a1', role: 'assistant', content: '答'.repeat(24000), timestamp: 2 })
    store.addMessage({ id: 'q2', role: 'user', content: '旧问题', timestamp: 3 })
    store.addMessage({ id: 'a2', role: 'assistant', content: '旧记录', publicHistoryUnverified: true, timestamp: 4 })
    vi.mocked(api.agentCorpChat).mockResolvedValue({ success: true, content: '完整答复。' })
    await useCorpAgentEngine().handleInput('当前问题')
    expect(vi.mocked(api.agentCorpChat).mock.calls[0][0].messages.map(m => m.content)).toEqual([
      '原始需求', '答'.repeat(24000), '当前问题',
    ])
  })
})
