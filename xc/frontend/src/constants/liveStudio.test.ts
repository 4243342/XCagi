import { isUniversalOverlayModId, shouldSuppressRedundantModMenuInFullHostSidebar } from './genericModPack'
import { flushPromises, mount } from '@vue/test-utils'
import { expect, it, vi } from 'vitest'
import { modRouteGlob as modRouteGlobEnterprise } from './modRouteGlob.enterprise'
import { modRouteGlob } from './modRouteGlob.full'
import { ADMIN_HOST_ROUTE_RECORDS } from '../../../admin-console/src/adminHostRoutes'
import { ADMIN_OPERATOR_AUX_MENU_ITEMS, ADMIN_OPERATOR_VISIBLE_CORE_KEYS } from '../../../admin-console/src/constants/adminOperatorNav'

const LIVE_ROUTE_KEY = '../../../mods/tools/x-live-studio/frontend/routes.js'

it('keeps the live studio out of the default client and in the admin console', () => {
  expect(modRouteGlobEnterprise[LIVE_ROUTE_KEY]).toBeUndefined()
  expect(modRouteGlob[LIVE_ROUTE_KEY]).toBeDefined()
  expect(isUniversalOverlayModId('x-live-studio')).toBe(false)
  expect(shouldSuppressRedundantModMenuInFullHostSidebar('mod-x-live-studio')).toBe(true)
  expect(ADMIN_OPERATOR_AUX_MENU_ITEMS).toContainEqual({ key: 'live-studio', name: '小X直播', iconClass: 'fa-video' })
  expect(ADMIN_OPERATOR_VISIBLE_CORE_KEYS.has('live-studio')).toBe(true)
  const route = ADMIN_HOST_ROUTE_RECORDS.find(record => record.name === 'live-studio')
  expect(route?.path).toBe('/live-studio')
  expect(route?.meta).toMatchObject({ title: '小X直播', requiresAdminAccount: true, hostAdmin: true })
})

it('uses the local admin bridge when mounted from the admin console', async () => {
  const liveStudio = vi.fn().mockResolvedValue({ state: 'blocked', message: '请在桌面主窗口操作' })
  vi.stubGlobal('xcagiAdminLive', { liveStudio })
  try {
    const Studio = (await import('../../../mods/tools/x-live-studio/frontend/views/LiveStudioView.vue')).default
    const wrapper = mount(Studio)
    await flushPromises()
    expect(liveStudio.mock.calls).toEqual([['check']])
    expect(wrapper.text()).toContain('请在桌面主窗口操作')
    wrapper.unmount()
  } finally {
    vi.unstubAllGlobals()
  }
})

it('loads the live Mod from its menu and requires a successful check before start', async () => {
  const liveStudio = vi.fn().mockResolvedValueOnce({ state: 'blocked', message: '请添加素材' })
    .mockResolvedValueOnce({ state: 'ready', account: '演示' })
    .mockResolvedValueOnce({ state: 'unknown', message: '请核对直播伴侣' })
  vi.stubGlobal('xcagiDesktop', { liveStudio })
  try {
    const mod = await modRouteGlob[LIVE_ROUTE_KEY]()
    const [route] = mod.modRoutes as { path: string; component: () => Promise<{ default: object }> }[]
    expect(mod.modMenu).toMatchObject([{ path: route.path, label: '小X直播' }])
    const wrapper = mount((await route.component()).default)
    await flushPromises()
    const start = wrapper.get('button.start')
    expect(start.attributes('disabled')).toBeDefined()
    await wrapper.findAll('button')[1].trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('演示')
    await start.trigger('click')
    await flushPromises()
    expect(liveStudio.mock.calls).toEqual([['check'], ['check'], ['start']])
    expect(wrapper.text()).toContain('请核对直播伴侣')
    expect(start.attributes('disabled')).toBeDefined()
    wrapper.unmount()
  } finally {
    vi.unstubAllGlobals()
  }
})

it('keeps rehearsal controls separate from the public start command', async () => {
  const liveStage = vi.fn().mockResolvedValueOnce('请在直播伴侣添加窗口').mockResolvedValue('完成')
  const liveStudio = vi.fn().mockResolvedValue({ state: 'blocked', message: '未连接' })
  vi.stubGlobal('xcagiDesktop', { liveStage, liveStudio })
  try {
    const mod = await modRouteGlob[LIVE_ROUTE_KEY]()
    const [route] = mod.modRoutes as { component: () => Promise<{ default: object }> }[]
    const wrapper = mount((await route.component()).default)
    await flushPromises()
    expect(wrapper.text()).not.toContain('比心')
    for (const label of ['打开竖屏', '鞠躬', '试播全部动作']) {
      await wrapper.findAll('button').find(button => button.text() === label)!.trigger('click')
      await flushPromises()
    }
    expect(liveStage.mock.calls).toEqual([['portrait', undefined], ['gesture', 'bow'], ['demo', undefined]])
    for (const [label,mode] of [['平台介绍','platform'],['开场连播平台介绍','both']]) {
      await wrapper.findAll('button').find(button => button.text() === label)!.trigger('click')
      await flushPromises()
      expect(liveStage.mock.calls).toContainEqual(['opening',mode])
    }
    const shots = wrapper.get('[aria-label="导播镜头"]').findAll('button')
    liveStage.mockResolvedValueOnce('镜头已切换')
    await shots[3].trigger('click')
    await flushPromises()
    expect(shots[3].attributes('aria-pressed')).toBe('true')
    expect(liveStage).toHaveBeenLastCalledWith('director', 'demo')
    for (const [i, name] of ['load', 'reset', 'product', 'host'].entries()) {
      await wrapper.get('[aria-label="直播素材"]').findAll('button')[i].trigger('click')
      expect(liveStage).toHaveBeenLastCalledWith('director', name)
    }
    const moods = wrapper.get('[aria-label="小C情绪"]').findAll('button')
    expect(moods.map(b => b.text())).toEqual(['自动','开心','思考','疑惑','害羞','认真','惊喜'])
    liveStage.mockResolvedValueOnce('舞台情绪已切换')
    await moods[4].trigger('click')
    await flushPromises()
    expect(moods[4].attributes('aria-pressed')).toBe('true')
    expect(liveStage).toHaveBeenLastCalledWith('emotion', 'shy')
    expect(liveStudio.mock.calls).toEqual([['check']])
    wrapper.unmount()
  } finally {
    vi.unstubAllGlobals()
  }
})

it('follows Beijing workdays, weekends and manual holds without ever starting the broadcast', async () => {
  const { setRuntimeTenantStorageScopeInput: account } = await import('@/utils/tenantStorageScopeRuntime')
  const Studio = (await import('../../../mods/tools/x-live-studio/frontend/views/LiveStudioView.vue')).default
  const liveStudio = vi.fn().mockResolvedValue({state:'ready'})
  const liveStage = vi.fn(async (action:string, _arg?:string) => action === 'show' ? '请在直播伴侣添加窗口「小C直播舞台」' : '镜头已切换')
  vi.stubGlobal('xcagiDesktop',{ liveStage,liveStudio })
  vi.useFakeTimers({toFake:['Date','setInterval','clearInterval']})
  const tick = async (date:string) => {
    vi.setSystemTime(new Date(date+'+08:00'))
    await vi.advanceTimersByTimeAsync(1000)
    await flushPromises()
  }
  await tick('2026-12-25T09:29:00')
  account({tenantId:7,marketUserId:1})
  let view = mount(Studio)
  const click = async (name:string) => {
    await view.findAll('button').find(b=>b.text()===name)!.trigger('click')
    await flushPromises()
  }
  try {
    await view.get('[role=switch]').trigger('click')
    await flushPromises()
    expect(liveStage).not.toHaveBeenCalled()
    await click('打开横屏')
    expect(liveStage).toHaveBeenLastCalledWith('director','solo')
    await tick('2026-12-25T09:30:00')
    await tick('2026-12-25T10:00:00')
    expect(liveStage.mock.calls).toEqual([['show',undefined],['director','solo'],['director','present']])
    await click('临时接管')
    await tick('2026-12-25T10:30:00')
    expect(liveStage).toHaveBeenCalledTimes(3)
    await click('恢复排程')
    expect(liveStage).toHaveBeenLastCalledWith('director','demo')
    await click('编辑排程')
    await view.get('[aria-label="结束时间"]').setValue('12:30')
    expect(view.findAll('button').find(b=>b.text()==='保存')!.element.disabled).toBe(true)
    await view.get('[aria-label="结束时间"]').setValue('09:30')
    await view.get('[aria-label="内容"]').setValue('周一到五早会')
    await view.get('[aria-label="小C周计划"] .slot input[type=checkbox]').setValue(true)
    await click('保存')
    await tick('2026-12-25T18:00:00')
    expect(view.text()).toContain('时段外待机')
    await tick('2026-12-26T10:15:00')
    expect(liveStage).toHaveBeenLastCalledWith('director','solo')
    expect(view.text()).toContain('刷抖音')
    view.unmount()
    await tick('2026-12-28T09:00:00')
    view = mount(Studio)
    expect(view.text()).toContain('周一到五早会')
    await click('打开横屏')
    expect(view.text()).toContain('跟随中')
    expect(liveStage.mock.calls.filter(([key])=>key==='opening')).toHaveLength(1)
    await click('关闭舞台')
    await click('打开横屏')
    expect(liveStage.mock.calls.filter(([key])=>key==='opening')).toHaveLength(1)
    await click('主屏特写')
    expect(view.text()).toContain('已暂停')
    await click('恢复排程')
    liveStage.mockResolvedValueOnce('请先打开直播舞台')
    await tick('2026-12-28T09:31:00')
    expect(view.text()).not.toContain('跟随中')
    await click('打开横屏')
    if (view.text().includes('恢复排程')) await click('恢复排程')
    expect(liveStage).toHaveBeenLastCalledWith('director','present')
    expect(view.text()).toContain('跟随中')
    account({tenantId:7,marketUserId:2})
    await flushPromises()
    expect(view.text()).not.toContain('周一到五早会')
    expect(view.text()).toContain('已关闭')
    expect(liveStudio.mock.calls).toEqual([['check'],['check']])
  } finally {
    view.unmount()
    account(null)
    localStorage.clear()
    vi.useRealTimers()
    vi.unstubAllGlobals()
  }
})
