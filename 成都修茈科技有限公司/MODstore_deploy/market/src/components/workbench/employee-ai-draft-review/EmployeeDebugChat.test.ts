import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const llmResolveChatDefault = vi.fn()
const llmChat = vi.fn()
const knowledgeExtractText = vi.fn()

vi.mock('../../../api', () => ({
  api: {
    llmResolveChatDefault: (...args: unknown[]) => llmResolveChatDefault(...args),
    llmChat: (...args: unknown[]) => llmChat(...args),
    knowledgeExtractText: (...args: unknown[]) => knowledgeExtractText(...args),
  },
}))

import EmployeeDebugChat from './EmployeeDebugChat.vue'

function makeDraft() {
  return {
    id: 'emp-1',
    name: '售后小美',
    role: '售后客服',
    scenario: '处理退换货',
    industry: '电商',
    complexity: 'medium',
    systemPrompt: '你是售后小美，回答要简短。',
    pricingTier: 'free',
    pricingCny: 0,
    pricingPeriod: 'month',
    skills: [{ name: '退款查询', brief: '查询订单退款进度', unverified: false }],
  }
}

describe('EmployeeDebugChat', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    llmResolveChatDefault.mockResolvedValue({ provider: 'openai', model: 'gpt-test' })
    llmChat.mockResolvedValue({ content: '您好，请提供订单号，我帮您查询。' })
  })

  afterEach(() => {
    vi.unstubAllGlobals()
  })

  it('试用员工模式按员工工作说明和基础记忆回答', async () => {
    const wrapper = mount(EmployeeDebugChat, {
      props: {
        draft: makeDraft(),
        memories: [{ title: '退款规则', category: '规则', content: '超过 500 元必须转人工' }],
      },
    })
    await wrapper.find('.emp-debug__input').setValue('我的订单退款到哪了？')
    await wrapper.find('.emp-debug__send').trigger('click')
    await flushPromises()

    expect(llmResolveChatDefault).toHaveBeenCalled()
    expect(llmChat).toHaveBeenCalledTimes(1)
    const messages = llmChat.mock.calls[0]?.[2] as Array<{ role: string; content: string }>
    expect(messages[0]?.role).toBe('system')
    expect(messages[0]?.content).toContain('你是售后小美')
    expect(messages[0]?.content).toContain('超过 500 元必须转人工')
    expect(messages[0]?.content).toContain('退款查询')
    expect(messages[messages.length - 1]).toEqual({ role: 'user', content: '我的订单退款到哪了？' })
    expect(wrapper.text()).toContain('您好，请提供订单号，我帮您查询。')
  })

  it('员工回复的 Markdown 星号加粗正常渲染而不是显示原始星号', async () => {
    llmChat.mockResolvedValue({ content: '**先说我的判断**，再给出建议。' })
    const wrapper = mount(EmployeeDebugChat, { props: { draft: makeDraft() } })
    await wrapper.find('.emp-debug__input').setValue('帮我判断一下')
    await wrapper.find('.emp-debug__send').trigger('click')
    await flushPromises()

    expect(wrapper.find('.emp-debug__markdown strong').text()).toBe('先说我的判断')
    expect(wrapper.text()).not.toContain('**')
  })

  it('调试预览禁止工具 JSON 并在模型仍返回时重试为自然语言', async () => {
    const toolJson =
      '{"id":"call_1","name":"list_workspace_dir","arguments":{"path":"."},"status":"completed","result":"工具执行完成"}'
    llmChat.mockResolvedValueOnce({ content: toolJson }).mockResolvedValueOnce({ content: '我可以帮你梳理需求，请先说明场景。' })
    const wrapper = mount(EmployeeDebugChat, { props: { draft: makeDraft() } })
    await wrapper.find('.emp-debug__input').setValue('看看工作区')
    await wrapper.find('.emp-debug__send').trigger('click')
    await flushPromises()

    expect(llmChat).toHaveBeenCalledTimes(2)
    const firstMessages = llmChat.mock.calls[0]?.[2] as Array<{ role: string; content: string }>
    expect(firstMessages[0]?.content).toContain('调试预览模式')
    expect(firstMessages[0]?.content).toContain('严禁输出任何 JSON')
    const retryMessages = llmChat.mock.calls[1]?.[2] as Array<{ role: string; content: string }>
    expect(retryMessages.some((m) => m.content.includes('不要输出 JSON、工具调用'))).toBe(true)
    expect(wrapper.text()).toContain('我可以帮你梳理需求，请先说明场景。')
    expect(wrapper.text()).not.toContain('list_workspace_dir')
  })

  it('模型连续返回工具 JSON 时不展示原始 JSON', async () => {
    const toolJson =
      '{"id":"call_1","name":"list_workspace_dir","arguments":{"path":"."},"status":"completed","result":"工具执行完成"}'
    llmChat.mockResolvedValue({ content: toolJson })
    const wrapper = mount(EmployeeDebugChat, { props: { draft: makeDraft() } })
    await wrapper.find('.emp-debug__input').setValue('看看工作区')
    await wrapper.find('.emp-debug__send').trigger('click')
    await flushPromises()

    expect(llmChat).toHaveBeenCalledTimes(2)
    expect(wrapper.text()).not.toContain('list_workspace_dir')
    expect(wrapper.text()).toContain('当前是调试预览，员工不能调用工具或读取工作区文件')
  })

  it('让 AI 修改模式更新工作说明并保存草稿', async () => {
    const fetchMock = vi.fn(async () =>
      new Response(
        JSON.stringify({
          improved_prompt: '你是售后小美，回答不超过 3 句；超过 500 元退款必须转人工。',
          diff_explanation: '已补充退款转人工规则并限制回答长度',
        }),
        { status: 200 },
      ),
    )
    vi.stubGlobal('fetch', fetchMock)
    const saveManifest = vi.fn().mockResolvedValue({ ok: true, version: '1.0.6' })
    const wrapper = mount(EmployeeDebugChat, {
      props: { draft: makeDraft(), saveManifest },
    })

    const modes = wrapper.findAll('.emp-debug__mode')
    await modes[1]?.trigger('click')
    await wrapper.find('.emp-debug__input').setValue('超过 500 元退款必须转人工')
    await wrapper.find('.emp-debug__send').trigger('click')
    await flushPromises()

    expect(fetchMock).toHaveBeenCalledWith(
      '/api/workbench/employee-ai/refine-prompt',
      expect.objectContaining({ method: 'POST' }),
    )
    const call = fetchMock.mock.calls[0] as unknown[]
    const body = JSON.parse(String((call[1] as RequestInit).body))
    expect(body.current_prompt).toContain('你是售后小美')
    expect(body.instruction).toBe('超过 500 元退款必须转人工')
    expect(wrapper.emitted('update-system-prompt')?.[0]?.[0]).toContain('超过 500 元退款必须转人工')
    expect(saveManifest).toHaveBeenCalledTimes(1)
    expect(wrapper.text()).toContain('已补充退款转人工规则并限制回答长度')
    expect(wrapper.text()).toContain('已更新员工工作说明并保存草稿（v1.0.6）')
    expect(body.role_context).toContain('退款查询')
  })

  it('记忆加载自动整理成基础记忆并开启', async () => {
    knowledgeExtractText.mockResolvedValue({ text: '超过 500 元退款必须转人工。' })
    llmChat.mockResolvedValue({
      content: JSON.stringify([
        { title: '退款转人工', category: '规则', content: '超过 500 元退款必须转人工。' },
      ]),
    })
    const wrapper = mount(EmployeeDebugChat, { props: { draft: makeDraft() } })
    await wrapper.find('.emp-debug__memory-toggle').trigger('click')
    await wrapper.find('.emp-debug__memory-text').setValue('退款规则：超过 500 元必须转人工')
    await wrapper.find('.emp-debug__memory-import').trigger('click')
    await flushPromises()

    expect(llmChat).toHaveBeenCalled()
    const emitted = wrapper.emitted('add-memories')?.[0]?.[0] as Array<Record<string, unknown>>
    expect(emitted).toHaveLength(1)
    expect(emitted[0]).toMatchObject({
      title: '退款转人工',
      category: '规则',
      content: '超过 500 元退款必须转人工。',
      enabled: true,
    })
    expect(wrapper.text()).toContain('已自动整理并开启 1 条基础记忆')
    expect(wrapper.text()).toContain('[规则] 退款转人工：超过 500 元退款必须转人工。')
  })

  it('记忆加载面板展示已开启的记忆条目', async () => {
    const wrapper = mount(EmployeeDebugChat, {
      props: {
        draft: makeDraft(),
        memories: [
          { title: '退款转人工', category: '规则', content: '超过 500 元退款必须转人工。', enabled: true },
          { title: '已关闭记忆', category: '事实', content: '不应展示', enabled: false },
        ],
      },
    })
    await wrapper.find('.emp-debug__memory-toggle').trigger('click')
    expect(wrapper.text()).toContain('已开启记忆（1）')
    expect(wrapper.find('.emp-debug__mem-saved-item').text()).toContain('退款转人工')
    expect(wrapper.text()).not.toContain('不应展示')
  })

  it('记忆加载文件上传渲染文件列表并支持移除', async () => {
    const wrapper = mount(EmployeeDebugChat, { props: { draft: makeDraft() } })
    await wrapper.find('.emp-debug__memory-toggle').trigger('click')
    const inputEl = wrapper.find('.emp-debug__upload-input').element as HTMLInputElement
    const file = new File(['超过 500 元退款必须转人工'], 'faq.txt', { type: 'text/plain' })
    Object.defineProperty(inputEl, 'files', { value: [file], configurable: true })
    await wrapper.find('.emp-debug__upload-input').trigger('change')

    expect(wrapper.find('.emp-debug__file-name').text()).toBe('faq.txt')
    await wrapper.find('.emp-debug__file-remove').trigger('click')
    expect(wrapper.findAll('.emp-debug__file')).toHaveLength(0)
  })

  it('长文本自动分块抽取并合并去重', async () => {
    const longLine = '退款规则说明。'.repeat(500)
    const text = `${longLine}\n${longLine}\n${longLine}`
    llmChat.mockImplementation(async (_provider: string, _model: string, messages: Array<{ content: string }>) => {
      const sys = String(messages[0]?.content || '')
      if (sys.includes('合并重复')) {
        return {
          content: JSON.stringify([
            { title: '退款转人工', category: '规则', content: '超过 500 元退款必须转人工。' },
          ]),
        }
      }
      return {
        content: JSON.stringify([
          { title: '退款转人工', category: '规则', content: '超过 500 元退款必须转人工。' },
          { title: '退款转人工', category: '规则', content: '超过 500 元退款必须转人工。' },
        ]),
      }
    })
    const wrapper = mount(EmployeeDebugChat, { props: { draft: makeDraft() } })
    await wrapper.find('.emp-debug__memory-toggle').trigger('click')
    await wrapper.find('.emp-debug__memory-text').setValue(text)
    await wrapper.find('.emp-debug__memory-import').trigger('click')
    await flushPromises()

    expect(llmChat.mock.calls.length).toBeGreaterThanOrEqual(2)
    const emitted = wrapper.emitted('add-memories')?.[0]?.[0] as Array<Record<string, unknown>>
    expect(emitted).toHaveLength(1)
    expect(emitted[0]?.content).toBe('超过 500 元退款必须转人工。')
  })

  it('返回草稿按钮触发 back 事件', async () => {
    const wrapper = mount(EmployeeDebugChat, { props: { draft: makeDraft() } })
    await wrapper.find('.emp-debug__back').trigger('click')
    expect(wrapper.emitted('back')).toBeTruthy()
  })
})
