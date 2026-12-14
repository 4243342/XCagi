import { afterEach, describe, expect, it } from 'vitest'
import { enableAutoUnmount, mount } from '@vue/test-utils'
import ChatMessageList from './ChatMessageList.vue'
import { readChatExecution } from './chatFailureRecovery'

enableAutoUnmount(afterEach)

const preview = {
  idempotency_key: 'turn-a', intent: 'bulk_destructive', committed: false,
  effect: 'preview', confirmable: true, tenant_id: 'demo', customer_count: 2, product_count: 3,
}

function mountPreview(inner: Record<string, unknown>) {
  return mount(ChatMessageList, { props: {
    isLoading: false, isStreamingReply: false, loadingProgressText: '',
    messageHeights: new Map<number, number>(), latestAiMessageIndex: 1, playingMsgIdx: -1,
    isMessageCollapsed: () => false, canSpeakMessage: () => false,
    messages: [
      { role: 'user', content: '清理测试数据', time: '12:00', turnId: 'turn-a' },
      { role: 'ai', content: '预览', time: '12:01', turnId: 'turn-a',
        execution: readChatExecution({ execution: preview, data: { execution: inner } }) },
    ],
  } })
}

describe('preview confirmation receipt integration (#2975)', () => {
  it.each([
    { confirmable: false },
    { idempotencyKey: 'turn-b' },
    { tenantId: 'other' },
    { intent: 'business_read' },
    { customerCount: 0 },
    { product_count: 4 },
  ])('does not expose a destructive confirmation for conflicting evidence %j', inner => {
    const wrapper = mountPreview(inner)
    expect(wrapper.find('[data-testid="chat-destructive-preview"]').exists()).toBe(false)
    expect(wrapper.emitted('confirm-destructive')).toBeUndefined()
  })

  it('still emits the original confirmation for matching evidence', async () => {
    const wrapper = mountPreview({ ...preview })
    await wrapper.get('[data-testid="chat-destructive-preview"] button').trigger('click')
    expect(wrapper.emitted('confirm-destructive')).toEqual([[{ text: '清理测试数据', idempotencyKey: 'turn-a' }]])
  })
})
