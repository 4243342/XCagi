import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { webcrypto } from 'node:crypto'
import { nextTick, ref } from 'vue'
import { useSuperEmployeeDispatch, type UseSuperEmployeeDispatchParams } from '../useSuperEmployeeDispatch'
import * as entries from '../useMessengerEntries'

const m = vi.hoisted(() => ({ admin: false, get: vi.fn(), post: vi.fn(), ssot: vi.fn(), directory: vi.fn(), toast: vi.fn(),
  codexFetch: vi.fn(), codexSend: vi.fn(), claudeFetch: vi.fn(), claudeSend: vi.fn(), cursorFetch: vi.fn(), cursorSend: vi.fn() }))
vi.mock('@/api', () => ({ default: { get: m.get, post: m.post } }))
vi.mock('@/utils/tenantStorageScopeRuntime', () => ({ getRuntimeTenantStorageScopeInput: () => ({ tenantId: 7, localUserId: 17 }) }))
vi.mock('@/utils/adminConsoleUrl', () => ({ isAdminConsoleSpa: () => m.admin }))
vi.mock('@/utils/platformShellApi', () => ({ fetchEmployeeSsot: m.ssot }))
vi.mock('@/api/employeeDirectory', () => ({ fetchEmployeeDirectory: m.directory }))
vi.mock('@/composables/useAppToast', () => ({ showAppToast: m.toast }))
vi.mock('@/api/codexSuperEmployee', () => ({ fetchCodexSuperEmployeeMessages: m.codexFetch, sendCodexSuperEmployeeMessage: m.codexSend }))
vi.mock('@/api/claudeSuperEmployee', () => ({ fetchClaudeSuperEmployeeMessages: m.claudeFetch, sendClaudeSuperEmployeeMessage: m.claudeSend }))
vi.mock('@/api/cursorSuperEmployee', () => ({ fetchCursorSuperEmployeeMessages: m.cursorFetch, sendCursorSuperEmployeeMessage: m.cursorSend }))
const duty = entries.normalizeDutyEmployee({ id: 'agent/test', name: 'Agent' })!
function setup(admin = true) {
  m.admin = admin
  const p: UseSuperEmployeeDispatchParams = {
    activeSystemEntry: ref(null), activeExternalEntry: ref(null), activeConversationId: ref(42), activeGroupChat: ref(false),
    messages: ref([]), hasMoreHistory: ref(true), localUserId: ref(7), isAdminCustomerServiceConsole: ref(admin),
    imApiReachable: ref(false), dutyEmployees: ref([]), closeContactPicker: vi.fn(), startChatWith: vi.fn(async () => {}),
    closeOverlappingAssistantFloat: vi.fn(), restoreOverlappingAssistantFloat: vi.fn(),
  }
  return { p, s: useSuperEmployeeDispatch(p) }
}
beforeEach(() => {
  localStorage.clear(); vi.stubGlobal('crypto', webcrypto)
  vi.useFakeTimers(); vi.setSystemTime(1000)
  for (const fn of [m.get, m.post, m.ssot, m.directory, m.toast, m.codexFetch, m.codexSend, m.claudeFetch, m.claudeSend, m.cursorFetch, m.cursorSend]) fn.mockReset()
  for (const fetch of [m.codexFetch, m.claudeFetch, m.cursorFetch]) fetch.mockResolvedValue([])
  m.ssot.mockResolvedValue({}); m.get.mockResolvedValue({}); m.post.mockImplementation(async (_path, payload) => ({ success: true, execution_state: 'completed', idempotency_key: payload.idempotency_key, run_id: 'original-run', data: { message: 'done' } }))
  m.directory.mockResolvedValue([])
})
afterEach(() => { vi.clearAllTimers(); vi.useRealTimers(); vi.restoreAllMocks() })

describe('super employee dispatch and conversation transitions', () => {
  it.each([
    [entries.CODEX_SUPER_EMPLOYEE_ENTRY, 'Codex', m.codexFetch, m.codexSend],
    [entries.CLAUDE_SUPER_EMPLOYEE_ENTRY, 'Claude', m.claudeFetch, m.claudeSend],
    [entries.CURSOR_SUPER_EMPLOYEE_ENTRY, 'Cursor', m.cursorFetch, m.cursorSend],
  ] as const)('routes %s history and messages to the matching service', async (entry, label, fetch, send) => {
    const { p, s } = setup()
    await s.activatePinnedEntry(entry)
    expect(fetch).toHaveBeenCalledWith({ scope: 'admin' })
    expect(p.activeSystemEntry.value?.id).toBe(entry.id)
    expect(p.activeConversationId.value).toBeNull()
    expect(p.hasMoreHistory.value).toBe(false)
    expect(s.codexMessageRoleLabel({ role: 'assistant' } as never)).toBe(label)
    expect(s.codexMessageRoleLabel({ role: 'user' } as never)).toBe('管理端')
    send.mockImplementation(async (_text, { request_id }) => ({ messages: [], dispatch: { request_id, status: 'accepted' }, message: { dispatch_request_id: request_id } }))
    s.codexDraft.value = '  hello  '
    await s.onCodexSend()
    expect(send).toHaveBeenCalledWith('hello', { source: 'admin_im', client_surface: 'admin_console', request_id: expect.stringMatching(/^[A-Za-z0-9_.-]{1,128}$/), target_devices: ['all'] }, { scope: 'admin' })
    expect(s.codexDraft.value).toBe('')
    expect(s.codexBusy.value).toBe(false)
    expect(s.codexLastStatus.value).toBe('已分发')
  })
  it.each([entries.AI_GROUP_CHAT_ENTRY, entries.KELLAI_CUSTOMER_IM_ENTRY, duty])('switches pinned entry %j without stale conversation history', async (entry) => {
    const { p, s } = setup()
    const scroll = { scrollTop: 0, scrollHeight: 123 } as HTMLElement
    s.dutyEmployeeScrollEl.value = scroll
    await s.activatePinnedEntry(entry)
    expect(p.closeOverlappingAssistantFloat).toHaveBeenCalledOnce()
    expect(p.closeContactPicker).toHaveBeenCalledOnce()
    expect(p.messages.value).toEqual([])
    expect(p.activeConversationId.value).toBeNull()
    if (entry === entries.AI_GROUP_CHAT_ENTRY) expect(p.activeGroupChat.value).toBe(true)
    else if (entry === entries.KELLAI_CUSTOMER_IM_ENTRY) expect(p.activeExternalEntry.value?.id).toBe(entry.id)
    else { expect(p.activeSystemEntry.value?.id).toBe(duty.id); expect(scroll.scrollTop).toBe(123) }
  })
  it('restores ordinary chat and suppresses sends without an active employee, while busy, or with blank input', async () => {
    const { p, s } = setup()
    const contact = { id: 5, display_name: 'User', username: 'user' }
    await s.activatePinnedEntry(contact)
    expect(p.startChatWith).toHaveBeenCalledWith(contact)
    expect(p.restoreOverlappingAssistantFloat).toHaveBeenCalledOnce()
    await s.onCodexSend(); await s.onDutyEmployeeSend()
    p.activeSystemEntry.value = entries.CODEX_SUPER_EMPLOYEE_ENTRY
    s.codexBusy.value = true; s.codexDraft.value = 'task'; await s.onCodexSend()
    s.codexBusy.value = false; s.codexDraft.value = ' '; await s.onCodexSend()
    p.activeSystemEntry.value = duty; s.dutyEmployeeBusy.value = true; await s.onDutyEmployeeSend()
    s.dutyEmployeeBusy.value = false; s.dutyEmployeeDraft.value = ' '; await s.onDutyEmployeeSend()
    expect(m.codexSend).not.toHaveBeenCalled(); expect(m.post).not.toHaveBeenCalled()
    expect(s.activeDutyEmployeeMessages.value).toEqual([])
  })
  it.each([false, true])('submits duty work with the correct surface and preserves replies, admin=%s', async (admin) => {
    const { p, s } = setup(admin)
    p.activeSystemEntry.value = duty; p.localUserId.value = admin ? 7 : null
    s.dutyEmployeeDraft.value = '  work  '
    expect(s.systemEntryLastStatus(duty)).toBe('等待任务')
    await s.onDutyEmployeeSend()
    expect(m.post).toHaveBeenCalledWith('/api/xcmax/local/employees/agent%2Ftest/execute', expect.objectContaining({ task: 'work', user_id: admin ? 7 : 0,
      idempotency_key: expect.any(String), turn_id: expect.any(String),
      input_data: expect.objectContaining({ source: admin ? 'admin_im' : 'enterprise_im', client_surface: admin ? 'admin_console' : 'enterprise_client' }) }), { signal: expect.any(AbortSignal), retry: false })
    expect(s.activeDutyEmployeeMessages.value.map((row) => [row.role, row.body])).toEqual([['user', 'work'], ['assistant', 'done']])
    expect(s.systemEntryLastStatus(duty)).toBe('已回复')
    expect(s.dutyEmployeeDraft.value).toBe(''); expect(s.dutyEmployeeBusy.value).toBe(false)
    expect(s.codexSenderLabel.value).toBe(admin ? '管理端' : '手机端')
  })
  it.each([new Error('offline'), 'unknown'])('shows failed dispatch and employee errors without leaving busy state: %s', async (error) => {
    const { p, s } = setup()
    p.activeSystemEntry.value = entries.CODEX_SUPER_EMPLOYEE_ENTRY; s.codexDraft.value = 'task'
    m.codexSend.mockRejectedValue(error); await s.onCodexSend()
    expect(m.toast).toHaveBeenCalledWith(error instanceof Error ? 'offline' : 'Codex 调用失败', 'error')
    expect(s.codexBusy.value).toBe(false); expect(s.codexStreamBody.value).toBe('')
    m.codexFetch.mockRejectedValue(error); await s.loadCodexConversation()
    expect(m.toast).toHaveBeenCalledWith(error instanceof Error ? 'offline' : '加载 Codex 对话失败', 'error')
    p.activeSystemEntry.value = duty; s.dutyEmployeeDraft.value = 'task'; m.post.mockRejectedValue(error)
    await s.onDutyEmployeeSend()
    expect(s.activeDutyEmployeeMessages.value.at(-1)).toMatchObject({ status: '待核对', body: expect.stringContaining('结果待核对') })
    expect(s.dutyEmployeeBusy.value).toBe(false)
  })
  it('updates the original pending bubble through read-only polling without another send', async () => {
    const { p, s } = setup()
    p.activeSystemEntry.value = duty; s.dutyEmployeeDraft.value = 'work'
    m.post.mockImplementation(async (_path, payload) => ({ success: false, execution_state: 'queued', idempotency_key: payload.idempotency_key, run_id: 'original-run' }))
    await s.onDutyEmployeeSend()
    const original = s.activeDutyEmployeeMessages.value.at(-1)!
    m.get.mockResolvedValue({ success: true, execution_state: 'completed', idempotency_key: original.request_key, run_id: original.run_id, data: { message: 'original result confirmed' } })
    // Fake time starts polling but cannot settle the native WebCrypto work.
    const nativeDigest = webcrypto.subtle.digest.bind(webcrypto.subtle)
    let releaseDigest!: () => void
    const digestReady = new Promise<void>(resolve => { releaseDigest = resolve })
    const pollDigest = vi.spyOn(webcrypto.subtle, 'digest').mockImplementationOnce(async (...args) => {
      await digestReady
      return nativeDigest(...args)
    })
    try {
      await vi.advanceTimersByTimeAsync(3000)
      expect(pollDigest).toHaveBeenCalledOnce()
      expect(m.get).not.toHaveBeenCalled()
      expect(s.activeDutyEmployeeMessages.value.at(-1)).toMatchObject({ id: original.id, status: '待核对', run_id: 'original-run' })
    } finally { releaseDigest() }
    await vi.waitFor(() => {
      expect(s.activeDutyEmployeeMessages.value).toHaveLength(2)
      expect(s.activeDutyEmployeeMessages.value.at(-1)).toMatchObject({ id: original.id, body: 'original result confirmed', status: '已回复', run_id: 'original-run' })
    })
    expect(m.post).toHaveBeenCalledTimes(1)
    expect(m.get).toHaveBeenCalledTimes(1)
    expect(m.get).toHaveBeenCalledWith(`/api/xcmax/local/employees/${encodeURIComponent(duty.id)}/runs?idempotency_key=${encodeURIComponent(original.request_key!)}`, {}, { signal: expect.any(AbortSignal), retry: false, quiet: true })
    expect(localStorage.length).toBe(0)
    s.stopDutyReceiptPolling()
  })
  it('recovers a persisted original key when reopening the employee conversation', async () => {
    const first = setup()
    first.p.activeSystemEntry.value = duty; first.s.dutyEmployeeDraft.value = 'work'
    m.post.mockImplementation(async (_path, payload) => ({ success: false, execution_state: 'queued', idempotency_key: payload.idempotency_key, run_id: 'original-run' }))
    await first.s.onDutyEmployeeSend()
    const original = first.s.activeDutyEmployeeMessages.value.at(-1)!
    first.s.stopDutyReceiptPolling()
    m.get.mockResolvedValue({ success: true, execution_state: 'completed', idempotency_key: original.request_key, run_id: original.run_id, data: { message: 'restored result' } })
    const reopened = setup()
    await reopened.s.activatePinnedEntry(duty)
    expect(reopened.s.activeDutyEmployeeMessages.value).toEqual([expect.objectContaining({ body: 'restored result', request_key: original.request_key, run_id: 'original-run' })])
    expect(m.post).toHaveBeenCalledTimes(1)
  })
  it('rejects uninstalled employees and renders busy and last-message states', async () => {
    const { p, s } = setup()
    p.activeSystemEntry.value = { ...duty, status: 'planned' }; s.dutyEmployeeDraft.value = 'work'
    await s.onDutyEmployeeSend()
    expect(m.toast).toHaveBeenCalledWith(expect.stringContaining('尚未安装'), 'warning')
    expect(m.post).not.toHaveBeenCalled()
    expect(s.systemEntryRuntimeStatus(p.activeSystemEntry.value)).toBe('未安装')
    p.activeSystemEntry.value = duty; s.dutyEmployeeBusy.value = true
    expect(s.systemEntryRuntimeStatus(duty)).toBe('执行中')
    expect(s.systemEntryRuntimeStatus({ ...duty, id: 'other' })).toBe('可对话')
    p.activeSystemEntry.value = entries.CODEX_SUPER_EMPLOYEE_ENTRY
    s.codexBusy.value = true; expect(s.systemEntryRuntimeStatus(entries.CODEX_SUPER_EMPLOYEE_ENTRY)).toBe('提交中')
    s.codexBusy.value = false; s.codexStreamActive.value = true
    expect(s.systemEntryRuntimeStatus(entries.CODEX_SUPER_EMPLOYEE_ENTRY)).toBe('回复中')
    s.codexStreamActive.value = false; expect(s.systemEntryRuntimeStatus(entries.CODEX_SUPER_EMPLOYEE_ENTRY)).toBe('可派工')
    for (const [status, label] of [['', '等待派工'], ['queued', '已入队'], ['dispatch_failed', '未成功'], ['dispatch_error', '未成功'], ['completed', '已完成']]) {
      s.codexDispatch.value = { status } as never; expect(s.systemEntryLastStatus(entries.CODEX_SUPER_EMPLOYEE_ENTRY)).toBe(label)
    }
    s.appendDutyEmployeeMessage(duty.id, { id: '1', role: 'user', body: 'question', created_at: '' })
    expect(s.systemEntryLastStatus(duty)).toBe('已发送')
    s.appendDutyEmployeeMessage(duty.id, { id: '2', role: 'assistant', body: 'answer', created_at: '' })
    expect(s.systemEntryLastStatus(duty)).toBe('已回复')
    p.activeSystemEntry.value = null; expect(s.activeDutyEmployeeMessages.value).toEqual([])
  })
  it('clears the previous roster immediately and reloads for the new account', async () => {
    const { p, s } = setup()
    m.get.mockResolvedValueOnce({ data: { items: [{ id: 'old', name: 'Old' }] } })
      .mockResolvedValueOnce({ data: { items: [{ id: 'new', name: 'New' }] } })
    await s.loadDutyEmployees()
    expect(p.dutyEmployees.value.map(row => row.id)).toEqual(['old'])
    p.activeSystemEntry.value = p.dutyEmployees.value[0]
    p.localUserId.value = 8
    expect(p.activeSystemEntry.value).toBeNull()
    expect(p.dutyEmployees.value).toEqual([])
    await vi.advanceTimersByTimeAsync(0)
    expect(p.dutyEmployees.value.map(row => row.id)).toEqual(['new'])
  })
  it('keeps chat-only staff in the directory without promising execution', async () => {
    const { p, s } = setup(false)
    m.directory.mockResolvedValue([
      { pack_id: 'helper', label: '顾问', prompt_only: true, runtime_ok: false },
      { pack_id: 'worker', label: '审核员', runtime_ok: true },
    ])
    await s.loadDutyEmployees()
    expect(p.dutyEmployees.value.map(row => row.subtitle)).toEqual(['AI 员工 · 仅对话', 'AI 员工 · 可执行'])
  })
  it('ignores a late enterprise directory after a newer refresh', async () => {
    const { p, s } = setup(false)
    let finish!: (rows: unknown[]) => void
    m.directory.mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
    const old = s.loadDutyEmployees()
    await s.loadDutyEmployees()
    finish([{ pack_id: 'old', label: 'Old' }])
    await old
    expect(p.dutyEmployees.value).toEqual([])
    expect(m.ssot).not.toHaveBeenCalled()
  })
  it('bounds both stalled roster reads and permits another refresh', async () => {
    const { p, s } = setup()
    m.ssot.mockReturnValueOnce(new Promise(() => {}))
    m.get.mockReturnValueOnce(new Promise(() => {}))
    const done = vi.fn()
    void s.loadDutyEmployees().then(done)
    await vi.advanceTimersByTimeAsync(20_001)
    expect(done).toHaveBeenCalledOnce()
    expect(m.get.mock.calls[0][2].signal.aborted).toBe(true)
    expect(m.toast).toHaveBeenCalledOnce()
    expect(p.imApiReachable.value).toBe(false)
    m.get.mockResolvedValue({ data: { items: [{ id: 'new', name: 'New' }] } })
    await s.loadDutyEmployees()
    expect(p.dutyEmployees.value.map(row => row.id)).toEqual(['new'])
  })
  it.each(['items', 'employees', 'missing', 'error', 'ssot', 'enterprise'] as const)('loads employee roster from %s', async (mode) => {
    const { p, s } = setup(mode !== 'enterprise')
    if (mode === 'ssot' || mode === 'enterprise') m.ssot.mockResolvedValue({ contacts: [{ employee_id: 'intake-dispatcher', display_name: 'Dispatch', installed: true }] })
    else m.ssot.mockRejectedValue(new Error('offline'))
    if (mode === 'enterprise') {
      m.directory.mockResolvedValue([
        { pack_id: 'csv-generate-employee', label: 'CSV 生成员', description: '', area: '', department: '', runtime_ok: true, handlers: [] },
        { pack_id: 'excel-qc-employee', label: 'Excel 质检员', description: '', area: '', department: '', runtime_ok: true, handlers: [] },
      ])
    }
    if (mode === 'error') m.get.mockRejectedValue(new Error('directory failed'))
    else if (mode !== 'missing') m.get.mockResolvedValue({ data: { [mode]: [{ id: 'worker', name: 'Worker' }, {}, { id: 'worker' }] } })
    await s.loadDutyEmployees()
    if (mode === 'enterprise') {
      expect(p.dutyEmployees.value.map((row) => row.id)).toEqual(['csv-generate-employee', 'excel-qc-employee'])
      expect(m.ssot).not.toHaveBeenCalled()
      expect(m.get).not.toHaveBeenCalled()
      expect(p.imApiReachable.value).toBe(true)
      return
    }
    if (mode === 'missing' || mode === 'error') {
      // 客户端不再内置员工兜底：接口缺失/失败时通讯录为空，只提示错误。
      expect(p.dutyEmployees.value).toEqual([])
      if (mode === 'error') expect(m.toast).toHaveBeenCalledWith(expect.any(String), 'warning')
      return
    }
    expect(p.dutyEmployees.value.length).toBeGreaterThan(0)
    if (mode === 'items' || mode === 'employees') expect(p.dutyEmployees.value.map((row) => row.id)).toEqual(['worker'])
    if (mode === 'ssot') expect(p.dutyEmployees.value[0].id).toBe('intake-dispatcher')
    expect(p.imApiReachable.value).toBe(true)
  })
  it('streams pending dispatches and replaces the placeholder when polling receives a result', async () => {
    const { p, s } = setup()
    p.activeSystemEntry.value = entries.CODEX_SUPER_EMPLOYEE_ENTRY
    const dispatch = { id: 'd1', role: 'system', kind: 'dispatcher', status: 'running', body: '任务运行中', dispatch_request_id: 'r1', created_at: '' }
    m.codexFetch.mockResolvedValueOnce([dispatch]).mockResolvedValue([{ id: 'answer', role: 'assistant', kind: 'task_result', body: 'complete answer', dispatch_request_id: 'r1' }])
    await s.loadCodexConversation()
    expect(s.codexVisibleMessages.value).toEqual([expect.objectContaining({ synthetic: true, streaming: true })])
    await vi.advanceTimersByTimeAsync(4500)
    expect(s.codexVisibleMessages.value).toEqual([expect.objectContaining({ id: 'answer', body: 'complete answer', streaming: false })])
    s.stopCodexPolling(); s.stopCodexTypewriter(true)
    expect(s.codexStreamBody.value).toBe('')
    m.codexFetch.mockResolvedValue([dispatch]); await s.loadCodexConversation({ syncStream: false })
    expect(s.codexVisibleMessages.value).toEqual([])
    p.isAdminCustomerServiceConsole.value = false; m.codexFetch.mockClear(); await s.loadCodexConversation()
    expect(m.codexFetch).not.toHaveBeenCalled()
  })
  it('restores keyboard focus after activation and tolerates browsers without focus options', async () => {
    const { p, s } = setup()
    p.activeSystemEntry.value = entries.CODEX_SUPER_EMPLOYEE_ENTRY
    const focus = vi.fn().mockImplementationOnce(() => { throw new Error('unsupported') })
    s.codexInputEl.value = { focus } as unknown as HTMLInputElement
    s.focusCodexInput(); await nextTick()
    expect(focus).toHaveBeenCalledWith({ preventScroll: true }); expect(focus).toHaveBeenCalledWith()
    await vi.advanceTimersByTimeAsync(600)
    expect(focus).toHaveBeenCalledTimes(5)
  })
})

describe('super employee history and polling recovery', () => {
  const running = { id: 'd', role: 'system', kind: 'dispatcher', status: 'running', body: '处理中', dispatch_request_id: 'job' }
  const done = { id: 'result', role: 'assistant', kind: 'task_result', body: '完成', dispatch_request_id: 'job' }
  const { CODEX_POLL_INTERVAL_MS: interval, CODEX_SUPER_EMPLOYEE_ENTRY: codex } = entries

  it.each(['first', 'poll'])('ignores late %s responses after switching tools', async phase => {
    const { s } = setup()
    let resolve!: (rows: unknown[]) => void
    if (phase === 'poll') m.codexFetch.mockResolvedValueOnce([running])
    m.codexFetch.mockImplementationOnce(() => new Promise(r => { resolve = r }))
    const opening = s.activatePinnedEntry(codex)
    await vi.advanceTimersByTimeAsync(interval)
    m.claudeFetch.mockResolvedValue([{ ...done, id: 'elsewhere' }])
    await s.activatePinnedEntry(entries.CLAUDE_SUPER_EMPLOYEE_ENTRY)
    resolve([running])
    await opening
    await vi.advanceTimersByTimeAsync(interval * 2)
    expect(s.codexMessages.value.map(row => row.id)).toEqual(['elsewhere'])
    expect(m.claudeFetch).toHaveBeenCalledOnce()
  })

  it.each(['silent', 'empty'])('keeps polling the original job after a %s read', async mode => {
    const { s } = setup()
    m.codexFetch.mockResolvedValueOnce([running])
      .mockImplementationOnce(() => mode === 'silent' ? new Promise(() => {}) : Promise.resolve([]))
      .mockResolvedValue([done])
    await s.activatePinnedEntry(codex)
    await vi.advanceTimersByTimeAsync(30_000 + interval * 2)
    expect(s.codexMessages.value).toEqual([done])
    expect(m.codexFetch).toHaveBeenCalledTimes(3)
    expect(m.codexSend).not.toHaveBeenCalled()
  })

  it('can resume another job after a previous poll completes', async () => {
    const { s } = setup()
    for (const dispatch_request_id of ['first', 'second']) {
      m.codexFetch.mockResolvedValueOnce([{ ...running, dispatch_request_id }])
        .mockResolvedValueOnce([{ ...done, dispatch_request_id }])
      await s.activatePinnedEntry(codex)
      await vi.advanceTimersByTimeAsync(interval)
      expect(s.codexStreamActive.value).toBe(false)
      expect(s.codexMessages.value[0].id).toBe('result')
    }
  })

  it.each(['silent', 'error'])('shows an unconfirmed result for %s reads at the polling limit', async mode => {
    const { s } = setup()
    m.codexFetch.mockResolvedValueOnce([running])
    if (mode === 'silent') m.codexFetch.mockImplementation(() => new Promise(() => {}))
    else m.codexFetch.mockRejectedValue(new Error('offline'))
    await s.activatePinnedEntry(codex)
    await vi.advanceTimersByTimeAsync(interval * entries.CODEX_POLL_MAX_ROUNDS + 30_000)
    expect(s.codexStreamActive.value).toBe(false)
    expect(s.codexStreamBody.value).toContain('待核对')
    expect(s.codexVisibleMessages.value.at(-1)?.status).toBe('unconfirmed')
    expect(s.codexStreamRequestId.value).toBe('job')
    expect(m.codexSend).not.toHaveBeenCalled()
  })
})

describe('super employee dispatch ownership', () => {
  it('keeps an immediate tool switch from redirecting the submission or replacing new history', async () => {
    const { s } = setup()
    await s.activatePinnedEntry(entries.CODEX_SUPER_EMPLOYEE_ENTRY)
    s.codexDraft.value = 'first job'
    let finish!: (value: unknown) => void
    m.codexSend.mockImplementation(() => new Promise(resolve => { finish = resolve }))
    m.claudeFetch.mockResolvedValue([{ id: 'other', role: 'user', body: 'other' }])
    const pending = s.onCodexSend()
    await s.activatePinnedEntry(entries.CLAUDE_SUPER_EMPLOYEE_ENTRY)
    expect(m.claudeSend).not.toHaveBeenCalled()
    expect(m.codexSend).toHaveBeenCalledOnce()
    finish({ messages: [{ id: 'original' }] })
    await pending
    expect(s.codexMessages.value.map(row => row.id)).toEqual(['other'])
    expect(s.codexBusy.value).toBe(false)
  })

  it('bounds an initial history read with no response', async () => {
    const { s } = setup()
    m.codexFetch.mockImplementationOnce(() => new Promise(() => {}))
    const opening = s.activatePinnedEntry(entries.CODEX_SUPER_EMPLOYEE_ENTRY)
    await vi.advanceTimersByTimeAsync(30_000)
    expect(m.toast).toHaveBeenCalledWith(expect.stringContaining('超时'), 'error')
    await opening
  })
})

it('recovers a missing dispatch acknowledgement by reading only the original request', async () => {
  const { s } = setup()
  await s.activatePinnedEntry(entries.CODEX_SUPER_EMPLOYEE_ENTRY)
  let finish!: (rows: unknown) => void
  m.codexSend.mockImplementation(() => new Promise(resolve => { finish = resolve }))
  s.codexDraft.value = 'check progress'
  const pending = s.onCodexSend()
  const original = s.codexStreamRequestId.value
  await vi.advanceTimersByTimeAsync(30_000)
  expect(s.codexBusy.value).toBe(false)
  await pending
  expect(m.codexSend.mock.calls[0][1].request_id).toBe(original)
  expect(s.codexStreamBody.value).toContain('待核对')
  expect(s.codexVisibleMessages.value.at(-1)?.status).toBe('unconfirmed')
  const result = { id: 'verified', kind: 'task_result', role: 'assistant', body: 'ok', dispatch_request_id: original }
  m.codexFetch.mockResolvedValueOnce([{ ...result, dispatch_request_id: 'different' }]).mockResolvedValue([result])
  await vi.advanceTimersByTimeAsync(entries.CODEX_POLL_INTERVAL_MS)
  expect(s.codexStreamBody.value).toContain('待核对')
  await vi.advanceTimersByTimeAsync(entries.CODEX_POLL_INTERVAL_MS)
  expect(s.codexMessages.value).toEqual([result])
  finish({ messages: [] })
  await nextTick()
  expect(s.codexMessages.value).toEqual([result])
  expect(m.codexSend).toHaveBeenCalledOnce()
})

describe('duty employee dispatch ownership', () => {
  const other = entries.normalizeDutyEmployee({ id: 'second', name: 'Second' })!
  function holdSubmission() {
    let release!: () => void
    m.post.mockImplementationOnce((_url, body) => new Promise(resolve => {
      release = () => resolve({ success: true, execution_state: 'completed',
        idempotency_key: body.idempotency_key, run_id: body.task, data: { message: body.task + ' result' } })
    }))
    return () => release()
  }

  it('keeps the pending send and draft on the original employee across navigation', async () => {
    const { p, s } = setup()
    p.activeSystemEntry.value = duty
    s.dutyEmployeeDraft.value = 'first'
    const releaseFirst = holdSubmission()
    const first = s.onDutyEmployeeSend()
    await vi.waitFor(() => expect(m.post).toHaveBeenCalledTimes(1))
    p.activeSystemEntry.value = other
    expect(s.dutyEmployeeBusy.value).toBe(false)
    expect(s.systemEntryRuntimeStatus(duty)).toBe('执行中')
    s.dutyEmployeeDraft.value = 'second'
    p.activeSystemEntry.value = duty
    expect(s.dutyEmployeeDraft.value).toBe('')
    expect(s.dutyEmployeeBusy.value).toBe(true)
    p.activeSystemEntry.value = other
    expect(s.dutyEmployeeDraft.value).toBe('second')
    const releaseSecond = holdSubmission()
    const second = s.onDutyEmployeeSend()
    await vi.waitFor(() => expect(m.post).toHaveBeenCalledTimes(2))
    releaseFirst()
    await first
    expect(s.dutyEmployeeBusy.value).toBe(true)
    expect(s.activeDutyEmployeeMessages.value.map(x => x.body)).toEqual(['second'])
    releaseSecond()
    await second
    expect(s.activeDutyEmployeeMessages.value.at(-1)?.body).toBe('second result')
    p.activeSystemEntry.value = duty
    expect(s.activeDutyEmployeeMessages.value.at(-1)?.body).toBe('first result')
    expect(s.dutyEmployeeBusy.value).toBe(false)
  })

  it('retires the old account messages and ignores late replies without unlocking the new owner', async () => {
    const { p, s } = setup()
    p.activeSystemEntry.value = duty
    s.dutyEmployeeDraft.value = 'old'
    const releaseOld = holdSubmission()
    const old = s.onDutyEmployeeSend()
    await vi.waitFor(() => expect(m.post).toHaveBeenCalledTimes(1))
    p.localUserId.value = 23
    expect(s.activeDutyEmployeeMessages.value).toEqual([])
    expect(s.dutyEmployeeBusy.value).toBe(false)
    s.dutyEmployeeDraft.value = 'new'
    const releaseNew = holdSubmission()
    const fresh = s.onDutyEmployeeSend()
    await vi.waitFor(() => expect(m.post).toHaveBeenCalledTimes(2))
    releaseOld()
    await old
    expect(s.dutyEmployeeBusy.value).toBe(true)
    releaseNew()
    await fresh
    expect(s.activeDutyEmployeeMessages.value.map(x => x.body)).toEqual(['new', 'new result'])
  })

  it('does not dispatch after leaving the employee during request preparation', async () => {
    const { p, s } = setup()
    p.activeSystemEntry.value = duty
    s.dutyEmployeeDraft.value = 'not sent'
    const pending = s.onDutyEmployeeSend()
    p.activeSystemEntry.value = other
    await pending
    expect(m.post).not.toHaveBeenCalled()
    expect(localStorage.length).toBe(0)
    p.activeSystemEntry.value = duty
    expect(s.activeDutyEmployeeMessages.value.at(-1)).toMatchObject({ status: '失败', body: expect.stringContaining('未提交') })
  })
})

it('shows ready duty receipts during a slow read and leaves pending keys recoverable on navigation', async () => {
  const { p, s } = setup()
  p.activeSystemEntry.value = duty
  m.post.mockImplementation(async (_path, body) => ({
    success: false, execution_state: 'queued', idempotency_key: body.idempotency_key, run_id: body.task,
  }))
  for (const text of ['slow', 'ready']) {
    s.dutyEmployeeDraft.value = text
    await s.onDutyEmployeeSend()
  }
  const rows = s.activeDutyEmployeeMessages.value
  const slow = rows.find(x => x.run_id === 'slow')!
  const ready = rows.find(x => x.run_id === 'ready')!
  const done = (row: typeof slow) => ({ success: true, execution_state: 'completed',
    idempotency_key: row.request_key, run_id: row.run_id, data: { message: row.run_id + ' result' } })
  let finish!: () => void
  m.get.mockImplementation(async (path: string) => path.endsWith(slow.request_key!)
    ? new Promise(resolve => { finish = () => resolve(done(slow)) }) : done(ready))
  const pending = s.refreshDutyEmployeeReceipts()
  await vi.waitFor(() => expect(s.activeDutyEmployeeMessages.value.find(x => x.request_key === ready.request_key)?.status).toBe('已回复'))
  expect(localStorage.length).toBe(1)
  p.activeSystemEntry.value = null
  expect(m.get.mock.calls.find(([path]) => path.endsWith(slow.request_key!))![2].signal.aborted).toBe(true)
  finish()
  expect(await pending).toBe(false)
  expect(localStorage.length).toBe(1)
  m.get.mockResolvedValue(done(slow))
  await s.activatePinnedEntry(duty)
  expect(s.activeDutyEmployeeMessages.value.filter(x => x.status === '已回复')).toHaveLength(2)
  expect(localStorage.length).toBe(0)
  expect(m.post).toHaveBeenCalledTimes(2)
})

describe('original super employee receipt', () => {
  it('keeps another tool idle and follows the parent status despite a device reply', async () => {
    const { s } = setup()
    await s.activatePinnedEntry(entries.CODEX_SUPER_EMPLOYEE_ENTRY)
    m.codexSend.mockImplementationOnce(async (_text, { request_id }) => ({
      dispatch: { request_id, status: 'queued' }, messages: [],
    }))
    s.codexDraft.value = 'work'
    await s.onCodexSend()
    expect(s.systemEntryRuntimeStatus(entries.CLAUDE_SUPER_EMPLOYEE_ENTRY)).toBe('可派工')
    expect(s.systemEntryLastStatus(entries.CURSOR_SUPER_EMPLOYEE_ENTRY)).toBe('等待派工')
    const dispatch_request_id = m.codexSend.mock.calls[0][1].request_id
    const parent = { dispatch_request_id, id: 'p', role: 'system', kind: 'dispatcher', body: '', status: 'accepted' }
    const device = { dispatch_request_id, id: 'd', role: 'assistant', kind: 'task_result', subtask_id: 'one', body: 'partial' }
    m.codexFetch.mockResolvedValueOnce([{ ...parent, task_status: 'running' }, device])
    await vi.advanceTimersByTimeAsync(entries.CODEX_POLL_INTERVAL_MS)
    expect(s.codexLastStatus.value).toBe('执行中')
    m.codexFetch.mockResolvedValueOnce([{ ...parent, task_status: 'cancelled' }, device])
    await vi.advanceTimersByTimeAsync(entries.CODEX_POLL_INTERVAL_MS)
    expect(s.codexLastStatus.value).toBe('已取消')
    expect(m.codexSend).toHaveBeenCalledOnce()
  })
  it.each(['queued', 'waiting_approval', 'empty', 'conflict', 'disconnect'])('keeps the original conversation for %s', async mode => {
    const { s } = setup()
    const earlier = { id: 'before', role: 'user', body: 'earlier' }
    m.codexFetch.mockResolvedValueOnce([earlier])
    await s.activatePinnedEntry(entries.CODEX_SUPER_EMPLOYEE_ENTRY)
    s.codexDraft.value = 'work'
    m.codexSend.mockImplementationOnce(async (_text, { request_id }) => {
      if (mode === 'disconnect') throw new TypeError('Failed to fetch')
      if (mode === 'empty') return { messages: [] }
      if (mode === 'conflict') return { dispatch: { request_id: 'other', status: 'accepted' }, messages: [
        { dispatch_request_id: 'other', id: 'wrong', role: 'assistant', body: 'wrong result' },
      ] }
      return { dispatch: { request_id, status: mode, agent_task_id: 'task-original' }, messages: [] }
    })
    await s.onCodexSend()
    const key = m.codexSend.mock.calls[0][1].request_id
    expect(s.codexMessages.value.map(row => row.body)).toEqual(['earlier', 'work'])
    expect(s.codexStreamRequestId.value).toBe(key)
    expect(s.codexBusy.value).toBe(false)
    if (mode === 'waiting_approval') {
      expect(s.codexStreamBody.value).toContain('等待审批')
      expect(s.codexStreamBody.value).toContain('task-original')
      expect(s.codexStreamActive.value).toBe(false)
      expect(s.codexVisibleMessages.value.at(-1)?.status).toBe('waiting_approval')
      await vi.advanceTimersByTimeAsync(10_000)
      expect(m.codexFetch).toHaveBeenCalledOnce()
    } else {
      if (mode === 'queued') expect(s.codexStreamBody.value).toContain('排队')
      else expect(s.codexVisibleMessages.value.at(-1)?.status).toBe('unconfirmed')
      const done = { dispatch_request_id: key, id: 'original', role: 'assistant', kind: 'task_result', body: 'complete' }
      m.codexFetch.mockResolvedValueOnce([done])
      await vi.advanceTimersByTimeAsync(entries.CODEX_POLL_INTERVAL_MS)
      expect(s.codexMessages.value).toEqual([done])
      expect(s.codexLastStatus.value).toBe('已回复')
    }
    expect(m.codexSend).toHaveBeenCalledOnce()
  })
})

it('keeps drafts on the selected tool and releases retired account waits without ending a new send', async () => {
  const { p, s } = setup()
  p.activeSystemEntry.value = entries.CODEX_SUPER_EMPLOYEE_ENTRY
  s.codexDraft.value = 'old'
  p.activeSystemEntry.value = entries.CLAUDE_SUPER_EMPLOYEE_ENTRY
  expect(s.codexDraft.value).toBe('')
  s.codexDraft.value = 'private draft'
  p.activeSystemEntry.value = entries.CODEX_SUPER_EMPLOYEE_ENTRY
  expect(s.codexDraft.value).toBe('old')
  const releases: (() => void)[] = []
  m.codexSend.mockImplementation((_text, { request_id }) => new Promise(resolve => {
    releases.push(() => resolve({ messages: [{ id: request_id, role: 'assistant', body: 'result', dispatch_request_id: request_id }] }))
  }))
  const old = s.onCodexSend()
  p.localUserId.value = 42
  expect(s.codexBusy.value).toBe(false)
  p.activeSystemEntry.value = entries.CLAUDE_SUPER_EMPLOYEE_ENTRY
  expect(s.codexDraft.value).toBe('')
  p.activeSystemEntry.value = entries.CODEX_SUPER_EMPLOYEE_ENTRY
  s.codexDraft.value = 'new'
  const fresh = s.onCodexSend()
  releases[0]()
  await old
  expect(s.codexBusy.value).toBe(true)
  expect(s.codexMessages.value.map(row => row.body)).toEqual(['new'])
  releases[1]()
  await fresh
  expect(s.codexBusy.value).toBe(false)
  expect(s.codexMessages.value.map(row => row.body)).toEqual(['result'])
})

it.each([408, 500, 502, 503, 504])('reads back the same request after HTTP %i without sending again', async status => {
  const { s } = setup()
  await s.activatePinnedEntry(entries.CODEX_SUPER_EMPLOYEE_ENTRY)
  m.codexSend.mockRejectedValueOnce(Object.assign(new Error('invalid upstream receipt'), { status }))
  s.codexDraft.value = '核对工作'
  await s.onCodexSend()
  const key = m.codexSend.mock.calls[0][1].request_id
  expect(s.codexVisibleMessages.value.at(-1)?.status).toBe('unconfirmed')
  expect(s.codexStreamRequestId.value).toBe(key)
  expect(s.codexBusy.value).toBe(false)
  const result = { dispatch_request_id: key, id: 'original', role: 'assistant', kind: 'task_result', body: 'complete' }
  m.codexFetch.mockResolvedValueOnce([result])
  await vi.advanceTimersByTimeAsync(entries.CODEX_POLL_INTERVAL_MS)
  expect(s.codexMessages.value).toEqual([result])
  expect(m.codexSend).toHaveBeenCalledOnce()
})

it.each([401, 403, 422])('does not poll an explicitly refused HTTP %i dispatch', async status => {
  const { s } = setup()
  await s.activatePinnedEntry(entries.CODEX_SUPER_EMPLOYEE_ENTRY)
  m.codexSend.mockRejectedValueOnce(Object.assign(new Error('refused'), { status }))
  s.codexDraft.value = '核对工作'
  await s.onCodexSend()
  await vi.advanceTimersByTimeAsync(10_000)
  expect(m.codexFetch).toHaveBeenCalledOnce()
  expect(m.codexSend).toHaveBeenCalledOnce()
  expect(m.toast).toHaveBeenCalledWith('refused', 'error')
})

describe('resuming the original dispatch after reopening a tool', () => {
  const codex = entries.CODEX_SUPER_EMPLOYEE_ENTRY
  const interval = entries.CODEX_POLL_INTERVAL_MS
  const other = { id: 'other', role: 'system', kind: 'dispatcher', status: 'running', dispatch_request_id: 'other', body: 'other task' }
  const result = (key: string) => ({ id: 'done', role: 'assistant', kind: 'task_result', body: 'confirmed', dispatch_request_id: key })

  it.each(['limit', 'switch', 'inflight'])('keeps the original ID across %s and a partial page', async mode => {
    const { s } = setup()
    await s.activatePinnedEntry(codex)
    s.codexDraft.value = 'check once'
    if (mode === 'inflight') m.codexSend.mockReturnValueOnce(new Promise(() => {}))
    else m.codexSend.mockRejectedValueOnce(new TypeError('offline'))
    const sending = s.onCodexSend()
    const id = m.codexSend.mock.calls[0][1].request_id
    if (mode === 'limit') {
      await vi.advanceTimersByTimeAsync(interval * entries.CODEX_POLL_MAX_ROUNDS + 30_000)
      expect(s.codexStreamBody.value).toContain('进度读取已暂停')
    }
    await s.activatePinnedEntry(entries.CLAUDE_SUPER_EMPLOYEE_ENTRY)
    await vi.advanceTimersByTimeAsync(30_000)
    await sending
    expect(s.codexStreamRequestId.value).toBe('')
    m.codexFetch.mockResolvedValueOnce([other]).mockResolvedValueOnce([result(id)])
    await s.activatePinnedEntry(codex)
    expect(s.codexStreamRequestId.value).toBe(id)
    expect(s.codexLastStatus.value).toBe('待核对')
    await vi.advanceTimersByTimeAsync(interval)
    expect(s.codexMessages.value).toEqual([result(id)])
    expect(s.codexLastStatus.value).toBe('已回复')
    m.codexFetch.mockResolvedValueOnce([other])
    await s.activatePinnedEntry(codex)
    expect(s.codexStreamRequestId.value).toBe('other')
    expect(m.codexSend).toHaveBeenCalledOnce()
    expect(m.claudeSend).not.toHaveBeenCalled()
  })

  it('forgets the pending ID on an account switch', async () => {
    const { p, s } = setup()
    await s.activatePinnedEntry(codex)
    s.codexDraft.value = 'old account'
    m.codexSend.mockRejectedValueOnce(new TypeError('offline'))
    await s.onCodexSend()
    p.localUserId.value = 42
    await s.activatePinnedEntry(codex)
    expect(s.codexStreamRequestId.value).toBe('')
    m.codexFetch.mockClear()
    await vi.advanceTimersByTimeAsync(interval * 2)
    expect(m.codexFetch).not.toHaveBeenCalled()
  })
})

it.each([undefined, ' ', 42, 'running'])('does not settle on a single device with parent state %j after reopening', async task_status => {
  const { s } = setup()
  await s.activatePinnedEntry(entries.CODEX_SUPER_EMPLOYEE_ENTRY)
  m.codexSend.mockRejectedValueOnce(new TypeError('offline'))
  s.codexDraft.value = 'multi-device work'
  await s.onCodexSend()
  const key = m.codexSend.mock.calls[0][1].request_id
  const partial = { id: 'one', role: 'assistant', kind: 'task_result', subtask_id: 'one',
    dispatch_request_id: key, status: 'completed', task_status, body: 'first device only' }
  m.codexFetch.mockResolvedValueOnce([partial]).mockResolvedValueOnce([{ ...partial, id: 'two', task_status: 'completed' }])
  await s.activatePinnedEntry(entries.CODEX_SUPER_EMPLOYEE_ENTRY)
  expect(s.codexLastStatus.value).not.toBe('已完成')
  expect(s.codexStreamMessageId.value).not.toBe('one')
  await vi.advanceTimersByTimeAsync(entries.CODEX_POLL_INTERVAL_MS)
  expect(s.codexLastStatus.value).toBe('已完成')
  expect(s.codexStreamMessageId.value).toBe('two')
  expect(m.codexSend).toHaveBeenCalledOnce()
})

it.each([401, 403])('pauses on HTTP %i reading progress and resumes by ID on reopen', async status => {
  const { s } = setup()
  await s.activatePinnedEntry(entries.CODEX_SUPER_EMPLOYEE_ENTRY)
  s.codexDraft.value = 'check once'
  m.codexSend.mockRejectedValueOnce(new TypeError('offline'))
  await s.onCodexSend()
  const id = m.codexSend.mock.calls[0][1].request_id
  m.codexFetch.mockRejectedValueOnce(Object.assign(new Error('denied'), { status }))
  await vi.advanceTimersByTimeAsync(entries.CODEX_POLL_INTERVAL_MS * 4)
  expect(m.codexFetch).toHaveBeenCalledTimes(2)
  expect(s.codexStreamBody.value).toContain('读取已暂停')
  expect(s.codexLastStatus.value).toBe('待核对')
  m.codexFetch.mockResolvedValueOnce([]).mockResolvedValueOnce([
    { id: 'done', role: 'assistant', kind: 'task_result', body: 'confirmed', dispatch_request_id: id },
  ])
  await s.activatePinnedEntry(entries.CODEX_SUPER_EMPLOYEE_ENTRY)
  expect(s.codexStreamRequestId.value).toBe(id)
  await vi.advanceTimersByTimeAsync(entries.CODEX_POLL_INTERVAL_MS)
  expect(s.codexLastStatus.value).toBe('已回复')
  expect(m.codexSend).toHaveBeenCalledOnce()
})

it.each([true, false])('retires a refused send after leaving the tool, already reopened %s', async reopened => {
  const { s } = setup()
  await s.activatePinnedEntry(entries.CODEX_SUPER_EMPLOYEE_ENTRY)
  s.codexDraft.value = 'check once'
  let refuse!: () => void
  m.codexSend.mockReturnValueOnce(new Promise((_, reject) => {
    refuse = () => reject(Object.assign(new Error('denied'), { status: 403 }))
  }))
  const sending = s.onCodexSend()
  await s.activatePinnedEntry(entries.CLAUDE_SUPER_EMPLOYEE_ENTRY)
  if (reopened) await s.activatePinnedEntry(entries.CODEX_SUPER_EMPLOYEE_ENTRY)
  refuse()
  await sending
  if (!reopened) {
    expect(m.toast).not.toHaveBeenCalledWith('denied', 'error')
    await s.activatePinnedEntry(entries.CODEX_SUPER_EMPLOYEE_ENTRY)
  }
  m.codexFetch.mockClear()
  await vi.advanceTimersByTimeAsync(entries.CODEX_POLL_INTERVAL_MS * 2)
  expect(m.codexFetch).not.toHaveBeenCalled()
  expect(s.codexStreamRequestId.value).toBe('')
  expect(m.codexSend).toHaveBeenCalledOnce()
})
