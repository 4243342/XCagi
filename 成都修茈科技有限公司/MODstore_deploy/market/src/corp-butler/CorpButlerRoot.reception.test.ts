import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'
import { nextTick } from 'vue'
import type { ASRResult } from '../composables/asr/types'
import { shallowMount } from '@vue/test-utils'
import CorpButlerRoot from './CorpButlerRoot.vue'
import FloatingAgentPanel from '../components/floating-agent/FloatingAgentPanel.vue'
import { useAgentStore } from '../stores/agent'
import { CORP_RECEPTION_GREETING } from '../content/siteKnowledge'
import type { XcContactIntake } from './contactIntakeBridge'
import { bindCorpReceptionSession } from './corpReceptionSession'
import { speakCorpIntro } from './corpPageIntro'
import { api } from '../api'

const voice = vi.hoisted(() => ({
  startListening: vi.fn(),
  stopListening: vi.fn(),
  abort: vi.fn(),
}))
vi.mock('../composables/useSpeechRecognition', async () => {
  const { ref } = await import('vue')
  return { useSpeechRecognition: () => ({
    ...voice, sessionReady: ref(true), loadingHint: ref(''),
  }) }
})

vi.mock('../api', async (getActual) => {
  const actual = await getActual<typeof import('../api')>()
  return { ...actual, api: { ...actual.api, agentCorpIntakeFill: vi.fn() } }
})

vi.mock('./corpPageIntro', async (getActual) => ({
  ...await getActual<typeof import('./corpPageIntro')>(),
  speakCorpIntro: vi.fn(async () => {}),
}))

vi.mock('../composables/agent/useCorpAgentEngine', () => ({
  useCorpAgentEngine: () => ({
    async handleInput(question: string, options?: { skipUserInsert?: boolean }) {
      const store = useAgentStore()
      if (options?.skipUserInsert) {
        store.updateLastMessage({ isLoading: false, isError: false, content: '您可以先了解考勤整理。' })
        return
      }
      store.addMessage({ id: 'corp-msg-1', role: 'user', content: question, timestamp: 1 })
      if (question === '食品厂方案') {
        store.addMessage({ id: 'corp-msg-2', role: 'assistant', timestamp: 2,
          content: [
            '先试生产批次。', '## 系统配置清单', '', '**标准基础系统**', '- 标准版自带轻量 ERP。',
            '', '**本次选配**', '- 已匹配现有候选 1 项（MES 生产执行管理），版本及费用待核实。',
            '', '**待确认范围**', '- 有 33 项业务能力需核实覆盖范围。',
            '', '### 配置明细', '', '**系统 MOD**', '- MES 生产执行管理 · 现有配置候选',
            '', '**待核实的业务能力**', ...Array.from({ length: 33 }, (_, i) => '- 待核对规则 ' + (i + 1)),
            '', '## 实施明细', '', '1. 核对工单',
          ].join('\n'),
          manifestRequirements: question })
      } else {
        store.addMessage({ id: 'corp-msg-2', role: 'assistant', content: '您可以先了解考勤整理。', timestamp: 2 })
      }
    },
    runIntakeTask: vi.fn(),
  }),
}))

function visit() {
  const pinia = createPinia()
  setActivePinia(pinia)
  const store = useAgentStore()
  store.enablePublicReception()
  if (!document.getElementById('xc-career-advisor')) bindCorpReceptionSession(store, 'reception')
  const wrapper = shallowMount(CorpButlerRoot, {
    props: { reception: true }, global: { plugins: [pinia], stubs: { Teleport: true, AdvisorSolutionCards: false } },
  })
  return { store, wrapper }
}

beforeEach(() => { localStorage.clear(); sessionStorage.clear() })
afterEach(() => { vi.clearAllMocks(); vi.useRealTimers() })

describe('public reception', () => {
  it('adds ASR to the guest consultation draft without sending, and discards callbacks after role switches', async () => {
    const originalPath = location.pathname + location.search + location.hash
    const target = document.createElement('div')
    target.id = 'xc-career-advisor'
    document.body.append(target)
    history.replaceState({}, '', '/solutions.html')
    let recognize: ((result: ASRResult) => void) | undefined
    voice.startListening.mockImplementation(async (onResult: (result: ASRResult) => void) => { recognize = onResult })
    const { wrapper, store } = visit()
    try {
      const input = wrapper.get<HTMLTextAreaElement>('#career-advisor-input')
      await input.setValue('现有需求')
      await wrapper.get('.career-advisor-voice').trigger('click')
      expect(voice.startListening).toHaveBeenCalledWith(expect.any(Function), expect.any(Function), undefined, { skipAuthenticatedBackend: true })
      recognize?.({ text: '库存', isFinal: false })
      await nextTick()
      expect(wrapper.get('.career-advisor-voice-preview').text()).toBe('库存')
      expect(wrapper.get<HTMLTextAreaElement>('#career-advisor-input').element.value).toBe('现有需求')
      recognize?.({ text: '库存核对', isFinal: true })
      await nextTick()
      // Teleport/重渲染可能替换 textarea，不能继续持有旧 DOM 节点。
      expect(wrapper.get<HTMLTextAreaElement>('#career-advisor-input').element.value).toBe('现有需求 库存核对')
      expect(store.messages.filter(message => message.role === 'user')).toHaveLength(0)
      await wrapper.get('.career-advisor-voice').trigger('click')
      const stale = recognize
      await wrapper.get('.career-role-switch').trigger('click')
      stale?.({ text: '不可进入其他角色', isFinal: true })
      await nextTick()
      expect(wrapper.get<HTMLTextAreaElement>('#career-advisor-input').element.value).toBe('')
      expect(voice.abort).toHaveBeenCalled()
    } finally {
      wrapper.unmount()
      target.remove()
      history.replaceState({}, '', originalPath)
    }
  })

  it('prefills a callback once and respects a visitor who clears or edits the draft', async () => {
    const originalPath = location.pathname + location.search + location.hash
    const target = document.createElement('div')
    target.id = 'xc-career-advisor'
    const callback = document.createElement('div')
    callback.innerHTML = '<button id="consultation-tab-human">回访</button><form id="quick-contact-form"><textarea name="message"></textarea></form>'
    document.body.append(target, callback)
    history.replaceState({}, '', '/solutions.html')
    const { wrapper, store } = visit()
    try {
      const tab = callback.querySelector('button')!
      const field = callback.querySelector('textarea')!
      tab.click()
      expect(field.value).toBe('')
      store.addMessage({ id: 'callback-user', role: 'user', content: '订单对账需求', timestamp: 1 })
      await nextTick()
      tab.click()
      expect(field.value).toBe('订单对账需求')
      field.value = '修改后的需求'
      field.dispatchEvent(new Event('input', { bubbles: true }))
      tab.click()
      expect(field.value).toBe('修改后的需求')
      field.value = ''
      field.dispatchEvent(new Event('input', { bubbles: true }))
      tab.click()
      expect(field.value).toBe('')
    } finally {
      wrapper.unmount()
      history.replaceState({}, '', originalPath)
      callback.remove()
      target.remove()
    }
  })

  it('switches from XiaoX to public XiaoC without losing draft or history and keeps private tickets gated', async () => {
    const originalPath = location.pathname + location.search + location.hash
    const target = document.createElement('div')
    target.id = 'xc-career-advisor'
    document.body.append(target)
    history.replaceState({}, '', '/solutions.html')
    const { wrapper, store } = visit()
    try {
      expect(wrapper.get('.career-advisor-chat').attributes('data-pane')).toBe('chat')
      const planButton = wrapper.findAll('.career-advisor-pane-switch button')[1]
      expect(planButton.text()).toBe('企业解决方案')
      await planButton.trigger('click')
      expect(wrapper.get('.career-advisor-chat').attributes('data-pane')).toBe('plan')
      expect(wrapper.get('[data-consultation-role-switch]').attributes('data-consultation-role-switch')).toBe('')
      expect(wrapper.get('[data-consultation-role-switch]').attributes('aria-label')).toBe('小X，切换小C客服')
      expect(wrapper.get('[data-consultation-role-switch] svg').attributes('aria-hidden')).toBe('true')
      expect(wrapper.get('[data-consultation-role-switch] svg path').attributes('d')).toBe('M3 4.5L6 7.5L9 4.5')
      expect(wrapper.get('[data-consultation-role-switch]').text()).not.toContain('⌄')
      store.addMessage({ id: 'corp-msg-x', role: 'user', content: '我的企业方案', timestamp: 1 })
      await wrapper.get('#career-advisor-input').setValue('小X草稿')
      await wrapper.get('[data-consultation-role-switch]').trigger('click')
      expect(location.search).toContain('role=c')
      expect(wrapper.get('[data-consultation-role-switch]').text()).toContain('小C')
      expect(wrapper.get('[data-consultation-role-switch]').attributes('aria-label')).toBe('小C，切换小X咨询')
      expect(wrapper.get('[data-consultation-role-switch] svg').attributes('aria-hidden')).toBe('true')
      expect(wrapper.get('[data-consultation-role-switch] svg path').attributes('d')).toBe('M3 4.5L6 7.5L9 4.5')
      expect(wrapper.get('[data-consultation-role-switch]').text()).not.toContain('⌄')
      expect(wrapper.get('#support-ticket-title').text()).toBe('我的工单')
      expect(wrapper.find('a[href^="/market/login?redirect="]').exists()).toBe(true)
      expect(store.messages).toEqual([])
      store.addMessage({ id: 'corp-msg-c', role: 'user', content: '安装方法', timestamp: 2 })
      await wrapper.get('#career-advisor-input').setValue('小C草稿')
      await wrapper.get('[data-consultation-role-switch]').trigger('click')
      expect(store.messages.map(m => m.content)).toEqual(['我的企业方案'])
      expect(wrapper.get<HTMLTextAreaElement>('#career-advisor-input').element.value).toBe('小X草稿')
      await wrapper.get('[data-consultation-role-switch]').trigger('click')
      expect(store.messages.map(m => m.content)).toEqual(['安装方法'])
      expect(wrapper.get<HTMLTextAreaElement>('#career-advisor-input').element.value).toBe('小C草稿')
    } finally {
      wrapper.unmount()
      history.replaceState({}, '', originalPath)
      target.remove()
    }
  })

  it('shows the body in the same bubble while it is still arriving, then enables final answer actions', async () => {
    const originalPath = location.pathname + location.search + location.hash
    const target = document.createElement('div')
    target.id = 'xc-career-advisor'
    document.body.append(target)
    history.replaceState({}, '', '/solutions.html')
    const { store, wrapper } = visit()
    try {
      store.addMessage({ id: 'corp-msg-live', role: 'assistant', timestamp: 1, isLoading: true,
        progressText: '正在生成答复', content: '' })
      await nextTick()
      const bubble = () => wrapper.findAll('.career-advisor-bubble').at(-1)!
      expect(bubble().get('[role="status"]').text()).toContain('正在生成答复')
      store.messages.at(-1)!.content = '先看<img src="x">'
      await nextTick()
      expect(bubble().get('.career-advisor-streaming').text()).toBe('先看<img src="x">')
      expect(bubble().find('img').exists()).toBe(false)
      expect(bubble().find('button').exists()).toBe(false)
      store.messages.at(-1)!.content = '## 当前官方收费与服务边界\n- **¥3,000** [买断](/pricing.html'
      await nextTick()
      expect(bubble().get('.career-advisor-streaming h2').text()).toBe('当前官方收费与服务边界')
      expect(bubble().get('.career-advisor-streaming li strong').text()).toBe('¥3,000')
      expect(bubble().get('.career-advisor-streaming').text()).not.toContain('[买断]')
      store.updateLastMessage({ content: '先看**订单**。', isLoading: false })
      await nextTick()
      expect(bubble().get('.career-advisor-markdown strong').text()).toBe('订单')
      expect(bubble().get('button').text()).toBe('整理业务需求')
    } finally {
      wrapper.unmount()
      history.replaceState({}, '', originalPath)
      target.remove()
    }
  })

  it('renders advisor Markdown and keeps untrusted HTML inert', async () => {
    const originalPath = location.pathname + location.search + location.hash
    const target = document.createElement('div')
    target.id = 'xc-career-advisor'
    document.body.append(target)
    history.replaceState({}, '', '/solutions.html')
    try {
      const { store, wrapper } = visit()
      store.addMessage({
        id: 'corp-msg-markdown', role: 'assistant',
        content: '## 企业方案\n\n### 1. 确认输入与规则\n\n避免出现“同一字段不同表”。\n\n### 价格边界\n\n**买断**\n\n- 已购软件永久使用\n- [价格](/pricing.html)\n\n### 试跑演示\n\n<script>alert(1)</script>',
        timestamp: 1,
      })
      await nextTick()
      const body = wrapper.get('.career-advisor-bubble .career-advisor-markdown')
      expect(body.get('h2').text()).toBe('企业方案')
      expect(body.findAll('h3').map(h => h.text())).toEqual(['1. 确认输入与规则', '价格边界', '试跑演示'])
      expect(body.get('strong').text()).toBe('买断')
      expect(body.findAll('li')).toHaveLength(2)
      expect(body.get('a').attributes('href')).toBe('/pricing.html')
      expect(body.find('script').exists()).toBe(false)
      const panel = wrapper.get('.career-advisor-solution-body')
      expect(panel.text()).toContain('尚未生成企业方案')
      expect(panel.text()).not.toContain('避免出现')
      expect(panel.find('.career-advisor-markdown').exists()).toBe(false)
      wrapper.unmount()
    } finally {
      history.replaceState({}, '', originalPath)
      target.remove()
    }
  })

  it('retries in place and preserves an advisor-owned plan without technical edits', async () => {
    const originalPath = location.pathname + location.search + location.hash
    const target = document.createElement('div')
    target.id = 'xc-career-advisor'
    document.body.append(target)
    history.replaceState({}, '', '/solutions.html')
    const { wrapper, store } = visit()
    const applyAdvisorSummary = vi.fn(() => true)
    window.XcContactIntake = { applyDraft: vi.fn(), applyAdvisorSummary } as unknown as XcContactIntake
    try {
      store.addMessage({ id: 'corp-msg-question', role: 'user', content: '了解订单', timestamp: 1 })
      store.addMessage({ id: 'corp-msg-failed', role: 'assistant', content: '请重试', timestamp: 2, isError: true })
      await nextTick()
      await wrapper.get('.career-advisor-recovery button').trigger('click')
      expect(store.messages.map(m => m.content)).toEqual(['了解订单', '您可以先了解考勤整理。'])
      expect(store.messages.map(m => m.id)).toEqual(['corp-msg-question', 'corp-msg-failed'])
      const fullPlan = '输入字段。'.repeat(1800) + '\n价格边界与试跑演示。'
      store.updateLastMessage({ content: fullPlan })
      await nextTick()
      await wrapper.get('.career-advisor-solution-body button').trigger('click')
      const draft = wrapper.get<HTMLTextAreaElement>('#advisor-plan-summary')
      expect(draft.element.value).toBe(fullPlan)
      expect(applyAdvisorSummary).not.toHaveBeenCalled()
      await wrapper.get('.career-advisor-plan').trigger('submit')
      expect(applyAdvisorSummary).toHaveBeenCalledWith(fullPlan)

      const source = '每天按订单号核对回款'
      store.updateLastMessage({
        content: '## 小X给您的方案建议\n\n**建议做什么**　先试一张订单。\n\n**您可以这样验收**　订单与回款一致。\n\n**费用与预算（初步估算）**\n\n- 预算 2 万元，具体费用待报价。\n\n**下一步**　这段聊天说明不应在右侧重复。\n\n## 实施明细\n\n**1. 核对回款**\n- 输入：详细订单数据\n**2. 记录差额**\n- 验收标准：留存记录\n**3. 核对客户**\n**4. 汇总月报**\n\n<em>待复核</em>',
        manifestRequirements: source,
      })
      await nextTick()
      const chat = wrapper.get('.career-advisor-bubble .career-advisor-markdown')
      const appendix = chat.get<HTMLDetailsElement>('details')
      expect(appendix.element.open).toBe(false)
      expect(appendix.get('summary').text()).toBe('实施明细')
      expect(appendix.text()).toContain('详细订单数据')
      expect(appendix.find('em').exists()).toBe(false)
      const cards = wrapper.get('.career-advisor-solution-body .advisor-solution-cards')
      expect(cards.text()).toContain('方案摘要')
      expect(cards.text()).toContain('先试一张订单。')
      expect(cards.text()).toContain('订单与回款一致。')
      expect(cards.text()).toContain('预算 2 万元，具体费用待报价。')
      expect(cards.text()).toContain('共 4 项')
      expect(cards.text()).toContain('另有 1 项')
      expect(cards.text()).not.toContain('详细订单数据')
      expect(cards.text()).not.toContain('这段聊天说明')
      expect(cards.find('details').exists()).toBe(false)
      const cardText = cards.text()
      await wrapper.get('.career-advisor-solution-body button').trigger('click')
      expect(wrapper.find('#advisor-plan-summary').exists()).toBe(false)
      const review = wrapper.get('.career-advisor-plan .advisor-solution-cards')
      expect(review.text()).toBe(cardText)
      expect(review.find('details').exists()).toBe(false)
      expect(wrapper.get('.career-advisor-plan button[type="submit"]').text()).toBe('继续获取正式报价')
      expect(applyAdvisorSummary).toHaveBeenCalledTimes(1)
      await wrapper.get('.career-advisor-plan').trigger('submit')
      expect(applyAdvisorSummary).toHaveBeenLastCalledWith(source, 'workflow')
      await wrapper.get('.career-advisor-solution-body button').trigger('click')
      const revise = wrapper.findAll('.career-advisor-plan button').find(button => button.text() === '调整业务需求')!
      expect(revise.exists()).toBe(true)
      await revise.trigger('click')
      expect(wrapper.find('.career-advisor-plan').exists()).toBe(false)
      expect(applyAdvisorSummary).toHaveBeenCalledTimes(2)
    } finally {
      wrapper.unmount()
      delete window.XcContactIntake
      history.replaceState({}, '', originalPath)
      target.remove()
    }
  })

  it('starts live extraction without review or navigating away from chat', async () => {
    const originalPath = location.pathname + location.search + location.hash
    const target = document.createElement('div')
    target.id = 'xc-career-advisor'
    document.body.append(target)
    history.replaceState({}, '', '/solutions.html')
    const { wrapper } = visit()
    const applyAdvisorSummary = vi.fn(() => true)
    vi.mocked(api.agentCorpIntakeFill).mockResolvedValue({ success: true, draft: { industry: '食品制造' } })
    const prefillLiveAdvisorDraft = vi.fn(async (loadDraft: () => Promise<unknown>) => {
      expect(await loadDraft()).toEqual({ industry: '食品制造' })
    })
    window.XcContactIntake = { applyDraft: vi.fn(), applyAdvisorSummary, prefillLiveAdvisorDraft } as unknown as XcContactIntake
    try {
      await wrapper.get('#career-advisor-input').setValue('我们做食品，月底人工核对库存')
      await wrapper.get('#career-advisor-input').trigger('keydown', { key: 'Enter' })
      await vi.waitFor(() => expect(prefillLiveAdvisorDraft).toHaveBeenCalledTimes(1))
      expect(api.agentCorpIntakeFill).toHaveBeenCalledWith({
        message: '从客户已提供的信息整理业务问卷', advisor_context: '我们做食品，月底人工核对库存',
      }, expect.any(AbortSignal))
      expect(applyAdvisorSummary).not.toHaveBeenCalled()
      expect(wrapper.find('#career-advisor-input').exists()).toBe(true)
    } finally {
      wrapper.unmount()
      delete window.XcContactIntake
      history.replaceState({}, '', originalPath)
      target.remove()
    }
  })

  it('automatically opens the configuration dialog for a new plan and preserves the quote handoff', async () => {
    const originalPath = location.pathname + location.search + location.hash
    const target = document.createElement('div')
    target.id = 'xc-career-advisor'
    document.body.append(target)
    history.replaceState({}, '', '/solutions.html')
    const { wrapper, store } = visit()
    const applyAdvisorSummary = vi.fn(() => true)
    vi.mocked(api.agentCorpIntakeFill).mockResolvedValue({ success: true, draft: { industry: '食品制造' } })
    const prefillAdvisorDraft = vi.fn(async (loadDraft: () => Promise<unknown>) => {
      expect(await loadDraft()).toEqual({ industry: '食品制造' })
    })
    window.XcContactIntake = { applyDraft: vi.fn(), applyAdvisorSummary, prefillAdvisorDraft } as unknown as XcContactIntake
    try {
      await wrapper.get('#career-advisor-input').setValue('食品厂方案')
      await wrapper.get('#career-advisor-input').trigger('keydown', { key: 'Enter' })
      await vi.waitFor(() => expect(wrapper.get('dialog').attributes('open')).toBeDefined())
      expect(wrapper.get('dialog').text()).toContain('MES 生产执行管理')
      expect(wrapper.get('.career-advisor-bubble .career-advisor-markdown').text()).not.toContain('MES 生产执行管理')
      const panel = wrapper.get('.career-advisor-solution-body .advisor-solution-cards')
      expect(panel.text()).toContain('系统配置清单')
      expect(panel.text()).toContain('MES 生产执行管理')
      expect(panel.text()).toContain('有 33 项业务能力需核实覆盖范围')
      expect(panel.text()).not.toContain('待核对规则 33')
      const details = wrapper.get<HTMLDetailsElement>('dialog details')
      expect(details.element.open).toBe(false)
      expect(details.get('summary').text()).toBe('查看配置明细')
      expect(details.text()).toContain('待核对规则 33')
      expect(details.text()).toContain('MES 生产执行管理 · 现有配置候选')
      expect(panel.text()).toContain('核对工单')
      expect(panel.text()).not.toContain('先试生产批次。')
      await wrapper.get('dialog [aria-label="关闭系统配置"]').trigger('click')
      expect(wrapper.find('dialog').exists()).toBe(false)
      const actions = wrapper.get('.career-advisor-bubble .career-advisor-message-actions')
      expect(actions.findAll('button').map(button => button.text())).toEqual(['查看系统配置', '查看方案与报价'])
      await actions.get('.career-configuration-open').trigger('click')
      await vi.waitFor(() => expect(wrapper.get('dialog').attributes('open')).toBeDefined())
      await wrapper.get('dialog .career-advisor-send').trigger('click')
      expect(wrapper.find('dialog').exists()).toBe(false)
      expect(applyAdvisorSummary).not.toHaveBeenCalled()
      expect(wrapper.get('.career-advisor-plan .advisor-solution-cards').text()).toContain('MES 生产执行管理')
      await wrapper.get('.career-advisor-plan').trigger('submit')
      expect(applyAdvisorSummary).toHaveBeenCalledWith('食品厂方案', 'workflow')
      expect(prefillAdvisorDraft).toHaveBeenCalledTimes(1)
      expect(api.agentCorpIntakeFill).toHaveBeenCalledWith({
        message: '从客户已提供的信息整理业务问卷', advisor_context: '食品厂方案',
      }, expect.any(AbortSignal))
      expect(store.messages.at(-1)?.manifestRequirements).toBe('食品厂方案')
    } finally {
      wrapper.unmount()
      delete window.XcContactIntake
      history.replaceState({}, '', originalPath)
      target.remove()
    }
  })

  it('shows a quiet welcome after three visible seconds and opens only when clicked', async () => {
    vi.useFakeTimers()
    const visibility = vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('visible')
    const { wrapper, store } = visit()
    try {
      await vi.advanceTimersByTimeAsync(2999)
      expect(wrapper.find('.corp-reception-welcome').exists()).toBe(false)
      await vi.advanceTimersByTimeAsync(1)
      expect(wrapper.get('.corp-reception-welcome').text()).toContain('重复表格')
      expect(store.isOpen).toBe(false)
      expect(store.messages).toEqual([])
      expect(speakCorpIntro).not.toHaveBeenCalled()
      await wrapper.get('.corp-reception-welcome__invite').trigger('click')
      expect(store.isOpen).toBe(true)
      expect(wrapper.find('.corp-reception-welcome').exists()).toBe(false)
      expect(store.messages.map(m => m.content)).toEqual([CORP_RECEPTION_GREETING])
      expect(speakCorpIntro).not.toHaveBeenCalled()
    } finally {
      wrapper.unmount()
      visibility.mockRestore()
    }
  })

  it('respects dismissal across website pages without consuming the chat greeting', async () => {
    vi.useFakeTimers()
    const visibility = vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('visible')
    const first = visit()
    try {
      await vi.advanceTimersByTimeAsync(3000)
      await first.wrapper.get('.corp-reception-welcome__close').trigger('click')
      expect(first.wrapper.find('.corp-reception-welcome').exists()).toBe(false)
      expect(first.store.isOpen).toBe(false)
    } finally {
      first.wrapper.unmount()
    }
    const next = visit()
    try {
      await vi.advanceTimersByTimeAsync(3000)
      expect(next.wrapper.find('.corp-reception-welcome').exists()).toBe(false)
      next.store.openPanel()
      expect(next.store.messages.map(m => m.content)).toEqual([CORP_RECEPTION_GREETING])
    } finally {
      next.wrapper.unmount()
      visibility.mockRestore()
    }
  })

  it('cancels the preview on early engagement and hides an ignored preview after twelve seconds', async () => {
    vi.useFakeTimers()
    const visibility = vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('visible')
    const first = visit()
    try {
      first.store.openPanel()
      first.store.closePanel()
      await vi.advanceTimersByTimeAsync(3000)
      expect(first.wrapper.find('.corp-reception-welcome').exists()).toBe(false)
    } finally {
      first.wrapper.unmount()
    }
    localStorage.clear()
    sessionStorage.clear()
    const next = visit()
    try {
      await vi.advanceTimersByTimeAsync(3000)
      expect(next.wrapper.find('.corp-reception-welcome').exists()).toBe(true)
      await vi.advanceTimersByTimeAsync(12000)
      expect(next.wrapper.find('.corp-reception-welcome').exists()).toBe(false)
      expect(next.store.messages).toEqual([])
      expect(next.store.isOpen).toBe(false)
    } finally {
      next.wrapper.unmount()
      visibility.mockRestore()
    }
  })

  it('opens immediately on engagement without consent, greets once in text, and restores the same conversation on another page', async () => {
    vi.useFakeTimers()
    const { store, wrapper } = visit()
    await vi.advanceTimersByTimeAsync(1500)
    expect(store.messages).toEqual([])
    store.openPanel()
    expect(store.showPermissionDialog).toBe(false)
    expect(store.isOpen).toBe(true)
    expect(store.consentGiven).toBe(false)
    expect(localStorage.getItem('xc_butler_consent')).toBeNull()
    await nextTick()
    expect(store.messages.map(m => m.content)).toEqual([CORP_RECEPTION_GREETING])
    expect(speakCorpIntro).not.toHaveBeenCalled()
    const panel = wrapper.getComponent(FloatingAgentPanel)
    await panel.props('handleInput')('考勤可以整理吗？')
    expect(speakCorpIntro).not.toHaveBeenCalled()
    store.closePanel()
    store.openPanel()
    await vi.advanceTimersByTimeAsync(1500)
    expect(store.messages.filter(m => m.content === CORP_RECEPTION_GREETING)).toHaveLength(1)
    wrapper.unmount()
    const next = visit()
    next.store.openPanel()
    expect(next.store.messages.map(m => m.role)).toEqual(['assistant', 'user', 'assistant'])
    next.store.clearMessages()
    next.store.closePanel()
    next.store.openPanel()
    expect(next.store.messages).toEqual([])
    next.wrapper.unmount()
  })

  it('reads subsequent replies only while the visitor enables the speaker', async () => {
    const { store, wrapper } = visit()
    store.openPanel()
    await nextTick()
    const panel = wrapper.getComponent(FloatingAgentPanel)
    wrapper.getComponent(FloatingAgentPanel).vm.$emit('toggle-read-aloud')
    await nextTick()
    expect(panel.props('readAloud')).toBe(true)
    expect(speakCorpIntro).not.toHaveBeenCalled()
    await panel.props('handleInput')('了解 AI 员工')
    expect(speakCorpIntro).toHaveBeenCalledOnce()
    wrapper.getComponent(FloatingAgentPanel).vm.$emit('toggle-read-aloud')
    await nextTick()
    expect(wrapper.getComponent(FloatingAgentPanel).props('readAloud')).toBe(false)
    await panel.props('handleInput')('还可以做什么？')
    expect(speakCorpIntro).toHaveBeenCalledOnce()
    wrapper.unmount()
  })
})
