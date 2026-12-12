import { flushPromises, shallowMount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { markRaw } from 'vue'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { useAuthStore } from '../../stores/auth'
import { useAgentStore } from '../../stores/agent'
import { usePrivacyManager } from '../../composables/agent/usePrivacyManager'
import FloatingAgentPanel from './FloatingAgentPanel.vue'

vi.mock('vue-router', () => ({ useRoute: () => ({ name: 'admin-customer-service' }), useRouter: () => ({}) }))

function panel(ticket?: number) {
  return shallowMount(FloatingAgentPanel, {
    attachTo: document.body,
    props: {
      handleInput: vi.fn(),
      activityOwner: 12,
      activityTicket: ticket,
      activityComponent: markRaw({ name: 'Activity', template: '<div>动态</div>' }),
    },
    global: { stubs: { teleport: false, AgentChatHistory: false, AgentActionPreview: false, Activity: false } },
  })
}

describe('小 C 页面操作确认', () => {
  beforeEach(() => setActivePinia(createPinia()))

  it.each([true, false])('工作动态内可见且只展示原操作一次，初始打开 %s', async initiallyOpen => {
    const store = useAgentStore()
    const request = usePrivacyManager().requestAction('fill', 'medium', '填入标题')
    const wrapper = panel(initiallyOpen ? 31 : undefined)
    try {
      if (!initiallyOpen) await wrapper.setProps({ activityTicket: 31 })
      await flushPromises()
      expect(wrapper.text()).toContain('动态')
      expect(wrapper.findAll('[role="alertdialog"]')).toHaveLength(1)
      expect(wrapper.get('[role="alertdialog"]').isVisible()).toBe(true)
      expect(wrapper.get('[role="alertdialog"]').text()).toContain('填入标题')
      const id = store.pendingAction?.id
      await wrapper.setProps({ activityTicket: undefined })
      await flushPromises()
      expect(wrapper.get('[role="alertdialog"]').isVisible()).toBe(true)
      expect(store.pendingAction?.id).toBe(id)
      await wrapper.setProps({ activityTicket: 32 })
      await wrapper.get('.action-btn--cancel').trigger('click')
      await expect(request).resolves.toBe(false)
      expect(store.pendingAction).toBeNull()
      expect(wrapper.find('[role="alertdialog"]').exists()).toBe(false)
    } finally {
      store.stopRequest()
      wrapper.unmount()
    }
  })

  it('停止后当帧内的旧按钮不能确认下一轮，原卡片在新一轮可正常使用', async () => {
    const store = useAgentStore()
    const wrapper = panel(31)
    const { requestAction } = usePrivacyManager()
    try {
      const first = requestAction('fill', 'medium', '旧标题')
      await flushPromises()
      const oldButton = wrapper.get('.action-btn--confirm').element as HTMLButtonElement
      store.stopRequest()
      const next = requestAction('click', 'high', '新操作')
      oldButton.click()
      await expect(first).resolves.toBe(false)
      await flushPromises()
      expect(store.pendingAction?.label).toBe('新操作')
      expect(wrapper.get('[role="alertdialog"]').text()).toContain('新操作')
      await wrapper.get('.action-btn--confirm').trigger('click')
      await expect(next).resolves.toBe(true)
      expect(store.pendingAction).toBeNull()
    } finally {
      store.stopRequest()
      wrapper.unmount()
    }
  })

  it('切换账号后工作动态中的原操作结束且不再显示', async () => {
    const auth = useAuthStore()
    auth.user = { id: 12 } as never
    const wrapper = panel(31)
    try {
      const first = usePrivacyManager().requestAction('fill', 'medium', '旧标题')
      await flushPromises()
      expect(wrapper.get('[role="alertdialog"]').isVisible()).toBe(true)
      auth.user = { id: 13 } as never
      await expect(first).resolves.toBe(false)
      await flushPromises()
      expect(wrapper.find('[role="alertdialog"]').exists()).toBe(false)
    } finally { wrapper.unmount() }
  })

  it('第二个请求不能替换用户还未处理的操作', async () => {
    const store = useAgentStore()
    const { requestAction } = usePrivacyManager()
    const first = requestAction('fill', 'medium', '填入标题')
    const original = store.pendingAction
    try {
      const second = requestAction('click', 'high', '提交')
      expect(store.pendingAction).toBe(original)
      await expect(second).resolves.toBe(false)
      original?.resolve(true)
      await expect(first).resolves.toBe(true)
      expect(store.pendingAction).toBeNull()
    } finally { store.stopRequest() }
  })
})
