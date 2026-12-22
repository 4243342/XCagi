import { describe, expect, it, vi, beforeEach, afterEach } from 'vitest'
import { mount } from '@vue/test-utils'
import { ref } from 'vue'
import WbQuickActions from './WbQuickActions.vue'
import WbChatSidePanel from './WbChatSidePanel.vue'
import type { WorkbenchHomeCtx } from './assemble'

function makeWb(overrides: Record<string, unknown> = {}) {
  const conversations = ref([
    {
      id: 'c-old',
      title: '旧会话',
      createdAt: 1,
      updatedAt: 10,
      pinned: false,
      messages: [],
    },
    {
      id: 'c-pin',
      title: '置顶会话',
      createdAt: 2,
      updatedAt: 5,
      pinned: true,
      messages: [],
    },
  ])
  const wb = {
    homeSuggestionChips: ref([] as string[]),
    applyStarterPrompt: vi.fn(),
    onWbNewChat: vi.fn(),
    conversations,
    activeConversationId: ref('c-old'),
    pickConversation: vi.fn(),
    _pinConversation: vi.fn(),
    _renameConversation: vi.fn(),
    _removeConversation: vi.fn(),
    persistConversations: vi.fn(),
    wbNav: { isMobile: false },
    wbSidebar: {
      setConversations: vi.fn(),
      pickConversation: vi.fn(),
    },
    orchestrationSession: ref({ session_id: 's-1', title: '制作订单员工', status: 'running', steps: [{}, {}] }),
    orchPhase: ref('running'),
    convTimeFormat: vi.fn(() => '刚刚'),
    formatHomeConvTime: vi.fn(() => '刚刚'),
    ...overrides,
  }
  return { wb: wb as unknown as WorkbenchHomeCtx, raw: wb }
}

describe('workbench smart chat chrome', () => {
  beforeEach(() => {
    vi.restoreAllMocks()
  })
  afterEach(() => {
    vi.restoreAllMocks()
  })

  it('renders quick actions from personal suggestions and falls back when empty', async () => {
    const { wb, raw } = makeWb({ homeSuggestionChips: ref([]) })
    const wrapper = mount(WbQuickActions, { props: { wb } })
    const buttons = wrapper.findAll('.wb-smart-quick-btn')
    expect(buttons.length).toBeGreaterThan(1)
    await buttons[0].trigger('click')
    expect(raw.applyStarterPrompt).toHaveBeenCalledWith('帮我分析数据')
    await wrapper.findAll('.wb-smart-quick-btn--new')[0].trigger('click')
    expect(raw.onWbNewChat).toHaveBeenCalled()

    const suggestionWb = makeWb({ homeSuggestionChips: ref(['自定义话术']) })
    const wrapper2 = mount(WbQuickActions, { props: { wb: suggestionWb.wb } })
    expect(wrapper2.text()).toContain('自定义话术')
    await wrapper2.findAll('.wb-smart-quick-btn')[0].trigger('click')
    expect(suggestionWb.raw.applyStarterPrompt).toHaveBeenCalledWith('自定义话术')
  })

  it('lists pinned conversations first and switches to task tab', async () => {
    const { wb, raw } = makeWb()
    const wrapper = mount(WbChatSidePanel, { props: { wb } })
    const rows = wrapper.findAll('.wb-smart-conv-item')
    expect(rows).toHaveLength(2)
    expect(rows[0].text()).toContain('置顶会话')
    await rows[1].find('.wb-smart-conv-main').trigger('click')
    expect(raw.pickConversation).toHaveBeenCalledWith('c-old')

    await wrapper.findAll('.wb-smart-side-tab')[0].trigger('click')
    expect(wrapper.text()).toContain('制作订单员工')
    expect(wrapper.text()).toContain('2 步')

    await wrapper.find('.wb-smart-side-close').trigger('click')
    expect(wrapper.emitted('close')).toBeTruthy()
  })

  it('supports pin, rename and remove conversation actions', async () => {
    const promptSpy = vi.fn(() => '新标题')
    ;(window as unknown as { prompt: typeof promptSpy }).prompt = promptSpy
    const { wb, raw } = makeWb()
    const wrapper = mount(WbChatSidePanel, { props: { wb } })
    const row = wrapper.findAll('.wb-smart-conv-item')[0]
    const actions = row.findAll('.wb-smart-conv-action')
    await actions[0].trigger('click')
    expect(raw._pinConversation).toHaveBeenCalledWith('c-pin')
    await actions[1].trigger('click')
    expect(promptSpy).toHaveBeenCalled()
    expect(raw._renameConversation).toHaveBeenCalledWith('c-pin', '新标题')
    await actions[2].trigger('click')
    expect(raw._removeConversation).toHaveBeenCalledWith('c-pin')
    expect(raw.persistConversations).toHaveBeenCalled()
  })
})
