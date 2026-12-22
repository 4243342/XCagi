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
  it('renders starter prompts, data-tour hooks, and expands all catalog items inline', async () => {
    const wrapper = mountSurface()
    expect(wrapper.attributes('data-tour')).toBe('store-shell')
    expect(wrapper.find('[data-tour="store-nav-office"]').exists()).toBe(true)
    expect(wrapper.text()).toContain('你想找什么 AI 员工，或想做什么？')
    await wrapper.get('.mc-browse-link').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('当前公开目录共有 1 个员工')
    expect(wrapper.text()).toContain('考勤整理专员')
  })

  it('opens featured pack inline using resolvePackItems and emits open-pack', async () => {
    const wrapper = mountSurface({
      resolvePackItems: () => ITEMS,
    })
    await wrapper.get('[data-tour="store-nav-office"]').trigger('click')
    await flushPromises()
    expect(wrapper.emitted('open-pack')?.[0]).toEqual(['office'])
    expect(wrapper.text()).toContain('「办公员工包」共找到 1 个成员')
    expect(wrapper.text()).toContain('考勤整理专员')
  })

  it('expands all matching cards inline when more than 6 match', async () => {
    const many = Array.from({ length: 8 }, (_, idx) => ({
      id: idx + 1,
      pkg_id: `report-${idx + 1}`,
      name: `报表助手 ${idx + 1}`,
      description: '自动生成日报报表',
      industry: '运营',
      price: 0,
    }))
    const wrapper = mountSurface({ items: many })
    await wrapper.get('#mc-input').setValue('报表')
    await wrapper.get('.mc-composer').trigger('submit')
    await flushPromises()
    expect(wrapper.findAll('.mc-card')).toHaveLength(6)
    await wrapper.get('.mc-reply__more .mc-browse-link').trigger('click')
    await flushPromises()
    expect(wrapper.findAll('.mc-card')).toHaveLength(8)
  })

  it('auto-runs initialQuery deep link and renders #after slot', async () => {
    const wrapper = mount(MarketChatSurface, {
      props: {
        marketType: 'employee' as const,
        items: ITEMS,
        loading: false,
        initialQuery: '考勤',
        featuredPacks: [],
        avatarFor: () => '',
        modIconClass: () => 'fa fa-user',
        collectionLabel: () => '办公员工包',
      },
      slots: {
        after: '<div class="custom-after-slot">modal</div>',
      },
    })
    await flushPromises()
    expect(wrapper.text()).toContain('考勤整理专员')
    expect(wrapper.find('.custom-after-slot').exists()).toBe(true)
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
