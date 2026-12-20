import { isUniversalOverlayModId } from './genericModPack'
import { flushPromises, mount } from '@vue/test-utils'
import { expect, it, vi } from 'vitest'
import { modRouteGlob } from './modRouteGlob.enterprise'

it('loads the live Mod from its menu and requires a successful check before start', async () => {
  const liveStudio = vi.fn().mockResolvedValueOnce({ state: 'blocked', message: '请添加素材' })
    .mockResolvedValueOnce({ state: 'ready', account: '演示' })
    .mockResolvedValueOnce({ state: 'unknown', message: '请核对直播伴侣' })
  vi.stubGlobal('xcagiDesktop', { liveStudio })
  try {
    const mod = await modRouteGlob['../../../mods/tools/x-live-studio/frontend/routes.js']()
    const [route] = mod.modRoutes as { path: string; component: () => Promise<{ default: object }> }[]
    expect(isUniversalOverlayModId('x-live-studio')).toBe(true)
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
  const liveStage = vi.fn().mockResolvedValue('完成')
  const liveStudio = vi.fn().mockResolvedValue({ state: 'blocked', message: '未连接' })
  vi.stubGlobal('xcagiDesktop', { liveStage, liveStudio })
  try {
    const mod = await modRouteGlob['../../../mods/tools/x-live-studio/frontend/routes.js']()
    const [route] = mod.modRoutes as { component: () => Promise<{ default: object }> }[]
    const wrapper = mount((await route.component()).default)
    await flushPromises()
    expect(wrapper.text()).not.toContain('比心')
    for (const label of ['打开竖屏', '鞠躬', '试播全部动作']) {
      await wrapper.findAll('button').find(button => button.text() === label)!.trigger('click')
      await flushPromises()
    }
    expect(liveStage.mock.calls).toEqual([['portrait', undefined], ['gesture', 'bow'], ['demo', undefined]])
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
