import { afterEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import AgentMessageBubble from './AgentMessageBubble.vue'
import type { AgentMessage } from '../../types/agent'

const msg = (change: Partial<AgentMessage> = {}): AgentMessage => ({
  id: 'message-1', role: 'assistant', content: '处理完成', timestamp: 1, ...change,
})

afterEach(() => vi.unstubAllGlobals())

describe('AgentMessageBubble', () => {
  it('copies raw message text instead of rendered HTML', async () => {
    const writeText = vi.fn(async (_text: string) => undefined)
    vi.stubGlobal('navigator', { clipboard: { writeText } })
    const wrapper = mount(AgentMessageBubble, { props: { msg: msg({ content: '**结果**' }) } })
    await wrapper.get('button[aria-label="复制消息正文"]').trigger('click')
    await flushPromises()
    expect(writeText).toHaveBeenCalledWith('**结果**')
    expect(wrapper.get('[role="status"]').text()).toBe('已复制')
    wrapper.unmount()
  })

  it('never exposes tool argument values in the conversation', () => {
    const wrapper = mount(AgentMessageBubble, {
      props: { msg: msg({ role: 'tool_call', content: '',
        toolCall: { name: 'search', args: { access_token: 'private-value' } } }) },
    })
    expect(wrapper.text()).toContain('search')
    expect(wrapper.text()).not.toContain('private-value')
    wrapper.unmount()
  })

  it('replaces the public waiting status with escaped streaming text', async () => {
    const pending = msg({ isLoading: true, progressText: '正在生成答复', content: '' })
    const wrapper = mount(AgentMessageBubble, { props: { msg: pending } })
    expect(wrapper.get('[role="status"]').text()).toBe('正在生成答复')
    await wrapper.setProps({ msg: { ...pending, content: '第一行\n<img src="x">' } })
    expect(wrapper.get('.bubble-streaming').text()).toContain('第一行')
    expect(wrapper.get('.bubble-streaming').text()).toContain('<img src="x">')
    expect(wrapper.get('.bubble-streaming').find('br').exists()).toBe(true)
    expect(wrapper.find('img').exists()).toBe(false)
    expect(wrapper.find('button').exists()).toBe(false)
    wrapper.unmount()
  })

  it('uses semantic Markdown during streaming and after completion', async () => {
    const pending = msg({ isLoading: true, progressText: '正在生成答复', content: '## 当前官方收费与服务边界\n- **¥3' })
    const wrapper = mount(AgentMessageBubble, { props: { msg: pending } })
    expect(wrapper.get('.bubble-streaming h2').text()).toBe('当前官方收费与服务边界')
    expect(wrapper.get('.bubble-streaming').text()).not.toContain('**')
    await wrapper.setProps({ msg: { ...pending, content: '## 当前官方收费与服务边界\n- **¥3,000** [买断](/pricing.html' } })
    expect(wrapper.get('.bubble-streaming li strong').text()).toBe('¥3,000')
    expect(wrapper.get('.bubble-streaming').text()).not.toContain('[买断]')
    await wrapper.setProps({ msg: { ...pending, isLoading: false, content: '## 当前官方收费与服务边界\n- **¥3,000** [买断](/pricing.html)' } })
    expect(wrapper.get('.bubble-text li a').attributes('href')).toBe('/pricing.html')
    wrapper.unmount()
  })

  it('distinguishes a loading reply from an unconfirmed failure', async () => {
    const wrapper = mount(AgentMessageBubble, { props: { msg: msg({ isLoading: true }) } })
    expect(wrapper.get('[role="status"]').attributes('aria-label')).toBe('正在思考')
    await wrapper.setProps({ msg: msg({ isError: true, content: '结果未核实' }) })
    expect(wrapper.get('[role="alert"]').text()).toContain('结果未核实')
    wrapper.unmount()
  })
})

it('页面步骤等待期间展示已核实的请求和任务编号', () => {
  const pending = msg({ isLoading: true, confirmedHostReceipt: '宿主已确认执行请求 admin-butler:turn:0，任务 task-42', content: '正在执行页面操作' })
  const wrapper = mount(AgentMessageBubble, { props: { msg: pending } })
  expect(wrapper.get('[role="status"]').text()).toContain('task-42')
  expect(wrapper.text()).toContain('admin-butler:turn:0')
  expect(wrapper.find('button').exists()).toBe(false)
  wrapper.unmount()
})
