import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { createRouter, createMemoryHistory } from 'vue-router'
import { ApiError } from '@/api/core'
import { fetchEmployeeDirectory } from '@/api/employeeDirectory'
import { setRuntimeTenantStorageScopeInput } from '@/utils/tenantStorageScopeRuntime'
import RuntimePanel from '@/components/chat/AgentTaskRuntimePanel.vue'
import { ElDialog, ElInput, ElSelect } from 'element-plus'
import Workspace from './EmployeeWorkspaceLoopConsole.vue'
import { useAgentTaskCenterStore } from '@/stores/agentTaskCenter'
const api = vi.hoisted(() => ({ listTasks: vi.fn(), getTaskRuntime: vi.fn(), getTask: vi.fn(), createTask: vi.fn(), getRun: vi.fn(), continueRun: vi.fn() }))
vi.mock('@/api/agentRuns', () => ({ default: api }))
vi.mock('@/api/employeeDirectory', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/api/employeeDirectory')>(),
  fetchEmployeeDirectory: vi.fn(async () => [
    { pack_id: 'auditor', label: '巡检员', department: '运营管理部', runtime_ok: true, management_employee: true, management_skills: [{ id: 'doc-check', label: '文档检查' }] },
    { pack_id: 'planned', label: '对话员工', prompt_only: true, runtime_ok: false },
  ]),
}))
vi.mock('./TaskExecutionGraph.vue', () => ({ default: { template: '<div>真实执行图</div>' } }))
vi.mock('@/components/chat/AgentTaskRuntimePanel.vue', () => ({ default: { props: ['task', 'controlState'], template: '<div>执行结果</div>' } }))
const task = {
  task_id: 'existing',
  user_id: '1',
  title: '已有巡检任务',
  status: 'failed',
  source: 'agent',
  task_type: 'agent',
  attempt: 1,
  run_count: 1,
  active_run_id: 'run-1',
  workspace_path: '/server/workspace',
  active_run: {
    run_id: 'run-1',
    user_id: '1',
    message: '巡检',
    status: 'failed',
    steps: [{ node_id: 'a', step_id: 'a', tool_id: 'employee', action: 'execute', status: 'failed' }],
  },
}
let wrapper: ReturnType<typeof mount>
async function setup(query: Record<string, string> = {}, pinia = createPinia()) {
  setActivePinia(pinia)
  const store = useAgentTaskCenterStore()
  vi.spyOn(store, 'start').mockImplementation(() => {})
  const router = createRouter({ history: createMemoryHistory(), routes: [
    { path: '/', component: { template: '<div />' } },
    { path: '/task/:taskId', name: 'task-workspace', component: { template: '<div />' } },
    { path: '/employees', name: 'duty-roster-graph', component: { template: '<div />' } },
    { path: '/office', name: 'workflow-employee-space', component: { template: '<div />' } },
    { path: '/workflow-employee-space/stitch-full', name: 'workflow-employee-stitch-full', component: { template: '<div />' } },
  ] })
  await router.push({ path: '/', query })
  await router.isReady()
  wrapper = mount(Workspace, {
    attachTo: document.body,
    global: { plugins: [pinia, router], stubs: { ElDialog: { props: ['modelValue'], template: '<div><slot /></div>' } } },
  })
  await flushPromises()
  return store
}
beforeEach(() => {
  vi.clearAllMocks()
  vi.stubEnv('VITE_XCMAX_ADMIN_CONSOLE', '')
  setRuntimeTenantStorageScopeInput(null)
  api.listTasks.mockResolvedValue({ success: true, data: [task] })
  api.getTaskRuntime.mockResolvedValue({
    success: true,
    data: {
      running: true,
      active_count: 0,
      max_workers: 4,
      executor: { host: 'worker-test', workspace_root: '/server/workspace', engine: 'langgraph' },
    },
  })
  api.getTask.mockResolvedValue({ success: true, data: task })
})
afterEach(() => {
  wrapper?.unmount()
  document.body.replaceChildren()
  vi.unstubAllEnvs()
})
describe('employee task workspace', () => {
  it('cancels an in-flight read when the reused route drops its task and follows later selections', async () => {
    vi.stubEnv('VITE_XCMAX_ADMIN_CONSOLE', '1')
    const other = { ...task, task_id: 'next', title: '新任务', metadata: { employee_id: 'auditor' } }
    api.listTasks.mockResolvedValue({ success: true, data: [task, other] })
    api.getTask.mockReturnValueOnce(new Promise(() => {}))
    const store = await setup({ task: task.task_id })
    const router = wrapper.vm.$router
    const signal = api.getTask.mock.calls[0][2]
    expect(wrapper.text()).toContain('正在读取任务详情')
    await router.replace({ query: {} })
    await flushPromises()
    expect(signal.aborted).toBe(true)
    expect(store.selectedTaskId).toBe('')
    expect(wrapper.text()).toContain('选择任务，查看工作空间与执行流程')
    api.getTask.mockResolvedValueOnce({ success: true, data: other })
    await router.replace({ query: { employee: 'auditor', task: 'next' } })
    await flushPromises()
    expect(wrapper.find('.workspace-task-heading').text()).toContain('新任务')
    await router.replace({ query: {} })
    await flushPromises()
    expect(store.selectedTaskId).toBe(task.task_id)
    expect(api.getTask).toHaveBeenCalledTimes(3)
    expect(api.listTasks).toHaveBeenCalledOnce()
  })

  it('does not cancel pending navigation when a slow list auto-selects the first task', async () => {
    let release!: () => void
    api.listTasks.mockReturnValueOnce(new Promise(resolve => {
      release = () => resolve({ success: true, data: [task] })
    }))
    await setup()
    const router = wrapper.vm.$router
    let resume!: () => void
    router.beforeEach(to => to.path === '/employees' ? new Promise<void>(resolve => { resume = resolve }) : undefined)
    const pending = router.push('/employees')
    await flushPromises()
    release()
    await flushPromises()
    expect(wrapper.text()).toContain('真实执行图')
    resume()
    await pending
    expect(router.currentRoute.value.path).toBe('/employees')
  })

  it('opens task details without waiting for runtime status or a stuck route update', async () => {
    let release!: () => void
    api.getTaskRuntime.mockReturnValueOnce(new Promise(resolve => {
      release = () => resolve({ success: false })
    }))
    const store = await setup()
    expect(store.loading).toBe(false)
    expect(wrapper.text()).toContain('执行服务状态待确认')
    expect(wrapper.text()).toContain('真实执行图')
    release()
    await flushPromises()
    expect(wrapper.text()).not.toContain('执行服务未启动')
    expect(store.stale).toBe(false)
    const other = { ...task, title: '另一个任务', task_id: 'second' }
    store.tasks = [task, other]
    await flushPromises()
    vi.spyOn(wrapper.vm.$router, 'replace').mockReturnValue(new Promise(() => {}))
    api.getTask.mockResolvedValueOnce({ success: true, data: other })
    await wrapper.findAll('.workspace-task')[1].trigger('click')
    await flushPromises()
    expect(wrapper.find('.workspace-task-heading').text()).toContain(other.title)
  })

  it('reads a deep-linked task once during a stalled list refresh', async () => {
    let release!: () => void
    api.listTasks.mockReturnValueOnce(new Promise(resolve => {
      release = () => resolve({ success: true, data: [task] })
    }))
    const store = await setup({ task: task.task_id })
    expect(store.loading).toBe(true)
    expect(wrapper.text()).toContain('真实执行图')
    await clickButton('返回任务列表')
    release()
    await flushPromises()
    expect(store.selectedTaskId).toBe('')
    expect(api.getTask).toHaveBeenCalledOnce()
  })

  it('keeps a failed detail readable during same-run progress until an explicit GET', async () => {
    vi.stubEnv('VITE_XCMAX_ADMIN_CONSOLE', '1')
    api.getTask.mockRejectedValueOnce(new Error('任务详情读取超时'))
    const store = await setup({ task: task.task_id })
    expect(wrapper.text()).toContain('重新读取详情')
    store.tasks = [{ ...task, updated_at: '2026-12-08T01:00:02Z' }]
    await flushPromises()
    expect(api.getTask).toHaveBeenCalledOnce()
    expect(wrapper.text()).toContain('任务详情读取超时')
    await clickButton('重新读取详情')
    await flushPromises()
    expect(wrapper.text()).toContain('真实执行图')
    expect(api.getTask).toHaveBeenCalledTimes(2)
    expect(api.createTask).not.toHaveBeenCalled()
  })

  it('keeps the verified run visible but read-only while progress updates arrive', async () => {
    const store = await setup()
    let release!: () => void
    api.getTask.mockReturnValueOnce(new Promise(resolve => {
      release = () => resolve({ success: true, data: task })
    }))
    for (const second of [1, 2, 3]) {
      store.tasks = [{ ...task, updated_at: `2026-12-08T01:00:0${second}Z` }]
      await flushPromises()
    }
    expect(api.getTask).toHaveBeenCalledTimes(2)
    expect(wrapper.text()).toContain('真实执行图')
    expect(wrapper.text()).toContain('正在更新详情')
    expect(wrapper.findComponent(RuntimePanel).props('controlState').needsVerification).toBe(true)
    release()
    await flushPromises()
    expect(wrapper.findComponent(RuntimePanel).props('controlState').needsVerification).toBe(false)
  })

  it('reads durable task evidence and preserves failure status', async () => {
    await setup()
    expect(wrapper.text()).toContain('已有巡检任务')
    expect(wrapper.text()).toContain('失败')
    expect(wrapper.text()).toContain('/server/workspace')
    expect(wrapper.text()).toContain('真实执行图')
    expect(wrapper.text()).not.toContain('视觉态忙')
    expect(api.getTask).toHaveBeenCalledWith('existing', undefined, expect.any(AbortSignal))
  })
  it.each([
    ['', 'desktop_employee_workbench', 'enterprise_desktop', 'workflow-employee-stitch-full'],
    ['1', 'admin_employee_workspace', 'admin_console', 'duty-roster-graph'],
  ])('dispatches and retries with stable identity on client %s', async (admin, source, clientSurface, graphRoute) => {
    vi.stubEnv('VITE_XCMAX_ADMIN_CONSOLE', admin)
    await setup()
    await wrapper
      .findAll('button')
      .find((b) => b.text() === '新建任务')!
      .trigger('click')
    await flushPromises()
    const select = wrapper.findAllComponents(ElSelect).find((c) => c.props('ariaLabel') === '执行员工')!
    select.vm.$emit('update:modelValue', 'auditor')
    const input = wrapper.findAllComponents(ElInput).find((c) => c.props('type') === 'textarea')!
    input.vm.$emit('update:modelValue', '只读检查')
    await flushPromises()
    api.createTask.mockRejectedValueOnce(new Error('连接中断')).mockRejectedValueOnce(new Error('仍未确认'))
    await wrapper.find('form').trigger('submit')
    await flushPromises()
    await wrapper.find('form').trigger('submit')
    await flushPromises()
    const first = api.createTask.mock.calls[0][0]
    const second = api.createTask.mock.calls[1][0]
    expect(second.task_id).toBe(first.task_id)
    expect(first).toMatchObject({ tool_id: 'employee', action: 'execute', params: { employee_id: 'auditor', task: '只读检查' } })
    expect(first.runtime_context).toMatchObject({ source, client_surface: clientSurface })
    expect(first.runtime_context.invoke_mode).toBeUndefined()
    expect(first.runtime_context).toMatchObject({ source, client_surface: clientSurface })
    expect(wrapper.text()).toContain('再次提交将核对同一任务')
    await clickButton('员工图谱')
    expect(wrapper.vm.$route.name).toBe(graphRoute)
  })
  it('submits the selected skill under its formal owner in the admin workspace', async () => {
    vi.stubEnv('VITE_XCMAX_ADMIN_CONSOLE', '1')
    await setup()
    await composeTask('检查已发布文档')
    const selection = wrapper.findAllComponents(ElSelect).find(c => c.props('ariaLabel') === '执行技能')!
    selection.vm.$emit('update:modelValue', 'doc-check')
    await flushPromises()
    api.createTask.mockResolvedValueOnce({ success: true, data: { run_id: 'original' } })
    await wrapper.find('form').trigger('submit')
    await flushPromises()
    expect(api.createTask.mock.calls[0][0].params).toEqual({
      employee_id: 'auditor', task: '检查已发布文档', input: { management_skill_id: 'doc-check' },
    })
  })
  it('does not dispatch a prompt-only employee without an executable runtime', async () => {
    await setup()
    await wrapper
      .findAll('button')
      .find((b) => b.text() === '新建任务')!
      .trigger('click')
    await flushPromises()
    wrapper
      .findAllComponents(ElSelect)
      .find((c) => c.props('ariaLabel') === '执行员工')!
      .vm.$emit('update:modelValue', 'planned')
    wrapper
      .findAllComponents(ElInput)
      .find((c) => c.props('type') === 'textarea')!
      .vm.$emit('update:modelValue', '执行检查')
    await wrapper.find('form').trigger('submit')
    await flushPromises()
    expect(api.createTask).not.toHaveBeenCalled()
  })
})
async function clickButton(label: string) {
  await wrapper.findAll('button').find(button => button.text() === label)!.trigger('click')
  await flushPromises()
}
async function composeTask(text = '核查业务记录') {
  await clickButton('新建任务')
  wrapper.findAllComponents(ElSelect).find(c => c.props('ariaLabel') === '执行员工')!.vm.$emit('update:modelValue', 'auditor')
  wrapper.findAllComponents(ElInput).find(c => c.props('type') === 'textarea')!.vm.$emit('update:modelValue', text)
  await flushPromises()
}
async function submitTask() {
  await wrapper.find('form').trigger('submit')
  await flushPromises()
}
describe('employee dispatch confirmation', () => {
  it.each(['lost', 'navigating'])('recovers the same dispatch on remount after %s without replay', async mode => {
    const pinia = createPinia()
    await setup({}, pinia)
    await composeTask('只派一次')
    if (mode === 'lost') api.createTask.mockRejectedValueOnce(new Error('offline'))
    else api.createTask.mockReturnValueOnce(new Promise(() => {}))
    await submitTask()
    const id = api.createTask.mock.calls[0][0].task_id
    wrapper.unmount()
    await setup({}, pinia)
    await clickButton('新建任务')
    expect(wrapper.text()).toContain(id)
    const draft = wrapper.findAllComponents(ElInput).find(c => c.props('type') === 'textarea')!
    expect(draft.props('modelValue')).toBe('只派一次')
    expect(draft.props('disabled')).toBe(true)
    api.getTask.mockResolvedValueOnce({ success: true, data: { ...task, task_id: id } })
    await clickButton('核对原任务')
    expect(wrapper.vm.$route.query.task).toBe(id)
    expect(api.createTask).toHaveBeenCalledOnce()
    wrapper.unmount()
    await setup({}, pinia)
    await clickButton('新建任务')
    expect(wrapper.text()).not.toContain(id)
    expect(wrapper.findAllComponents(ElInput).find(c => c.props('type') === 'textarea')!.props('modelValue')).toBe('')
  })

  it('retries only the original employee and selected skill after returning to the workspace', async () => {
    vi.stubEnv('VITE_XCMAX_ADMIN_CONSOLE', '1')
    const pinia = createPinia()
    await setup({}, pinia)
    await composeTask('检查文档')
    wrapper.findAllComponents(ElSelect).find(c => c.props('ariaLabel') === '执行技能')!.vm.$emit('update:modelValue', 'doc-check')
    await flushPromises()
    api.createTask.mockRejectedValueOnce(new Error('offline')).mockRejectedValueOnce(new Error('offline'))
    await submitTask()
    const original = api.createTask.mock.calls[0][0]
    wrapper.unmount()
    await setup({ compose: '1', employee: 'planned' }, pinia)
    expect(api.createTask).toHaveBeenCalledOnce()
    expect(wrapper.findAllComponents(ElSelect).find(c => c.props('ariaLabel') === '执行技能')!.props('modelValue')).toBe('doc-check')
    await submitTask()
    expect(api.createTask).toHaveBeenCalledTimes(2)
    expect(api.createTask.mock.calls[1][0]).toEqual(original)
  })

  it.each(['account', 'scope-reset', 'surface'])('does not restore another dispatch after %s', async change => {
    const pinia = createPinia()
    const store = await setup({}, pinia)
    await composeTask('原账号派工')
    api.createTask.mockRejectedValueOnce(new Error('offline'))
    await submitTask()
    const id = api.createTask.mock.calls[0][0].task_id
    wrapper.unmount()
    if (change === 'account') setRuntimeTenantStorageScopeInput({ localUserId: 'other' })
    if (change === 'scope-reset') store.restartForScope()
    if (change === 'surface') vi.stubEnv('VITE_XCMAX_ADMIN_CONSOLE', '1')
    await setup({}, pinia)
    await clickButton('新建任务')
    expect(wrapper.text()).not.toContain(id)
    expect(wrapper.findAllComponents(ElInput).find(c => c.props('type') === 'textarea')!.props('modelValue')).toBe('')
    expect(api.createTask).toHaveBeenCalledOnce()
  })

  it.each(['', '1'])('releases a stalled dispatch and checks its original ID without resending (%s)', async admin => {
    vi.stubEnv('VITE_XCMAX_ADMIN_CONSOLE', admin)
    await setup()
    await composeTask()
    let late!: (response: unknown) => void
    api.createTask.mockImplementationOnce(() => new Promise(resolve => { late = resolve }))
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    try {
      await submitTask()
      const [payload, signal] = api.createTask.mock.calls[0]
      await vi.advanceTimersByTimeAsync(30_000)
      await flushPromises()
      expect(wrapper.text()).toContain('派发回执等待超时')
      expect(signal.aborted).toBe(true)
      expect(wrapper.text()).toContain(payload.task_id)
      expect(wrapper.findAll('button').find(b => b.text() === '关闭')!.attributes('disabled')).toBeUndefined()
      late({ success: true, data: { run_id: 'late' } })
      await flushPromises()
      expect(wrapper.findComponent(ElDialog).props('modelValue')).toBe(true)
      await clickButton('核对原任务')
      expect(wrapper.text()).toContain('尚未查到原任务')
      expect(api.createTask).toHaveBeenCalledOnce()
      const original = { ...task, task_id: payload.task_id }
      api.getTask.mockResolvedValueOnce({ success: true, data: { ...original, active_run_id: 'mismatch' } })
      await clickButton('核对原任务')
      expect(wrapper.findComponent(ElDialog).props('modelValue')).toBe(true)
      api.getTask.mockResolvedValueOnce({ success: true, data: original })
      await clickButton('核对原任务')
      expect(wrapper.findComponent(ElDialog).props('modelValue')).toBe(false)
      expect(wrapper.vm.$route.query.task).toBe(payload.task_id)
      expect(api.createTask).toHaveBeenCalledOnce()
    } finally {
      vi.useRealTimers()
    }
  })

  it('finds an older dispatch by id when the recent list is stale, with one GET and no replay', async () => {
    const store = await setup()
    await composeTask()
    api.createTask.mockRejectedValueOnce(new Error('lost'))
    await submitTask()
    const id = api.createTask.mock.calls[0][0].task_id
    store.stale = true
    api.getTask.mockClear().mockResolvedValueOnce({ success: true, data: { ...task, task_id: id } })
    await clickButton('核对原任务')
    expect(api.getTask).toHaveBeenCalledExactlyOnceWith(id, undefined, expect.any(AbortSignal))
    expect(api.createTask).toHaveBeenCalledOnce()
    expect(wrapper.vm.$route.query.task).toBe(id)
    expect(store.selectedTask?.task_id).toBe(id)
    expect(store.selectedDetailRead.status).toBe('ready')
    expect(store.stale).toBe(true)
    expect(wrapper.findComponent(ElDialog).props('modelValue')).toBe(false)
  })

  it.each([{ snapshot_only: true }, { attempt: 0 }, { active_run_id: ' ' }, { task_id: 'another' }])(
    'keeps the original task when an unconfirmed detail matches a list entry %j', async wrong => {
      const store = await setup()
      await composeTask()
      api.createTask.mockRejectedValueOnce(new Error('lost'))
      await submitTask()
      const id = api.createTask.mock.calls[0][0].task_id
      const original = { ...task, task_id: id }
      api.listTasks.mockResolvedValue({ success: true, data: [original] })
      api.getTask.mockResolvedValueOnce({ success: true, data: { ...original, ...wrong } })
      await clickButton('核对原任务')
      expect(wrapper.findComponent(ElDialog).props('modelValue')).toBe(true)
      expect(wrapper.text()).toContain(id)
      expect(store.selectedTaskId).toBe('existing')
      expect(api.createTask).toHaveBeenCalledOnce()
    },
  )

  it('aborts a stalled confirmation and keeps the original ID for another read', async () => {
    await setup()
    await composeTask()
    api.createTask.mockRejectedValueOnce(new Error('lost'))
    await submitTask()
    const id = api.createTask.mock.calls[0][0].task_id
    api.getTask.mockClear().mockReturnValueOnce(new Promise(() => {}))
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    try {
      await clickButton('核对原任务')
      await vi.advanceTimersByTimeAsync(12000)
      await flushPromises()
      expect(api.getTask.mock.calls[0][2].aborted).toBe(true)
      expect(wrapper.text()).toContain('超时')
      expect(wrapper.text()).toContain(id)
      expect(api.createTask).toHaveBeenCalledOnce()
    } finally { vi.useRealTimers() }
  })

  it('opens a confirmed task without waiting on a slow refresh of the full list', async () => {
    const store = await setup()
    await composeTask()
    api.createTask.mockResolvedValueOnce({ success: true, data: { run_id: 'run-1' } })
    let finish!: (response: unknown) => void
    api.listTasks.mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
    await submitTask()
    const id = api.createTask.mock.calls[0][0].task_id
    expect(store.selectedTaskId).toBe(id)
    finish({ success: true, data: [task] })
    await flushPromises()
  })

  it('does not replace another selection when a read for the old submission returns', async () => {
    const store = await setup()
    await composeTask()
    api.createTask.mockRejectedValueOnce(new Error('lost'))
    await submitTask()
    const id = api.createTask.mock.calls[0][0].task_id
    let finish!: (response: unknown) => void
    api.getTask.mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
    await clickButton('核对原任务')
    store.showTaskList()
    finish({ success: true, data: { ...task, task_id: id } })
    await flushPromises()
    expect(store.selectedTaskId).toBe('')
    expect(wrapper.findComponent(ElDialog).props('modelValue')).toBe(true)
    expect(api.createTask).toHaveBeenCalledOnce()
  })

  it.each(['task', 'run'])('preserves the submission when the execution receipt has another %s', async kind => {
    await setup()
    await composeTask()
    api.createTask.mockImplementationOnce(async payload => ({
      success: true, data: { run_id: 'run-1' },
      execution: { task_id: kind === 'task' ? 'wrong' : payload.task_id, run_id: kind === 'run' ? 'wrong' : 'run-1' },
    }))
    await submitTask()
    expect(wrapper.findComponent(ElDialog).props('modelValue')).toBe(true)
    expect(wrapper.text()).toContain(api.createTask.mock.calls[0][0].task_id)
  })

  it('does not forget an uncertain dispatch when a later request is denied', async () => {
    await setup()
    await composeTask()
    api.createTask.mockRejectedValueOnce(new Error('连接中断'))
      .mockRejectedValueOnce(Object.assign(new Error('禁止执行'), { status: 403 }))
      .mockRejectedValueOnce(new Error('连接中断'))
    await submitTask()
    await submitTask()
    await submitTask()
    expect(new Set(api.createTask.mock.calls.map(([body]) => body.task_id)).size).toBe(1)
  })

  it.each([{ success: true, data: { run_id: '  ' } }, { data: { run_id: 'unconfirmed' } }])(
    'keeps the form when admission has no confirmed run identity', async response => {
      await setup()
      await composeTask()
      api.createTask.mockResolvedValueOnce(response)
      await submitTask()
      expect(wrapper.text()).toContain('任务提交未确认')
      expect(wrapper.findComponent(ElDialog).props('modelValue')).toBe(true)
    },
  )
})

describe('workspace submission and navigation boundaries', () => {
  it('selects the acknowledged task and clears its compose form', async () => {
    await setup({ employee: 'auditor' })
    await composeTask()
    api.createTask.mockResolvedValueOnce({ success: true, data: { run_id: 'new-run' } })
    await submitTask()
    const id = api.createTask.mock.calls[0][0].task_id
    expect(api.getTask).toHaveBeenLastCalledWith(id, undefined, expect.any(AbortSignal))
    expect(wrapper.vm.$route.query.task).toBe(id)
    expect(wrapper.findAllComponents(ElInput).find(c => c.props('type') === 'textarea')!.props('modelValue')).toBe('')
    expect(api.listTasks).toHaveBeenCalledTimes(2)
  })
  it('releases a definitively rejected submission, but preserves an unconfirmed receipt', async () => {
    await setup()
    await composeTask()
    api.createTask.mockRejectedValueOnce(Object.assign(new Error('禁止执行'), { status: 403 }))
    await submitTask()
    expect(wrapper.text()).toContain('禁止执行')
    expect(wrapper.text()).not.toContain('再次提交将核对同一任务')
    const rejectedId = api.createTask.mock.calls[0][0].task_id
    api.createTask.mockResolvedValueOnce({ success: false, message: '尚无回执' })
    await submitTask()
    expect(api.createTask.mock.calls[1][0].task_id).not.toBe(rejectedId)
    expect(wrapper.text()).toContain('尚无回执。再次提交将核对同一任务')
    wrapper.findAllComponents(ElInput).find(c => c.props('type') === 'textarea')!.vm.$emit('update:modelValue', '更换内容')
    await submitTask()
    expect(api.createTask).toHaveBeenCalledTimes(2)
    expect(wrapper.text()).toContain('请勿更换内容后重复提交')
    await clickButton('关闭')
    expect(wrapper.findComponent(ElDialog).props('modelValue')).toBe(false)
    await clickButton('新建任务')
    expect(wrapper.findAllComponents(ElInput).find(c => c.props('type') === 'textarea')!.props('disabled')).toBe(true)
    wrapper.findComponent(ElDialog).vm.$emit('update:modelValue', false)
    await flushPromises()
    expect(wrapper.findComponent(ElDialog).props('modelValue')).toBe(false)
  })
  it('renders directory failures without allowing a new task', async () => {
    await setup()
    vi.mocked(fetchEmployeeDirectory).mockRejectedValueOnce(new Error('offline'))
    await composeTask('保留这份核对要求')
    expect(wrapper.text()).toContain('员工目录读取失败')
    await submitTask()
    expect(api.createTask).not.toHaveBeenCalled()
    await clickButton('重试读取员工目录')
    expect(wrapper.text()).not.toContain('员工目录读取失败')
    expect(api.createTask).not.toHaveBeenCalled()
    await submitTask()
    expect(api.createTask).toHaveBeenCalledOnce()
    expect(api.createTask.mock.calls[0][0].params.task).toBe('保留这份核对要求')
  })
  it('filters actual task states and searches case-insensitively', async () => {
    api.listTasks.mockResolvedValue({ success: true, data: [
      ...['completed', 'paused', 'running', 'queued'].map(status => ({ ...task, task_id: status, title: `Task ${status}`, status, updated_at: '2026-11-16T12:00:00Z' })),
      { ...task, updated_at: 'invalid' },
    ] })
    await setup()
    const filter = wrapper.findAllComponents(ElSelect).find(c => c.props('ariaLabel') === '任务状态筛选')!
    for (const [value, expected] of [['active', 2], ['attention', 2], ['completed', 1], ['all', 5]] as const) {
      filter.vm.$emit('update:modelValue', value)
      await flushPromises()
      expect(wrapper.findAll('.workspace-task')).toHaveLength(expected)
    }
    const search = wrapper.findAllComponents(ElInput).find(c => c.props('ariaLabel') === '搜索任务')!
    search.vm.$emit('update:modelValue', ' TASK RUNNING ')
    await flushPromises()
    expect(wrapper.findAll('.workspace-task')).toHaveLength(1)
    expect(wrapper.find('.workspace-task').text()).toContain('Task running')
    search.vm.$emit('update:modelValue', 'missing')
    await flushPromises()
    expect(wrapper.text()).toContain('没有匹配任务')
  })
  it.each([
    ['', 'workflow-employee-stitch-full'],
    ['1', 'duty-roster-graph'],
  ])('refreshes durable tasks and navigates to the graph for surface %s', async (admin, graphRoute) => {
    vi.stubEnv('VITE_XCMAX_ADMIN_CONSOLE', admin)
    const store = await setup()
    api.getTask.mockClear()
    store.tasks = [{ ...task, updated_at: '2026-11-16T13:00:00Z' }]
    await flushPromises()
    expect(api.getTask).toHaveBeenCalledWith('existing', undefined, expect.any(AbortSignal))
    await wrapper.vm.$router.replace({ query: { task: 'other' } })
    await flushPromises()
    expect(api.getTask).toHaveBeenLastCalledWith('other', undefined, expect.any(AbortSignal))
    api.getTask.mockResolvedValue({ success: true, data: task })
    await wrapper.find('.workspace-task').trigger('click')
    await flushPromises()
    await clickButton('刷新')
    expect(api.listTasks).toHaveBeenCalledTimes(2)
    await clickButton('返回任务列表')
    expect(store.selectedTaskId).toBe('')
    expect(wrapper.vm.$route.query.task).toBeUndefined()
    expect(wrapper.text()).toContain('选择任务，查看工作空间与执行流程')
    await clickButton('员工图谱')
    expect(wrapper.vm.$route.name).toBe(graphRoute)
  })
  it('routes a task conversation and forwards every runtime control to the selected task', async () => {
    api.getTask.mockResolvedValue({ success: true, data: { ...task, capabilities: { approve: true, pause: true, resume: true, cancel: true, retry: true } } })
    const store = await setup()
    const control = vi.spyOn(store, 'controlTask').mockResolvedValue(undefined)
    for (const [label, action] of [['审批并执行', 'approve'], ['暂停', 'pause'], ['恢复', 'resume'], ['取消', 'cancel'], ['重试', 'retry']]) {
      await clickButton(label)
      expect(control).toHaveBeenLastCalledWith('existing', action, ...(action === 'approve' ? [expect.any(AbortSignal)] : []))
      wrapper.findComponent(RuntimePanel).vm.$emit(action)
      await flushPromises()
      expect(control).toHaveBeenLastCalledWith('existing', action, ...(action === 'approve' ? [expect.any(AbortSignal)] : []))
    }
    wrapper.findComponent(RuntimePanel).vm.$emit('refresh')
    await flushPromises()
    expect(api.listTasks).toHaveBeenCalledTimes(2)
    await clickButton('任务对话')
    expect(wrapper.vm.$route.name).toBe('task-workspace')
    wrapper.findComponent(RuntimePanel).vm.$emit('open')
    await flushPromises()
    expect(wrapper.vm.$route.name).toBe('task-workspace')
    expect(wrapper.vm.$route.query.conversation).toBe('existing')
  })
  it('shows the assigned employee and persisted event history from a run fallback', async () => {
    api.getTask.mockResolvedValue({ success: true, data: { ...task, active_run: undefined, runs: [{ ...task.active_run,
      steps: [{ ...task.active_run.steps[0], params: { employee_id: 'auditor' } }],
      events: [{ event_id: 'event-1', event_type: 'finished', message: '实际执行完成', created_at: '2026-11-16T13:00:00Z' }],
    }] } })
    await setup()
    expect(wrapper.text()).toContain('执行员工 巡检员')
    expect(wrapper.text()).toContain('实际执行完成')
    expect(wrapper.text()).toContain('真实执行图')
  })

  it('keeps an employee selection when opening tasks, the office and the graph', async () => {
    const own = { ...task, metadata: { employee_id: 'auditor' } }
    api.listTasks.mockResolvedValue({ success: true, data: [own, { ...task, task_id: 'other-task', title: '其他员工任务', metadata: { employee_id: 'another' } }] })
    api.getTask.mockResolvedValue({ success: true, data: own })
    await setup({ employee: 'auditor' })
    expect(wrapper.findAll('.workspace-task')).toHaveLength(1)
    expect(wrapper.find('.workspace-task').text()).toContain('已有巡检任务')
    await clickButton('员工空间')
    expect(wrapper.vm.$route.name).toBe('workflow-employee-space')
    expect(wrapper.vm.$route.query.employee).toBe('auditor')
    await clickButton('员工图谱')
    expect(wrapper.vm.$route.name).toBe('workflow-employee-stitch-full')
    expect(wrapper.vm.$route.query.employee).toBe('auditor')
  })

  it('opens the selected employee compose form without dispatching on navigation', async () => {
    await setup({ employee: 'auditor', compose: '1' })
    expect(wrapper.findComponent(ElDialog).props('modelValue')).toBe(true)
    expect(wrapper.findAllComponents(ElSelect).find(c => c.props('ariaLabel') === '执行员工')!.props('modelValue')).toBe('auditor')
    expect(wrapper.vm.$route.query.compose).toBeUndefined()
    expect(api.createTask).not.toHaveBeenCalled()
  })

  it('shows a metadata-only uncertain receipt as attention and disables replay in the workbench', async () => {
    const uncertain = {
      ...task, status: 'completed', active_run: undefined,
      metadata: { employee_id: 'auditor', reconciliation_required: true },
      capabilities: { retry: true },
    }
    const verified = { ...uncertain, task_id: 'verified', title: '已核验任务', metadata: { reconciliation_required: false } }
    api.listTasks.mockResolvedValue({ success: true, data: [uncertain, verified] })
    api.getTask.mockResolvedValue({ success: true, data: uncertain })
    await setup({ task: uncertain.task_id })
    expect(wrapper.find('.workspace-task').text()).toContain('结果待核对')
    expect(wrapper.find('.workspace-task-header').text()).toContain('结果待核对')
    expect(wrapper.find('.workspace-task-header').text()).not.toContain('执行完成')
    expect(wrapper.findAll('button').find(button => button.text() === '重试')!.attributes('disabled')).toBeDefined()
    expect(wrapper.findComponent(RuntimePanel).props('task').status).toBe('blocked')
    expect(wrapper.findComponent(RuntimePanel).props('controlState').needsVerification).toBe(true)
    const filter = wrapper.findAllComponents(ElSelect).find(c => c.props('ariaLabel') === '任务状态筛选')!
    filter.vm.$emit('update:modelValue', 'completed')
    await flushPromises()
    expect(wrapper.findAll('.workspace-task')).toHaveLength(1)
    expect(wrapper.find('.workspace-task').text()).toContain('已核验任务')
    filter.vm.$emit('update:modelValue', 'attention')
    await flushPromises()
    expect(wrapper.findAll('.workspace-task')).toHaveLength(1)
    expect(wrapper.find('.workspace-task').text()).toContain('已有巡检任务')
  })

  it('disables task controls while the shared task state is stale', async () => {
    api.getTask.mockResolvedValue({ success: true, data: { ...task, capabilities: { retry: true } } })
    const store = await setup()
    store.stale = true
    await flushPromises()
    expect(wrapper.findAll('button').find(button => button.text() === '重试')!.attributes('disabled')).toBeDefined()
    expect(wrapper.findComponent(RuntimePanel).props('controlState').needsVerification).toBe(true)
  })

  it('drops an old submission response after the account scope changes', async () => {
    await setup({ employee: 'auditor' })
    await composeTask()
    let resolve!: (response: unknown) => void
    api.createTask.mockImplementationOnce(() => new Promise(r => { resolve = r }))
    await submitTask()
    const oldId = api.createTask.mock.calls[0][0].task_id
    setRuntimeTenantStorageScopeInput({ localUserId: 'another-account' })
    await flushPromises()
    resolve({ success: true, data: { run_id: 'old-account-run' } })
    await flushPromises()
    expect(api.createTask.mock.calls[0][1].aborted).toBe(true)
    expect(wrapper.vm.$route.query.task).not.toBe(oldId)
    expect(wrapper.findComponent(ElDialog).props('modelValue')).toBe(false)
    expect(api.createTask).toHaveBeenCalledOnce()
  })
})

it('keeps history read-only and binds events, status and verified file links to each original run', async () => {
  function slot(id: string, day: string, status: string) {
    return {
      ...task.active_run, run_id: id, status, scheduled_for: `2027-01-${day}T00:00:00Z`,
      final_output: { summary: `回执-${id}` },
      events: [{ event_id: id, event_type: 'task.event', message: `事件-${id}` }],
      artifacts: [{ artifact_id: 'report', artifact_type: 'file', name: `${id}.xlsx`,
        run_id: id, uri: `/api/agent/runs/${id}/artifacts/report` }],
    }
  }
  const latest = slot('latest', '03', 'unknown')
  const failure = slot('failure', '02', 'failed')
  const success = slot('success', '01', 'completed')
  failure.artifacts.push(success.artifacts[0])
  const detail = { ...task, task_id: 'employee_cron_jobs', active_run_id: 'latest',
    active_run: latest, runs: [latest, failure], history_next: 'failure', capabilities: { retry: true } }
  api.listTasks.mockResolvedValue({ success: true, data: [detail] })
  api.getTask.mockResolvedValue({ success: true, data: detail })
  const store = await setup({ task: detail.task_id })
  const control = vi.spyOn(store, 'controlTask')
  const select = wrapper.get('select[aria-label="历次运行"]')
  await select.setValue('failure')
  await flushPromises()
  expect(wrapper.text()).toContain('事件-failure')
  expect(wrapper.text()).not.toContain('事件-latest')
  expect(wrapper.text()).toContain('回执-failure')
  expect(wrapper.text()).toContain('下载 failure.xlsx')
  expect(wrapper.text()).not.toContain('下载 success.xlsx')
  expect(wrapper.find('.workspace-controls').exists()).toBe(false)
  expect(wrapper.findComponent(RuntimePanel).exists()).toBe(false)
  expect(wrapper.get('.workspace-task-heading').text()).toContain('失败')
  api.getTask.mockResolvedValueOnce({ success: true, data: { ...detail, runs: [success], history_next: '' } })
  await wrapper.get('.workspace-history button').trigger('click')
  await flushPromises()
  expect(api.getTask).toHaveBeenLastCalledWith(detail.task_id, 'failure', expect.any(AbortSignal))
  expect(wrapper.text()).toContain('事件-success')
  expect(wrapper.text()).toContain('回执-success')
  expect(wrapper.text()).toContain('下载 success.xlsx')
  expect(wrapper.get('.workspace-task-heading').text()).toContain('执行完成')
  expect(store.selectedTask?.active_run_id).toBe('latest')
  await select.setValue('')
  expect(wrapper.findComponent(RuntimePanel).exists()).toBe(true)
  expect(control).not.toHaveBeenCalled()
  expect(api.createTask).not.toHaveBeenCalled()
})

it.each(['deadline', 'navigate'])('ends a stalled history read on %s and discards its late page', async reason => {
  const latest = { ...task.active_run, scheduled_for: '2027-01-03T00:00:00Z' }
  const detail = { ...task, task_id: 'employee_cron_early', runs: [latest], history_next: 'cursor' }
  api.listTasks.mockResolvedValue({ success: true, data: [detail] })
  api.getTask.mockResolvedValue({ success: true, data: detail })
  const store = await setup({ task: detail.task_id })
  let finish!: (value: unknown) => void
  api.getTask.mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
  vi.useFakeTimers()
  try {
    await wrapper.get('.workspace-history button').trigger('click')
    const signal = api.getTask.mock.calls.at(-1)?.[2]
    if (reason === 'navigate') store.showTaskList()
    else {
      await vi.advanceTimersByTimeAsync(12_000)
      expect(wrapper.get('.workspace-history button').element).toHaveProperty('disabled', false)
      expect(wrapper.text()).toContain('无法核对历史轮次')
    }
    expect(signal?.aborted).toBe(true)
    finish({ success: true, data: { ...detail, runs: [{ ...latest, run_id: 'late-page' }], history_next: '' } })
    await vi.advanceTimersByTimeAsync(0)
    expect(wrapper.text()).not.toContain('late-page')
    expect(api.createTask).not.toHaveBeenCalled()
  } finally {
    vi.useRealTimers()
  }
})


it.each(['unmount', 'history'])('abandons a pending approval read on %s without submitting it', async change => {
  const active = { ...task.active_run, status: 'waiting_user', scheduled_for: '2027-01-03T00:00:00Z' }
  const old = { ...active, run_id: 'old', scheduled_for: '2027-01-02T00:00:00Z' }
  const detail = { ...task, task_id: 'employee_cron_pending', status: 'waiting_user',
    active_run: active, runs: [active, old], history_next: '', capabilities: { approve: true } }
  api.listTasks.mockResolvedValue({ success: true, data: [detail] })
  api.getTask.mockResolvedValue({ success: true, data: detail })
  let finish!: (result: unknown) => void
  api.getRun.mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
  const store = await setup({ task: detail.task_id })
  await clickButton('审批并执行')
  expect(api.getRun).toHaveBeenCalledOnce()
  if (change === 'unmount') wrapper.unmount()
  else await wrapper.get('select[aria-label="历次运行"]').setValue('old')
  await flushPromises()
  const pending = store.actionPending
  finish({ success: true, data: active, approval: { grant: 'old' } })
  await flushPromises()
  expect(api.continueRun).not.toHaveBeenCalled()
  expect(pending).toBe('')
  expect(store.error).toBe('')
})

it.each(['ready', 'refreshing', 'missing-on-open'])(
  'loads a new attempt when a selected task returns to the bounded list (%s)', async mode => {
    if (mode === 'missing-on-open') api.listTasks.mockResolvedValueOnce({ success: true, data: [] })
    const store = await setup({ task: task.task_id })
    expect(store.selectedDetailRead.status).toBe('ready')
    expect(api.getTask).toHaveBeenCalledOnce()
    api.listTasks.mockResolvedValueOnce({ success: true, data: [] })
    await store.refresh()
    await flushPromises()
    expect(store.selectedTask?.active_run_id).toBe('run-1')
    let finish!: (value: unknown) => void
    if (mode === 'refreshing') api.getTask.mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
    const previous = mode === 'refreshing' ? store.refreshDetail() : undefined
    const next = { ...task, active_run_id: 'run-2', attempt: 2, run_count: 2, active_run: undefined }
    const detail = { ...next, title: '第二轮巡检详情', active_run: { ...task.active_run, run_id: 'run-2' } }
    api.listTasks.mockResolvedValue({ success: true, data: [next] })
    api.getTask.mockResolvedValue({ success: true, data: detail })
    await store.refresh()
    await flushPromises()
    if (mode === 'refreshing') {
      expect(api.getTask.mock.calls[1][2].aborted).toBe(true)
      finish({ success: true, data: task })
      await previous
    }
    expect(store.selectedDetailRead.status).toBe('ready')
    expect(store.selectedTask?.active_run?.run_id).toBe('run-2')
    expect(wrapper.text()).toContain('第二轮巡检详情')
    await store.refresh()
    await flushPromises()
    expect(api.getTask).toHaveBeenCalledTimes(mode === 'refreshing' ? 3 : 2)
    expect(api.createTask).not.toHaveBeenCalled()
    expect(api.continueRun).not.toHaveBeenCalled()
  },
)

it.each(['advance', 'unchanged', 'failed'])('tracks same-run progress across a gap in the list (%s)', async mode => {
  const original = { ...task, updated_at: '2026-12-08T01:00:00Z' }
  api.listTasks.mockResolvedValue({ success: true, data: [original] })
  if (mode === 'failed') api.getTask.mockRejectedValueOnce(Object.assign(new Error('详情读取被拒绝'), { status: 403 }))
  else api.getTask.mockResolvedValueOnce({ success: true, data: original })
  const store = await setup({ task: task.task_id })
  api.listTasks.mockResolvedValueOnce({ success: true, data: [] })
  await store.refresh()
  await flushPromises()
  const next = { ...original, updated_at: mode === 'unchanged' ? original.updated_at : '2026-12-08T02:00:00Z' }
  api.listTasks.mockResolvedValue({ success: true, data: [next] })
  api.getTask.mockResolvedValue({ success: true, data: { ...next, workspace_path: '/server/new-progress' } })
  await store.refresh()
  await flushPromises()
  expect(api.getTask).toHaveBeenCalledTimes(mode === 'advance' ? 2 : 1)
  if (mode === 'advance') expect(wrapper.text()).toContain('/server/new-progress')
  if (mode === 'failed') expect(wrapper.text()).toContain('详情读取被拒绝')
  expect(api.createTask).not.toHaveBeenCalled()
})

it.each(['fresh', 'still-old', 'denied', 'new-selection', 'other-run', 'other-owner', 'other-tenant'])(
  'rechecks an overtaken initial detail at most once when a new attempt first appears (%s)', async outcome => {
    let finish!: (value: unknown) => void
    api.getTask.mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
    api.listTasks.mockResolvedValueOnce({ success: true, data: [] })
    const store = await setup({ task: task.task_id })
    const latest = { ...task, attempt: 2, active_run_id: 'run-2', active_run: { ...task.active_run, run_id: 'run-2' } }
    api.listTasks.mockResolvedValue({ success: true, data: [latest] })
    await store.refresh()
    await flushPromises()
    expect(api.getTask).toHaveBeenCalledOnce()
    if (outcome === 'new-selection') await wrapper.vm.$router.replace({ query: {} })
    else if (outcome === 'denied') api.getTask.mockRejectedValueOnce(Object.assign(new Error('访问被拒绝'), { status: 403 }))
    else if (outcome === 'other-run') api.getTask.mockResolvedValue({ success: true, data: { ...task, attempt: 2 } })
    else if (outcome === 'other-owner') api.getTask.mockResolvedValue({ success: true, data: { ...latest, user_id: '2', active_run: undefined } })
    else if (outcome === 'other-tenant') api.getTask.mockResolvedValue({ success: true, data: { ...latest, tenant_id: 'other' } })
    else api.getTask.mockResolvedValue({ success: true, data: outcome === 'fresh' ? latest : task })
    finish({ success: true, data: task })
    await flushPromises()
    expect(api.getTask).toHaveBeenCalledTimes(outcome === 'new-selection' ? 1 : 2)
    if (outcome === 'fresh') {
      expect(store.selectedDetailRead.status).toBe('ready')
      expect(store.selectedTask?.active_run_id).toBe('run-2')
    } else if (outcome === 'new-selection') expect(store.selectedTaskId).toBe('')
    else {
      expect(store.selectedDetailRead.status).toBe('failed')
      expect(wrapper.text()).toContain('重新读取详情')
      expect(wrapper.text()).not.toContain('真实执行图')
    }
    expect(api.createTask).not.toHaveBeenCalled()
    expect(api.continueRun).not.toHaveBeenCalled()
  },
)

it.each(['running', 'waiting_input', 'queued', 'paused', 'failed', 'completed', 'hidden', 'denied', 'detached', 'partial'])(
  'checks an active task even when it stays outside the latest 200 entries (%s)', async mode => {
    vi.useFakeTimers()
    const visibility = vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('visible')
    try {
      const status = ['hidden', 'denied', 'detached', 'partial'].includes(mode) ? 'running' : mode
      const original = { ...task, status, active_run: { ...task.active_run, status } }
      const recent = Array.from({ length: 200 }, (_, i) => ({ ...task, task_id: 'newer-' + i }))
      if (mode === 'partial') recent[0].task_id = ''
      api.listTasks.mockResolvedValue({ success: true, data: recent })
      api.getTask.mockReset().mockResolvedValue({ success: true, data: original })
      const store = await setup({ task: task.task_id })
      expect(store.selectedTask?.status).toBe(status)
      expect(api.getTask).toHaveBeenCalledOnce()
      if (mode === 'hidden') visibility.mockReturnValue('hidden')
      if (mode === 'detached') await wrapper.vm.$router.replace({ query: {} })
      if (mode === 'denied') api.getTask.mockRejectedValue(Object.assign(new Error('详情暂不可用'), { status: 403 }))
      else api.getTask.mockResolvedValue({ success: true, data: {
        ...task, status: 'completed', active_run: { ...task.active_run, status: 'completed' }, title: '原任务完成',
      } })
      for (const elapsed of [1000, 1000, 13_000, 15_000, 15_000]) {
        await vi.advanceTimersByTimeAsync(elapsed)
        await store.refresh()
        await flushPromises()
        if (elapsed === 1000) expect(api.getTask).toHaveBeenCalledOnce()
      }
      if (['hidden', 'failed', 'completed', 'detached'].includes(mode)) {
        expect(api.getTask).toHaveBeenCalledOnce()
      } else {
        expect(api.getTask).toHaveBeenCalledTimes(2)
        expect(api.getTask.mock.calls[1][0]).toBe(task.task_id)
        if (mode === 'denied') expect(wrapper.text()).toContain('详情暂不可用')
        else expect(wrapper.text()).toContain('原任务完成')
      }
      expect(api.createTask).not.toHaveBeenCalled()
      expect(api.continueRun).not.toHaveBeenCalled()
    } finally {
      visibility.mockRestore()
      vi.useRealTimers()
    }
  },
)

it.each(['active', 'hidden', 'terminal', 'in-list', 'detached'])(
  'keeps selected detail current on compact-stream heartbeats without list reads (%s)', async mode => {
    vi.useFakeTimers()
    const visibility = vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('visible')
    try {
      const status = mode === 'terminal' ? 'completed' : 'running'
      const original = { ...task, status, active_run: { ...task.active_run, status } }
      api.listTasks.mockResolvedValue({ success: true, data: mode === 'in-list' ? [original] : [] })
      api.getTask.mockReset().mockResolvedValue({ success: true, data: original })
      const store = await setup({ task: task.task_id })
      expect(api.getTask).toHaveBeenCalledOnce()
      const reads = api.listTasks.mock.calls.length
      if (mode === 'hidden') visibility.mockReturnValue('hidden')
      if (mode === 'detached') await wrapper.vm.$router.replace({ query: {} })
      api.getTask.mockResolvedValue({ success: true, data: {
        ...original, status: 'completed', title: '原任务完成',
        active_run: { ...original.active_run, status: 'completed' },
      } })
      for (const elapsed of [1000, 14000, 15000]) {
        await vi.advanceTimersByTimeAsync(elapsed)
        store.compactDetailHeartbeat++
        await flushPromises()
        if (elapsed === 1000) expect(api.getTask).toHaveBeenCalledOnce()
      }
      expect(api.listTasks).toHaveBeenCalledTimes(reads)
      expect(api.getTask).toHaveBeenCalledTimes(mode === 'active' ? 2 : 1)
      if (mode === 'active') {
        expect(api.getTask.mock.calls[1][0]).toBe(task.task_id)
        expect(wrapper.text()).toContain('原任务完成')
      }
      expect(api.createTask).not.toHaveBeenCalled()
      expect(api.continueRun).not.toHaveBeenCalled()
    } finally {
      visibility.mockRestore()
      vi.useRealTimers()
    }
  },
)

it.each(['timeout', 'offline', 'restart', 'persistent', 'switched', 'missing', 'invalid'])(
  'bounds recovery after a verified task outside the list loses its heartbeat (%s)', async mode => {
    vi.useFakeTimers()
    try {
      const running = { ...task, status: 'running', active_run: { ...task.active_run, status: 'running' } }
      api.listTasks.mockResolvedValue({ success: true, data: [] })
      api.getTask.mockReset().mockResolvedValueOnce({ success: true, data: running })
      const store = await setup({ task: task.task_id })
      const unavailable = new ApiError('暂不可用', 503, null)
      if (mode === 'timeout') api.getTask.mockReturnValueOnce(new Promise(() => {}))
      else if (mode === 'invalid') api.getTask.mockResolvedValueOnce({ success: true, data: {} })
      else if (mode === 'missing') api.getTask.mockRejectedValueOnce(Object.assign(new Error('已删除'), { status: 404 }))
      else if (mode === 'offline') api.getTask.mockRejectedValueOnce(new ApiError('网络错误', 0, null))
      else api.getTask.mockRejectedValueOnce(unavailable)
      if (mode === 'persistent') api.getTask.mockRejectedValue(unavailable)
      else api.getTask.mockResolvedValue({ success: true, data: { ...task, title: '已同步终态' } })
      await vi.advanceTimersByTimeAsync(15_000)
      await store.refresh()
      await flushPromises()
      await vi.advanceTimersByTimeAsync(12_000)
      expect(store.selectedDetailRead.status).toBe('failed')
      if (mode === 'switched') await wrapper.vm.$router.replace({ query: {} })
      await store.refresh()
      await flushPromises()
      expect(api.getTask).toHaveBeenCalledTimes(2)
      for (const elapsed of [3000, 15000, 15000, 15000, 15000]) {
        await vi.advanceTimersByTimeAsync(elapsed)
        await store.refresh()
        await flushPromises()
        if (elapsed === 3000 && mode === 'timeout') expect(api.getTask).toHaveBeenCalledTimes(2)
      }
      if (['missing', 'invalid', 'switched'].includes(mode)) expect(api.getTask).toHaveBeenCalledTimes(2)
      else {
        expect(api.getTask).toHaveBeenCalledTimes(3)
        expect(api.getTask.mock.calls[2][0]).toBe(task.task_id)
        if (mode === 'persistent') expect(wrapper.text()).toContain('重新读取详情')
        else expect(wrapper.text()).toContain('已同步终态')
      }
      expect(api.createTask).not.toHaveBeenCalled()
      expect(api.continueRun).not.toHaveBeenCalled()
    } finally { vi.useRealTimers() }
  },
)

it.each(['fresh', 'stale', 'denied', 'timeout', 'switched', 'same-time', 'same-time-stale'])(
  'checks the original result when a same-run completion overtakes its detail (%s)', async outcome => {
    vi.useFakeTimers()
    try {
      const running = { ...task, status: 'running', updated_at: '2026-12-08T01:00:00Z',
        active_run: { ...task.active_run, status: 'running', message: '旧进度' } }
      const done = { ...running, status: 'completed', updated_at: outcome.startsWith('same-time') ? running.updated_at : '2026-12-08T01:00:02Z',
        active_run: { ...running.active_run, status: 'completed', message: '实际完成结果' } }
      api.listTasks.mockResolvedValue({ success: true, data: [running] })
      let finish!: () => void
      api.getTask.mockReset().mockReturnValueOnce(new Promise(resolve => {
        finish = () => resolve({ success: true, data: running })
      }))
      const store = await setup({ task: task.task_id })
      await vi.advanceTimersByTimeAsync(11_000)
      api.listTasks.mockResolvedValue({ success: true, data: [{ ...done, active_run: undefined }] })
      await store.refresh()
      await flushPromises()
      expect(api.getTask).toHaveBeenCalledOnce()
      if (outcome === 'switched') await wrapper.vm.$router.replace({ query: {} })
      else if (outcome === 'denied') api.getTask.mockRejectedValue(Object.assign(new Error('读取被拒绝'), { status: 403 }))
      else if (outcome === 'timeout') api.getTask.mockReturnValue(new Promise(() => {}))
      else api.getTask.mockResolvedValue({ success: true, data: ['fresh', 'same-time'].includes(outcome) ? done : running })
      finish()
      await flushPromises()
      await vi.advanceTimersByTimeAsync(1000)
      expect(api.getTask).toHaveBeenCalledTimes(outcome === 'switched' ? 1 : 2)
      if (['fresh', 'same-time'].includes(outcome)) {
        expect(store.selectedDetailRead.status).toBe('ready')
        expect(store.selectedTask?.active_run?.message).toBe('实际完成结果')
      } else if (outcome === 'switched') expect(store.selectedTask).toBeNull()
      else {
        expect(store.selectedDetailRead.status).toBe('failed')
        expect(wrapper.text()).toContain('重新读取详情')
      }
      expect(api.createTask).not.toHaveBeenCalled()
      expect(api.continueRun).not.toHaveBeenCalled()
    } finally { vi.useRealTimers() }
  },
)

it.each(['paused', 'completed', 'waiting_user', 'running'])(
  'reads the current run when the status reaches %s without a new timestamp', async status => {
    const before = status === 'running' ? 'paused' : 'running'
    const original = { ...task, status: before, updated_at: '2026-12-08T01:00:00Z',
      active_run: { ...task.active_run, status: before } }
    const latest = { ...original, status, active_run: { ...original.active_run, status, message: '已同步当前运行' } }
    api.listTasks.mockResolvedValue({ success: true, data: [original] })
    api.getTask.mockResolvedValue({ success: true, data: original })
    const store = await setup({ task: task.task_id })
    api.listTasks.mockResolvedValue({ success: true, data: [{ ...latest, active_run: undefined }] })
    api.getTask.mockResolvedValue({ success: true, data: latest })
    for (let i = 0; i < 3; i++) {
      await store.refresh()
      await flushPromises()
    }
    expect(api.getTask).toHaveBeenCalledTimes(2)
    expect(store.selectedTask?.active_run?.message).toBe('已同步当前运行')
    expect(store.selectedDetailRead.status).toBe('ready')
    expect(api.continueRun).not.toHaveBeenCalled()
  },
)

it.each(['paused', 'waiting_user'])('keeps same-time %s list state when both detail reads are stale', async status => {
  const original = { ...task, status: 'running', updated_at: '2026-12-08T01:00:00Z',
    active_run: { ...task.active_run, status: 'running' } }
  const latest = { ...original, status, active_run: undefined }
  api.listTasks.mockResolvedValue({ success: true, data: [original] })
  api.getTask.mockResolvedValue({ success: true, data: original })
  const store = await setup({ task: task.task_id })
  api.listTasks.mockResolvedValue({ success: true, data: [latest] })
  await store.refresh()
  await flushPromises()
  expect(api.getTask).toHaveBeenCalledTimes(3)
  expect(store.selectedTask?.status).toBe(status)
  expect(store.selectedDetailRead.status).toBe('failed')
  expect(wrapper.text()).toContain('重新读取详情')
  expect(api.continueRun).not.toHaveBeenCalled()
})

it.each([['pause', '暂停'], ['resume', '恢复'], ['cancel', '取消']] as const)(
  'disables only the matching %s in the workspace and runtime panel until settlement', async (action, label) => {
    const command = { command_id: 'cmd', task_id: task.task_id, run_id: task.active_run_id, status: 'requested', action }
    const current = { ...task, status: action === 'resume' ? 'paused' : 'running',
      capabilities: { pause: true, resume: true, cancel: true }, control_command: command }
    api.getTask.mockResolvedValue({ success: true, data: current })
    api.listTasks.mockResolvedValue({ success: true, data: [current] })
    const store = await setup({ task: task.task_id })
    const button = (name: string) => wrapper.findAll('.workspace-controls button').find(b => b.text() === name)!
    expect(button(label).attributes('disabled')).toBeDefined()
    expect(button(action === 'cancel' ? '暂停' : '取消').attributes('disabled')).toBeUndefined()
    expect(wrapper.text()).toContain(label + '请求已提交')
    expect(wrapper.findComponent(RuntimePanel).props('task').payload.capabilities[action]).toBe(false)
    const settled = { ...current, control_command: { ...command, status: 'rejected' } }
    api.getTask.mockResolvedValue({ success: true, data: settled })
    api.listTasks.mockResolvedValue({ success: true, data: [settled] })
    await store.refresh()
    await flushPromises()
    expect(button(label).attributes('disabled')).toBeUndefined()
    expect(wrapper.text()).not.toContain(label + '请求已提交')
    expect(wrapper.findComponent(RuntimePanel).props('task').payload.capabilities[action]).toBe(true)
  },
)
