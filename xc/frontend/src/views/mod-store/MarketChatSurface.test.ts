import { flushPromises, mount } from '@vue/test-utils'
import { describe, expect, it, vi } from 'vitest'
import MarketChatSurface from './MarketChatSurface.vue'

const ITEMS = [
  {
    id: 1,
    pkg_id: 'attendance-helper',
    name: '考勤整理专员',
    description: '整理每日考勤与请假异常',
    industry: '人事',
    price: 0,
  },
]

function mountSurface(extraProps: Record<string, unknown> = {}) {
  return mount(MarketChatSurface, {
    props: {
      marketType: 'employee' as const,
      items: ITEMS,
      loading: false,
      featuredPacks: [{ tab: 'office', label: '办公员工包', description: '日常办公', icon: 'fa-briefcase', total: 10 }],
      avatarFor: () => '',
      modIconClass: () => 'fa fa-user',
      collectionLabel: () => '办公员工包',
      ...extraProps,
    },
  })
}

describe('MarketChatSurface', () => {
  it('renders starter prompts and switches to browse view', async () => {
    const wrapper = mountSurface()
    expect(wrapper.text()).toContain('你想找什么 AI 员工，或想做什么？')
    await wrapper.get('.mc-browse-link').trigger('click')
    expect(wrapper.emitted('switch-browse')?.[0]).toEqual([''])
  })

  it('matches real catalog items inline without invoking assistant for simple keyword search', async () => {
    const askAssistant = vi.fn(async () => 'should not be called')
    const wrapper = mountSurface({ askAssistant })

    await wrapper.get('#mc-input').setValue('考勤')
    await wrapper.get('.mc-composer').trigger('submit')
    await flushPromises()

    expect(wrapper.text()).toContain('考勤整理专员')
    expect(askAssistant).not.toHaveBeenCalled()
  })

  it('shows inline make-employee card for creation intent', async () => {
    const wrapper = mountSurface()
    await wrapper.get('#mc-input').setValue('做一个电商售后客服')
    await wrapper.get('.mc-composer').trigger('submit')
    await flushPromises()

    expect(wrapper.text()).toContain('制作专属 AI 员工（草稿不上架）')
    expect(wrapper.text()).toContain('做一个电商售后客服')
    await wrapper.get('.mc-make-card .mc-primary-btn').trigger('click')
    expect(wrapper.emitted('make-employee')?.[0]).toEqual(['做一个电商售后客服'])
  })

  it('streams assistant reply on zero-match or consultative questions', async () => {
    const askAssistant = vi.fn(async (req: { onDelta: (t: string) => void }) => {
      req.onDelta('¥99 体验 30 天')
      return '¥99 体验 30 天含 ¥100 AI 使用额度。'
    })
    const wrapper = mountSurface({ askAssistant })

    await wrapper.get('#mc-input').setValue('考勤助手多少钱？')
    await wrapper.get('.mc-composer').trigger('submit')
    await flushPromises()

    expect(askAssistant).toHaveBeenCalledTimes(1)
    expect(wrapper.text()).toContain('¥99 体验 30 天含 ¥100 AI 使用额度。')
  })

  it('falls back cleanly to make card when assistant fails on zero match', async () => {
    const askAssistant = vi.fn(async () => {
      throw new Error('503')
    })
    const wrapper = mountSurface({ askAssistant })

    await wrapper.get('#mc-input').setValue('火星气象预报')
    await wrapper.get('.mc-composer').trigger('submit')
    await flushPromises()

    expect(wrapper.text()).toContain('制作专属 AI 员工（草稿不上架）')
  })
})
