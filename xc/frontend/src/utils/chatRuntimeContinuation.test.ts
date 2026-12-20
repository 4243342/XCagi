import { describe, expect, it } from 'vitest'
import { clearSettledRuntimeContinuation, isLocalAssistantPlaceholder, isRuntimeQueued, isRuntimeWaiting, isSettledAssistantReply, pendingRuntimeRunId, restoreRuntimeContinuation, runtimeContinuationFromPayload, withoutSettledQueueReplies } from './chatRuntimeContinuation'
import type { ChatPlannerPayload } from '@/types/chat'
import type { UiChatMessage } from '@/types/chat-ui'

describe('queued runtime continuation', () => {
  it.each(['queued', 'running'])('keeps a %s run accessible for explicitly targeted feedback', status => {
    const continuation = restoreRuntimeContinuation({ runId: 'run-1', status, sessionId: 's1' })
    expect(continuation).toEqual({ runId: 'run-1', status, sessionId: 's1' })
    expect(pendingRuntimeRunId([{ role: 'ai', runtimeContinuation: continuation }] as UiChatMessage[], 's1')).toBeUndefined()
  })

  it('never treats a queued run as a user-input wait to resubmit', () => {
    const messages = [{
      role: 'ai',
      content: '任务已受理，正在等待后台执行。',
      time: '',
      runtimeContinuation: { runId: 'run-1', status: 'queued', sessionId: 's1' },
    }] as UiChatMessage[]
    expect(pendingRuntimeRunId(messages, 's1')).toBeUndefined()
  })

  it('recognizes the queued execution state from the payload envelope', () => {
    const payload = {
      runtime: 'xiaox',
      execution_state: 'queued',
      data: { execution_state: 'queued' },
    } as unknown as ChatPlannerPayload
    expect(isRuntimeQueued(payload)).toBe(true)
  })
})

describe.each(['codex', 'xiaox'])('runtime label %s', (runtime) => {
  it.each(['root', 'envelope'])('preserves the waiting parent from the %s label', (placement) => {
    const payload: ChatPlannerPayload = {
      ...(placement === 'root' ? { runtime } : {}),
      data: { ...(placement === 'envelope' ? { runtime } : {}), execution_state: 'waiting_user' },
      runtime_context_update: { agent_runtime_run_id: 'run_codex_original', conversation_id: 's1' },
    }
    const continuation = runtimeContinuationFromPayload(payload)
    expect(continuation).toEqual({ runId: 'run_codex_original', status: 'waiting_user', sessionId: 's1' })
    expect(isRuntimeWaiting(payload)).toBe(true)
    const messages = [{ role: 'ai', content: 'waiting', time: '', runtimeContinuation: continuation }] as UiChatMessage[]
    expect(pendingRuntimeRunId(messages, 's1')).toBe('run_codex_original')
    expect(pendingRuntimeRunId(messages, 's2')).toBeUndefined()
  })

  it('follows queued work without admitting a continuation', () => {
    const payload: ChatPlannerPayload = {
      data: { runtime, execution_state: 'queued' },
      runtime_context_update: { agent_runtime_run_id: 'run_codex_original', conversation_id: 's1' },
    }
    expect(isRuntimeQueued(payload)).toBe(true)
    expect(isRuntimeWaiting(payload)).toBe(false)
    const continuation = runtimeContinuationFromPayload(payload)
    expect(continuation?.runId).toBe('run_codex_original')
    expect(pendingRuntimeRunId([{ role: 'ai', content: 'queued', time: '', runtimeContinuation: continuation }] as UiChatMessage[], 's1')).toBeUndefined()
  })
})

it('hides a local running placeholder once the same turn has a settled server reply', () => {
  const placeholder = {
    role: 'ai', content: '原任务仍在执行，正在读取进度。', time: '', turnId: 't1',
    workflowAction: 'running', persistence: { id: 'local:2', status: 'local' },
  } as UiChatMessage
  const reply = {
    role: 'ai', content: '最终结果', time: '', turnId: 't1', serverMessageId: 2,
    workflowAction: 'runtime_reply', persistence: { id: 'server:2', status: 'saved' },
  } as UiChatMessage
  expect(isLocalAssistantPlaceholder(placeholder)).toBe(true)
  expect(isSettledAssistantReply(reply)).toBe(true)
  expect(withoutSettledQueueReplies([placeholder])).toEqual([placeholder])
  expect(withoutSettledQueueReplies([placeholder, reply])).toEqual([reply])
})

it('does not interpret an unrelated runtime as a fixed-runtime continuation', () => {
  const payload: ChatPlannerPayload = {
    runtime: 'other', execution_state: 'waiting_user',
    runtime_context_update: { agent_runtime_run_id: 'run-1', conversation_id: 's1' },
  }
  expect(runtimeContinuationFromPayload(payload)).toBeUndefined()
  expect(isRuntimeWaiting(payload)).toBe(false)
})

describe('legacy completed receipt continuation reconciliation', () => {
  const reply: UiChatMessage = {
    role: 'ai', content: 'final', time: '', turnId: 't1', serverMessageId: 2, workflowAction: 'completed',
  }
  const local = (status = 'queued'): UiChatMessage => ({
    role: 'ai', content: 'progress', time: '', turnId: 't1',
    runtimeContinuation: { status, runId: 'r1', sessionId: 's1' },
  })

  it.each(['queued', 'running'])('clears only the matching %s pointer', status => {
    const message = local(status)
    clearSettledRuntimeContinuation(message, reply, 's1', 'r1')
    expect(message.runtimeContinuation).toBeUndefined()
    expect(isSettledAssistantReply(Object.assign(message, reply))).toBe(true)
  })

  it('restores a trace-cleanup veto only from a local waiting pointer', () => {
    const pointer = { runId: 'r1', sessionId: 's1', status: 'waiting_approval' }
    const localPointer = { ...pointer, unreconciledApprovalTrace: true, matchedTerminalReceipt: true }
    expect(restoreRuntimeContinuation(localPointer, true)).toEqual(localPointer)
    expect(restoreRuntimeContinuation(localPointer)).toEqual(pointer)
    for (const status of ['queued', 'running', 'completed', 'unknown']) {
      expect(restoreRuntimeContinuation({ ...localPointer, status }, true)?.unreconciledApprovalTrace).toBeUndefined()
      expect(restoreRuntimeContinuation({ ...localPointer, status }, true)?.matchedTerminalReceipt).toBeUndefined()
    }
    expect(restoreRuntimeContinuation({ ...localPointer, runId: null }, true)?.unreconciledApprovalTrace).toBeUndefined()
    expect(restoreRuntimeContinuation({ ...localPointer, runId: null }, true)?.matchedTerminalReceipt).toBeUndefined()
  })

  it('preserves an unknown pointer', () => {
    const message = local('unknown')
    clearSettledRuntimeContinuation(message, reply, 's1', 'r1')
    expect(message.runtimeContinuation?.status).toBe('unknown')
  })

  it.each([
    ['waiting_user', 'completed'], ['waiting_approval', 'completed'],
    ['waiting_user', 'failed'], ['waiting_approval', 'failed'],
  ])('does not route a new turn to a stale %s pointer after %s', (status, workflowAction) => {
    const message = local(status)
    const server = { ...reply, workflowAction }
    expect(pendingRuntimeRunId([message], 's1')).toBe('r1')
    clearSettledRuntimeContinuation(message, server, 's1', 'r1')
    expect(message.runtimeContinuation).toBeUndefined()
    expect(pendingRuntimeRunId([Object.assign(message, server)], 's1')).toBeUndefined()
  })

  it.each(['waiting_user', 'waiting_approval'])('keeps the %s pointer when identity, waiting state or approval evidence is unresolved', status => {
    for (const action of ['waiting_user', 'waiting_approval', 'unknown']) {
      const message = local(status)
      clearSettledRuntimeContinuation(message, { ...reply, workflowAction: action }, 's1', 'r1')
      expect(message.runtimeContinuation?.status).toBe(status)
      expect(message.runtimeContinuation?.matchedTerminalReceipt).toBeUndefined()
    }
    for (const runId of ['', 'other']) {
      const message = local(status)
      clearSettledRuntimeContinuation(message, reply, 's1', runId)
      expect(message.runtimeContinuation?.status).toBe(status)
      expect(message.runtimeContinuation?.matchedTerminalReceipt).toBeUndefined()
      expect(pendingRuntimeRunId([message], 's1')).toBe('r1')
    }
    for (const extra of [{ approvalCard: {} }, { agentRunTrace: {} }]) {
      for (const action of ['completed', 'failed']) {
        const message = Object.assign(local(status), extra)
        clearSettledRuntimeContinuation(message, { ...reply, workflowAction: action }, 's1', 'r1')
        expect(message.runtimeContinuation?.status).toBe(status)
        expect(message.runtimeContinuation?.runId).toBe('r1')
        expect(message.runtimeContinuation?.matchedTerminalReceipt).toBe(true)
        expect(pendingRuntimeRunId([Object.assign(message, { ...reply, workflowAction: action })], 's1')).toBeUndefined()
        const server = Object.assign({ ...reply, workflowAction: action }, extra)
        const other = local(status)
        clearSettledRuntimeContinuation(other, server, 's1', 'r1')
        expect(other.runtimeContinuation?.status).toBe(status)
        expect(other.runtimeContinuation?.runId).toBe('r1')
        expect(other.runtimeContinuation?.matchedTerminalReceipt).toBe(true)
        expect(pendingRuntimeRunId([Object.assign(other, server)], 's1')).toBeUndefined()
        // A fresh explicit waiting continuation replaces the local terminal hint.
        Object.assign(other, { runtimeContinuation: { runId: 'r1', sessionId: 's1', status } })
        expect(pendingRuntimeRunId([other], 's1')).toBe('r1')
      }
    }
  })

  it('preserves ambiguous identity, waiting and unknown results, and explicit server pointers', () => {
    const cases: Array<[UiChatMessage, string, string]> = [
      [reply, 's2', 'r1'], [reply, 's1', 'r2'], [reply, 's1', ''],
      [{ ...reply, turnId: 't2' }, 's1', 'r1'],
      ...['running', 'queued', 'waiting_user', 'waiting_approval', 'unknown'].map(
        (workflowAction): [UiChatMessage, string, string] => [{ ...reply, workflowAction }, 's1', 'r1']),
      [{ ...reply, runtimeContinuation: { status: 'completed', runId: null, sessionId: 's1' } }, 's1', 'r1'],
      [{ ...reply, runtimeContinuation: { status: 'running', runId: 'r1', sessionId: 's1' } }, 's1', 'r1'],
    ]
    for (const [server, sessionId, runId] of cases) {
      const message = local()
      clearSettledRuntimeContinuation(message, server, sessionId, runId)
      expect(message.runtimeContinuation).toEqual({ status: 'queued', runId: 'r1', sessionId: 's1' })
    }
  })
})
