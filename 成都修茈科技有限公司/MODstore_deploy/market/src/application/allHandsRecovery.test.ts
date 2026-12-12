import { beforeEach, afterEach, it, vi, expect } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'
import { useAuthStore } from '../stores/auth'
import { useAdminDutyState } from '../components/admin/adminDuty/useAdminDutyState'
import { useAdminDutyAllHands } from '../components/admin/adminDuty/useAdminDutyAllHands'
import { askAllHandsSkill } from '../composables/agent/skills/skillAllHandsAsk'
import type { AgentContext } from '../types/agent'

const mocks = vi.hoisted(() => ({ start: vi.fn(), read: vi.fn(), defaults: vi.fn(), chat: vi.fn() }))
vi.mock('../api', () => ({ api: { butlerAllHandsReportStartSession: mocks.start, workbenchGetSession: mocks.read, llmResolveChatDefault: mocks.defaults, llmChat: mocks.chat } }))
const context = { userMessage: '全员大会', userId: 11 } as AgentContext
const done = { id: 'm1', user_id: 11, status: 'done', artifact: { all_hands_report: { ok: true, employees: [], summary: { total: 0 } } } }
function admin() {
  const state = useAdminDutyState()
  const actions = useAdminDutyAllHands(state, { togglePanel: vi.fn() } as never, { focusEmployee: vi.fn() })
  return { ...state, ...actions }
}
beforeEach(() => {
  setActivePinia(createPinia())
  useAuthStore().user = { id: 11, username: 'A', is_admin: true }
  vi.useFakeTimers()
  mocks.start.mockReset().mockResolvedValue({ session_id: 'm1' })
  mocks.defaults.mockReset().mockResolvedValue({ provider: 'test', model: 'example' })
  mocks.chat.mockReset().mockResolvedValue({ content: '新报告' })
  mocks.read.mockReset().mockResolvedValue(done)
})
afterEach(() => {
  vi.clearAllTimers()
  vi.useRealTimers()
})

it('stops waiting for an unacknowledged meeting without starting twice', async () => {
  mocks.start.mockReturnValueOnce(new Promise(() => {}))
  const settled = vi.fn()
  void askAllHandsSkill.execute(context).then(settled)
  await vi.advanceTimersByTimeAsync(30_000)
  expect(settled).toHaveBeenCalledWith(expect.objectContaining({ success: false, assistantReply: expect.stringContaining('勿重复') }))
  expect(mocks.start).toHaveBeenCalledOnce()
  expect(mocks.read).not.toHaveBeenCalled()
})

it('does not accept a failed report as a successful answer', async () => {
  mocks.read.mockResolvedValueOnce({ ...done, artifact: { all_hands_report: { ok: false, error: '未取得报告' } } })
  expect(await askAllHandsSkill.execute(context)).toMatchObject({ success: false })
})

it('stops querying after the chat turn ends', async () => {
  const controller = new AbortController()
  mocks.read.mockResolvedValueOnce({ ...done, status: 'running' })
  const result = askAllHandsSkill.execute({ ...context, signal: controller.signal })
  await vi.advanceTimersByTimeAsync(0)
  controller.abort()
  await vi.advanceTimersByTimeAsync(2500)
  expect(mocks.read).toHaveBeenCalledOnce()
  expect(await result).toMatchObject({ success: false })
})

it('limits stalled status reads and only reads the original meeting on recheck', async () => {
  const view = admin()
  mocks.read.mockImplementation(() => new Promise(() => {}))
  await view.runAllHands()
  await vi.advanceTimersByTimeAsync(41_000)
  expect(view.allHandsBusy.value).toBe(false)
  expect(view.allHandsError.value).toContain('核对')
  expect(mocks.read).toHaveBeenCalledTimes(3)
  mocks.read.mockResolvedValue(done)
  await view.runAllHands({ recheck: true })
  await vi.advanceTimersByTimeAsync(0)
  expect(view.allHandsReport.value?.ok).toBe(true)
  expect(mocks.start).toHaveBeenCalledOnce()
  expect(mocks.read.mock.calls.map(([id]) => id)).toEqual(Array(4).fill('m1'))
  expect(vi.getTimerCount()).toBe(0)
})

it('ignores a late result after the panel stops polling', async () => {
  const view = admin()
  let resolve!: (value: unknown) => void
  mocks.read.mockReturnValueOnce(
    new Promise((r) => {
      resolve = r
    }),
  )
  await view.runAllHands()
  view.stopAllHandsPolling()
  resolve(done)
  await vi.advanceTimersByTimeAsync(0)
  expect(view.allHandsReport.value).toBeNull()
})

it('never applies the report after a change of account', async () => {
  const view = admin()
  mocks.read.mockResolvedValueOnce({ ...done, status: 'running' })
  await view.runAllHands()
  await vi.advanceTimersByTimeAsync(0)
  useAuthStore().user = { id: 22, username: 'B', is_admin: true }
  await vi.advanceTimersByTimeAsync(2500)
  expect(mocks.read).toHaveBeenCalledOnce()
  expect(view.allHandsReport.value).toBeNull()
})

it('never uses a different meeting receipt, even when it is marked done', async () => {
  mocks.read.mockResolvedValueOnce({ ...done, id: 'm2' })
  expect(await askAllHandsSkill.execute(context)).toMatchObject({ success: false })
  mocks.read.mockResolvedValueOnce({ ...done, user_id: 22 })
  expect(await askAllHandsSkill.execute(context)).toMatchObject({ success: false })
})

it('releases an ongoing report after five minutes without generating another one', async () => {
  const view = admin()
  mocks.read.mockResolvedValue({ ...done, status: 'running' })
  await view.runAllHands()
  await vi.advanceTimersByTimeAsync(300_000)
  expect(view.allHandsBusy.value).toBe(false)
  expect(view.allHandsSessionId.value).toBe('m1')
  expect(mocks.start).toHaveBeenCalledOnce()
  expect(vi.getTimerCount()).toBe(0)
})

it.each(['start', 'read', 'delay'])('releases the chat immediately when stopped during %s', async (phase) => {
  const controller = new AbortController()
  const stalled = phase === 'start' ? mocks.start : mocks.read
  if (phase === 'delay') mocks.read.mockResolvedValueOnce({ ...done, status: 'running' })
  else stalled.mockReturnValueOnce(new Promise(() => {}))
  const settled = vi.fn()
  void askAllHandsSkill.execute({ ...context, signal: controller.signal }).then(settled)
  await vi.advanceTimersByTimeAsync(0)
  expect(settled).not.toHaveBeenCalled()
  controller.abort()
  await vi.advanceTimersByTimeAsync(0)
  expect(settled).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({ success: false }))
  if (phase !== 'delay') expect(stalled.mock.calls[0][1].aborted).toBe(true)
  expect(vi.getTimerCount()).toBe(0)
  await vi.advanceTimersByTimeAsync(31_000)
  expect(mocks.start).toHaveBeenCalledOnce()
  expect(mocks.read).toHaveBeenCalledTimes(phase === 'start' ? 0 : 1)
})

it('keeps the original meeting reference on an empty response', async () => {
  mocks.read.mockResolvedValueOnce(null)
  expect(await askAllHandsSkill.execute(context)).toMatchObject({
    success: false,
    assistantReply: expect.stringContaining('原会议 m1'),
  })
  expect(mocks.start).toHaveBeenCalledOnce()
})

const employee = {
  employee_id: 'employee', name: '员工', warnings: [], research_sources: [], recent_failures: [], report_markdown: '本次报告',
  status: 'done', area: '', cognition_error: '',
  manifest_signals: { name: '', persona: '', expertise: [], handlers: [], depends_on: [], skills: [], workflow_id: 0 },
}

it.each(['defaults', 'chat'] as const)('bounds an unresponsive explanation at %s without replay', async (phase) => {
  const view = admin()
  const settled = vi.fn()
  mocks[phase].mockReturnValueOnce(new Promise(() => {}))
  void view.requestPlainLang(employee).then(settled)
  await vi.advanceTimersByTimeAsync(121_000)
  expect(settled).toHaveBeenCalledOnce()
  expect(view.allHandsPlainLoading.value.employee).toBe(false)
  expect(view.allHandsPlainText.value.employee).toContain('超时')
  expect(mocks.chat).toHaveBeenCalledTimes(phase === 'chat' ? 1 : 0)
  expect(vi.getTimerCount()).toBe(0)
})

it('does not submit a previous account report after model lookup completes', async () => {
  const view = admin()
  let release!: (value: unknown) => void
  mocks.defaults.mockReturnValueOnce(new Promise(resolve => { release = resolve }))
  const pending = view.requestPlainLang(employee)
  useAuthStore().user = { id: 22, username: 'B', is_admin: true }
  release({ provider: 'test', model: 'example' })
  await pending
  expect(mocks.chat).not.toHaveBeenCalled()
  expect(view.allHandsPlainText.value).toEqual({})
})

it('ignores late explanations even when the next account opens the same employee', async () => {
  const view = admin()
  let release!: (value: unknown) => void
  mocks.chat.mockReturnValueOnce(new Promise(resolve => { release = resolve }))
  const pending = view.requestPlainLang(employee)
  await vi.advanceTimersByTimeAsync(0)
  useAuthStore().user = { id: 22, username: 'B', is_admin: true }
  await view.requestPlainLang(employee)
  release({ content: '旧报告' })
  await pending
  expect(view.allHandsPlainText.value.employee).toBe('新报告')
})

it('stops a stalled explanation and does not automatically call the model again', async () => {
  const view = admin()
  mocks.chat.mockReturnValueOnce(new Promise(() => {}))
  const pending = view.requestPlainLang(employee)
  await vi.advanceTimersByTimeAsync(0)
  await view.requestPlainLang(employee)
  await pending
  expect(mocks.chat.mock.calls[0].at(-1).aborted).toBe(true)
  expect(view.allHandsPlainLoading.value.employee).toBe(false)
  expect(view.allHandsPlainOpen.value.employee).toBe(false)
  expect(mocks.chat).toHaveBeenCalledOnce()
  expect(vi.getTimerCount()).toBe(0)
})

it('lets a user reopen a failed explanation without caching the timeout as a result', async () => {
  const view = admin()
  mocks.defaults.mockReturnValueOnce(new Promise(() => {}))
  const pending = view.requestPlainLang(employee)
  await vi.advanceTimersByTimeAsync(12_000)
  await pending
  await view.requestPlainLang(employee)
  expect(mocks.chat).not.toHaveBeenCalled()
  await view.requestPlainLang(employee)
  expect(view.allHandsPlainText.value.employee).toBe('新报告')
  expect(mocks.chat).toHaveBeenCalledOnce()
})

const original = '本周库存？'
const answer = { question: original, markdown: '库存已核对', cited_employees: [] }
const summary = { user_question: original, total: 0 }
function meeting(report: Record<string, unknown>) {
  return { ...done, artifact: { all_hands_report: report, meeting_minutes: { text: '会议纪要' } } }
}

it.each([
  { summary: { ...summary, user_question: '另一轮' }, synthesized_answer: answer },
  { summary, synthesized_answer: { ...answer, question: '另一轮' } },
  { summary, synthesized_answer: { ...answer, cited_employees: 'bad' } },
  { summary, synthesized_answer: null },
  { summary, employees: [null] },
])('does not attach unrelated or unusable answers to the chat question %j', async fields => {
  mocks.read.mockResolvedValueOnce(meeting({ ok: true, employees: [], ...fields }))
  const result = await askAllHandsSkill.execute({ ...context, userMessage: '/全员大会 ' + original })
  expect(result.success).toBe(false)
  expect(result.assistantReply).toContain('m1')
  expect(result.assistantReply).not.toContain(answer.markdown)
  expect(mocks.start).toHaveBeenCalledOnce()
  expect(mocks.read).toHaveBeenCalledOnce()
})

it.each([
  { summary: undefined },
  { summary: { ...summary, user_question: '下一轮' } },
  { synthesized_answer: { ...answer, question: '下一轮' } },
  { employees: [null] },
  { ok: 'true' },
])('retains the submitted question across edits and a read-only recheck %j', async fields => {
  const view = admin()
  const valid = { ok: true, employees: [], summary, synthesized_answer: answer }
  mocks.read.mockResolvedValueOnce(meeting({ ...valid, ...fields })).mockResolvedValueOnce(meeting(valid))
  view.allHandsQuestion.value = original
  const pending = view.runAllHands({ withQuestion: true })
  view.allHandsQuestion.value = '下一轮'
  await pending
  await vi.advanceTimersByTimeAsync(0)
  expect(view.allHandsBusy.value).toBe(false)
  expect(view.allHandsError.value).toContain('核对')
  expect(view.allHandsReport.value).toBeNull()
  expect(view.allHandsMeetingMinutes.value).toBeNull()
  expect(view.allHandsSessionId.value).toBe('m1')
  await view.runAllHands({ recheck: true })
  await vi.advanceTimersByTimeAsync(0)
  expect(view.allHandsReport.value?.summary.user_question).toBe(original)
  expect(view.allHandsMeetingMinutes.value?.text).toBe('会议纪要')
  expect(view.allHandsQuestion.value).toBe('下一轮')
  expect(mocks.start).toHaveBeenCalledOnce()
  expect(mocks.read.mock.calls.map(([id]) => id)).toEqual(['m1', 'm1'])
})

it('preserves an explicit failure without publishing meeting minutes', async () => {
  mocks.read.mockResolvedValueOnce(meeting({ ok: false, error: '没有在岗员工', employees: [], summary: {} }))
  const view = admin()
  await view.runAllHands()
  await vi.advanceTimersByTimeAsync(0)
  expect(view.allHandsError.value).toBe('没有在岗员工')
  expect(view.allHandsReport.value).toBeNull()
  expect(view.allHandsMeetingMinutes.value).toBeNull()
  expect(view.allHandsBusy.value).toBe(false)
})

it('keeps usable employee reports when the fact source and minutes are unavailable', async () => {
  const row = { employee_id: 'staff', status: 'error', warnings: [], manifest_signals: {}, recent_failures: [], research_sources: [] }
  const snapshot = meeting({ ok: true, employees: [row], summary: { total: 1, error: 1 } })
  mocks.read.mockResolvedValueOnce({ ...snapshot, artifact: { ...snapshot.artifact, meeting_minutes: { text: 4 } } })
  const view = admin()
  await view.runAllHands()
  await vi.advanceTimersByTimeAsync(0)
  expect(view.allHandsReport.value?.employees[0].status).toBe('error')
  expect(view.allHandsMeetingMinutes.value).toBeNull()
  expect(view.allHandsBusy.value).toBe(false)
})
