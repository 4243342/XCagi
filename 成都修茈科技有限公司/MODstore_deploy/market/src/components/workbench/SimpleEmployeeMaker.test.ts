import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'

const runEmployeeDraft = vi.fn()
const extractText = vi.fn()
const uploadDocument = vi.fn()
const resolveChatDefault = vi.fn()
const llmChat = vi.fn()

vi.mock('../../api', () => ({
  api: {
    knowledgeExtractText: (...args: unknown[]) => extractText(...args),
    knowledgeUploadDocument: (...args: unknown[]) => uploadDocument(...args),
    llmResolveChatDefault: (...args: unknown[]) => resolveChatDefault(...args),
    llmChat: (...args: unknown[]) => llmChat(...args),
  },
}))

vi.mock('../../composables/useAgentLoop', () => ({
  useAgentLoop: () => ({ runEmployeeDraft }),
}))

vi.mock('../../stores/workbench', () => ({
  useWorkbenchStore: () => ({
    employeeDraftStatus: { phase: 'idle' },
    currentRun: null,
  }),
}))

vi.mock('./EmployeeAiDraftReview.vue', () => ({
  default: { template: '<div class="draft-review-stub" />' },
}))

vi.mock('vue-element-plus-x', async () => {
  const { defineComponent, ref } = await import('vue')
  return {
    XSender: defineComponent({
      name: 'XSender',
      emits: ['submit', 'pasteFile'],
      setup(_, { expose }) {
        const text = ref('')
        expose({
          getModelValue: () => ({ text: text.value }),
          clear: () => {
            text.value = ''
          },
        })
        return { text }
      },
      template: '<textarea class="xsender-stub" v-model="text" @keydown.enter.prevent="$emit(\'submit\')" />',
    }),
    BubbleList: defineComponent({
      name: 'BubbleList',
      props: { list: { type: Array, default: () => [] } },
      template:
        '<div class="bubble-list-stub"><div v-for="item in list" :key="item.id" class="bubble-item">{{ item.content }}</div></div>',
    }),
    Attachments: defineComponent({
      name: 'Attachments',
      props: { items: { type: Array, default: () => [] } },
      emits: ['uploadChange', 'deleteCard'],
      template: '<div class="attachments-stub" />',
    }),
    Welcome: defineComponent({
      name: 'Welcome',
      props: { title: { type: String, default: '' }, description: { type: String, default: '' } },
      template: '<div class="welcome-stub">{{ title }}{{ description }}</div>',
    }),
  }
})

import SimpleEmployeeMaker from './SimpleEmployeeMaker.vue'

describe('SimpleEmployeeMaker', () => {
  beforeEach(() => {
    runEmployeeDraft.mockResolvedValue({ runId: 'run-1', abort: vi.fn() })
    extractText.mockResolvedValue({ text: '退换货政策：七天无理由' })
    uploadDocument.mockResolvedValue({ id: 'doc-1' })
    resolveChatDefault.mockResolvedValue({ provider: 'openai', model: 'gpt-test' })
    llmChat.mockResolvedValue({ content: '好的，请再告诉我退款规则。' })
  })

  it('renders requirement form and module tabs consistent with the workbench', () => {
    const wrapper = mount(SimpleEmployeeMaker)
    expect(wrapper.find('textarea#maker-requirement').exists()).toBe(true)
    expect(wrapper.find('[data-testid="maker-file-input"]').exists()).toBe(true)
    const tabs = wrapper.findAll('.maker-tab')
    expect(tabs.map((t) => t.text())).toEqual(['需求与文件', '基础记忆', '生成结果'])
    expect(wrapper.find('.maker-submit').attributes('disabled')).toBeDefined()
  })

  it('submits requirement together with extracted attachment text', async () => {
    const wrapper = mount(SimpleEmployeeMaker)
    await wrapper.find('#maker-requirement').setValue('做一个售后客服员工')

    const input = wrapper.find('[data-testid="maker-file-input"]')
    const file = new File(['hello'], 'policy.txt', { type: 'text/plain' })
    Object.defineProperty(input.element, 'files', { value: [file], configurable: true })
    await input.trigger('change')
    expect(wrapper.find('.maker-file__name').text()).toBe('policy.txt')

    await wrapper.find('.maker-submit').trigger('click')
    await flushPromises()

    expect(extractText).toHaveBeenCalledTimes(1)
    expect(runEmployeeDraft).toHaveBeenCalledTimes(1)
    const brief = String(runEmployeeDraft.mock.calls[0][0])
    expect(brief).toContain('做一个售后客服员工')
    expect(brief).toContain('policy.txt')
    expect(brief).toContain('退换货政策：七天无理由')
  })

  it('chats with AI in memory tab and saves summarized foundational memory', async () => {
    llmChat
      .mockResolvedValueOnce({ content: '明白，退款场景需要转人工。还有其它规则吗？' })
      .mockResolvedValueOnce({
        content: JSON.stringify([{ title: '退款转人工', category: '规则', content: '用户提出退款时必须转人工客服处理' }]),
      })
    const wrapper = mount(SimpleEmployeeMaker)
    await wrapper.findAll('.maker-tab')[1].trigger('click')
    expect(wrapper.find('.memory-bubbles').text()).toContain('我是员工制作助手')

    const sender = wrapper.find('textarea.xsender-stub')
    await sender.setValue('退款必须转人工')
    await sender.trigger('keydown.enter')
    await flushPromises()
    expect(wrapper.find('.memory-bubbles').text()).toContain('退款场景需要转人工')

    const summarizeBtn = wrapper.find('.memory-actions-row .btn-primary')
    await summarizeBtn.trigger('click')
    await flushPromises()
    expect(wrapper.find('.memory-draft__title').element).toHaveProperty('value', '退款转人工')

    const confirmBtn = wrapper.find('.memory-drafts .btn-primary')
    await confirmBtn.trigger('click')
    await flushPromises()
    expect(wrapper.find('.memory-saved').text()).toContain('用户提出退款时必须转人工客服处理')

    await wrapper.findAll('.maker-tab')[0].trigger('click')
    await wrapper.find('#maker-requirement').setValue('做一个售后客服员工')
    await wrapper.find('.maker-submit').trigger('click')
    await flushPromises()
    const brief = String(runEmployeeDraft.mock.calls[0][0])
    expect(brief).toContain('基础记忆')
    expect(brief).toContain('用户提出退款时必须转人工客服处理')
  })

  it('lets the user remove an uploaded file', async () => {
    const wrapper = mount(SimpleEmployeeMaker)
    const input = wrapper.find('[data-testid="maker-file-input"]')
    const file = new File(['hello'], 'faq.md', { type: 'text/markdown' })
    Object.defineProperty(input.element, 'files', { value: [file], configurable: true })
    await input.trigger('change')
    expect(wrapper.findAll('.maker-file')).toHaveLength(1)
    await wrapper.find('.maker-file .maker-icon-btn').trigger('click')
    expect(wrapper.findAll('.maker-file')).toHaveLength(0)
  })
})
