import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { defineComponent } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { ElSlider } from 'element-plus/es/components/slider/index'
import { ElPopover } from 'element-plus/es/components/popover/index'
import { ElInputNumber } from 'element-plus/es/components/input-number/index'
import { ElDialog } from 'element-plus/es/components/dialog/index'
import { xiaocLifeApi, type XiaoCLifeState, type XiaoCPortfolioLimits } from '../../application/xiaocLifeApi'
import { ApiError } from '../../infrastructure/http/client'
import XiaoCLifeControl from './XiaoCLifeControl.vue'
import XiaoCLifeActivity from './XiaoCLifeActivity.vue'

function snapshot(change: Partial<XiaoCLifeState> = {}): XiaoCLifeState {
  return {
    identity_id: 'enterprise-xiaoc',
    scope: 'enterprise',
    revision: 4,
    level: 4,
    paused: false,
    status: 'blocked',
    mission: '维护企业，探索新知识',
    activity: null,
    goals: [],
    interests: [],
    self_model: {},
    events: [],
    budget: { date: '2026-11-21', timezone: 'Asia/Shanghai', used_tokens: 0, reserved_tokens: 0, cycles: 0, exploration_tokens: 0 },
    policy: {
      daily_token_limit: 0,
      daily_cycle_limit: 4,
      exploration_percent: 20,
      wake_interval_seconds: 900,
      authorization_expires_at: null,
    },
    blockers: ['尚未设置后台模型预算'],
    updated_at: '2026-11-21T10:00:00Z',
    next_wake_at: null,
    ...change,
  }
}

function deferred<T>() {
  let resolve!: (value: T) => void
  const promise = new Promise<T>((done) => {
    resolve = done
  })
  return { promise, resolve }
}

const wrappers: VueWrapper[] = []
function track<T extends VueWrapper>(wrapper: T): T {
  wrappers.push(wrapper)
  return wrapper
}
async function click(wrapper: VueWrapper, label: string) {
  const button = wrapper.findAll('button').find((node) => node.text().trim() === label)
  if (!button) throw new Error(`找不到按钮：${label}`)
  await button.trigger('click')
}

beforeEach(() => {
  vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('visible')
})
afterEach(() => {
  wrappers.splice(0).forEach((wrapper) => wrapper.unmount())
})

describe('企业唯一小 C 管理界面', () => {
  it('未读到后端状态时禁用滑杆，不把不可用显示为在线', async () => {
    vi.spyOn(xiaocLifeApi, 'read').mockRejectedValue(new ApiError('unavailable', 503))
    const update = vi.spyOn(xiaocLifeApi, 'update')
    const wrapper = track(mount(XiaoCLifeControl, { props: { owner: 11 } }))
    await flushPromises()
    expect(wrapper.getComponent(ElSlider).props('disabled')).toBe(true)
    expect(wrapper.get('[role=alert]').text()).toContain('无法读取')
    expect(wrapper.text()).not.toContain('在线')
    expect(update).not.toHaveBeenCalled()
  })

  it('权限撤销后清除旧状态并拒绝再次提交', async () => {
    const read = vi.spyOn(xiaocLifeApi, 'read').mockResolvedValueOnce(snapshot({ level: 6 }))
      .mockRejectedValue(new ApiError('forbidden', 403))
    const update = vi.spyOn(xiaocLifeApi, 'update')
    const wrapper = track(mount(XiaoCLifeControl, { props: { owner: 11 } }))
    await flushPromises()
    expect(wrapper.text()).toContain('L6 · 数字生命')
    window.dispatchEvent(new Event('focus'))
    await flushPromises()
    expect(read).toHaveBeenCalledTimes(2)
    expect(wrapper.text()).not.toContain('L6 · 数字生命')
    expect(wrapper.get('[role=alert]').text()).toContain('无法管理')
    expect(wrapper.getComponent(ElSlider).props('disabled')).toBe(true)
    wrapper.getComponent(ElSlider).vm.$emit('change', 5)
    await flushPromises()
    expect(update).not.toHaveBeenCalled()
  })

  it('读取暂时失败后禁止旧版本写入，直到权威读取成功', async () => {
    const read = vi.spyOn(xiaocLifeApi, 'read').mockResolvedValueOnce(snapshot())
      .mockRejectedValueOnce(new ApiError('unavailable', 503))
    const update = vi.spyOn(xiaocLifeApi, 'update')
    const wrapper = track(mount(XiaoCLifeControl, { props: { owner: 11 } }))
    await flushPromises()
    window.dispatchEvent(new Event('focus'))
    await flushPromises()
    const slider = wrapper.getComponent(ElSlider)
    expect(slider.props('disabled')).toBe(true)
    slider.vm.$emit('change', 6)
    expect(wrapper.findAll('button').find(node => node.text().trim() === '暂停自主活动')?.attributes('disabled')).toBeDefined()
    await flushPromises()
    expect(update).not.toHaveBeenCalled()
    const recovery = deferred<XiaoCLifeState>()
    read.mockReturnValueOnce(recovery.promise)
    await click(wrapper, '刷新')
    await flushPromises()
    expect(slider.props('disabled')).toBe(true)
    recovery.resolve(snapshot({ level: 2, revision: 5 }))
    await flushPromises()
    expect(slider.props('disabled')).toBe(false)
    expect(slider.props('modelValue')).toBe(2)
  })

  it('松开六档滑杆后提交企业版本，并按服务端回执显示等级', async () => {
    vi.spyOn(xiaocLifeApi, 'read').mockResolvedValue(snapshot())
    const next = deferred<XiaoCLifeState>()
    const update = vi.spyOn(xiaocLifeApi, 'update').mockReturnValue(next.promise)
    const wrapper = track(mount(XiaoCLifeControl, { props: { owner: 11 } }))
    await flushPromises()
    const slider = wrapper.getComponent(ElSlider)
    slider.vm.$emit('update:modelValue', 6)
    await flushPromises()
    expect(update).not.toHaveBeenCalled()
    slider.vm.$emit('change', 6)
    await flushPromises()
    expect(update).toHaveBeenCalledWith(4, { level: 6 })
    expect(wrapper.text()).toContain('L4 · 自治运营')
    expect(slider.props('disabled')).toBe(true)
    next.resolve(snapshot({ revision: 5, level: 6 }))
    await flushPromises()
    expect(wrapper.text()).toContain('L6 · 数字生命')
    expect(wrapper.text()).toContain('全企业生效')
  })

  it('输入框紧凑模式仅在确认后更新企业等级，等待服务端回执', async () => {
    vi.spyOn(xiaocLifeApi, 'read').mockResolvedValue(snapshot())
    const next = deferred<XiaoCLifeState>()
    const update = vi.spyOn(xiaocLifeApi, 'update').mockReturnValue(next.promise)
    const wrapper = track(mount(XiaoCLifeControl, { attachTo: document.body, props: { owner: 11, compact: true }, global: { stubs: { teleport: true } } }))
    await flushPromises()
    const trigger = wrapper.get('[data-xiaoc-autonomy-trigger]')
    expect(trigger.attributes('aria-expanded')).toBe('false')
    expect(trigger.text()).toBe('自主任务')
    expect(trigger.attributes('title')).not.toContain('L4')
    await trigger.trigger('click')
    await flushPromises()
    expect(wrapper.getComponent(ElPopover).props('visible')).toBe(true)
    const popup = wrapper.get('section')
    expect(popup.get('[role="slider"]').attributes('aria-valuetext')).toBe('L4 · 自治运营')
    expect(popup.get('.xiaoc-life-control__value').text()).toBe('L4 · 自治运营')
    expect(popup.find('button, summary').exists()).toBe(false)
    const slider = wrapper.getComponent(ElSlider)
    expect(slider.props('marks')).toBeUndefined()
    slider.vm.$emit('update:modelValue', 6)
    slider.vm.$emit('change', 6)
    await flushPromises()
    expect(update).not.toHaveBeenCalled()
    expect(wrapper.getComponent(ElDialog).props('modelValue')).toBe(false)
    expect(popup.get('.xiaoc-life-control__value').text()).toBe('L6 · 数字生命')
    expect(wrapper.get('[data-xiaoc-autonomy-trigger]').text()).toBe('自主任务')
    expect(slider.props('modelValue')).toBe(6)
    await popup.get('[role="slider"]').trigger('keydown', { key: 'Enter' })
    await flushPromises()
    expect(wrapper.getComponent(ElDialog).props('modelValue')).toBe(true)
    expect(wrapper.getComponent(ElDialog).text()).toContain('L6 · 数字生命')
    await click(wrapper, '确认切换')
    await flushPromises()
    expect(update).toHaveBeenCalledWith(4, { level: 6 })
    expect(wrapper.get('[data-xiaoc-autonomy-trigger]').text()).toBe('自主任务')
    next.resolve(snapshot({ revision: 5, level: 6 }))
    await flushPromises()
    expect(wrapper.get('[data-xiaoc-autonomy-trigger]').text()).toBe('自主任务')
    expect(trigger.attributes('aria-expanded')).toBe('false')
    await trigger.trigger('click')
    await flushPromises()
    expect(wrapper.get('section').get('[role="slider"]').attributes('aria-valuetext')).toBe('L6 · 数字生命')
    expect(wrapper.getComponent(ElDialog).props('modelValue')).toBe(false)
  })

  it('紧凑模式拒绝读取失败时更改自治等级', async () => {
    vi.spyOn(xiaocLifeApi, 'read').mockRejectedValue(new ApiError('unavailable', 503))
    const update = vi.spyOn(xiaocLifeApi, 'update')
    const wrapper = track(mount(XiaoCLifeControl, { props: { owner: 11, compact: true }, global: { stubs: { teleport: true } } }))
    await flushPromises()
    const trigger = wrapper.get('[data-xiaoc-autonomy-trigger]')
    expect(trigger.text()).toBe('自主任务')
    expect(trigger.attributes('title')).toContain('状态待同步')
    await trigger.trigger('click')
    await flushPromises()
    expect(wrapper.getComponent(ElSlider).props('disabled')).toBe(true)
    expect(wrapper.getComponent(ElDialog).props('modelValue')).toBe(false)
    expect(update).not.toHaveBeenCalled()
  })

  it('紧凑弹层 Escape 和外部点击关闭，丢弃未确认预选', async () => {
    vi.spyOn(xiaocLifeApi, 'read').mockResolvedValue(snapshot())
    const update = vi.spyOn(xiaocLifeApi, 'update')
    const wrapper = track(mount(XiaoCLifeControl, { attachTo: document.body, props: { owner: 11, compact: true }, global: { stubs: { teleport: true } } }))
    await flushPromises()
    const trigger = wrapper.get('[data-xiaoc-autonomy-trigger]')
    await trigger.trigger('click')
    await flushPromises()
    wrapper.getComponent(ElSlider).vm.$emit('update:modelValue', 6)
    await flushPromises()
    trigger.element.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }))
    await flushPromises()
    expect(trigger.attributes('aria-expanded')).toBe('false')
    expect(document.activeElement).toBe(trigger.element)
    await trigger.trigger('click')
    await flushPromises()
    expect(wrapper.getComponent(ElSlider).props('modelValue')).toBe(4)
    document.body.dispatchEvent(new Event('pointerdown', { bubbles: true }))
    await flushPromises()
    expect(trigger.attributes('aria-expanded')).toBe('false')
    expect(update).not.toHaveBeenCalled()
  })

  it('紧凑弹层仅处理内部 Escape，触屏内部操作不误关闭，焦点移出不抢回焦点', async () => {
    vi.spyOn(xiaocLifeApi, 'read').mockResolvedValue(snapshot())
    const update = vi.spyOn(xiaocLifeApi, 'update')
    const wrapper = track(mount(XiaoCLifeControl, { attachTo: document.body, props: { owner: 11, compact: true }, global: { stubs: { teleport: true } } }))
    const outside = document.createElement('button')
    document.body.append(outside)
    try {
      await flushPromises()
      const trigger = wrapper.get('[data-xiaoc-autonomy-trigger]')
      await trigger.trigger('click')
      await flushPromises()
      const section = wrapper.get('section')
      section.element.dispatchEvent(Object.assign(new Event('pointerdown', { bubbles: true }), { pointerType: 'touch' }))
      expect(trigger.attributes('aria-expanded')).toBe('true')
      const unrelated = new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true })
      outside.dispatchEvent(unrelated)
      expect(unrelated.defaultPrevented).toBe(false)
      expect(trigger.attributes('aria-expanded')).toBe('true')
      wrapper.getComponent(ElSlider).vm.$emit('update:modelValue', 6)
      outside.focus()
      await flushPromises()
      expect(trigger.attributes('aria-expanded')).toBe('false')
      expect(document.activeElement).toBe(outside)
      expect(wrapper.getComponent(ElSlider).props('modelValue')).toBe(4)
      expect(update).not.toHaveBeenCalled()
    } finally {
      outside.remove()
    }
  })

  it('在自主状态页保留暂停与预算入口', async () => {
    vi.spyOn(xiaocLifeApi, 'read').mockResolvedValue(snapshot())
    const update = vi.spyOn(xiaocLifeApi, 'update').mockResolvedValue(snapshot({ revision: 5, paused: true }))
    const wrapper = track(mount(XiaoCLifeActivity, { props: { owner: 11 }, global: { stubs: { teleport: true } } }))
    await flushPromises()
    await click(wrapper, '暂停自主活动')
    await flushPromises()
    expect(update).toHaveBeenCalledWith(4, { paused: true })
    expect(wrapper.text()).toContain('恢复自主活动')
    expect(wrapper.text()).toContain('设置预算')
  })

  it('换账号时关闭待确认的企业档位，不提交原选择', async () => {
    vi.spyOn(xiaocLifeApi, 'read').mockResolvedValue(snapshot())
    const update = vi.spyOn(xiaocLifeApi, 'update')
    const wrapper = track(mount(XiaoCLifeControl, { attachTo: document.body, props: { owner: 11, compact: true }, global: { stubs: { teleport: true } } }))
    await flushPromises()
    const trigger = wrapper.get('[data-xiaoc-autonomy-trigger]')
    await trigger.trigger('click')
    await flushPromises()
    wrapper.getComponent(ElSlider).vm.$emit('update:modelValue', 7)
    await flushPromises()
    expect(wrapper.getComponent(ElSlider).props('modelValue')).toBe(4)
    await wrapper.get('section').trigger('pointerdown')
    wrapper.getComponent(ElSlider).vm.$emit('update:modelValue', 6)
    wrapper.getComponent(ElSlider).vm.$emit('change', 6)
    await flushPromises()
    expect(wrapper.getComponent(ElDialog).props('modelValue')).toBe(true)
    await wrapper.setProps({ owner: 12 })
    await flushPromises()
    expect(trigger.attributes('aria-expanded')).toBe('false')
    expect(wrapper.getComponent(ElDialog).props('modelValue')).toBe(false)
    expect(update).not.toHaveBeenCalled()
  })

  it('同一页面的控制与活动共用一次读取，窗口重新聚焦后同步后台降级', async () => {
    const read = vi.spyOn(xiaocLifeApi, 'read').mockResolvedValue(snapshot())
    const wrapper = track(
      mount(
        defineComponent({
          components: { XiaoCLifeControl, XiaoCLifeActivity },
          template: '<XiaoCLifeControl :owner="11" /><XiaoCLifeActivity :owner="11" />',
        }),
      ),
    )
    await flushPromises()
    expect(read).toHaveBeenCalledTimes(1)
    expect(wrapper.text()).toContain('尚未设置后台模型预算')
    read.mockResolvedValue(snapshot({ revision: 5, level: 1, paused: true }))
    window.dispatchEvent(new Event('focus'))
    await flushPromises()
    expect(wrapper.text()).toContain('L1 · 对话助手')
    expect(wrapper.text()).toContain('自主活动已暂停')
    expect(wrapper.getComponent(ElSlider).props('modelValue')).toBe(1)
  })

  it('CAS 冲突回读新等级，旧选择不会自动覆盖另一管理员设置', async () => {
    vi.spyOn(xiaocLifeApi, 'read')
      .mockResolvedValueOnce(snapshot())
      .mockResolvedValue(snapshot({ revision: 7, level: 2 }))
    const update = vi.spyOn(xiaocLifeApi, 'update').mockRejectedValue(new ApiError('version conflict', 409))
    const wrapper = track(mount(XiaoCLifeControl, { props: { owner: 11 } }))
    await flushPromises()
    wrapper.getComponent(ElSlider).vm.$emit('change', 6)
    await flushPromises()
    expect(update).toHaveBeenCalledTimes(1)
    expect(wrapper.text()).toContain('L2 · 智能执行')
    expect(wrapper.get('[role=alert]').text()).toContain('其他窗口更新')
    expect(wrapper.getComponent(ElSlider).props('modelValue')).toBe(2)
  })

  it('版本冲突后回读失败时不会声称已读取最新状态', async () => {
    vi.spyOn(xiaocLifeApi, 'read').mockResolvedValueOnce(snapshot()).mockRejectedValue(new ApiError('unavailable', 503))
    const update = vi.spyOn(xiaocLifeApi, 'update').mockRejectedValue(new ApiError('version conflict', 409))
    const wrapper = track(mount(XiaoCLifeControl, { props: { owner: 11 } }))
    await flushPromises()
    wrapper.getComponent(ElSlider).vm.$emit('change', 6)
    await flushPromises()
    expect(wrapper.get('[role=alert]').text()).toContain('无法读取')
    expect(wrapper.text()).not.toContain('已读取最新状态')
    expect(wrapper.getComponent(ElSlider).props('disabled')).toBe(true)
    expect(update).toHaveBeenCalledOnce()
  })

  it('业务冲突回读同一版本时不误报其他窗口更新，刷新后能修改', async () => {
    vi.spyOn(xiaocLifeApi, 'read').mockResolvedValue(snapshot())
    const update = vi.spyOn(xiaocLifeApi, 'update').mockRejectedValue(new ApiError('预算授权到期时间须在未来 31 天内', 409))
    const wrapper = track(mount(XiaoCLifeControl, { props: { owner: 11 } }))
    await flushPromises()
    wrapper.getComponent(ElSlider).vm.$emit('change', 6)
    await flushPromises()
    expect(wrapper.text()).toContain('未通过')
    expect(wrapper.text()).not.toContain('其他窗口更新')
    expect(wrapper.getComponent(ElSlider).props('disabled')).toBe(true)
    await click(wrapper, '刷新')
    await flushPromises()
    expect(wrapper.getComponent(ElSlider).props('disabled')).toBe(false)
    expect(update).toHaveBeenCalledOnce()
  })

  it('旧读取响应不会覆盖已保存的新模式', async () => {
    const delayed = deferred<XiaoCLifeState>()
    vi.spyOn(xiaocLifeApi, 'read').mockResolvedValueOnce(snapshot()).mockReturnValueOnce(delayed.promise)
    vi.spyOn(xiaocLifeApi, 'update').mockResolvedValue(snapshot({ revision: 5, paused: true }))
    const wrapper = track(mount(XiaoCLifeControl, { props: { owner: 11 } }))
    await flushPromises()
    window.dispatchEvent(new Event('focus'))
    await click(wrapper, '暂停自主活动')
    await flushPromises()
    delayed.resolve(snapshot())
    await flushPromises()
    expect(wrapper.text()).toContain('恢复自主活动')
    expect(wrapper.text()).toContain('自主活动已暂停')
  })

  it('停止后只能明确启动，原身份及持久状态版本来自服务端', async () => {
    vi.spyOn(xiaocLifeApi, 'read').mockResolvedValue(snapshot({ state_version: 10 }))
    const update = vi.spyOn(xiaocLifeApi, 'update')
      .mockResolvedValueOnce(snapshot({ revision: 5, state_version: 11, stopped: true, paused: true, status: 'stopped' }))
      .mockResolvedValueOnce(snapshot({ revision: 6, state_version: 12 }))
    const wrapper = track(mount(XiaoCLifeControl, { props: { owner: 11 } }))
    await flushPromises()
    await click(wrapper, '停止自主活动')
    await flushPromises()
    expect(update).toHaveBeenCalledWith(4, { stopped: true })
    expect(wrapper.text()).toContain('状态版本 11')
    expect(wrapper.text()).not.toContain('恢复自主活动')
    await click(wrapper, '启动自主活动')
    await flushPromises()
    expect(update).toHaveBeenCalledWith(5, { stopped: false, paused: false })
    expect(wrapper.text()).toContain('状态版本 12')
  })

  it('切换账号丢弃上一账号未完成的读取，退出视图后清掉轮询监听', async () => {
    const delayed = deferred<XiaoCLifeState>()
    const read = vi
      .spyOn(xiaocLifeApi, 'read')
      .mockReturnValueOnce(delayed.promise)
      .mockResolvedValue(snapshot({ revision: 8, level: 2 }))
    const wrapper = track(mount(XiaoCLifeControl, { props: { owner: 11 } }))
    await wrapper.setProps({ owner: 12 })
    await flushPromises()
    delayed.resolve(snapshot({ mission: '旧账号不应出现的信息', level: 6 }))
    await flushPromises()
    expect(wrapper.text()).toContain('L2 · 智能执行')
    expect(wrapper.text()).not.toContain('L6 · 数字生命')
    wrapper.unmount()
    wrappers.splice(wrappers.indexOf(wrapper), 1)
    const calls = read.mock.calls.length
    window.dispatchEvent(new Event('focus'))
    await flushPromises()
    expect(read).toHaveBeenCalledTimes(calls)
  })

  it('模型预算必须显式填写期限，授权提交保留编辑开始的版本', async () => {
    vi.spyOn(xiaocLifeApi, 'read').mockResolvedValue(snapshot())
    const update = vi.spyOn(xiaocLifeApi, 'update').mockImplementation(async (_, change) =>
      snapshot({ revision: 5, owner_user_id: 11, policy: { ...snapshot().policy, ...change.policy } }),
    )
    const wrapper = track(mount(XiaoCLifeActivity, { props: { owner: 11 }, global: { stubs: { teleport: true } } }))
    await flushPromises()
    await click(wrapper, '设置预算')
    wrapper.findAllComponents(ElInputNumber)[0].vm.$emit('update:modelValue', 1000)
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(update).not.toHaveBeenCalled()
    expect(wrapper.text()).toContain('请填写授权到期时间')
    const tomorrow = new Date(Date.now() + 86_400_000)
    const localTomorrow = new Date(tomorrow.getTime() - tomorrow.getTimezoneOffset() * 60_000).toISOString().slice(0, 16)
    await wrapper.get('input[type=datetime-local]').setValue(localTomorrow)
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(update).toHaveBeenCalledWith(4, {
      policy: {
        ...snapshot().policy,
        daily_token_limit: 1000,
        authorization_expires_at: new Date(localTomorrow).toISOString(),
      },
    })
    expect(wrapper.text()).toContain('设置已保存')
    expect(wrapper.getComponent(ElDialog).props('modelValue')).toBe(false)
  })

  it('真实目标、兴趣与未知执行回执分别显示，不把排队或未知当作完成', async () => {
    vi.spyOn(xiaocLifeApi, 'read').mockResolvedValue(
      snapshot({
        goals: [{ id: 'goal-1', domain: 'exploration', title: '研究记忆召回', status: 'queued', evidence_refs: ['event-1'] }],
        interests: [{ topic: '长期记忆', confidence: 0.6, evidence_refs: ['event-1'] }],
        events: [
          {
            id: 'event-1',
            kind: 'reflection',
            summary: '试验尚无回执',
            status: 'unknown',
            evidence_refs: [],
            created_at: '2026-11-21T10:00:00Z',
            actual_tokens: null,
          },
        ],
      }),
    )
    const wrapper = track(mount(XiaoCLifeActivity, { props: { owner: 11 } }))
    await flushPromises()
    expect(wrapper.text()).toContain('自主探索 · 已排队')
    expect(wrapper.text()).toContain('长期记忆')
    expect(wrapper.text()).toContain('状态待核实（unknown）')
    expect(wrapper.text()).not.toContain('已完成')
    expect(wrapper.text()).toContain('北京时间')
  })

  it('目标只转成待审核提案，绑定服务器回执，不自动调用审批', async () => {
    const limits: XiaoCPortfolioLimits = {
      cost_cents: 1000,
      tokens: 50000,
      compute_seconds: 300,
      max_parallel: 1,
      max_failures: 2,
      stop_loss_cents: 1000,
      min_roi_bps: 0,
      observation_hours: 168,
      expires_at: new Date(Date.now() + 86_400_000).toISOString(),
      tariffs: [
        { provider: 'platform', model: 'model-1', input_cents_per_million: 120, output_cents_per_million: 430, source: '人工登记' },
      ],
    }
    const initial = snapshot({
      owner_user_id: 11,
      goals: [{ id: 'goal-1', domain: 'enterprise', title: '验证检索方案', status: 'proposed', evidence_refs: ['receipt-1'] }],
    })
    initial.policy = { ...initial.policy, employee_id: 'employee-1', portfolio_limits: limits, task_input: { date: '2026-11-21' } }
    vi.spyOn(xiaocLifeApi, 'read').mockResolvedValue(initial)
    const promote = vi.spyOn(xiaocLifeApi, 'promote').mockResolvedValue({
      decision_id: 'decision-1',
      life: { ...initial, revision: 5, goals: [{ ...initial.goals[0], decision_id: 'decision-1', status: 'awaiting_approval' }] },
    })
    const approve = vi.spyOn(xiaocLifeApi, 'approvePortfolio')
    const wrapper = track(mount(XiaoCLifeActivity, { props: { owner: 11 } }))
    await flushPromises()
    await click(wrapper, '转为企业提案')
    await flushPromises()
    expect(promote).toHaveBeenCalledExactlyOnceWith('goal-1', 4, 'employee-1', limits, { date: '2026-11-21' })
    expect(wrapper.text()).toContain('查看企业提案 decision-1')
    expect(wrapper.text()).toContain('企业任务 · 待审批')
    expect(approve).not.toHaveBeenCalled()
  })
})

describe('明确无限预算授权', () => {
  const planning = 'input[aria-label="管理端规划不限额"]'

  function grant() {
    return {
      ...snapshot().policy,
      daily_token_unlimited: true,
      authorization_indefinite: false,
      authorization_expires_at: new Date(Date.now() + 48 * 3600_000).toISOString().replace(/:\d\d\.\d{3}Z$/, ':37.419Z'),
    }
  }

  async function openGrant(initial: XiaoCLifeState) {
    const read = vi.spyOn(xiaocLifeApi, 'read').mockResolvedValue(initial)
    const update = vi.spyOn(xiaocLifeApi, 'update')
    const wrapper = track(mount(XiaoCLifeActivity, { props: { owner: 11 }, global: { stubs: { teleport: true } } }))
    await flushPromises()
    await click(wrapper, '设置预算')
    return { wrapper, read, update }
  }

  it('原 L4 管理员明确授权后独立回读，保留原到期精度和关闭时的轮次', async () => {
    const policy = grant()
    const { wrapper, read, update } = await openGrant(snapshot({ owner_user_id: 11, policy }))
    expect((wrapper.get(planning).element as HTMLInputElement).checked).toBe(false)
    expect(wrapper.text()).toContain('可能产生费用')
    await wrapper.get(planning).setValue(true)
    expect(wrapper.get('input[type=datetime-local]').attributes('disabled')).toBeDefined()
    expect(wrapper.findAllComponents(ElInputNumber)[1].props('disabled')).toBe(true)
    expect(update).not.toHaveBeenCalled()
    const authorized = { ...policy, management_planning_unlimited: true }
    const next = snapshot({ owner_user_id: 11, revision: 5, policy: authorized })
    update.mockResolvedValue(next)
    read.mockResolvedValue(next)
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(update).toHaveBeenCalledExactlyOnceWith(4, { policy: authorized })
    expect(read).toHaveBeenCalledTimes(2)
    expect(wrapper.text()).toContain('设置已保存')
    expect(wrapper.text()).toContain('0 / 不限额')
  })

  it.each(['非原授权人', 'L3', 'L5', '有限 token', '长期', '无期限', '已到期', '暂停', '运行中', '用量未知'])('阻止不满足条件的规划授权 %s', async (kind) => {
    const initial = snapshot({ owner_user_id: 11, policy: grant() })
    if (kind === '非原授权人') initial.owner_user_id = 22
    if (kind === 'L3') initial.level = 3
    if (kind === 'L5') initial.level = 5
    if (kind === '有限 token') initial.policy.daily_token_unlimited = false
    if (kind === '长期') initial.policy.authorization_indefinite = true
    if (kind === '无期限') initial.policy.authorization_expires_at = null
    if (kind === '已到期') initial.policy.authorization_expires_at = new Date(Date.now() - 60_000).toISOString()
    if (kind === '暂停') initial.paused = true
    if (kind === '运行中') initial.activity = { phase: 'decide' }
    if (kind === '用量未知') initial.unknown_usage = true
    const { wrapper, update } = await openGrant(initial)
    expect(wrapper.get(planning).attributes('disabled')).toBeDefined()
    expect(update).not.toHaveBeenCalled()
  })

  it('无原期限时不自动续期，只允许显式填写未来 24 小时内的期限', async () => {
    const { wrapper } = await openGrant(snapshot({ owner_user_id: 11, policy: { ...grant(), authorization_expires_at: null } }))
    const date = wrapper.get('input[type=datetime-local]')
    const later = (hours: number) => {
      const time = new Date(Date.now() + hours * 3600_000)
      return new Date(time.getTime() - time.getTimezoneOffset() * 60_000).toISOString().slice(0, 16)
    }
    expect((date.element as HTMLInputElement).value).toBe('')
    await date.setValue(later(25))
    expect(wrapper.get(planning).attributes('disabled')).toBeDefined()
    await date.setValue(later(12))
    expect(wrapper.get(planning).attributes('disabled')).toBeUndefined()
    expect((wrapper.get(planning).element as HTMLInputElement).checked).toBe(false)
  })

  it('旧版有限期限可显式启用，申请必须声明非长期且不能预先延长到期时间', async () => {
    const policy: XiaoCLifeState['policy'] = grant()
    delete policy.authorization_indefinite
    const { wrapper, update, read } = await openGrant(snapshot({ owner_user_id: 11, policy }))
    const date = wrapper.get('input[type=datetime-local]')
    const expiry = (date.element as HTMLInputElement).value
    const extended = new Date(Date.now() + 72 * 3600_000)
    await date.setValue(new Date(extended.getTime() - extended.getTimezoneOffset() * 60_000).toISOString().slice(0, 16))
    expect(wrapper.get(planning).attributes('disabled')).toBeDefined()
    await date.setValue(expiry)
    await wrapper.get(planning).setValue(true)
    const authorized = { ...policy, authorization_indefinite: false, management_planning_unlimited: true }
    const next = snapshot({ owner_user_id: 11, revision: 5, policy: authorized })
    update.mockResolvedValue(next)
    read.mockResolvedValue(next)
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(update).toHaveBeenCalledExactlyOnceWith(4, { policy: authorized })
    expect(wrapper.text()).toContain('设置已保存')
  })

  it.each(['缺字段', '未生效', '原轮次被改', '跨账号'])('回读不一致时不报成功 %s', async (kind) => {
    const policy = grant()
    const { wrapper, read, update } = await openGrant(snapshot({ owner_user_id: 11, policy }))
    const original = snapshot({ owner_user_id: 11, revision: 5, policy: { ...policy, management_planning_unlimited: true } })
    const confirmed = { ...original, policy: { ...original.policy } }
    if (kind === '缺字段') delete confirmed.policy.management_planning_unlimited
    if (kind === '未生效') confirmed.policy.management_planning_unlimited = false
    if (kind === '原轮次被改') confirmed.policy.daily_cycle_limit = 1
    if (kind === '跨账号') confirmed.owner_user_id = 22
    update.mockResolvedValue(original)
    read.mockResolvedValue(confirmed)
    await wrapper.get(planning).setValue(true)
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(update).toHaveBeenCalledOnce()
    expect(wrapper.text()).not.toContain('设置已保存')
    expect(wrapper.text()).toContain('暂时无法确认')
  })

  it('已过期仍能单独撤销，不修改到期时间和其他预算字段', async () => {
    const policy = { ...grant(), management_planning_unlimited: true, authorization_expires_at: new Date(Date.now() - 1000).toISOString() }
    const { wrapper, read, update } = await openGrant(snapshot({ owner_user_id: 11, policy }))
    const next = snapshot({ owner_user_id: 11, revision: 5, policy: { ...policy, management_planning_unlimited: false } })
    update.mockResolvedValue(next)
    read.mockResolvedValue(next)
    await wrapper.get(planning).setValue(false)
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(update).toHaveBeenCalledExactlyOnceWith(4, { policy: { management_planning_unlimited: false } })
    expect(wrapper.text()).toContain('已关闭管理端规划不限额')
    expect(wrapper.text()).toContain('0 / 4')
  })

  it('requires an explicit choice to repair a malformed daily budget and preserves the current level', async () => {
    const policy = { ...snapshot().policy, daily_token_limit: 'invalid', authorization_expires_at: 'permanent' }
    const initial = snapshot({ level: 3, revision: 9, policy: policy as unknown as XiaoCLifeState['policy'] })
    vi.spyOn(xiaocLifeApi, 'read').mockResolvedValue(initial)
    const update = vi.spyOn(xiaocLifeApi, 'update').mockImplementation(async (_, change) =>
      snapshot({ level: 3, revision: 10, owner_user_id: 11, policy: { ...snapshot().policy, ...change.policy } }),
    )
    const wrapper = track(mount(XiaoCLifeActivity, { props: { owner: 11 }, global: { stubs: { teleport: true } } }))
    await flushPromises()
    expect(wrapper.text()).toContain('额度待核对')
    expect(wrapper.text()).toContain('期限待核对')
    await click(wrapper, '设置预算')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(update).not.toHaveBeenCalled()
    await wrapper.get('input[aria-label="每日 token 不限额"]').setValue(true)
    await wrapper.get('input[aria-label="授权长期有效"]').setValue(true)
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(update).toHaveBeenCalledExactlyOnceWith(9, { policy: {
      ...snapshot().policy, daily_token_unlimited: true, authorization_indefinite: true,
    } })
    expect(wrapper.text()).toContain('设置已保存')
  })

  it.each(['stale', 'wrong-owner', 'wrong-policy', 'wrong-identity'])('does not claim a mismatched budget receipt was saved: %s', async (kind) => {
    vi.spyOn(xiaocLifeApi, 'read').mockResolvedValue(snapshot())
    const update = vi.spyOn(xiaocLifeApi, 'update').mockResolvedValue(snapshot({
      revision: kind === 'stale' ? 4 : 5,
      owner_user_id: kind === 'wrong-owner' ? 22 : 11,
      identity_id: kind === 'wrong-identity' ? 'other' : 'enterprise-xiaoc',
      policy: { ...snapshot().policy, daily_token_limit: kind === 'wrong-policy' ? 123 : 0 },
    }))
    const wrapper = track(mount(XiaoCLifeActivity, { props: { owner: 11 }, global: { stubs: { teleport: true } } }))
    await flushPromises()
    await click(wrapper, '设置预算')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(update).toHaveBeenCalledOnce()
    expect(wrapper.text()).not.toContain('设置已保存')
    expect(wrapper.text()).toContain('暂时无法确认')
  })

  it('discards the open budget draft on account change', async () => {
    vi.spyOn(xiaocLifeApi, 'read').mockResolvedValue(snapshot())
    const wrapper = track(mount(XiaoCLifeActivity, { props: { owner: 11 }, global: { stubs: { teleport: true } } }))
    await flushPromises()
    await click(wrapper, '设置预算')
    await wrapper.setProps({ owner: 22 })
    await flushPromises()
    expect(wrapper.getComponent(ElDialog).props('modelValue')).toBe(false)
  })

  it('按服务器回执显示不限额和长期有效', async () => {
    vi.spyOn(xiaocLifeApi, 'read').mockResolvedValue(snapshot({
      policy: { ...snapshot().policy, daily_token_unlimited: true, authorization_indefinite: true },
    }))
    const wrapper = track(mount(XiaoCLifeActivity, { props: { owner: 11 } }))
    await flushPromises()
    expect(wrapper.text()).toContain('不限额')
    expect(wrapper.text()).toContain('长期有效（可随时撤销）')
    expect(wrapper.text()).not.toContain('0 上限')
    expect(wrapper.text()).not.toContain('未授权后台模型消费')
  })

  it('显式选择无限与长期授权后清除旧额度和旧到期时间', async () => {
    vi.spyOn(xiaocLifeApi, 'read').mockResolvedValue(snapshot({
      policy: { ...snapshot().policy, daily_token_limit: 1000, authorization_expires_at: '2030-01-01T00:00:00Z' },
    }))
    const update = vi.spyOn(xiaocLifeApi, 'update').mockResolvedValue(snapshot({ revision: 5 }))
    const wrapper = track(mount(XiaoCLifeActivity, { props: { owner: 11 }, global: { stubs: { teleport: true } } }))
    await flushPromises()
    await click(wrapper, '设置预算')
    await wrapper.get('input[aria-label="每日 token 不限额"]').setValue(true)
    await wrapper.get('input[aria-label="授权长期有效"]').setValue(true)
    expect(wrapper.get('input[type=datetime-local]').attributes('disabled')).toBeDefined()
    expect(wrapper.findAllComponents(ElInputNumber)[0].props('disabled')).toBe(true)
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(update).toHaveBeenCalledWith(4, { policy: expect.objectContaining({
      daily_token_limit: 0, daily_token_unlimited: true,
      authorization_expires_at: null, authorization_indefinite: true,
    }) })
  })

  it('不限额仍须授权期限或明确长期有效', async () => {
    vi.spyOn(xiaocLifeApi, 'read').mockResolvedValue(snapshot())
    const update = vi.spyOn(xiaocLifeApi, 'update').mockResolvedValue(snapshot({ revision: 5 }))
    const wrapper = track(mount(XiaoCLifeActivity, { props: { owner: 11 }, global: { stubs: { teleport: true } } }))
    await flushPromises()
    await click(wrapper, '设置预算')
    await wrapper.get('input[aria-label="每日 token 不限额"]').setValue(true)
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(update).not.toHaveBeenCalled()
    expect(wrapper.text()).toContain('请填写授权到期时间')
  })

  it('管理员可通过原版本提交撤销两个无限模式', async () => {
    vi.spyOn(xiaocLifeApi, 'read').mockResolvedValue(snapshot({
      policy: { ...snapshot().policy, daily_token_unlimited: true, authorization_indefinite: true },
    }))
    const update = vi.spyOn(xiaocLifeApi, 'update').mockResolvedValue(snapshot({ revision: 5 }))
    const wrapper = track(mount(XiaoCLifeActivity, { props: { owner: 11 }, global: { stubs: { teleport: true } } }))
    await flushPromises()
    await click(wrapper, '设置预算')
    await wrapper.get('input[aria-label="每日 token 不限额"]').setValue(false)
    await wrapper.get('input[aria-label="授权长期有效"]').setValue(false)
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(update).toHaveBeenCalledWith(4, { policy: expect.objectContaining({
      daily_token_limit: 0, daily_token_unlimited: false,
      authorization_expires_at: null, authorization_indefinite: false,
    }) })
  })
})
