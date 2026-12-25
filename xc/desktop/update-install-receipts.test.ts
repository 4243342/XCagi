import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'

const state = vi.hoisted(() => {
  const holder = { userDataDir: '/tmp/xcagi-update-receipt-default' }
  return {
    holder,
    app: { getPath: vi.fn(() => holder.userDataDir) },
  }
})

vi.mock('electron', () => ({ app: state.app }))

import {
  loadOrCreateInstallationId,
  readPendingUpdateInstallReceipt,
  reportPendingUpdateInstallation,
  stageUpdateInstallReceipt,
} from './update-install-receipts'

describe('update installation receipts', () => {
  let root: string

  beforeEach(() => {
    root = fs.mkdtempSync(path.join(os.tmpdir(), 'xcagi-update-receipt-'))
    state.holder.userDataDir = path.join(root, 'userData')
  })

  afterEach(() => {
    vi.unstubAllGlobals()
    fs.rmSync(root, { recursive: true, force: true })
  })

  it('migrates the existing desktop device identity into installation receipts', () => {
    fs.mkdirSync(state.holder.userDataDir, { recursive: true })
    fs.writeFileSync(
      path.join(state.holder.userDataDir, 'device_id'),
      '37793b37f088431583f1b275f844d680\n',
    )

    expect(loadOrCreateInstallationId()).toBe('37793b37f088431583f1b275f844d680')
    expect(
      fs.readFileSync(path.join(state.holder.userDataDir, 'installation-id'), 'utf8').trim(),
    ).toBe('37793b37f088431583f1b275f844d680')
  })

  it('reports the installed build and only then removes the durable marker', async () => {
    const pending = stageUpdateInstallReceipt({
      targetVersion: '1.0.0.1',
      targetBuildSha: 'expected-sha',
    })
    expect(readPendingUpdateInstallReceipt()?.idempotencyKey).toBe(pending.idempotencyKey)
    const fetchMock = vi.fn(async (_url: string, init: RequestInit) => {
      const headers = new Headers(init.headers)
      expect(headers.get('X-XCAGI-Desktop-Local')).toBe('1')
      const body = JSON.parse(String(init.body))
      expect(body.status).toBe('installed')
      expect(body.target_build_sha).toBe('expected-sha')
      expect(body.installed_build_sha).toBe('expected-sha')
      return new Response('{"ok":true}', { status: 200 })
    })
    vi.stubGlobal('fetch', fetchMock)

    await expect(reportPendingUpdateInstallation({
      backendPort: 17600,
      installedVersion: '1.0.0.1',
      installedBuildSha: 'expected-sha',
    })).resolves.toEqual({ reported: true, status: 'installed' })
    expect(fetchMock).toHaveBeenCalledTimes(1)
    expect(readPendingUpdateInstallReceipt()).toBeNull()
  })

  it.each(['', 'unknown'])('reports unverified target version %j as failed', async (targetVersion) => {
    stageUpdateInstallReceipt({ targetVersion, targetBuildSha: 'a'.repeat(40) })
    const fetchMock = vi.fn(async (_url: string, init: RequestInit) => {
      const body = JSON.parse(String(init.body))
      expect(body.status).toBe('failed')
      expect(body.target_version).toBe(targetVersion)
      expect(body.installed_version).toBe('1.0.1.1')
      return new Response('{"ok":true}', { status: 200 })
    })
    vi.stubGlobal('fetch', fetchMock)
    await expect(reportPendingUpdateInstallation({
      backendPort: 17600, installedVersion: '1.0.1.1', installedBuildSha: 'a'.repeat(40),
    })).resolves.toEqual({ reported: true, status: 'failed' })
    expect(fetchMock).toHaveBeenCalledTimes(1)
    expect(readPendingUpdateInstallReceipt()).toBeNull()
  })

  it('keeps the marker quietly while the desktop session has no market account', async () => {
    stageUpdateInstallReceipt({ targetVersion: '1.0.0.1', targetBuildSha: 'expected-sha' })
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => new Response('{"detail":"当前桌面会话未绑定市场账号"}', { status: 409 })),
    )

    await expect(reportPendingUpdateInstallation({
      backendPort: 17600,
      installedVersion: '1.0.0.1',
      installedBuildSha: 'expected-sha',
    })).resolves.toEqual({ reported: false, reason: 'market_account_unbound' })
    expect(readPendingUpdateInstallReceipt()).not.toBeNull()
  })

  it('keeps the marker for retry when the receipt endpoint fails', async () => {
    stageUpdateInstallReceipt({ targetVersion: '1.0.0.1', targetBuildSha: 'expected-sha' })
    vi.stubGlobal('fetch', vi.fn(async () => new Response('offline', { status: 503 })))

    await expect(reportPendingUpdateInstallation({
      backendPort: 17600,
      installedVersion: '1.0.0.0',
      installedBuildSha: 'wrong-sha',
    })).rejects.toThrow('HTTP 503')
    expect(readPendingUpdateInstallReceipt()).not.toBeNull()
  })

  it('bootstraps the first installed-build receipt when the old updater left no marker', async () => {
    const bodies: Record<string, unknown>[] = []
    const fetchMock = vi.fn(async (_url: string, init: RequestInit) => {
      bodies.push(JSON.parse(String(init.body)))
      return new Response('{"ok":true}', { status: 200 })
    })
    vi.stubGlobal('fetch', fetchMock)

    await expect(reportPendingUpdateInstallation({
      backendPort: 17600,
      installedVersion: '1.0.0.1',
      installedBuildSha: 'first-receipt-build',
    })).resolves.toEqual({ reported: true, status: 'installed' })
    await expect(reportPendingUpdateInstallation({
      backendPort: 17600,
      installedVersion: '1.0.0.1',
      installedBuildSha: 'first-receipt-build',
    })).resolves.toEqual({ reported: false, reason: 'no_pending_receipt' })

    expect(fetchMock).toHaveBeenCalledTimes(1)
    expect(bodies[0]).toMatchObject({
      source: 'desktop_inventory',
      target_version: '1.0.0.1',
      target_build_sha: 'first-receipt-build',
      installed_build_sha: 'first-receipt-build',
      status: 'installed',
    })
  })

  it('keeps one deterministic bootstrap outbox for retry', async () => {
    const idempotencyKeys: string[] = []
    const fetchMock = vi.fn(async (_url: string, init: RequestInit) => {
      const body = JSON.parse(String(init.body))
      idempotencyKeys.push(body.idempotency_key)
      return new Response(idempotencyKeys.length === 1 ? 'offline' : '{"ok":true}', {
        status: idempotencyKeys.length === 1 ? 503 : 200,
      })
    })
    vi.stubGlobal('fetch', fetchMock)

    const input = {
      backendPort: 17600,
      installedVersion: '1.0.0.1',
      installedBuildSha: 'retry-build',
    }
    await expect(reportPendingUpdateInstallation(input)).rejects.toThrow('HTTP 503')
    expect(readPendingUpdateInstallReceipt()?.source).toBe('desktop_inventory')
    await expect(reportPendingUpdateInstallation(input)).resolves.toEqual({
      reported: true,
      status: 'installed',
    })
    expect(idempotencyKeys[0]).toBe(idempotencyKeys[1])
  })

  it('refreshes inventory evidence after the heartbeat interval', async () => {
    fs.mkdirSync(state.holder.userDataDir, { recursive: true })
    fs.writeFileSync(
      path.join(state.holder.userDataDir, 'installation-id'),
      'customer-installation-heartbeat-01\n',
    )
    fs.writeFileSync(
      path.join(state.holder.userDataDir, 'reported-update-installation.json'),
      JSON.stringify({
        installationId: 'customer-installation-heartbeat-01',
        installedVersion: '1.0.0.1',
        installedBuildSha: 'a'.repeat(40),
        reportedAt: '2026-09-01T00:00:00.000Z',
      }),
    )
    const bodies: Record<string, unknown>[] = []
    vi.stubGlobal('fetch', vi.fn(async (_url: string, init: RequestInit) => {
      bodies.push(JSON.parse(String(init.body)))
      return new Response('{"ok":true}', { status: 200 })
    }))

    await reportPendingUpdateInstallation({
      backendPort: 17600,
      installedVersion: '1.0.0.1',
      installedBuildSha: 'a'.repeat(40),
    })

    expect(bodies[0]).toMatchObject({
      source: 'desktop_heartbeat',
      status: 'installed',
      installed_build_sha: 'a'.repeat(40),
    })
  })
})
