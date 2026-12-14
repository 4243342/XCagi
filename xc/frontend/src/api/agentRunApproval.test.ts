import { beforeEach, describe, expect, it, vi } from 'vitest'

const getRun = vi.fn()
const continueRun = vi.fn()
vi.mock('./agentRuns', () => ({ default: { getRun: (...a: unknown[]) => getRun(...a), continueRun: (...a: unknown[]) => continueRun(...a) } }))

import { APPROVAL_GRANT_MISSING_MESSAGE, APPROVAL_GRANT_REJECTED_MESSAGE, approveRunWithFreshGrant } from './agentRunApproval'

const waiting = (grant: string) => ({ data: { status: 'waiting_user' }, approval: { grant } })
const forbidden = () => Object.assign(new Error('approval_grant 无效、过期或与当前步骤不匹配'), { status: 403 })

describe('approveRunWithFreshGrant (#2289)', () => {
  beforeEach(() => {
    getRun.mockReset()
    continueRun.mockReset()
  })

  it('re-fetches a fresh grant once after a 403 and continues', async () => {
    getRun.mockResolvedValueOnce(waiting('old')).mockResolvedValueOnce(waiting('new'))
    continueRun.mockRejectedValueOnce(forbidden()).mockResolvedValueOnce({ success: true })
    await expect(approveRunWithFreshGrant('run_1')).resolves.toEqual({ success: true })
    expect(continueRun).toHaveBeenNthCalledWith(2, 'run_1', { approval_grant: 'new' })
  })

  it('surfaces a readable error instead of failing silently when 403 persists', async () => {
    getRun.mockResolvedValue(waiting('g'))
    continueRun.mockRejectedValue(forbidden())
    await expect(approveRunWithFreshGrant('run_1')).rejects.toThrow(APPROVAL_GRANT_REJECTED_MESSAGE)
    expect(continueRun).toHaveBeenCalledTimes(2)
  })

  it('keeps a 403 refresh bound to the first step even when a task-center click supplied no step ID', async () => {
    getRun.mockResolvedValueOnce({ data: { run_id: 'run_1' }, approval: { step_id: 'step-1', grant: 'original' } })
      .mockResolvedValueOnce({ data: { run_id: 'run_1' }, approval: { step_id: 'step-2', grant: 'unrelated' } })
    continueRun.mockRejectedValueOnce(forbidden())
    await expect(approveRunWithFreshGrant('run_1')).resolves.toBeNull()
    expect(getRun).toHaveBeenCalledTimes(2)
    expect(continueRun).toHaveBeenCalledTimes(1)
    expect(continueRun).toHaveBeenCalledWith('run_1', { approval_grant: 'original' })
  })

  it('does not call continue without a waiting step grant', async () => {
    getRun.mockResolvedValue({ data: { status: 'completed' } })
    await expect(approveRunWithFreshGrant('run_1')).rejects.toThrow(APPROVAL_GRANT_MISSING_MESSAGE)
    expect(continueRun).not.toHaveBeenCalled()
  })

  it('honors an explicit denial from the run even when the snapshot includes a grant', async () => {
    getRun.mockResolvedValue({ ...waiting('grant'), capabilities: { approve: false } })
    await expect(approveRunWithFreshGrant('run_1')).rejects.toThrow(APPROVAL_GRANT_MISSING_MESSAGE)
    expect(continueRun).not.toHaveBeenCalled()
  })

  it.each([
    ['different-run', 'run_1', 'step-1'],
    ['run_1', 'different-run', 'step-1'],
    ['run_1', 'run_1', 'later-step'],
  ])('never continues an unrelated run or step (%s, %s, %s)', async (snapshotRun, grantRun, stepId) => {
    getRun.mockResolvedValue({ data: { run_id: snapshotRun }, approval: { run_id: grantRun, step_id: stepId, grant: 'g' } })
    const onGrant = vi.fn()
    await expect(approveRunWithFreshGrant('run_1', { expectedStepId: 'step-1', onGrant })).resolves.toBeNull()
    expect(onGrant).not.toHaveBeenCalled()
    expect(continueRun).not.toHaveBeenCalled()
  })

  it('accepts only the latest waiting event when a step requests a second decision', async () => {
    const events = ['first', 'second'].map(event_id => ({
      run_id: 'run_1', event_id, event_type: 'step.waiting_user', data: { step_id: 'step-1' },
    }))
    getRun.mockResolvedValue({ data: { run_id: 'run_1', events }, approval: { run_id: 'run_1', step_id: 'step-1', grant: 'fresh' } })
    continueRun.mockResolvedValue({ success: true })
    const options = { expectedStepId: 'step-1', expectedEventId: 'first' }
    await expect(approveRunWithFreshGrant('run_1', options)).resolves.toBeNull()
    expect(continueRun).not.toHaveBeenCalled()
    await expect(approveRunWithFreshGrant('run_1', { ...options, expectedEventId: 'second' })).resolves.toEqual({ success: true })
    expect(continueRun).toHaveBeenCalledOnce()
  })

  it('checks a legacy approval card against the node of the freshly granted step', async () => {
    const node = { node_id: 'n1', tool_id: 'business_db', action: 'write' }
    const step = { ...node, step_id: 'step-1' }
    const approval = { run_id: 'run_1', step_id: 'step-1', grant: 'fresh' }
    getRun.mockResolvedValue({ data: { run_id: 'run_1', steps: [step] }, approval })
    continueRun.mockResolvedValue({ success: true })
    await expect(approveRunWithFreshGrant('run_1', { expectedNode: node })).resolves.toEqual({ success: true })
    expect(continueRun).toHaveBeenCalledWith('run_1', { approval_grant: 'fresh' })
    continueRun.mockClear()
    for (const mismatch of [{ node_id: 'n2' }, { tool_id: 'other-tool' }, { action: 'read' }]) {
      await expect(approveRunWithFreshGrant('run_1', { expectedNode: { ...node, ...mismatch } })).resolves.toBeNull()
    }
    getRun.mockResolvedValue({ data: { run_id: 'run_1', steps: [{ ...step, step_id: 'old-step' }] }, approval })
    await expect(approveRunWithFreshGrant('run_1', { expectedNode: node })).resolves.toBeNull()
    expect(continueRun).not.toHaveBeenCalled()
  })

  it('abandons the approval when the caller is no longer current', async () => {
    getRun.mockResolvedValue(waiting('g'))
    await expect(approveRunWithFreshGrant('run_1', { isCurrent: () => false })).resolves.toBeNull()
    expect(continueRun).not.toHaveBeenCalled()
  })

  it('does not retry non-approval errors', async () => {
    getRun.mockResolvedValue(waiting('g'))
    continueRun.mockRejectedValue(Object.assign(new Error('busy'), { status: 503 }))
    await expect(approveRunWithFreshGrant('run_1', { runtimeContext: { source: 'x' } })).rejects.toThrow('busy')
    expect(continueRun).toHaveBeenCalledWith('run_1', { approval_grant: 'g', runtime_context: { source: 'x' } })
    expect(continueRun).toHaveBeenCalledTimes(1)
  })
})

describe('approval wait budget', () => {
  it('does not acquire another grant after the workspace changed during submission', async () => {
    let current = true
    getRun.mockReset().mockResolvedValue(waiting('original'))
    continueRun.mockReset().mockImplementation(async () => {
      current = false
      throw forbidden()
    })
    await expect(approveRunWithFreshGrant('run_1', { isCurrent: () => current })).resolves.toBeNull()
    expect(getRun).toHaveBeenCalledOnce()
    expect(continueRun).toHaveBeenCalledOnce()
  })

  it.each(['snapshot', 'submit', 'refresh'])('ends the wait at %s and drops delayed results', async stage => {
    getRun.mockReset().mockResolvedValue(waiting('g'))
    continueRun.mockReset()
    let finish!: () => void
    const delayed = new Promise((resolve, reject) => {
      finish = () => stage === 'submit' ? reject(forbidden()) : resolve(waiting('late'))
    })
    if (stage === 'submit') continueRun.mockReturnValueOnce(delayed)
    else if (stage === 'refresh') {
      getRun.mockResolvedValueOnce(waiting('original')).mockReturnValueOnce(delayed)
      continueRun.mockRejectedValueOnce(forbidden())
    } else getRun.mockReturnValueOnce(delayed)
    vi.useFakeTimers()
    try {
      const pending = approveRunWithFreshGrant('run_1')
      const outcome = vi.fn()
      void pending.then(() => outcome('completed'), error => outcome(error.message))
      await vi.advanceTimersByTimeAsync(30_000)
      expect(outcome).toHaveBeenCalledExactlyOnceWith(expect.stringContaining('审批等待超时'))
      finish()
      await vi.advanceTimersByTimeAsync(1)
      expect(getRun).toHaveBeenCalledTimes(stage === 'refresh' ? 2 : 1)
      expect(continueRun).toHaveBeenCalledTimes(stage === 'snapshot' ? 0 : 1)
    } finally {
      vi.useRealTimers()
    }
  })
})

describe('keeping a decision on its original waiting event', () => {
  const approval = { run_id: 'run_1', step_id: 'step-1', grant: 'initial', tool_id: 'report', action: 'save' }
  const event = { event_id: 'wait-1', run_id: 'run_1', event_type: 'step.waiting_user', data: { step_id: 'step-1' } }
  const snapshot = { success: true, data: { run_id: 'run_1', status: 'waiting_user', events: [event] }, approval }
  beforeEach(() => {
    getRun.mockReset()
    continueRun.mockReset().mockResolvedValue({ success: true })
  })

  it.each([{ events: [] }, { events: [{ ...event, run_id: 'unrelated' }] }, { events: [{ ...event, data: { step_id: 'later' } }] }])(
    'does not continue a card after its waiting event disappears %#', async ({ events }) => {
      getRun.mockResolvedValue({ ...snapshot, data: { ...snapshot.data, events } })
      await expect(approveRunWithFreshGrant('run_1', { expectedEventId: event.event_id })).resolves.toBeNull()
      expect(continueRun).not.toHaveBeenCalled()
    },
  )

  it.each(['missing-event', 'tool', 'action'])('stops the second submission when a refresh changes %s', async change => {
    getRun.mockResolvedValueOnce(snapshot).mockResolvedValueOnce({
      ...snapshot,
      data: { ...snapshot.data, events: change === 'missing-event' ? [] : [event] },
      approval: { ...approval, grant: 'new', ...(change === 'tool' ? { tool_id: 'other' } : change === 'action' ? { action: 'other' } : {}) },
    })
    continueRun.mockRejectedValueOnce(forbidden())
    await expect(approveRunWithFreshGrant('run_1')).resolves.toBeNull()
    expect(continueRun).toHaveBeenCalledOnce()
  })

  it('does not search past a newer waiting step to find an old card', async () => {
    const later = { ...event, event_id: 'wait-2', data: { step_id: 'step-2' } }
    getRun.mockResolvedValue({ ...snapshot, data: { ...snapshot.data, events: [event, later] } })
    await expect(approveRunWithFreshGrant('run_1', { expectedEventId: event.event_id })).resolves.toBeNull()
    expect(continueRun).not.toHaveBeenCalled()
  })

  it('allows a refreshed grant for the same decision and action', async () => {
    getRun.mockResolvedValueOnce(snapshot).mockResolvedValueOnce({ ...snapshot, approval: { ...approval, grant: 'renewed' } })
    continueRun.mockRejectedValueOnce(forbidden())
    await expect(approveRunWithFreshGrant('run_1', { expectedEventId: event.event_id })).resolves.toEqual({ success: true })
    expect(continueRun).toHaveBeenNthCalledWith(2, 'run_1', { approval_grant: 'renewed' })
  })

  it('does not retry an inaccessible detail as an expired approval', async () => {
    const denied = Object.assign(new Error('detail forbidden'), { status: 403 })
    getRun.mockRejectedValueOnce(denied).mockResolvedValueOnce(snapshot)
    await expect(approveRunWithFreshGrant('run_1')).rejects.toBe(denied)
    expect(getRun).toHaveBeenCalledOnce()
    expect(continueRun).not.toHaveBeenCalled()
  })
})
