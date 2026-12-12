/** Real Vue lifecycle and API core over loopback HTTP; only the clock is controlled. */
import { createServer, type ServerResponse } from 'node:http'
import { writeFileSync } from 'node:fs'
import type { Socket } from 'node:net'
import { setImmediate as ioTurn } from 'node:timers/promises'
import { afterAll, afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest'
import { mount, type VueWrapper } from '@vue/test-utils'
import { nextTick } from 'vue'
import AdminDeployUpdateModal from './AdminDeployUpdateModal.vue'
import { invalidateEnterpriseSessionCache } from '../../utils/authSessionCache'
import { productReadAccountEpoch } from '../../utils/productReadAccountScope'

type Job = {
  id: string
  delay: number | null
  status: 'running' | 'done'
  calls: number
  active: number
  peak: number
  aborted: number
}

const checkData = {
  admin_local: { version: 'local', git_sha: 'local-sha' },
  update_hub: { version: 'hub', git_sha: 'hub-sha' },
  enterprise: { reachable: true },
  flags: { needs_push: true },
}
const jobs = new Map<string, Job>()
const sockets = new Set<Socket>()
const mounted = new Map<VueWrapper, HTMLElement>()
const pushes: Array<{ job: Job; response: ServerResponse }> = []
const checks: ServerResponse[] = []
const otherRequests: string[] = []
const samples: Array<Record<string, string | number>> = []
let nextDelay: number | null = 5
let holdPush = false
let holdCheck = false
let checkCalls = 0
let sequence = 0
let serverOrigin = ''
const networkFetch = globalThis.fetch

function reply(response: ServerResponse, data: unknown) {
  if (!response.destroyed) response.end(JSON.stringify({ data }))
}

function admitted(job: Job) {
  return { job_id: job.id, status: job.status, steps: [{ id: 'initial', label: `${job.id}:admitted`, status: 'running' }] }
}

const server = createServer((request, response) => {
  response.setHeader('content-type', 'application/json')
  response.setHeader('connection', 'close')
  const path = new URL(request.url || '/', 'http://localhost').pathname
  if (request.method === 'POST' && path === '/test-host/api/xcmax/admin/deploy/push') {
    let body = ''
    request.setEncoding('utf8')
    request.on('data', part => { body += part })
    request.on('end', () => {
      const key = JSON.parse(body).request_id
      if (key && request.headers['idempotency-key'] !== key) {
        response.writeHead(400).end('{}')
        return
      }
      const job: Job = { id: key || `job-${++sequence}`, delay: nextDelay, status: 'running', calls: 0, active: 0, peak: 0, aborted: 0 }
      jobs.set(job.id, job)
      pushes.push({ job, response })
      if (!holdPush) reply(response, admitted(job))
    })
    return
  }
  if (request.method === 'GET' && path === '/test-host/api/xcmax/admin/deploy/check') {
    checkCalls++
    checks.push(response)
    if (!holdCheck) reply(response, checkData)
    return
  }
  const job = jobs.get(path.split('/').at(-1) || '')
  if (request.method === 'GET' && path.startsWith('/test-host/api/xcmax/admin/deploy/jobs/') && job) {
    job.calls++
    job.active++
    job.peak = Math.max(job.peak, job.active)
    const call = job.calls
    let completed = false
    const timer = job.delay === null ? null : setTimeout(() => {
      completed = true
      reply(response, { job_id: job.id, status: job.status, steps: [{ id: 'step', label: `${job.id}:${call}`, status: job.status }] })
    }, job.delay)
    response.on('close', () => {
      if (timer !== null) clearTimeout(timer)
      job.active--
      if (!completed) job.aborted++
    })
    return
  }
  otherRequests.push(`${request.method} ${path}`)
  response.writeHead(404).end('{}')
})
server.on('connection', socket => {
  sockets.add(socket)
  socket.once('close', () => sockets.delete(socket))
})

async function until(predicate: () => boolean, label: string) {
  const deadline = Date.now() + 3_000
  while (!predicate()) {
    if (Date.now() > deadline) throw new Error(`HTTP/Vue did not settle: ${label}`)
    await ioTurn()
    await nextTick()
  }
}

async function advance(ms: number) {
  await vi.advanceTimersByTimeAsync(ms)
  await ioTurn()
  await nextTick()
}

function openModal() {
  const container = document.createElement('div')
  document.body.append(container)
  const wrapper = mount(AdminDeployUpdateModal, {
    props: { modelValue: true }, attachTo: container,
    global: { stubs: { Teleport: true } },
  })
  mounted.set(wrapper, container)
  return wrapper
}

function unmount(wrapper: VueWrapper) {
  wrapper.unmount()
  mounted.get(wrapper)?.remove()
  mounted.delete(wrapper)
}

async function start(wrapper: VueWrapper) {
  const prior = pushes.length
  await wrapper.findAll('button')[2].trigger('click')
  await until(() => pushes.length === prior + 1, 'original push HTTP')
  const job = pushes.at(-1)!.job
  if (!holdPush) await until(() => wrapper.text().includes(`${job.id}:admitted`), 'rendered original push receipt')
  return job
}

type Retirement = 'unmount' | 'close' | 'logout' | 'account'
async function retire(wrapper: VueWrapper, cause: Retirement) {
  if (cause === 'unmount') unmount(wrapper)
  else if (cause === 'close') await wrapper.setProps({ modelValue: false })
  else if (cause === 'logout') invalidateEnterpriseSessionCache()
  else productReadAccountEpoch.value++
  await nextTick()
}

beforeAll(async () => {
  await new Promise<void>(resolve => server.listen(0, '127.0.0.1', resolve))
  const address = server.address()
  if (!address || typeof address === 'string') throw new Error('missing loopback address')
  serverOrigin = `http://127.0.0.1:${address.port}`
})

beforeEach(() => {
  jobs.clear(); pushes.length = 0; checks.length = 0; otherRequests.length = 0
  nextDelay = 5; holdPush = false; holdCheck = false; checkCalls = 0
  ;(window as unknown as { __XCMAX_API_BASE__: string }).__XCMAX_API_BASE__ = '/test-host'
  // Browsers resolve relative requests against the page. Node fetch needs an
  // absolute URL. Keep the actual HTTP exchange inside this test's server.
  vi.stubGlobal('fetch', (path: string, init?: RequestInit) => {
    const url = new URL(path, serverOrigin)
    if (url.origin !== serverOrigin) throw new Error('Unexpected deployment test origin')
    return networkFetch(url, init)
  })
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'setInterval', 'clearInterval'] })
})

afterEach(async () => {
  for (const wrapper of mounted.keys()) unmount(wrapper)
  server.closeAllConnections()
  await until(() => sockets.size === 0, 'HTTP sockets closed')
  vi.clearAllTimers()
  vi.useRealTimers()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
  delete (window as unknown as { __XCMAX_API_BASE__?: string }).__XCMAX_API_BASE__
})

afterAll(async () => {
  server.closeAllConnections()
  await new Promise<void>((resolve, reject) => server.close(error => error ? reject(error) : resolve()))
  if (process.env.XCAGI_DEPLOY_POLLING_REPORT) {
    writeFileSync(process.env.XCAGI_DEPLOY_POLLING_REPORT, JSON.stringify({
      clock: 'controlled timers; actual Vue mount/unmount, API core, fetch and loopback HTTP',
      interval_ms: 1_200, request_timeout_ms: 15_000, samples,
    }, null, 2) + '\n')
  }
})

describe('AdminDeployUpdateModal original lifecycle over real HTTP', () => {
  it.each(['logout', 'account'] as const)('retires idle polling immediately on %s without requiring unmount', async cause => {
    const wrapper = openModal()
    const job = await start(wrapper)
    if (cause === 'logout') invalidateEnterpriseSessionCache()
    else productReadAccountEpoch.value++
    await nextTick()
    await advance(12_000)
    expect(job.calls).toBe(0)
    expect(vi.getTimerCount()).toBe(0)
    expect(job.status).toBe('running')
    expect(otherRequests).toEqual([])
  })

  it('cancels a pending post-done check when the observer unmounts', async () => {
    const wrapper = openModal()
    const job = await start(wrapper)
    job.status = 'done'; holdCheck = true
    await advance(1_200)
    await until(() => job.calls === 1, 'job status HTTP')
    await advance(5)
    await until(() => checks.length === 1, 'post-done check HTTP')
    unmount(wrapper)
    await until(() => checks[0].destroyed, 'unmounted check cancellation')
    expect(wrapper.emitted('done')).toBeUndefined()
    expect(vi.getTimerCount()).toBe(0)
    expect(otherRequests).toEqual([])
  })

  it.each([5, 2_600, null])('100 mounts with %s ms HTTP delay preserve one flight and release observer resources', async delay => {
    nextDelay = delay
    const interval = vi.spyOn(window, 'setInterval')
    const causes: Retirement[] = ['unmount', 'close', 'logout', 'account']
    for (let round = 0; round < 100; round++) {
      const wrapper = openModal()
      const job = await start(wrapper)
      await advance(1_200)
      await until(() => job.calls === 1, 'first status request')
      expect(job.active).toBe(1)
      if (delay === null) {
        await advance(14_999)
        expect(job.calls).toBe(1)
        expect(job.active).toBe(1)
        await advance(1)
        await until(() => job.active === 0 && wrapper.text().includes('请求超时'), '15 second status timeout')
      } else {
        if (delay === 2_600) {
          await advance(1_200)
          await advance(1_200)
          expect(job.calls).toBe(1)
          expect(job.active).toBe(1)
          await advance(200)
        } else await advance(5)
        await until(() => wrapper.text().includes(`${job.id}:1`) && job.active === 0, 'first status rendered')
        await advance(delay === 5 ? 1_195 : 1_000)
        await until(() => job.calls === 2, 'next status request')
        expect(job.active).toBe(1)
      }
      const cause = causes[round % causes.length]
      const atRetirement = job.calls
      await retire(wrapper, cause)
      await until(() => job.active === 0, 'retired status connection')
      await advance(30_000)
      await until(() => sockets.size === 0, 'no retained sockets')
      expect(job.calls).toBe(atRetirement)
      expect(job.peak).toBe(1)
      expect(job.aborted).toBe(1)
      expect(job.status).toBe('running')
      expect(wrapper.emitted('done')).toBeUndefined()
      expect(vi.getTimerCount()).toBe(0)
      if (mounted.has(wrapper)) unmount(wrapper)
      expect(document.querySelectorAll('.deploy-update-modal')).toHaveLength(0)
      expect(otherRequests).toEqual([])
      samples.push({ delay_ms: delay ?? 'timeout', round, cause, requests: job.calls,
        maximum_in_flight: job.peak, new_requests_after_retirement: job.calls - atRetirement,
        remaining_requests: job.active, remaining_timers: vi.getTimerCount(), remaining_sockets: sockets.size,
        remaining_modals: document.querySelectorAll('.deploy-update-modal').length })
    }
    const registeredPeriods = interval.mock.calls.reduce<Record<string, number>>((counts, [, ms]) => {
      const key = String(ms)
      counts[key] = (counts[key] || 0) + 1
      return counts
    }, {})
    // The DOM/HTTP environment also owns timers; count the modal's native period.
    expect(registeredPeriods['1200']).toBe(100)
    console.info(JSON.stringify({ delay_ms: delay ?? 'timeout', rounds: 100, registeredPeriods }))
    expect(pushes).toHaveLength(100)
    expect(samples.filter(sample => sample.delay_ms === (delay ?? 'timeout'))).toHaveLength(100)
  })

  it.each(['unmount', 'close', 'logout', 'account'] as const)('a late push receipt cannot restart observation after %s', async cause => {
    holdPush = true
    const wrapper = openModal()
    const job = await start(wrapper)
    await retire(wrapper, cause)
    // Observation teardown does not cancel the original side-effect request.
    expect(pushes[0].response.destroyed).toBe(false)
    reply(pushes[0].response, admitted(job))
    await until(() => pushes[0].response.writableFinished, 'original push response')
    await advance(12_000)
    await until(() => sockets.size === 0, 'late push connection settled')
    expect(job.calls).toBe(0)
    expect(job.status).toBe('running')
    expect(pushes).toHaveLength(1)
    expect(wrapper.emitted('done')).toBeUndefined()
    expect(vi.getTimerCount()).toBe(0)
    expect(otherRequests).toEqual([])
  })

  it('keeps a late admission observable without hanging the dialog or replaying the POST', async () => {
    holdPush = true
    const wrapper = openModal()
    const job = await start(wrapper)
    await advance(30_000)
    expect(wrapper.text()).toContain('受理结果未知')
    expect(wrapper.findAll('button')[0].attributes('disabled')).toBeUndefined()
    expect(wrapper.findAll('button')[2].attributes('disabled')).toBeDefined()
    expect(pushes[0].response.destroyed).toBe(false)
    reply(pushes[0].response, admitted(job))
    await until(() => wrapper.text().includes(job.id + ':admitted'), 'late admission')
    job.status = 'done'
    await advance(1200)
    await until(() => job.calls === 1, 'original job poll')
    await advance(5)
    await until(() => wrapper.emitted('done')?.length === 1, 'original job verified')
    expect(pushes).toHaveLength(1)
  })

  it('ends a long observation and reads only the original job on demand', async () => {
    const wrapper = openModal()
    const job = await start(wrapper)
    await advance(1200)
    await until(() => job.calls === 1, 'job status')
    await advance(5)
    await until(() => wrapper.text().includes(job.id + ':1'), 'job progress')
    // One unresponsive adapter keeps the next read pending across the observation deadline.
    const pending = new Promise<Response>(() => {})
    const priorFetch = globalThis.fetch
    const stalled = vi.fn(() => pending)
    vi.stubGlobal('fetch', stalled)
    await advance(15 * 60_000)
    expect(wrapper.text()).toContain('待核对')
    expect(wrapper.findAll('button')[0].attributes('disabled')).toBeUndefined()
    expect(wrapper.findAll('button')[2].attributes('disabled')).toBeDefined()
    expect(wrapper.emitted('done')).toBeUndefined()
    expect(stalled).toHaveBeenCalledTimes(1)
    vi.stubGlobal('fetch', priorFetch)
    job.status = 'done'
    await wrapper.findAll('button').find(btn => btn.text() === '重新读取原任务')!.trigger('click')
    await advance(1200)
    await until(() => job.calls === 2, 'original job recheck')
    await advance(5)
    await until(() => wrapper.emitted('done')?.length === 1, 'recovered completion')
    expect(pushes).toHaveLength(1)
  })

  it('reopens an unknown admission by its original key and only starts a new intent after done', async () => {
    holdPush = true
    const wrapper = openModal()
    const oldJob = await start(wrapper)
    expect(oldJob.id).toMatch(/^[0-9a-f]{32}$/)
    await advance(30_000)
    await wrapper.setProps({ modelValue: false })
    await wrapper.setProps({ modelValue: true })
    await until(() => checkCalls === 1 && !wrapper.text().includes('正在检测更新'), 'reopened check')
    expect(wrapper.text()).toContain(oldJob.id)
    expect(wrapper.findAll('button')[2].attributes('disabled')).toBeDefined()
    await wrapper.findAll('button')[2].trigger('click')
    expect(pushes).toHaveLength(1)
    oldJob.status = 'done'
    await wrapper.findAll('button').find(btn => btn.text() === '重新读取原任务')!.trigger('click')
    await advance(1200)
    await until(() => oldJob.calls === 1, 'read by original request ID')
    await advance(5)
    await until(() => wrapper.emitted('done')?.length === 1, 'original job verified')
    holdPush = false
    const newJob = await start(wrapper)
    expect(newJob.id).not.toBe(oldJob.id)
    reply(pushes[0].response, admitted(oldJob))
    await advance(1200)
    await until(() => newJob.calls === 1, 'new job status')
    await advance(5)
    await until(() => wrapper.text().includes(`${newJob.id}:1`), 'new job rendered')
    expect(wrapper.text()).not.toContain(oldJob.id)
    expect(oldJob.calls).toBe(1)
    expect(pushes).toHaveLength(2)
    expect(wrapper.emitted('done')).toHaveLength(1)
  })

  it('preserves a known job after closing, and clears the reference on account switch', async () => {
    const wrapper = openModal()
    const job = await start(wrapper)
    await wrapper.setProps({ modelValue: false })
    await wrapper.setProps({ modelValue: true })
    await until(() => checkCalls === 1, 'reopened status')
    expect(wrapper.text()).toContain(job.id)
    expect(wrapper.findAll('button')[2].attributes('disabled')).toBeDefined()
    productReadAccountEpoch.value++
    await wrapper.setProps({ modelValue: false })
    await wrapper.setProps({ modelValue: true })
    await until(() => checkCalls === 2 && wrapper.findAll('button')[2].attributes('disabled') === undefined, 'new account')
    expect(wrapper.text()).not.toContain(job.id)
    expect(job.calls).toBe(0)
    expect(pushes).toHaveLength(1)
  })

  it('does not repeat done or its check while that check is delayed', async () => {
    const wrapper = openModal()
    const job = await start(wrapper)
    job.status = 'done'; holdCheck = true
    await advance(1_200)
    await until(() => job.calls === 1, 'done request')
    await advance(5)
    await until(() => checkCalls === 1, 'done check')
    await advance(6_000)
    expect(job.calls).toBe(1)
    expect(checkCalls).toBe(1)
    expect(wrapper.emitted('done')).toBeUndefined()
    reply(checks[0], checkData)
    await until(() => wrapper.emitted('done')?.length === 1, 'single done emission')
    await advance(30_000)
    expect(job.calls).toBe(1)
    expect(checkCalls).toBe(1)
    expect(wrapper.emitted('done')).toHaveLength(1)
    expect(vi.getTimerCount()).toBe(0)
  })

  it('close and reopen retires the old done check without replacing the new view', async () => {
    const wrapper = openModal()
    const job = await start(wrapper)
    job.status = 'done'; holdCheck = true
    await advance(1_200)
    await until(() => job.calls === 1, 'done request')
    await advance(5)
    await until(() => checkCalls === 1, 'old check')
    await wrapper.setProps({ modelValue: false })
    await until(() => checks[0].destroyed, 'old check aborted')
    await wrapper.setProps({ modelValue: true })
    await until(() => checkCalls === 2, 'new check')
    reply(checks[0], { ...checkData, admin_local: { version: 'stale-version' } })
    reply(checks[1], { ...checkData, admin_local: { version: 'current-version' } })
    await until(() => wrapper.text().includes('current-version'), 'current view')
    await advance(30_000)
    expect(wrapper.text()).not.toContain('stale-version')
    expect(wrapper.emitted('done')).toBeUndefined()
    expect(job.calls).toBe(1)
    expect(checkCalls).toBe(2)
    expect(vi.getTimerCount()).toBe(0)
  })

  it('a stalled read-only update check times out once without retry', async () => {
    holdCheck = true
    const wrapper = openModal()
    await wrapper.findAll('button')[1].trigger('click')
    await until(() => checkCalls === 1, 'check request')
    await advance(14_999)
    expect(checks[0].destroyed).toBe(false)
    await advance(1)
    await until(() => checks[0].destroyed && wrapper.text().includes('请求超时'), 'bounded check')
    await advance(30_000)
    expect(checkCalls).toBe(1)
    expect(pushes).toHaveLength(0)
    expect(vi.getTimerCount()).toBe(0)
    expect(otherRequests).toEqual([])
  })
})
