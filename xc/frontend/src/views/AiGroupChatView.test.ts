vi.mock('@/components/im/MatureChat.vue', async () => ({ default: (await import('@/test-stubs/MatureChatStub.vue')).default }))
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { ref } from 'vue'

vi.mock('@/composables/messenger/useOpenIMGroup', () => ({
  useOpenIMGroup: () => ({ start: vi.fn().mockResolvedValue(false), history: vi.fn(),
    active: ref(false), connected: ref(false), interrupted: ref(false), retire: vi.fn(), error: ref(''), hasOlder: ref(false) }),
}))

const mocks = vi.hoisted(() => ({
  fetchAiGroups: vi.fn(),
  fetchAiGroupMessages: vi.fn(),
  postAiGroupMessage: vi.fn(),
  createAiGroup: vi.fn(),
  addAiGroupMember: vi.fn(),
  removeAiGroupMember: vi.fn(),
  apiFetch: vi.fn(),
}))

vi.mock('@/api/aiGroups', () => ({
  fetchAiGroups: mocks.fetchAiGroups,
  fetchAiGroupMessages: mocks.fetchAiGroupMessages,
  postAiGroupMessage: mocks.postAiGroupMessage,
  createAiGroup: mocks.createAiGroup,
  addAiGroupMember: mocks.addAiGroupMember,
  removeAiGroupMember: mocks.removeAiGroupMember,
}))

vi.mock('@/utils/apiBase', () => ({
  apiFetch: mocks.apiFetch,
}))

import AiGroupChatView from './AiGroupChatView.vue'

const { fetchAiGroups, fetchAiGroupMessages, postAiGroupMessage, createAiGroup, removeAiGroupMember, apiFetch: apiFetchMock } = mocks

const sampleGroup = {
  id: 'g1',
  name: '测试群',
  member_count: 2,
  last_message_preview: '你好',
  members: [{ employee_id: 'e1', name: 'AI助手A', avatar: '', summary: '' }],
}

const sampleMessage = {
  id: 'm1',
  group_id: 'g1',
  role: 'assistant',
  sender_id: 'e1',
  sender_name: 'AI助手A',
  sender_avatar: '',
  body: '你好，有什么可以帮你？',
  created_at: '2026-06-24T10:00:00Z',
}

const wrappers: ReturnType<typeof mount>[] = []
afterEach(() => { wrappers.splice(0).forEach((wrapper) => wrapper.unmount()); vi.restoreAllMocks() })
function mountView() {
  const wrapper = mount(AiGroupChatView)
  wrappers.push(wrapper)
  return wrapper
}

describe('AiGroupChatView', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    fetchAiGroups.mockResolvedValue([])
    fetchAiGroupMessages.mockResolvedValue([])
    apiFetchMock.mockResolvedValue({
      json: async () => ({ data: { candidates: [] } }),
    } as Response)
  })

  it('opens the supplied group directly without a second group list', async () => {
    const group = { ...sampleGroup, department_key: '', last_message_at: '', members: [] }
    const wrapper = mount(AiGroupChatView, { props: { group } })
    wrappers.push(wrapper)
    await flushPromises()
    expect(wrapper.find('.aigc-list').exists()).toBe(false)
    expect(wrapper.get('.chat-title').text()).toBe('测试群')
    expect(fetchAiGroupMessages).toHaveBeenCalledWith('g1', 'admin', expect.any(AbortSignal))
    expect(fetchAiGroups).not.toHaveBeenCalled()
  })

  it('renders the main container', () => {
    const wrapper = mountView()
    expect(wrapper.find('.aigc').exists()).toBe(true)
  })

  it('renders group list sidebar', () => {
    const wrapper = mountView()
    expect(wrapper.find('.aigc-list').exists()).toBe(true)
  })

  it('renders create group button', () => {
    const wrapper = mountView()
    expect(wrapper.find('.aigc-icon-btn').exists()).toBe(true)
  })

  it('shows loading text when no groups loaded', () => {
    const wrapper = mountView()
    expect(wrapper.find('.aigc-list__body .aigc-empty').text()).toContain('加载中')
  })

  it('loads groups on mount', async () => {
    fetchAiGroups.mockResolvedValue([sampleGroup])
    fetchAiGroupMessages.mockResolvedValue([sampleMessage])
    const wrapper = mountView()
    await flushPromises()
    expect(fetchAiGroups).toHaveBeenCalledWith('admin', expect.any(AbortSignal))
    expect(wrapper.find('.aigc-group__name').text()).toBe('测试群')
  })

  it('selects first group automatically on load', async () => {
    fetchAiGroups.mockResolvedValue([sampleGroup])
    fetchAiGroupMessages.mockResolvedValue([sampleMessage])
    const wrapper = mountView()
    await flushPromises()
    expect(fetchAiGroupMessages).toHaveBeenCalledWith('g1', 'admin', expect.any(AbortSignal))
    expect(wrapper.find('.chat-title').text()).toBe('测试群')
  })

  it('renders messages in chat body', async () => {
    fetchAiGroups.mockResolvedValue([sampleGroup])
    fetchAiGroupMessages.mockResolvedValue([sampleMessage])
    const wrapper = mountView()
    await flushPromises()
    expect(wrapper.find('.chat-message').text()).toContain('你好，有什么可以帮你？')
  })

  it('renders empty chat placeholder when no active group', async () => {
    fetchAiGroups.mockResolvedValue([])
    const wrapper = mountView()
    await flushPromises()
    expect(wrapper.find('.aigc-chat--empty').exists()).toBe(true)
    expect(wrapper.find('.aigc-chat--empty').text()).toContain('选择左侧的群')
  })

  it('shows member count in chat header when present', async () => {
    fetchAiGroups.mockResolvedValue([sampleGroup])
    fetchAiGroupMessages.mockResolvedValue([])
    const wrapper = mountView()
    await flushPromises()
    expect(wrapper.find('.chat-subtitle').text()).toContain('2 个 AI 成员')
  })

  it('shows group member preview when no last_message_preview', async () => {
    const group = { ...sampleGroup, last_message_preview: '' }
    fetchAiGroups.mockResolvedValue([group])
    fetchAiGroupMessages.mockResolvedValue([])
    const wrapper = mountView()
    await flushPromises()
    expect(wrapper.find('.aigc-group__sub').text()).toContain('2 个 AI 成员')
  })

  it('shows invite prompt when group has no members', async () => {
    const group = { ...sampleGroup, member_count: 0, last_message_preview: '' }
    fetchAiGroups.mockResolvedValue([group])
    fetchAiGroupMessages.mockResolvedValue([])
    const wrapper = mountView()
    await flushPromises()
    expect(wrapper.find('.aigc-group__sub').text()).toContain('还没有成员')
  })

  it('disables send button when input is empty', async () => {
    fetchAiGroups.mockResolvedValue([sampleGroup])
    fetchAiGroupMessages.mockResolvedValue([])
    const wrapper = mountView()
    await flushPromises()
    expect(wrapper.find('.chat-send').attributes('disabled')).toBeDefined()
  })

  it('enables send button when input has text', async () => {
    fetchAiGroups.mockResolvedValue([sampleGroup])
    fetchAiGroupMessages.mockResolvedValue([])
    const wrapper = mountView()
    await flushPromises()
    await wrapper.find('.chat-input').setValue('你好')
    expect(wrapper.find('.chat-send').attributes('disabled')).toBeUndefined()
  })

  it.each([{ members: [null] }, { name: ' ' }, { members: 'broken' }])(
    'keeps the confirmed message without replacing the group with a damaged snapshot %#', async damage => {
      fetchAiGroups.mockResolvedValue([sampleGroup])
      const reply = { ...sampleMessage, body: '收到本轮任务' }
      postAiGroupMessage.mockResolvedValueOnce({ messages: [reply], group: { ...sampleGroup, ...damage } })
      const wrapper = mountView()
      await flushPromises()
      await wrapper.get('.chat-input').setValue('已提交的任务')
      await wrapper.get('.chat-send').trigger('click')
      await flushPromises()
      expect(wrapper.get('.chat-title').text()).toBe(sampleGroup.name)
      expect(wrapper.text()).toContain(reply.body)
      expect(wrapper.emitted('group-updated')).toBeUndefined()
      expect(wrapper.get('.chat-input').element).toHaveProperty('value', '')
      expect(postAiGroupMessage).toHaveBeenCalledOnce()
    },
  )

  it('sends message when send button is clicked', async () => {
    fetchAiGroups.mockResolvedValue([sampleGroup])
    fetchAiGroupMessages.mockResolvedValue([])
    postAiGroupMessage.mockResolvedValue({
      messages: [sampleMessage],
      group: sampleGroup,
    })
    const wrapper = mountView()
    await flushPromises()
    await wrapper.find('.chat-input').setValue('你好')
    await wrapper.find('.chat-send').trigger('click')
    await flushPromises()
    expect(postAiGroupMessage).toHaveBeenCalledWith('g1', '你好', [], 'admin', { dispatch: false, signal: expect.any(AbortSignal) })
  })

  it('shows discussion badge for discussion messages', async () => {
    const discussionMsg = {
      ...sampleMessage,
      id: 'd1',
      kind: 'discussion',
      body: '我建议先对齐需求边界，再定负责人。',
    }
    fetchAiGroups.mockResolvedValue([sampleGroup])
    fetchAiGroupMessages.mockResolvedValue([discussionMsg])
    const wrapper = mountView()
    await flushPromises()
    expect(wrapper.find('.chat-label').text()).toBe('讨论')
    expect(wrapper.find('.chat-row').text()).toContain('讨论')
  })

  it.each([
    [undefined, undefined, '待复核'],
    ['unknown', undefined, '待复核'],
    ['cancelled', undefined, '待复核'],
    ['failed', undefined, '待复核'],
    ['completed', undefined, '待复核'],
    ['completed', { status: 'needs_review', completed: 2, total: 2 }, '待复核'],
    ['completed', { status: 'completed', completed: 1, total: 2 }, '待复核'],
    ['completed', { status: 'completed', completed: 0, total: 0 }, '待复核'],
    ['completed', { status: 'completed', completed: 2, total: 2, task_ids: ['a'] }, '待复核'],
    ['completed', { status: 'completed', completed: 2, total: 2, task_ids: ['a', 'a'] }, '待复核'],
    ['completed', { status: 'completed', completed: 2, total: 2, task_ids: ['a', 'b'] }, '可验收'],
  ] as const)('checks acceptance evidence before displaying a positive badge %#', async (status, payload, badge) => {
    fetchAiGroups.mockResolvedValue([sampleGroup])
    fetchAiGroupMessages.mockResolvedValue([{ ...sampleMessage, kind: 'work_acceptance', status, payload }])
    const wrapper = mountView()
    await flushPromises()
    expect(wrapper.get('.chat-label').text()).toBe(badge)
  })

  it('shows needs-review badge for false acceptance', async () => {
    const acceptanceMsg = {
      ...sampleMessage,
      id: 'a1',
      kind: 'work_acceptance',
      status: 'needs_review',
      body: '【小C验收】需要复核 0/2',
    }
    fetchAiGroups.mockResolvedValue([sampleGroup])
    fetchAiGroupMessages.mockResolvedValue([acceptanceMsg])
    const wrapper = mountView()
    await flushPromises()
    expect(wrapper.find('.chat-label').text()).toBe('待复核')
    expect(wrapper.find('.chat-label').text()).toContain('待复核')
  })

  it('sends message in dispatch mode when dispatch toggle is active', async () => {
    fetchAiGroups.mockResolvedValue([sampleGroup])
    fetchAiGroupMessages.mockResolvedValue([])
    postAiGroupMessage.mockResolvedValue({
      messages: [
        {
          ...sampleMessage,
          id: 'work-1',
          kind: 'work_report',
          body: '【AI助手A 执行汇报】\n状态：完成',
        },
      ],
      group: sampleGroup,
    })
    const wrapper = mountView()
    await flushPromises()
    await wrapper.find('.aigc-text-btn[aria-pressed]').trigger('click')
    await wrapper.find('.chat-input').setValue('整理客户数据')
    await wrapper.find('.chat-send').trigger('click')
    await flushPromises()
    expect(postAiGroupMessage).toHaveBeenCalledWith('g1', '整理客户数据', [], 'admin', {
      dispatch: true, signal: expect.any(AbortSignal),
    })
    expect(wrapper.text()).toContain('执行汇报')
  })

  it('shows typing indicator while sending', async () => {
    fetchAiGroups.mockResolvedValue([sampleGroup])
    fetchAiGroupMessages.mockResolvedValue([])
    let resolvePost: (v: unknown) => void
    postAiGroupMessage.mockReturnValue(
      new Promise((resolve) => {
        resolvePost = resolve
      }),
    )
    const wrapper = mountView()
    await flushPromises()
    await wrapper.find('.chat-input').setValue('你好')
    await wrapper.find('.chat-send').trigger('click')
    await flushPromises()
    expect(wrapper.find('.chat-busy').exists()).toBe(true)
    resolvePost!({ messages: [sampleMessage], group: null })
    await flushPromises()
    expect(wrapper.find('.chat-busy').exists()).toBe(false)
  })

  it('clears input after sending', async () => {
    fetchAiGroups.mockResolvedValue([sampleGroup])
    fetchAiGroupMessages.mockResolvedValue([])
    postAiGroupMessage.mockResolvedValue({ messages: [sampleMessage], group: null })
    const wrapper = mountView()
    await flushPromises()
    await wrapper.find('.chat-input').setValue('你好')
    await wrapper.find('.chat-send').trigger('click')
    await flushPromises()
    expect((wrapper.find('.chat-input').element as HTMLInputElement).value).toBe('')
  })

  it('toggles members panel when group members button is clicked', async () => {
    fetchAiGroups.mockResolvedValue([sampleGroup])
    fetchAiGroupMessages.mockResolvedValue([])
    const wrapper = mountView()
    await flushPromises()
    expect(wrapper.find('.aigc-members').exists()).toBe(false)
    await wrapper.find('.aigc-text-btn:not([aria-pressed])').trigger('click')
    expect(wrapper.find('.aigc-members').exists()).toBe(true)
  })

  it('renders existing members in members panel', async () => {
    fetchAiGroups.mockResolvedValue([sampleGroup])
    fetchAiGroupMessages.mockResolvedValue([])
    const wrapper = mountView()
    await flushPromises()
    await wrapper.find('.aigc-text-btn:not([aria-pressed])').trigger('click')
    expect(wrapper.text()).toContain('AI助手A')
  })

  it('removes member when remove button is clicked', async () => {
    const updatedGroup = { ...sampleGroup, members: [] }
    fetchAiGroups.mockResolvedValue([sampleGroup])
    fetchAiGroupMessages.mockResolvedValue([])
    removeAiGroupMember.mockResolvedValue(updatedGroup)
    const wrapper = mountView()
    await flushPromises()
    await wrapper.find('.aigc-text-btn:not([aria-pressed])').trigger('click')
    const removeBtn = wrapper.find('.aigc-text-btn--danger')
    await removeBtn.trigger('click')
    await flushPromises()
    expect(removeAiGroupMember).toHaveBeenCalledWith('g1', 'e1', 'admin', expect.any(AbortSignal))
  })

  it('creates new group when create button is clicked and prompt is filled', async () => {
    fetchAiGroups.mockResolvedValue([])
    createAiGroup.mockResolvedValue({ id: 'g2', name: '新群', member_count: 0, members: [] })
    const promptSpy = vi.spyOn(window, 'prompt').mockReturnValue('新群')
    const wrapper = mountView()
    await flushPromises()
    await wrapper.find('.aigc-icon-btn').trigger('click')
    await flushPromises()
    expect(createAiGroup).toHaveBeenCalledWith('新群', 'admin', expect.any(AbortSignal))
    promptSpy.mockRestore()
  })

  it('does not create group when prompt is cancelled', async () => {
    fetchAiGroups.mockResolvedValue([])
    const promptSpy = vi.spyOn(window, 'prompt').mockReturnValue(null)
    const wrapper = mountView()
    await flushPromises()
    await wrapper.find('.aigc-icon-btn').trigger('click')
    await flushPromises()
    expect(createAiGroup).not.toHaveBeenCalled()
    promptSpy.mockRestore()
  })

  it('does not create group when prompt is empty', async () => {
    fetchAiGroups.mockResolvedValue([])
    const promptSpy = vi.spyOn(window, 'prompt').mockReturnValue('   ')
    const wrapper = mountView()
    await flushPromises()
    await wrapper.find('.aigc-icon-btn').trigger('click')
    await flushPromises()
    expect(createAiGroup).not.toHaveBeenCalled()
    promptSpy.mockRestore()
  })

  it('loads employees on mount', async () => {
    fetchAiGroups.mockResolvedValue([])
    apiFetchMock.mockResolvedValue({
      json: async () => ({
        data: {
          candidates: [
            { employee_id: 'e1', name: '员工1' },
            { employee_id: 'e2', name: '员工2' },
          ],
        },
      }),
    } as Response)
    mountView()
    await flushPromises()
    expect(apiFetchMock).toHaveBeenCalledWith(
      '/api/admin/ai-groups/candidates',
      expect.objectContaining({ headers: { 'Content-Type': 'application/json' } }),
    )
  })

  it('shows empty state in chat when group has no messages', async () => {
    fetchAiGroups.mockResolvedValue([sampleGroup])
    fetchAiGroupMessages.mockResolvedValue([])
    const wrapper = mountView()
    await flushPromises()
    expect(wrapper.find('.chat-empty').exists()).toBe(true)
  })

  it('shows different empty state text when group has members vs no members', async () => {
    const groupWithMembers = { ...sampleGroup, member_count: 2 }
    fetchAiGroups.mockResolvedValue([groupWithMembers])
    fetchAiGroupMessages.mockResolvedValue([])
    const wrapper = mountView()
    await flushPromises()
    expect(wrapper.find('.chat-empty').text()).toContain('暂无消息')
  })

  it('renders user message with is-user class', async () => {
    fetchAiGroups.mockResolvedValue([sampleGroup])
    fetchAiGroupMessages.mockResolvedValue([])
    const userMsg = { ...sampleMessage, id: 'm2', role: 'user', sender_id: 'user', body: '用户消息' }
    postAiGroupMessage.mockResolvedValue({ messages: [userMsg], group: null })
    const wrapper = mountView()
    await flushPromises()
    await wrapper.find('.chat-input').setValue('用户消息')
    await wrapper.find('.chat-send').trigger('click')
    await flushPromises()
    const userMsgEl = wrapper.findAll('.chat-row').find((m) => m.classes().includes('mine'))
    expect(userMsgEl).toBeTruthy()
    expect(userMsgEl!.text()).toContain('用户消息')
  })

  it('handles fetchAiGroups error gracefully', async () => {
    fetchAiGroups.mockRejectedValue(new Error('network'))
    const wrapper = mountView()
    await flushPromises()
    expect(wrapper.find('.aigc').exists()).toBe(true)
  })

  it('handles fetchAiGroupMessages error gracefully', async () => {
    fetchAiGroups.mockResolvedValue([sampleGroup])
    fetchAiGroupMessages.mockRejectedValue(new Error('network'))
    const wrapper = mountView()
    await flushPromises()
    expect(wrapper.find('.aigc-chat').exists()).toBe(true)
  })

  it('handles postAiGroupMessage error gracefully', async () => {
    fetchAiGroups.mockResolvedValue([sampleGroup])
    fetchAiGroupMessages.mockResolvedValue([])
    postAiGroupMessage.mockRejectedValue(new Error('send failed'))
    const wrapper = mountView()
    await flushPromises()
    await wrapper.find('.chat-input').setValue('你好')
    await wrapper.find('.chat-send').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('请先重新连接并核对群消息')
    expect(wrapper.text()).not.toContain('正在连接…')
    expect(wrapper.get('.chat-input').element).toHaveProperty('value', '你好')
  })

  it('renders AI avatar with first character of sender_name', async () => {
    fetchAiGroups.mockResolvedValue([sampleGroup])
    fetchAiGroupMessages.mockResolvedValue([sampleMessage])
    const wrapper = mountView()
    await flushPromises()
    const avatar = wrapper.find('.chat-avatar')
    expect(avatar.exists()).toBe(true)
    expect(avatar.text()).toBe('A')
  })

  it('uses "AI" as fallback when sender_name is empty', async () => {
    const msg = { ...sampleMessage, sender_name: '' }
    fetchAiGroups.mockResolvedValue([sampleGroup])
    fetchAiGroupMessages.mockResolvedValue([msg])
    const wrapper = mountView()
    await flushPromises()
    const avatar = wrapper.find('.chat-avatar')
    expect(avatar.text()).toBe('A')
  })

  it('selects a group when group item is clicked', async () => {
    const g1 = { ...sampleGroup, id: 'g1', name: '群1' }
    const g2 = { ...sampleGroup, id: 'g2', name: '群2', members: [] }
    fetchAiGroups.mockResolvedValue([g1, g2])
    fetchAiGroupMessages.mockResolvedValue([])
    const wrapper = mountView()
    await flushPromises()
    fetchAiGroupMessages.mockClear()
    const groups = wrapper.findAll('.aigc-group')
    await groups[1].trigger('click')
    await flushPromises()
    expect(fetchAiGroupMessages).toHaveBeenCalledWith('g2', 'admin', expect.any(AbortSignal))
  })

  it('marks selected group as active', async () => {
    fetchAiGroups.mockResolvedValue([sampleGroup])
    fetchAiGroupMessages.mockResolvedValue([])
    const wrapper = mountView()
    await flushPromises()
    const group = wrapper.find('.aigc-group')
    expect(group.classes()).toContain('is-active')
  })

  it('sends message on enter key in input', async () => {
    fetchAiGroups.mockResolvedValue([sampleGroup])
    fetchAiGroupMessages.mockResolvedValue([])
    postAiGroupMessage.mockResolvedValue({ messages: [], group: null })
    const wrapper = mountView()
    await flushPromises()
    await wrapper.find('.chat-input').setValue('回车发送')
    await wrapper.find('.chat-input').trigger('keyup.enter')
    await flushPromises()
    expect(postAiGroupMessage).toHaveBeenCalled()
  })

  it('does not send empty message on enter', async () => {
    fetchAiGroups.mockResolvedValue([sampleGroup])
    fetchAiGroupMessages.mockResolvedValue([])
    const wrapper = mountView()
    await flushPromises()
    await wrapper.find('.chat-input').trigger('keyup.enter')
    await flushPromises()
    expect(postAiGroupMessage).not.toHaveBeenCalled()
  })

  it('does not send when already sending', async () => {
    fetchAiGroups.mockResolvedValue([sampleGroup])
    fetchAiGroupMessages.mockResolvedValue([])
    let resolvePost: (v: unknown) => void
    postAiGroupMessage.mockReturnValue(
      new Promise((resolve) => {
        resolvePost = resolve
      }),
    )
    const wrapper = mountView()
    await flushPromises()
    await wrapper.find('.chat-input').setValue('第一条')
    await wrapper.find('.chat-send').trigger('click')
    await flushPromises()
    postAiGroupMessage.mockClear()
    await wrapper.find('.chat-input').setValue('第二条')
    await wrapper.find('.chat-send').trigger('click')
    await flushPromises()
    expect(postAiGroupMessage).not.toHaveBeenCalled()
    resolvePost!({ messages: [sampleMessage], group: null })
    await flushPromises()
  })
  it.each(['success', 'empty', 'error'])('adds a catalog employee through the membership drawer: %s', async (result) => {
    const employee = { employee_id: 'e2', mod_id: 'mod-2', name: '新增员工', avatar: '/avatars/e2.png', summary: '待加入' }
    const other = { ...sampleGroup, id: 'g2', name: '另一个群' }
    fetchAiGroups.mockResolvedValue([{ ...sampleGroup, members: [{ ...sampleGroup.members[0], avatar: 'https://example.com/e1.png' }] }, other])
    apiFetchMock.mockResolvedValue({ json: async () => ({ candidates: [
      { employee_id: 'e1', name: '已加入' }, employee, { employee_id: 'e3', name: '无头像' }, {},
    ] }) })
    mocks.addAiGroupMember.mockResolvedValue(result === 'success' ? { ...sampleGroup, members: [...sampleGroup.members, employee], member_count: 3 } : null)
    if (result === 'error') mocks.addAiGroupMember.mockRejectedValueOnce(new Error('member service offline'))
    const wrapper = mountView()
    await flushPromises()
    await wrapper.get('.aigc-text-btn:not([aria-pressed])').trigger('click')
    expect(wrapper.findAll('.aigc-member--add')).toHaveLength(2)
    expect(wrapper.get('.aigc-member:not(button) img').attributes('src')).toBe('https://example.com/e1.png')
    const candidate = wrapper.get('.aigc-member--add')
    expect(candidate.get('img').attributes('src')).toBe('/avatars/e2.png')
    await candidate.trigger('click')
    await flushPromises()
    expect(mocks.addAiGroupMember).toHaveBeenCalledWith('g1', employee, 'admin', expect.any(AbortSignal))
    expect(wrapper.findAll('.aigc-member--add')).toHaveLength(result === 'success' ? 1 : 2)
    expect(wrapper.findAll('.aigc-group')[1].text()).toContain('另一个群')
    expect(wrapper.get('.aigc-members__head').text()).toContain(result === 'success' ? '3' : '2')
  })

  it('keeps the group usable when employee discovery fails', async () => {
    fetchAiGroups.mockResolvedValue([sampleGroup])
    apiFetchMock.mockRejectedValueOnce(new Error('employee service offline'))
    const wrapper = mountView()
    await flushPromises()
    await wrapper.get('.aigc-text-btn:not([aria-pressed])').trigger('click')
    expect(wrapper.text()).toContain('员工列表加载失败')
    expect(wrapper.get('.chat-title').text()).toBe('测试群')
  })

})

describe('group chat recovery', () => {
  beforeEach(() => {
    vi.useFakeTimers()
    vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('visible')
    vi.clearAllMocks()
    fetchAiGroups.mockResolvedValue([sampleGroup, { ...sampleGroup, id: 'g2' }])
    fetchAiGroupMessages.mockResolvedValue([])
  })
  afterEach(() => vi.useRealTimers())

  it('distinguishes an empty list from a timed-out list and allows retry', async () => {
    fetchAiGroups.mockReturnValueOnce(new Promise(() => {})).mockResolvedValueOnce([])
    const wrapper = mountView()
    await vi.advanceTimersByTimeAsync(15_000)
    expect(wrapper.text()).toContain('群列表加载失败')
    expect(fetchAiGroups.mock.calls[0][1].aborted).toBe(true)
    await wrapper.get('.aigc-empty button').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('暂无群聊')
    expect(wrapper.text()).not.toContain('加载中')
  })

  it('reconnects after initial history stalls and ignores the late history', async () => {
    let finish!: (rows: typeof sampleMessage[]) => void
    fetchAiGroupMessages.mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
    const wrapper = mountView()
    await flushPromises()
    await vi.advanceTimersByTimeAsync(15_000)
    expect(wrapper.text()).toContain('重新连接')
    expect(fetchAiGroupMessages.mock.calls[0][2].aborted).toBe(true)
    await wrapper.get('[role="alert"] button').trigger('click')
    await flushPromises()
    finish([sampleMessage])
    await flushPromises()
    expect(wrapper.text()).not.toContain(sampleMessage.body)
    expect(wrapper.find('.chat-busy').exists()).toBe(false)
  })

  it.each([{ messages: [] }, { messages: [{ ...sampleMessage, group_id: 'g2' }] }, { messages: [{ ...sampleMessage, id: 7 }] }])('does not clear a draft for a missing or foreign receipt %#', async ({ messages }) => {
    postAiGroupMessage.mockResolvedValueOnce({ messages })
    const wrapper = mountView()
    await flushPromises()
    await wrapper.get('.chat-input').setValue('原群草稿')
    await wrapper.get('.chat-send').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('发送结果尚未确认')
    expect(wrapper.text()).not.toContain(sampleMessage.body)
    expect(wrapper.get('.chat-input').element).toHaveProperty('value', '原群草稿')
  })

  it('keeps an uncertain dispatch in its group and does not resubmit on reconnect', async () => {
    let finish!: (value: unknown) => void
    postAiGroupMessage.mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
    const wrapper = mountView()
    await flushPromises()
    await wrapper.get('[aria-pressed]').trigger('click')
    await wrapper.get('.chat-input').setValue('核对进度')
    await wrapper.get('.chat-send').trigger('click')
    await vi.advanceTimersByTimeAsync(90_000)
    expect(wrapper.text()).toContain('发送结果尚未确认')
    expect(postAiGroupMessage.mock.calls[0][4].signal.aborted).toBe(true)
    expect(wrapper.get('.chat-send').attributes('disabled')).toBeDefined()
    expect(wrapper.find('.aigc-reviewed').exists()).toBe(false)
    const reads = fetchAiGroupMessages.mock.calls.length
    await vi.advanceTimersByTimeAsync(5000)
    expect(fetchAiGroupMessages.mock.calls.length).toBeGreaterThan(reads)
    await wrapper.get('[role="alert"] button').trigger('click')
    await flushPromises()
    expect(wrapper.get('.chat-input').element).toHaveProperty('value', '核对进度')
    await wrapper.findAll('.aigc-group')[1].trigger('click')
    await flushPromises()
    expect(wrapper.get('.chat-input').element).toHaveProperty('value', '')
    expect(wrapper.get('[aria-pressed]').attributes('aria-pressed')).toBe('false')
    finish({ messages: [sampleMessage] })
    await flushPromises()
    expect(wrapper.text()).not.toContain(sampleMessage.body)
    expect(postAiGroupMessage).toHaveBeenCalledTimes(1)
  })
})

describe('recovering group management receipts', () => {
  beforeEach(() => {
    vi.useFakeTimers()
    vi.clearAllMocks()
    fetchAiGroups.mockResolvedValue([sampleGroup, { ...sampleGroup, id: 'g2', name: '第二群' }])
    fetchAiGroupMessages.mockResolvedValue([])
    apiFetchMock.mockResolvedValue({ json: async () => ({ candidates: [] }) })
  })
  afterEach(() => vi.useRealTimers())

  async function drawer() {
    const wrapper = mountView()
    await flushPromises()
    await wrapper.get('[aria-expanded]').trigger('click')
    return wrapper
  }

  it('does not repeat an unconfirmed removal and checks the current group without another write', async () => {
    let finish!: (group: unknown) => void
    removeAiGroupMember.mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
    const wrapper = await drawer()
    const remove = wrapper.get('.aigc-text-btn--danger')
    await remove.trigger('click')
    await remove.trigger('click')
    expect(removeAiGroupMember).toHaveBeenCalledOnce()
    await vi.advanceTimersByTimeAsync(15_000)
    expect(wrapper.text()).toContain('核对群成员')
    fetchAiGroups.mockResolvedValueOnce([{ ...sampleGroup, members: [], member_count: 0 }])
    await wrapper.get('.aigc-member-check').trigger('click')
    await flushPromises()
    expect(removeAiGroupMember).toHaveBeenCalledOnce()
    expect(wrapper.find('.aigc-text-btn--danger').exists()).toBe(false)
    finish(sampleGroup)
    await flushPromises()
    expect(wrapper.emitted('group-updated')).toHaveLength(1)
  })

  it.each([null, { ...sampleGroup, id: 'g2', members: [] }, sampleGroup])('does not accept an unrelated or unchanged removal %#', async result => {
    removeAiGroupMember.mockResolvedValueOnce(result)
    const wrapper = await drawer()
    await wrapper.get('.aigc-text-btn--danger').trigger('click')
    await flushPromises()
    expect(wrapper.get('.chat-title').text()).toBe('测试群')
    expect(wrapper.emitted('group-updated')).toBeUndefined()
    expect(wrapper.get('.aigc-members [role="alert"]').text()).toContain('移出')
  })

  it('keeps an uncertain removal locked when the same group has conflicting membership', async () => {
    removeAiGroupMember.mockRejectedValueOnce(new Error('lost response'))
    const wrapper = await drawer()
    await wrapper.get('.aigc-text-btn--danger').trigger('click')
    await flushPromises()
    fetchAiGroups.mockResolvedValueOnce([sampleGroup, { ...sampleGroup, members: [] }])
    await wrapper.get('.aigc-member-check').trigger('click')
    await flushPromises()
    expect(wrapper.find('.aigc-member-check').exists()).toBe(true)
    expect(wrapper.emitted('group-updated')).toBeUndefined()
    expect(removeAiGroupMember).toHaveBeenCalledOnce()
  })

  it('keeps creation locked while a directory refresh is incomplete', async () => {
    vi.spyOn(window, 'prompt').mockReturnValue('新群')
    createAiGroup.mockRejectedValueOnce(new Error('lost response'))
    const wrapper = mountView()
    await flushPromises()
    await wrapper.get('.aigc-icon-btn').trigger('click')
    await flushPromises()
    fetchAiGroups.mockResolvedValueOnce([null, sampleGroup])
    await wrapper.get('.aigc-list [role="alert"] button').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('核对群列表')
    expect(wrapper.get('.aigc-icon-btn').attributes('disabled')).toBeDefined()
    expect(createAiGroup).toHaveBeenCalledOnce()
  })

  it('allows checking the list after a lost create receipt without creating twice', async () => {
    vi.spyOn(window, 'prompt').mockReturnValue('新群')
    createAiGroup.mockReturnValueOnce(new Promise(() => {}))
    const wrapper = mountView()
    await flushPromises()
    await wrapper.get('.aigc-icon-btn').trigger('click')
    await wrapper.get('.aigc-icon-btn').trigger('click')
    await vi.advanceTimersByTimeAsync(15_000)
    expect(createAiGroup).toHaveBeenCalledOnce()
    expect(wrapper.text()).toContain('核对群列表')
    await wrapper.get('.aigc-list [role="alert"] button').trigger('click')
    await flushPromises()
    expect(fetchAiGroups).toHaveBeenCalledTimes(2)
    expect(createAiGroup).toHaveBeenCalledOnce()
  })

  it('retries stalled discovery against the group directory and skips malformed entries', async () => {
    apiFetchMock.mockReturnValueOnce(new Promise(() => {}))
    const wrapper = await drawer()
    await vi.advanceTimersByTimeAsync(15_000)
    expect(wrapper.text()).toContain('员工列表加载失败')
    apiFetchMock.mockResolvedValueOnce({ json: async () => ({ candidates: [null, { employee_id: 'e3', name: '新员工' }] }) })
    await wrapper.get('.aigc-members [role="alert"] button').trigger('click')
    await flushPromises()
    expect(wrapper.get('.aigc-member--add').text()).toContain('新员工')
    expect(apiFetchMock).toHaveBeenLastCalledWith('/api/admin/ai-groups/candidates', expect.anything())
  })
  it('ignores late changes across groups and requires a current roster before sending', async () => {
    let finish!: (group: unknown) => void
    removeAiGroupMember.mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
    const wrapper = await drawer()
    await wrapper.get('.chat-input').setValue('待发消息')
    await wrapper.get('.aigc-text-btn--danger').trigger('click')
    await wrapper.findAll('.aigc-group')[1].trigger('click')
    await flushPromises()
    expect(removeAiGroupMember.mock.calls[0][3].aborted).toBe(true)
    finish({ ...sampleGroup, members: [] })
    await flushPromises()
    expect(wrapper.get('.chat-title').text()).toBe('第二群')
    expect(wrapper.emitted('group-updated')).toBeUndefined()
    await wrapper.findAll('.aigc-group')[0].trigger('click')
    await flushPromises()
    await wrapper.get('[aria-expanded]').trigger('click')
    expect(wrapper.get('.chat-send').attributes('disabled')).toBeDefined()
    await wrapper.get('.aigc-member-check').trigger('click')
    await flushPromises()
    expect(wrapper.get('.chat-send').attributes('disabled')).toBeUndefined()
    expect(wrapper.get('.chat-input').element).toHaveProperty('value', '待发消息')
    expect(postAiGroupMessage).not.toHaveBeenCalled()
    expect(removeAiGroupMember).toHaveBeenCalledOnce()
  })

})

describe('group directory recovery', () => {
  it.each([
    [null], [{ ...sampleGroup, id: ' ' }], [{ ...sampleGroup, id: 'bad-members', members: [null] }],
    [{ ...sampleGroup, id: 'duplicate' }, { ...sampleGroup, id: 'duplicate' }],
  ])('opens only the unambiguous group after damaged entries %#', async (...bad) => {
    vi.clearAllMocks()
    fetchAiGroups.mockResolvedValue([...bad, sampleGroup])
    fetchAiGroupMessages.mockResolvedValue([])
    const wrapper = mountView()
    await flushPromises()
    expect(wrapper.findAll('.aigc-group')).toHaveLength(1)
    expect(fetchAiGroupMessages).toHaveBeenCalledExactlyOnceWith('g1', 'admin', expect.any(AbortSignal))
    expect(wrapper.get('.aigc-list__body [role="alert"]').text()).toContain('重试')
  })

  it('recovers an unreadable directory without selecting an invalid group', async () => {
    vi.clearAllMocks()
    fetchAiGroups.mockResolvedValueOnce([{ ...sampleGroup, id: '' }]).mockResolvedValue([sampleGroup])
    fetchAiGroupMessages.mockResolvedValue([])
    const wrapper = mountView()
    await flushPromises()
    expect(fetchAiGroupMessages).not.toHaveBeenCalled()
    await wrapper.get('.aigc-list__body [role="alert"] button').trigger('click')
    await flushPromises()
    expect(wrapper.findAll('.aigc-group')).toHaveLength(1)
    expect(wrapper.find('.aigc-list__body [role="alert"]').exists()).toBe(false)
  })
})

describe('group send receipt identity', () => {
  const original = { ...sampleMessage, id: 'sent', role: 'user', sender_id: 'user', body: '整理客户数据' }
  const reply = { ...sampleMessage, id: 'new-reply', role: 'ai', body: '本轮工作报告' }
  beforeEach(() => {
    vi.clearAllMocks()
    fetchAiGroups.mockResolvedValue([sampleGroup])
    fetchAiGroupMessages.mockResolvedValue([sampleMessage])
    apiFetchMock.mockResolvedValue({ json: async () => ({ data: { candidates: [] } }) } as Response)
  })

  it.each([
    [sampleMessage],
    [{ ...original, body: '另一项工作' }, reply],
    [original, { ...reply, id: original.id }],
    [original, { ...original, id: 'another' }],
    [{ ...original, id: 'local-1' }],
    [{ ...original, sender_id: 'employee' }],
  ].map(messages => ({ messages })))('keeps an uncertain dispatch for a stale or conflicting same-group reply %#', async ({ messages }) => {
    postAiGroupMessage.mockResolvedValueOnce({ messages, group: sampleGroup })
    const wrapper = mountView()
    await flushPromises()
    await wrapper.get('.aigc-text-btn[aria-pressed]').trigger('click')
    await wrapper.get('.chat-input').setValue(original.body)
    await wrapper.get('.chat-send').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('发送结果尚未确认')
    expect(wrapper.text()).not.toContain(reply.body)
    expect(wrapper.get('.chat-input').element).toHaveProperty('value', original.body)
    expect(wrapper.emitted('group-updated')).toBeUndefined()
    expect(postAiGroupMessage).toHaveBeenCalledOnce()
  })
})
