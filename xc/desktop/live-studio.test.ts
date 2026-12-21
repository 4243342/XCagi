import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { liveStudio } from './live-studio'

const ready = { account: '演示', state: 'ready', message: '' }
beforeEach(() => { vi.stubGlobal('process', Object.create(process)); Object.defineProperty(process, 'platform', { value: 'darwin' }) })
afterEach(() => { vi.unstubAllGlobals(); vi.useRealTimers() })

it('never submits a blocked or cancelled broadcast', async () => {
  const confirm = vi.fn().mockResolvedValue(false)
  const read = vi.fn().mockResolvedValueOnce({ state: 'blocked' }).mockResolvedValue(ready)
  await liveStudio('start', confirm, read)
  expect(confirm).not.toHaveBeenCalled()
  expect((await liveStudio('start', confirm, read)).message).toContain('取消')
  expect(read.mock.calls).toEqual([[], []])
})

it('passes the confirmed account and stops on an account switch', async () => {
  const read = vi.fn().mockResolvedValueOnce(ready).mockResolvedValue({ state: 'blocked' })
  expect((await liveStudio('start', async () => true, read)).state).toBe('blocked')
  expect(read.mock.calls).toEqual([[], ['演示']])
})

it.each(['live', 'unknown'])('checks the outcome once submitted and prevents concurrent presses (%s)', async state => {
  vi.useFakeTimers()
  const read = vi.fn().mockResolvedValueOnce(ready).mockResolvedValueOnce({ state: 'sent' })
    .mockResolvedValue({ ...ready, state: 'live', account: state === 'live' ? ready.account : '其他' })
  const run = () => liveStudio('start', async () => true, read)
  const result = run()
  expect((await run()).state).toBe('busy')
  await vi.runAllTimersAsync()
  expect((await result).state).toBe(state)
  expect(read.mock.calls.filter(args => args.length)).toEqual([['演示']])
})
