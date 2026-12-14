import { afterEach, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { ref } from 'vue'
import { createGroupChatRecovery } from '@/composables/messenger/groupChatRecovery'
import { productReadAccountEpoch } from '@/utils/productReadAccountScope'
import AiGroupChatView from './AiGroupChatView.vue'
const mocks = vi.hoisted(() => ({ start: vi.fn(), history: vi.fn(), messages: vi.fn(), send: vi.fn(), groups: vi.fn(), active: true }))
vi.mock('@/components/im/MatureChat.vue', async () => ({ default: (await import('@/test-stubs/MatureChatStub.vue')).default }))
let connected = ref(false)
let interrupted = ref(false)
const retire = vi.fn()
vi.mock('@/composables/messenger/useOpenIMGroup', () => ({ useOpenIMGroup: () => {
  connected = ref(mocks.active)
  interrupted = ref(false)
  return { start: mocks.start, history: mocks.history, active: ref(mocks.active), connected, interrupted, retire, error: ref(''), hasOlder: ref(true) }
} }))
vi.mock('@/api/aiGroups', () => ({ fetchAiGroupMessages: mocks.messages, fetchAiGroups: mocks.groups,
  postAiGroupMessage: mocks.send, createAiGroup: vi.fn(), addAiGroupMember: vi.fn(), removeAiGroupMember: vi.fn(),
}))
vi.mock('@/utils/apiBase', () => ({ apiFetch: vi.fn().mockResolvedValue({ json: async () => ({ items: [] }) }) }))
let wrapper: ReturnType<typeof mount>
afterEach(() => { wrapper?.unmount(); vi.useRealTimers(); vi.restoreAllMocks() })
it.each([true, false])('merges host receipts without reconnecting (SDK active=%s)', async (active) => {
  mocks.active = active; mocks.messages.mockClear(); mocks.start.mockClear()
  vi.useFakeTimers()
  vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('visible')
  mocks.start.mockResolvedValue(active)
  mocks.messages.mockResolvedValue([{ id: 'receipt', group_id: 'g', role: 'ai', sender_id: 'employee',
    sender_name: 'synthetic employee', body: 'synthetic Para result', created_at: '2026-01-01T00:00:00Z' }])
  wrapper = mount(AiGroupChatView, { props: { group: {
    id: 'g', name: 'synthetic group', member_count: 0, members: [], department_key: '', last_message_at: '', last_message_preview: '',
  } } })
  await flushPromises()
  await vi.advanceTimersByTimeAsync(10000)
  expect(mocks.messages).toHaveBeenCalledTimes(active ? 2 : 3)
  expect(mocks.start).toHaveBeenCalledTimes(1)
  expect(wrapper.findAll('.chat-message')).toHaveLength(1)
  expect(wrapper.get('.chat-message').text()).toContain('synthetic Para result')
})

it('does not restore old account messages after a pending send completes', async () => {
  mocks.active = true; mocks.start.mockResolvedValue(true)
  let resolve!: (value: unknown) => void
  mocks.send.mockImplementationOnce(() => new Promise(r => { resolve = r }))
  const group = { id: 'g', name: 'old account group', member_count: 0, members: [], department_key: '', last_message_at: '', last_message_preview: '' }
  wrapper = mount(AiGroupChatView, { props: { group } })
  await flushPromises()
  await wrapper.get('.chat-input').setValue('old account draft')
  await wrapper.get('.chat-send').trigger('click')
  productReadAccountEpoch.value++
  resolve({ messages: [{ id: 'old', group_id: 'g', role: 'ai', body: 'old response', created_at: '' }], group })
  await flushPromises()
  expect(wrapper.text()).not.toContain('old response')
  expect(wrapper.text()).not.toContain('old account group')
  expect(wrapper.emitted('group-updated')).toBeUndefined()
})

it.each(['transport', 'initial host read'])('keeps forbidden %s closed until reconnect succeeds', async (failure) => {
  vi.useFakeTimers()
  vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('visible')
  mocks.active = false; mocks.send.mockReset(); mocks.messages.mockReset(); mocks.start.mockReset()
  mocks.start.mockResolvedValue(false); mocks.messages.mockResolvedValue([])
  if (failure === 'transport') mocks.start.mockRejectedValueOnce({ status: 403 })
  else mocks.messages.mockRejectedValueOnce({ status: 403 })
  const group = { id: 'g', name: 'forbidden group', member_count: 0, members: [], department_key: '', last_message_at: '', last_message_preview: '' }
  wrapper = mount(AiGroupChatView, { props: { group } })
  await flushPromises()
  const initialReads = mocks.messages.mock.calls.length
  await vi.advanceTimersByTimeAsync(15000)
  expect(mocks.messages).toHaveBeenCalledTimes(initialReads)
  expect(wrapper.get('.chat-input').attributes('disabled')).toBeDefined()
  await wrapper.get('.chat-input').setValue('forbidden')
  await wrapper.get('.chat-send').trigger('click')
  expect(mocks.send).not.toHaveBeenCalled()
  await wrapper.get('.aigc-error button').trigger('click')
  await flushPromises()
  expect(wrapper.get('.chat-input').attributes('disabled')).toBeUndefined()
  await vi.advanceTimersByTimeAsync(5000)
  expect(mocks.messages).toHaveBeenCalledTimes(initialReads + 2)
})
it('releases old group sending state without clearing a newer send', async () => {
  mocks.active = true; mocks.start.mockResolvedValue(true); mocks.send.mockReset()
  const group = { id: 'g1', name: 'first group', member_count: 0, members: [], department_key: '', last_message_at: '', last_message_preview: '' }
  mocks.groups.mockResolvedValue([group, { ...group, id: 'g2', name: 'second group' }])
  let first!: (value: unknown) => void, second!: (value: unknown) => void
  mocks.send.mockImplementationOnce(() => new Promise(r => { first = r }))
    .mockImplementationOnce(() => new Promise(r => { second = r }))
  wrapper = mount(AiGroupChatView)
  await flushPromises()
  await wrapper.get('.chat-input').setValue('first draft')
  await wrapper.get('.chat-send').trigger('click')
  await wrapper.findAll('.aigc-group')[1].trigger('click')
  await flushPromises()
  expect(wrapper.get('.chat-input').attributes('disabled')).toBeUndefined()
  await wrapper.get('.chat-input').setValue('second draft')
  await wrapper.get('.chat-send').trigger('click')
  first({ messages: [], group })
  await flushPromises()
  expect(wrapper.get('.chat-title').text()).toBe('second group')
  expect(wrapper.get('.chat-input').attributes('disabled')).toBeDefined()
  second({ messages: [{ ...group, id: 'reply', group_id: 'g2', role: 'user', body: 'second draft', created_at: '' }] })
  await flushPromises()
  expect(wrapper.get('.chat-input').attributes('disabled')).toBeUndefined()
  expect(mocks.send).toHaveBeenCalledTimes(2)
})

it.each([401, 403])('pauses on host HTTP %i until the host confirms access again', async status => {
  vi.useFakeTimers()
  vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('visible')
  mocks.active = true
  mocks.start.mockResolvedValue(true)
  mocks.send.mockReset()
  mocks.messages.mockReset().mockRejectedValueOnce({ status }).mockRejectedValueOnce({ status }).mockResolvedValue([])
  const group = { id: 'g', name: 'group', member_count: 0, members: [], department_key: '', last_message_at: '', last_message_preview: '' }
  wrapper = mount(AiGroupChatView, { props: { group } })
  await flushPromises()
  await wrapper.get('.chat-input').setValue('draft')
  await vi.advanceTimersByTimeAsync(20_000)
  expect(mocks.messages).toHaveBeenCalledTimes(1)
  expect(wrapper.get('.chat-input').attributes('disabled')).toBeDefined()
  expect(wrapper.text()).toContain('访问权限')
  await wrapper.get('.aigc-error button').trigger('click')
  await flushPromises()
  expect(mocks.messages).toHaveBeenCalledTimes(2)
  expect(wrapper.get('.chat-input').attributes('disabled')).toBeDefined()
  await wrapper.get('.aigc-error button').trigger('click')
  await flushPromises()
  expect(wrapper.get('.chat-input').attributes('disabled')).toBeUndefined()
  expect((wrapper.get('.chat-input').element as HTMLInputElement).value).toBe('draft')
  await vi.advanceTimersByTimeAsync(5000)
  expect(mocks.messages).toHaveBeenCalledTimes(4)
  expect(mocks.send).not.toHaveBeenCalled()
})

it.each(['send', 'initial read'])('rechecks the host when SDK returns after denied %s', async mode => {
  vi.useFakeTimers()
  vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('visible')
  mocks.active = true
  mocks.start.mockReset().mockResolvedValue(true)
  mocks.messages.mockReset().mockResolvedValue([])
  mocks.send.mockReset().mockRejectedValue({ status: 403 })
  if (mode === 'initial read') {
    mocks.start.mockResolvedValueOnce(false)
    mocks.messages.mockRejectedValueOnce({ status: 403 })
  }
  const group = { id: 'g', name: 'group', member_count: 0, members: [], department_key: '', last_message_at: '', last_message_preview: '' }
  wrapper = mount(AiGroupChatView, { props: { group } })
  await flushPromises()
  if (mode === 'send') {
    await wrapper.get('.chat-input').setValue('draft')
    await wrapper.get('.chat-send').trigger('click')
    await flushPromises()
  }
  mocks.messages.mockClear()
  await vi.advanceTimersByTimeAsync(15000)
  expect(mocks.messages).not.toHaveBeenCalled()
  await wrapper.get('.aigc-error button').trigger('click')
  await flushPromises()
  expect(mocks.messages).toHaveBeenCalledOnce()
  expect(mocks.send).toHaveBeenCalledTimes(mode === 'send' ? 1 : 0)
  expect(wrapper.get('.chat-input').attributes('disabled')).toBeUndefined()
})

it.each(['reconnect', 'expired', 'denied'])('keeps host receipts live through a temporary SDK interruption until %s', async mode => {
  vi.useFakeTimers()
  vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('visible')
  mocks.active = true
  mocks.start.mockReset().mockResolvedValue(true)
  mocks.send.mockReset()
  retire.mockClear()
  const result = { id: 'receipt', group_id: 'g', role: 'ai', sender_id: 'employee',
    sender_name: 'member', body: '任务已完成', created_at: '2026-01-01T00:00:00Z' }
  mocks.messages.mockReset().mockResolvedValue([result])
  const group = { id: 'g', name: 'team', member_count: 0, members: [], department_key: '', last_message_at: '', last_message_preview: '' }
  wrapper = mount(AiGroupChatView, { props: { group } })
  await flushPromises()
  await wrapper.get('.chat-input').setValue('draft')
  interrupted.value = true
  connected.value = false
  await vi.advanceTimersByTimeAsync(5000)
  expect(mocks.messages).toHaveBeenCalledOnce()
  expect(wrapper.text()).toContain('任务已完成')
  expect(wrapper.get('.chat-input').attributes('disabled')).toBeDefined()
  if (mode === 'denied') {
    mocks.messages.mockRejectedValueOnce({ status: 403 })
    await vi.advanceTimersByTimeAsync(5000)
    expect(retire).toHaveBeenCalledOnce()
    expect(wrapper.text()).toContain('访问权限')
  } else if (mode === 'expired') {
    mocks.messages.mockReturnValueOnce(new Promise(() => {}))
    await vi.advanceTimersByTimeAsync(5000)
    interrupted.value = false
    expect(mocks.messages.mock.calls[1][2].aborted).toBe(true)
  } else {
    connected.value = true
    interrupted.value = false
  }
  await vi.advanceTimersByTimeAsync(15000)
  expect(mocks.messages).toHaveBeenCalledTimes(mode === 'reconnect' ? 4 : 2)
  expect(wrapper.get('.chat-input').attributes('disabled') === undefined).toBe(mode === 'reconnect')
  expect((wrapper.get('.chat-input').element as HTMLInputElement).value).toBe('draft')
  expect(wrapper.findAll('.chat-message')).toHaveLength(1)
  expect(mocks.start).toHaveBeenCalledOnce()
  expect(mocks.send).not.toHaveBeenCalled()
})

it('retires an outstanding send on host denial and checks access before restarting the SDK', async () => {
  vi.useFakeTimers()
  vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('visible')
  mocks.active = true
  mocks.start.mockReset().mockResolvedValue(true)
  mocks.messages.mockReset().mockRejectedValue({ status: 403 })
  let finish!: (result: unknown) => void
  mocks.send.mockReset().mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
  const group = { id: 'g', name: 'team', member_count: 0, members: [], department_key: '', last_message_at: '', last_message_preview: '' }
  wrapper = mount(AiGroupChatView, { props: { group } })
  await flushPromises()
  await wrapper.get('.chat-input').setValue('original draft')
  await wrapper.get('.chat-send').trigger('click')
  await vi.advanceTimersByTimeAsync(5000)
  expect(mocks.send.mock.calls[0][4].signal.aborted).toBe(true)
  finish({ group, messages: [{ id: 'late', group_id: 'g', body: 'late response', created_at: '' }] })
  await flushPromises()
  expect(wrapper.text()).not.toContain('late response')
  expect(wrapper.emitted('group-updated')).toBeUndefined()
  await wrapper.get('.aigc-error button').trigger('click')
  await flushPromises()
  expect(mocks.start).toHaveBeenCalledOnce()
  expect(mocks.messages).toHaveBeenCalledTimes(2)
  expect((wrapper.get('.chat-input').element as HTMLInputElement).value).toBe('original draft')
  expect(mocks.send).toHaveBeenCalledOnce()
})

it.each([null, { id: 7 }, { id: ' ' }, { created_at: [] }, { body: {} }])(
  'isolates a damaged host row during initial load and subsequent receipt refresh %#', async damage => {
    vi.useFakeTimers()
    vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('visible')
    mocks.active = false
    mocks.start.mockReset().mockResolvedValue(false)
    const result = { id: 'receipt', group_id: 'g', role: 'ai', sender_id: 'employee',
      sender_name: 'member', body: '原任务进度', created_at: '2026-01-01T00:00:00Z' }
    const broken = damage && { ...result, id: 'broken', body: '异常记录', ...damage }
    mocks.messages.mockReset().mockResolvedValueOnce([result, broken])
      .mockResolvedValue([result, broken, { ...result, id: 'final', body: '原任务已完成' }])
    const group = { id: 'g', name: 'team', member_count: 0, members: [], department_key: '', last_message_at: '', last_message_preview: '' }
    wrapper = mount(AiGroupChatView, { props: { group } })
    await flushPromises()
    expect(wrapper.text()).toContain('原任务进度')
    expect(wrapper.findAll('.chat-message')).toHaveLength(1)
    await vi.advanceTimersByTimeAsync(10_000)
    expect(wrapper.text()).toContain('原任务已完成')
    expect(wrapper.findAll('.chat-message')).toHaveLength(2)
    expect(mocks.messages).toHaveBeenCalledTimes(3)
  },
)

it('retries older messages without replacing a pending dispatch warning or reconnecting', async () => {
  mocks.active = true
  mocks.start.mockClear().mockResolvedValue(true)
  mocks.send.mockClear().mockRejectedValueOnce(new Error('offline'))
  mocks.history.mockRejectedValueOnce(new Error('offline')).mockResolvedValueOnce(undefined)
  wrapper = mount(AiGroupChatView, { props: { group: {
    id: 'g', name: 'group', member_count: 0, members: [], department_key: '', last_message_at: '', last_message_preview: '',
  } } })
  await flushPromises()
  await wrapper.get('.chat-input').setValue('任务进展')
  await wrapper.get('.chat-send').trigger('click')
  await flushPromises()
  expect(wrapper.text()).toContain('避免重复派工')
  await wrapper.get('.chat-load-older').trigger('click')
  await flushPromises()
  expect(wrapper.text()).toContain('历史消息加载失败')
  expect(wrapper.text()).toContain('避免重复派工')
  await wrapper.get('.chat-load-older').trigger('click')
  await flushPromises()
  expect(wrapper.text()).not.toContain('历史消息加载失败')
  expect(wrapper.text()).toContain('避免重复派工')
  expect(mocks.start).toHaveBeenCalledOnce()
  expect(mocks.send).toHaveBeenCalledOnce()
})

it.each(['timeout', 'offline', 'denied', 'account', 'manual'])(
  'recovers the first host page by reading only the selected group after %s', async mode => {
    vi.useFakeTimers()
    vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('visible')
    mocks.active = false
    mocks.start.mockReset().mockResolvedValue(false)
    mocks.send.mockReset()
    const group = { id: 'g', name: 'team', member_count: 0, members: [], department_key: '', last_message_at: '', last_message_preview: '' }
    const result = { id: 'receipt', group_id: 'g', role: 'ai', sender_id: 'employee',
      sender_name: 'member', body: '本次任务已完成', created_at: '2026-01-01T00:00:00Z' }
    let finish!: (rows: unknown[]) => void
    mocks.messages.mockReset().mockResolvedValue([result])
    if (mode === 'timeout') mocks.messages.mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
    else mocks.messages.mockRejectedValueOnce(new Error('offline'))
    if (mode === 'denied') mocks.messages.mockRejectedValueOnce({ status: 403 })
    if (mode === 'account' || mode === 'manual') mocks.messages.mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
    wrapper = mount(AiGroupChatView, { props: { group } })
    await flushPromises()
    if (mode === 'timeout') await vi.advanceTimersByTimeAsync(15000)
    expect(wrapper.get('.chat-input').attributes('disabled')).toBeDefined()
    await vi.advanceTimersByTimeAsync(5000)
    expect(mocks.messages).toHaveBeenCalledTimes(2)
    expect(mocks.start).toHaveBeenCalledOnce()
    if (mode === 'account' || mode === 'manual') {
      if (mode === 'account') productReadAccountEpoch.value++
      else await wrapper.get('.aigc-error button').trigger('click')
      await flushPromises()
      expect(mocks.messages.mock.calls[1][2].aborted).toBe(true)
    }
    if (finish) finish([{ ...result, id: 'old', body: '迟到的记录' }])
    await vi.advanceTimersByTimeAsync(10000)
    expect(wrapper.text()).not.toContain('迟到的记录')
    expect(mocks.send).not.toHaveBeenCalled()
    if (mode === 'denied' || mode === 'account') {
      expect(mocks.messages).toHaveBeenCalledTimes(2)
      expect(wrapper.text()).not.toContain('本次任务已完成')
      if (mode === 'denied') expect(wrapper.text()).toContain('访问权限')
    } else {
      expect(wrapper.text()).toContain('本次任务已完成')
      expect(wrapper.get('.chat-input').attributes('disabled')).toBeUndefined()
      expect(wrapper.findAll('.chat-message')).toHaveLength(1)
      expect(wrapper.text()).not.toContain('消息加载失败')
      expect(mocks.messages).toHaveBeenCalledTimes(mode === 'manual' ? 5 : 4)
    }
  },
)

it.each(['denied', 'interrupted', 'rate-limited', 'transport'] as const)(
  'does not start background retries while waiting for a manual check after %s', async mode => {
    vi.useFakeTimers()
    vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('visible')
    mocks.active = false
    mocks.start.mockReset().mockResolvedValue(false)
    mocks.send.mockReset()
    mocks.messages.mockReset().mockRejectedValue(mode === 'rate-limited' ? { status: 429 } : new Error('offline'))
    const recovery = createGroupChatRecovery()
    if (mode === 'interrupted' || mode === 'denied') recovery[mode].add('g')
    if (mode === 'transport') mocks.start.mockRejectedValueOnce(new Error('offline'))
    const group = { id: 'g', name: 'team', member_count: 0, members: [], department_key: '', last_message_at: '', last_message_preview: '' }
    wrapper = mount(AiGroupChatView, { props: { group, recovery } })
    await flushPromises()
    await vi.advanceTimersByTimeAsync(30000)
    expect(mocks.messages).toHaveBeenCalledTimes(mode === 'transport' ? 0 : 1)
    expect(mocks.start).toHaveBeenCalledTimes(mode === 'interrupted' || mode === 'denied' ? 0 : 1)
    expect(wrapper.get('.chat-input').attributes('disabled')).toBeDefined()
    expect(mocks.send).not.toHaveBeenCalled()
  },
)

it.each(['initial', 'recovering', 'interrupted', 'denied'] as const)(
  'keeps %s pending when the entire host page belongs elsewhere or is damaged', async mode => {
    vi.useFakeTimers()
    vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('visible')
    mocks.active = false
    mocks.start.mockReset().mockResolvedValue(false)
    mocks.send.mockReset()
    const group = { id: 'g', name: 'team', member_count: 0, members: [], department_key: '', last_message_at: '', last_message_preview: '' }
    const recovery = createGroupChatRecovery()
    const manual = mode === 'interrupted' || mode === 'denied'
    if (manual) recovery[mode].add(group.id)
    const result = { id: 'receipt', group_id: 'g', role: 'ai', sender_id: 'employee', sender_name: 'member', body: '本群已完成' }
    mocks.messages.mockReset().mockResolvedValue([result])
    if (mode === 'recovering') mocks.messages.mockRejectedValueOnce(new Error('offline'))
    mocks.messages.mockResolvedValueOnce([{ ...result, group_id: 'other', body: '外群记录' }])
      .mockResolvedValueOnce([null, { ...result, id: ' ', body: '损坏记录' }])
    wrapper = mount(AiGroupChatView, { props: { group, recovery } })
    await flushPromises()
    if (mode === 'recovering') await vi.advanceTimersByTimeAsync(5000)
    for (let i = 0; i < 2; i++) {
      expect(wrapper.get('.chat-input').attributes('disabled')).toBeDefined()
      expect(wrapper.text()).not.toContain('外群记录')
      expect(wrapper.text()).not.toContain('损坏记录')
      if (manual) {
        expect(mocks.start).not.toHaveBeenCalled()
        expect(recovery[mode].has('g')).toBe(true)
        await wrapper.get('.aigc-error button').trigger('click')
        await flushPromises()
      } else await vi.advanceTimersByTimeAsync(5000)
    }
    expect(wrapper.text()).toContain('本群已完成')
    expect(mocks.start).toHaveBeenCalledOnce()
    expect(mocks.send).not.toHaveBeenCalled()
    if (mode !== 'interrupted') expect(wrapper.get('.chat-input').attributes('disabled')).toBeUndefined()
    else expect(wrapper.text()).toContain('避免重复派工')
  },
)

it.each([false, true])('compares a send receipt against an earlier host refresh (conflict=%s)', async conflict => {
  vi.useFakeTimers()
  vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('visible')
  mocks.active = true
  mocks.start.mockResolvedValue(true)
  const group = { id: 'g', name: 'group', member_count: 0, members: [], department_key: '', last_message_at: '', last_message_preview: '' }
  const sent = { id: 'sent', group_id: 'g', role: 'user', sender_id: 'user', body: '整理客户数据', created_at: '' }
  const reply = { ...sent, id: 'reply', role: 'ai', sender_id: 'employee', body: '已收到派工' }
  mocks.messages.mockReset().mockResolvedValue([sent, reply])
  let finish!: (data: unknown) => void
  mocks.send.mockReset().mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
  wrapper = mount(AiGroupChatView, { props: { group } })
  await flushPromises()
  await wrapper.get('.chat-input').setValue(sent.body)
  await wrapper.get('.chat-send').trigger('click')
  await vi.advanceTimersByTimeAsync(5000)
  await flushPromises()
  expect(wrapper.text()).toContain(reply.body)
  finish({ group, messages: [sent, conflict ? { ...reply, body: '其他回复' } : reply] })
  await flushPromises()
  expect(wrapper.text()).not.toContain('其他回复')
  expect(wrapper.findAll('.chat-message')).toHaveLength(2)
  expect(wrapper.get('.chat-input').element).toHaveProperty('value', conflict ? sent.body : '')
  expect(wrapper.text().includes('发送结果尚未确认')).toBe(conflict)
  expect(mocks.send).toHaveBeenCalledOnce()
})

it.each(['conflict', 'broken-copy', 'local', 'foreign', 'damaged'])(
  'does not unlock an interrupted dispatch from a partial host page (%s)', async mode => {
    vi.useFakeTimers()
    vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('visible')
    mocks.active = false
    mocks.start.mockReset().mockResolvedValue(false)
    mocks.send.mockReset()
    const group = { id: 'g', name: 'team', member_count: 0, members: [], department_key: '', last_message_at: '', last_message_preview: '' }
    const recovery = createGroupChatRecovery()
    recovery.interrupted.add('g')
    recovery.drafts.set('g', { text: '核对原派工', dispatch: true })
    const row = { id: 'known', group_id: 'g', role: 'ai', sender_id: 'worker', sender_name: 'member', body: '原始回执' }
    const bad = {
      conflict: { ...row, body: '另一个结果' },
      'broken-copy': { ...row, body: null },
      local: { ...row, id: 'local-1' },
      foreign: { ...row, id: 'external', group_id: 'other' },
      damaged: null,
    }[mode]
    mocks.messages.mockReset().mockResolvedValueOnce([row, bad]).mockResolvedValue([row])
    wrapper = mount(AiGroupChatView, { props: { group, recovery } })
    await flushPromises()
    expect(wrapper.find('.aigc-reviewed').exists()).toBe(false)
    expect(wrapper.text()).toContain('原派工结果无法核对')
    expect(wrapper.get('.chat-input').attributes('disabled')).toBeDefined()
    expect(recovery.interrupted.has('g')).toBe(true)
    expect(mocks.start).not.toHaveBeenCalled()
    await wrapper.get('.aigc-error button').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain(row.body)
    await wrapper.get('.aigc-reviewed').trigger('click')
    expect(wrapper.get('.chat-input').element).toHaveProperty('value', '核对原派工')
    expect(recovery.interrupted.has('g')).toBe(false)
    expect(mocks.send).not.toHaveBeenCalled()
  },
)

it.each(['conflict', 'broken-copy', 'local'])('keeps healthy host progress alongside %s', async mode => {
  vi.useFakeTimers()
  vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('visible')
  mocks.active = false
  mocks.start.mockReset().mockResolvedValue(false)
  const group = { id: 'g', name: 'team', member_count: 0, members: [], department_key: '', last_message_at: '', last_message_preview: '' }
  const row = { id: 'known', group_id: 'g', role: 'ai', sender_id: 'worker', sender_name: 'member', body: '原始记录' }
  const progress = { ...row, id: 'progress', body: '正常进度' }
  const bad = { ...row, id: mode === 'local' ? 'local-1' : row.id, body: '冲突记录' }
  const other = { ...row, body: mode === 'broken-copy' ? null : '重复记录' }
  mocks.messages.mockReset().mockResolvedValueOnce([row]).mockResolvedValueOnce(
    mode === 'local' ? [bad, progress] : [bad, other, progress],
  ).mockResolvedValue([row, progress])
  wrapper = mount(AiGroupChatView, { props: { group } })
  await flushPromises()
  await vi.advanceTimersByTimeAsync(5000)
  expect(wrapper.text()).toContain(row.body)
  expect(wrapper.text()).toContain(progress.body)
  expect(wrapper.findAll('.chat-message')).toHaveLength(2)
  expect(wrapper.text()).not.toContain('冲突记录')
  await vi.advanceTimersByTimeAsync(5000)
  expect(wrapper.findAll('.chat-message')).toHaveLength(2)
})
