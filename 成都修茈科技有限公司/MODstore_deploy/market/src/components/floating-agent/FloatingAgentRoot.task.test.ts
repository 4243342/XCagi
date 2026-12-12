import { flushPromises, shallowMount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { useAgentStore } from '../../stores/agent'
import { useAuthStore } from '../../stores/auth'
import { publishButlerTask } from '../../utils/agent/butlerTaskBus'
import FloatingAgentRoot from './FloatingAgentRoot.vue'

const handle = vi.hoisted(() => vi.fn())
vi.mock('vue-router', () => ({ useRouter: () => ({}) }))
vi.mock('../../composables/agent/useAgentEngine', () => ({ useAgentEngine: () => ({ handleInput: handle }) }))
vi.mock('../../composables/agent/useAgentSuggestions', () => ({ useAgentSuggestions: () => ({}) }))
vi.mock('../../composables/agent/useESkillRuntime', () => ({ useESkillRuntime: vi.fn() }))
vi.mock('../../composables/agent/useButlerOrchestrator', () => ({ useButlerOrchestrator: () => ({}) }))
vi.mock('../../composables/agent/skills/index', () => ({ registerBuiltinSkills: vi.fn() }))
vi.mock('./FloatingAgentPanel.vue', () => ({ default: { template: '<div />' } }))
vi.mock('./FloatingAgentBall.vue', () => ({ default: { template: '<div />' } }))

function send(brief: string) {
  return publishButlerTask({ source: 'admin-duty-graph', employeeId: 'A', brief })
}

describe('butler task delivery', () => {
  let wrapper: ReturnType<typeof shallowMount>
  beforeEach(() => {
    setActivePinia(createPinia())
    useAuthStore().user = { id: 11 } as never
    useAgentStore().grantConsent()
    handle.mockReset().mockResolvedValue(undefined)
    wrapper = shallowMount(FloatingAgentRoot)
  })
  afterEach(() => { wrapper.unmount() })

  it('waits for a manual reply and consumes both published tasks in order', async () => {
    const store = useAgentStore()
    store.isLoading = true
    expect(send('first task').admission).toBe('queued')
    expect(send('second task').admission).toBe('queued')
    await flushPromises()
    expect(handle).not.toHaveBeenCalled()
    store.isLoading = false
    await flushPromises()
    expect(handle).toHaveBeenCalledTimes(2)
    expect(handle.mock.calls[0][0]).toContain('first task')
    expect(handle.mock.calls[1][0]).toContain('second task')
  })

  it('reports no local receiver instead of acknowledging delivery', () => {
    wrapper.unmount()
    expect(send('task').admission).toBe('unavailable')
    expect(handle).not.toHaveBeenCalled()
  })

  it('requires a new publish after consent', async () => {
    const store = useAgentStore()
    store.consentGiven = false
    expect(send('task').admission).toBe('consent')
    expect(store.showPermissionDialog).toBe(true)
    store.grantConsent()
    await flushPromises()
    expect(handle).not.toHaveBeenCalled()
    expect(send('new task').admission).toBe('queued')
    expect(handle).toHaveBeenCalledOnce()
  })

  it('does not let a stopped handler lock or drain the next conversation', async () => {
    const store = useAgentStore()
    handle.mockReturnValueOnce(new Promise(() => {}))
    send('stuck')
    send('discard')
    store.stopRequest()
    send('new')
    await flushPromises()
    expect(handle).toHaveBeenCalledTimes(2)
    expect(handle.mock.calls[1][0]).toContain('new')
  })

  it('takes a snapshot of a report while another reply is in progress', async () => {
    const store = useAgentStore()
    store.isLoading = true
    const inputData = { report: 'original report' }
    const receipt = publishButlerTask({ source: 'admin-duty-graph:all-hands', employeeId: 'A', brief: 'follow up', inputData })
    expect(receipt.admission).toBe('queued')
    inputData.report = 'changed report'
    store.isLoading = false
    await flushPromises()
    expect(handle.mock.calls[0][0]).toContain('original report')
  })

  it.each(['stop', 'account', 'unmount'])('drops old queued work on %s', async kind => {
    let finish!: () => void
    handle.mockReturnValueOnce(new Promise<void>(resolve => { finish = resolve }))
    send('first task')
    send('old task')
    await flushPromises()
    expect(handle).toHaveBeenCalledOnce()
    if (kind === 'stop') useAgentStore().stopRequest()
    if (kind === 'unmount') wrapper.unmount()
    if (kind === 'account') useAuthStore().user = { id: 22 } as never
    finish()
    await flushPromises()
    expect(handle).toHaveBeenCalledOnce()
  })
})
