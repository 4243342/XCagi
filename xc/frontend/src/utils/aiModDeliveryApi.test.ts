import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const { apiFetch } = vi.hoisted(() => ({ apiFetch: vi.fn() }))
vi.mock('@/utils/apiBase', () => ({ apiFetch }))

import { aiModBriefFromChat, generateAndInstallAiMod } from './aiModDeliveryApi'
import { setRuntimeTenantStorageScopeInput } from './tenantStorageScopeRuntime'

const jsonResponse = (body: unknown, status = 200): Response => Response.json(body, { status })

describe('aiModDeliveryApi', () => {
  beforeEach(() => {
    apiFetch.mockReset()
    setRuntimeTenantStorageScopeInput({ tenantId: 1, localUserId: 1 })
  })

  it.each(['start', 'progress'])('retains generation without installing under a new account after %s', async stage => {
    const switchOwner = () => setRuntimeTenantStorageScopeInput({ tenantId: 1, localUserId: 2 })
    apiFetch.mockImplementation(async (path: string) => {
      if (stage === 'start' || path.endsWith('/sess-1')) switchOwner()
      return jsonResponse({ success: true, data: { session_id: 'sess-1', status: 'done', artifact: { mod_id: 'private-mod' } } })
    })
    await expect(generateAndInstallAiMod('生成一个库存 MOD')).rejects.toThrow('账号或 MOD 已切换')
    expect(apiFetch).toHaveBeenCalledTimes(stage === 'start' ? 1 : 2)
    expect(apiFetch.mock.calls.some(([path]) => path.endsWith('/install'))).toBe(false)
  })

  it('only intercepts explicit requests to create a self-use module or workflow', () => {
    expect(aiModBriefFromChat('帮我做一个请假审批流')).toBe('帮我做一个请假审批流')
    expect(aiModBriefFromChat('生成一个库存 MOD')).toBe('生成一个库存 MOD')
    expect(aiModBriefFromChat('请假审批流是什么')).toBe('')
    expect(aiModBriefFromChat('请创建一份验收文本文件。审批后实际生成文件并返回真实文件路径。不要修改应用安装目录。')).toBe('')
    expect(aiModBriefFromChat('不要创建应用，请导出工具执行记录')).toBe('')
    expect(aiModBriefFromChat('审批流帮我创建')).toBe('审批流帮我创建')
  })

  it('runs generate, validate and install as one user flow', async () => {
    apiFetch
      .mockResolvedValueOnce(jsonResponse({ success: true, data: { session_id: 'sess-1', status: 'running' } }))
      .mockResolvedValueOnce(
        jsonResponse({ success: true, data: { status: 'running', steps: [{ status: 'running', message: '生成画布' }] } }),
      )
      .mockResolvedValueOnce(
        jsonResponse({ success: true, data: { status: 'done', artifact: { mod_id: 'leave-approval' }, steps: [] } }),
      )
      .mockResolvedValueOnce(jsonResponse({ success: true, message: '安装并激活成功', data: { id: 'leave-approval' } }))
    const progress: string[] = []

    const result = await generateAndInstallAiMod('帮我做一个请假审批流', {
      intervalMs: 10,
      maxRounds: 3,
      onProgress: (row) => progress.push(row.status),
    })

    expect(result.modId).toBe('leave-approval')
    expect(result.installMessage).toBe('安装并激活成功')
    expect(progress).toEqual(['running', 'done'])
    expect(apiFetch).toHaveBeenLastCalledWith('/api/mod-store/ai-delivery/sessions/sess-1/install', { method: 'POST', signal: expect.any(AbortSignal) })
  })

  it('fails closed when workbench validation fails', async () => {
    apiFetch
      .mockResolvedValueOnce(jsonResponse({ success: true, data: { session_id: 'sess-2' } }))
      .mockResolvedValueOnce(jsonResponse({ success: true, data: { status: 'failed', error: '质量校验失败' } }))

    await expect(generateAndInstallAiMod('生成一个销售 MOD', { intervalMs: 10, maxRounds: 1 })).rejects.toThrow('质量校验失败')
    expect(apiFetch).toHaveBeenCalledTimes(2)
  })
})

describe('MOD delivery receipts', () => {
  const started = { success: true, data: { session_id: 'original' } }
  const done = { success: true, data: { session_id: 'original', status: 'done', artifact: { mod_id: 'inventory' } } }
  const installed = { success: true, data: { id: 'inventory' } }

  beforeEach(() => {
    apiFetch.mockReset()
    vi.useFakeTimers()
  })
  afterEach(() => { vi.useRealTimers() })

  it.each([0, 1, 2])('bounds operation %i including a stalled body and never continues a late reply', async index => {
    const responses = [started, done, installed]
    let release!: () => void
    const stalled = new Promise<void>(resolve => { release = resolve })
    responses.forEach((reply, i) => {
      apiFetch.mockResolvedValueOnce(i === index ? { ok: true, json: () => stalled.then(() => reply) } : jsonResponse(reply))
    })
    const finished = vi.fn()
    const onProgress = vi.fn()
    const pending = generateAndInstallAiMod('生成库存 MOD', { onProgress }).then(finished, finished)
    await vi.advanceTimersByTimeAsync(120_000)
    expect(finished).toHaveBeenCalledTimes(1)
    expect(finished.mock.calls[0][0].message).toContain('未确认')
    if (index) expect(finished.mock.calls[0][0].message).toContain('original')
    expect(apiFetch.mock.calls[index][1].signal.aborted).toBe(true)
    release()
    await pending
    await vi.advanceTimersByTimeAsync(1)
    expect(apiFetch).toHaveBeenCalledTimes(index + 1)
    expect(onProgress).toHaveBeenCalledTimes(index === 2 ? 1 : 0)
    expect(vi.getTimerCount()).toBe(0)
  })

  it('counts slow progress reads against the total observation budget', async () => {
    apiFetch.mockResolvedValueOnce(jsonResponse(started))
    apiFetch.mockImplementation(() => new Promise(resolve => setTimeout(() => resolve(
      jsonResponse({ success: true, data: { status: 'running' } }),
    ), 58_000)))
    const result = expect(generateAndInstallAiMod('生成库存 MOD')).rejects.toThrow(/未确认.*original/)
    await vi.advanceTimersByTimeAsync(600_000)
    await result
    expect(apiFetch).toHaveBeenCalledTimes(11)
    expect(vi.getTimerCount()).toBe(0)
  })

  it('does not treat a missing creation acknowledgement as permission to continue', async () => {
    apiFetch.mockResolvedValueOnce(jsonResponse({ data: started.data }))
    await expect(generateAndInstallAiMod('生成库存 MOD')).rejects.toThrow('未确认')
    expect(apiFetch).toHaveBeenCalledTimes(1)
  })

  it.each([{}, { success: true, data: { id: 'different' } }, { success: 'true' }])('does not confirm installation from %j', async receipt => {
    for (const row of [started, done, receipt]) apiFetch.mockResolvedValueOnce(jsonResponse(row))
    await expect(generateAndInstallAiMod('生成库存 MOD')).rejects.toThrow(/未确认.*original/)
    expect(apiFetch).toHaveBeenCalledTimes(3)
  })

  it.each([{ ...done.data, session_id: 'another' }, {}, { status: 'done', artifact: { mod_id: {} } }])('stops at an invalid progress receipt %j', async data => {
    apiFetch.mockResolvedValueOnce(jsonResponse(started)).mockResolvedValueOnce(jsonResponse({ success: true, data }))
    apiFetch.mockResolvedValueOnce(jsonResponse(installed))
    await expect(generateAndInstallAiMod('生成库存 MOD', { maxRounds: 1 })).rejects.toThrow(/未确认.*original/)
    expect(apiFetch).toHaveBeenCalledTimes(2)
  })
})
