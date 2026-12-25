import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'

const mocks = vi.hoisted(() => ({
  quit: vi.fn(),
  showMessageBox: vi.fn(),
  downloadUpdate: vi.fn(),
  assertSelfUpdateInstallSupported: vi.fn(),
  installUpdate: vi.fn(),
  forceRequired: vi.fn(),
  getPath: vi.fn(),
  setPath: vi.fn(),
  crashReporterStart: vi.fn(),
}))

vi.mock('electron', () => ({
  app: {
    quit: mocks.quit,
    getPath: mocks.getPath,
    getVersion: vi.fn(),
    setPath: mocks.setPath,
  },
  crashReporter: { start: mocks.crashReporterStart },
  dialog: { showMessageBox: mocks.showMessageBox },
}))

vi.mock('./updater', () => ({
  downloadUpdate: mocks.downloadUpdate,
  isForceUpgradeRequired: mocks.forceRequired,
  readLocalProductVersion: vi.fn(() => '1.0.0.0'),
}))
vi.mock('./desktop-install-update', () => ({
  assertSelfUpdateInstallSupported: mocks.assertSelfUpdateInstallSupported,
  installUpdate: mocks.installUpdate,
}))

import { createForceUpgradeHandler, uploadCrashReports, recordDesktopCleanExit, recordDesktopProcessStart, reportRendererError } from './desktop-resilience'

describe('desktop resilience force-upgrade handler', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    mocks.forceRequired.mockReturnValue(true)
    mocks.showMessageBox.mockResolvedValue({ response: 0 })
    mocks.downloadUpdate.mockResolvedValue(undefined)
    mocks.installUpdate.mockResolvedValue(undefined)
  })

  afterEach(() => {
    vi.unstubAllGlobals()
    vi.useRealTimers()
  })

  it('does nothing when the signed policy does not require an upgrade', async () => {
    mocks.forceRequired.mockReturnValue(false)
    const handler = createForceUpgradeHandler({
      appName: 'XCAGI',
      writeLog: vi.fn(),
      beforeInstall: vi.fn(),
      onInstallFailed: vi.fn(),
      prepareQuit: vi.fn(),
    })

    await handler()

    expect(mocks.showMessageBox).not.toHaveBeenCalled()
    expect(mocks.downloadUpdate).not.toHaveBeenCalled()
  })

  it('keeps an ineligible installation on the manual download path', async () => {
    const reason = '此安装副本不支持在线更新'
    mocks.assertSelfUpdateInstallSupported.mockImplementationOnce(() => { throw new Error(reason) })
    const handler = createForceUpgradeHandler({
      appName: 'XCAGI',
      writeLog: vi.fn(),
      beforeInstall: vi.fn(),
      onInstallFailed: vi.fn(),
      prepareQuit: vi.fn(),
    })

    await handler()

    expect(mocks.downloadUpdate).not.toHaveBeenCalled()
    expect(mocks.installUpdate).not.toHaveBeenCalled()
    expect(mocks.showMessageBox).toHaveBeenLastCalledWith(
      expect.objectContaining({ type: 'error', detail: expect.stringContaining(reason) }),
    )
  })

  it('downloads and installs after explicit confirmation', async () => {
    const beforeInstall = vi.fn()
    const onInstallFailed = vi.fn()
    const prepareQuit = vi.fn()
    const handler = createForceUpgradeHandler({
      appName: 'XCAGI',
      writeLog: vi.fn(),
      beforeInstall,
      onInstallFailed,
      prepareQuit,
    })

    await handler()

    expect(mocks.assertSelfUpdateInstallSupported).toHaveBeenCalledOnce()
    expect(mocks.downloadUpdate).toHaveBeenCalledOnce()
    expect(mocks.installUpdate).toHaveBeenCalledWith(beforeInstall, onInstallFailed, prepareQuit)
  })

  it('quits without downloading when the user rejects the blocking upgrade', async () => {
    mocks.showMessageBox.mockResolvedValue({ response: 1 })
    const handler = createForceUpgradeHandler({
      appName: 'XCAGI',
      writeLog: vi.fn(),
      beforeInstall: vi.fn(),
      onInstallFailed: vi.fn(),
      prepareQuit: vi.fn(),
    })

    await handler()

    expect(mocks.quit).toHaveBeenCalledOnce()
    expect(mocks.downloadUpdate).not.toHaveBeenCalled()
  })
})

/**
 * M12 回归：桌面崩溃上报通道必须携带 `X-XCAGI-Desktop-Local: 1`。
 *
 * 后端 `app/middleware/csrf.py` 只对「带该专用头」的本机桌面上报做 CSRF 豁免；
 * 缺少该头时 Electron 主进程的每一次上报都会在中间件层被 403 拒绝，且失败在
 * 客户端是静默的（只写一行 `[crash] upload failed ...`），崩溃现场永远不落盘。
 */
describe('desktop crash reporting — M12 CSRF 豁免请求头', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  afterEach(() => {
    vi.unstubAllGlobals()
    vi.useRealTimers()
  })

  it('JSON 渲染错误上报携带专用头且保留 application/json', () => {
    const fetchMock = vi.fn(async (_url: string, _init: RequestInit) => ({ ok: true, status: 200 }))
    vi.stubGlobal('fetch', fetchMock)

    reportRendererError({ port: 17500, writeLog: vi.fn() }, { type: 'renderer', error: 'boom' })

    expect(fetchMock).toHaveBeenCalledTimes(1)
    const [url, init] = fetchMock.mock.calls[0]
    expect(url).toBe('http://127.0.0.1:17500/api/desktop/crash-report')
    expect(init.method).toBe('POST')
    expect(init.headers).toEqual({
      'Content-Type': 'application/json',
      'X-XCAGI-Desktop-Local': '1',
    })
  })

  it('minidump 上报携带专用头，且不得手工设置 Content-Type（否则丢失 boundary）', async () => {
    const tmpRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'xcagi-m12-'))
    const crashDir = path.join(tmpRoot, 'crash-dumps')
    fs.mkdirSync(crashDir, { recursive: true })
    fs.writeFileSync(path.join(crashDir, 'crash-1.dmp'), Buffer.from('dump'))
    mocks.getPath.mockImplementation((name: string) =>
      name === 'crashDumps' ? crashDir : tmpRoot,
    )

    const fetchMock = vi.fn(async (_url: string, _init: RequestInit) => ({
      ok: true, status: 200, json: async () => ({ saved: true, files: ['stored.dmp'] }),
    }))
    vi.stubGlobal('fetch', fetchMock)

    try {
      await uploadCrashReports({ port: 17500, writeLog: vi.fn() })

      expect(fetchMock).toHaveBeenCalledTimes(1)
      const [url, init] = fetchMock.mock.calls[0]
      expect(url).toBe('http://127.0.0.1:17500/api/desktop/crash-report')
      expect(init.headers).toEqual({ 'X-XCAGI-Desktop-Local': '1' })
      expect(Object.keys(init.headers as Record<string, string>)).not.toContain('Content-Type')
      expect(fs.existsSync(path.join(crashDir, '.uploaded-markers', 'crash-1.dmp.ok'))).toBe(true)
    } finally {
      vi.useRealTimers()
      fs.rmSync(tmpRoot, { recursive: true, force: true })
    }
  })
})

describe('desktop crash report persistence receipts', () => {
  afterEach(() => vi.unstubAllGlobals())

  it.each([
    { status: 204, receipt: null },
    { status: 200, receipt: { saved: false, files: ['stored.dmp'] } },
    { status: 200, receipt: { saved: true, files: [] } },
    { status: 200, receipt: { saved: true, files: [''] } },
  ])('retains the original dump without a positive saved-file receipt ($status)', async ({ status, receipt }) => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'xcagi-crash-receipt-'))
    const dump = path.join(dir, 'pending.dmp')
    const marker = path.join(dir, '.uploaded-markers', 'pending.dmp.ok')
    fs.writeFileSync(dump, 'original')
    mocks.getPath.mockReturnValue(dir)
    const fetchMock = vi.fn()
      .mockResolvedValueOnce({ ok: true, status, json: async () => receipt })
      .mockResolvedValueOnce({ ok: true, status: 200, json: async () => ({ saved: true, files: ['stored.dmp'] }) })
    vi.stubGlobal('fetch', fetchMock)
    try {
      await uploadCrashReports({ port: 17500, writeLog: vi.fn() })
      expect(fs.existsSync(marker)).toBe(false)
      expect(fs.readFileSync(dump, 'utf8')).toBe('original')
      await uploadCrashReports({ port: 17500, writeLog: vi.fn() })
      expect(fs.existsSync(marker)).toBe(true)
      await uploadCrashReports({ port: 17500, writeLog: vi.fn() })
      expect(fetchMock).toHaveBeenCalledTimes(2)
    } finally {
      fs.rmSync(dir, { recursive: true, force: true })
    }
  })

  it('ignores crashpad metadata and empty dumps', async () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'xcagi-crash-meta-'))
    fs.writeFileSync(path.join(dir, 'metadata'), 'crashpad metadata')
    fs.writeFileSync(path.join(dir, 'empty.dmp'), '')
    fs.writeFileSync(path.join(dir, 'valid.dmp'), 'small dump')
    mocks.getPath.mockReturnValue(dir)
    const fetchMock = vi.fn(async () => ({
      ok: true, status: 200, json: async () => ({ saved: true, files: ['stored.dmp'] }),
    }))
    vi.stubGlobal('fetch', fetchMock)
    try {
      await uploadCrashReports({ port: 17500, writeLog: vi.fn() })
      expect(fetchMock).toHaveBeenCalledOnce()
      const body = fetchMock.mock.calls[0][1].body as FormData
      expect((body.get('minidump') as File).name).toBe('valid.dmp')
    } finally {
      fs.rmSync(dir, { recursive: true, force: true })
    }
  })

  it('skips oversized dumps without losing them or blocking other valid reports', async () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'xcagi-crash-limit-'))
    const oversized = path.join(dir, 'oversized.dmp')
    fs.writeFileSync(oversized, '')
    fs.truncateSync(oversized, 20 * 1024 * 1024 + 1)
    fs.writeFileSync(path.join(dir, 'valid.dmp'), 'small dump')
    mocks.getPath.mockReturnValue(dir)
    const fetchMock = vi.fn(async (_url: string, _init: RequestInit) => ({
      ok: true, status: 200, json: async () => ({ saved: true, files: ['stored.dmp'] }),
    }))
    vi.stubGlobal('fetch', fetchMock)
    try {
      await uploadCrashReports({ port: 17500, writeLog: vi.fn() })
      expect(fetchMock).toHaveBeenCalledOnce()
      const body = fetchMock.mock.calls[0][1].body as FormData
      expect((body.get('minidump') as File).name).toBe('valid.dmp')
      expect(fs.statSync(oversized).size).toBe(20 * 1024 * 1024 + 1)
      expect(fs.existsSync(path.join(dir, '.uploaded-markers', 'oversized.dmp.ok'))).toBe(false)
      expect(fs.existsSync(path.join(dir, '.uploaded-markers', 'valid.dmp.ok'))).toBe(true)
    } finally {
      fs.rmSync(dir, { recursive: true, force: true })
    }
  })
})

describe('桌面进程退出标记', () => {
  it('上次未写干净标记时，下次启动记下异常退出', () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'xcagi-life-'))
    const lines: string[] = []
    try {
      recordDesktopProcessStart(dir, line => lines.push(line))
      recordDesktopProcessStart(dir, line => lines.push(line))
      expect(lines.some(line => line.includes('previous_exit=abnormal'))).toBe(true)
      lines.length = 0
      recordDesktopCleanExit(dir, 'SIGTERM', line => lines.push(line))
      recordDesktopCleanExit(dir, 'before-quit', line => lines.push(line))
      expect(lines).toEqual(['[shutdown] reason=SIGTERM\n', '[shutdown] reason=SIGTERM\n'])
      lines.length = 0
      recordDesktopProcessStart(dir, line => lines.push(line))
      expect(lines.some(line => line.includes('previous_exit=abnormal'))).toBe(false)
    } finally {
      fs.rmSync(dir, { recursive: true, force: true })
    }
  })

  it('does not abort startup or falsely report clean exit when the diagnostic marker cannot be replaced', () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'xcagi-life-failed-'))
    const lines: string[] = []
    try {
      fs.mkdirSync(path.join(dir, 'session-lifecycle.json'))
      expect(() => recordDesktopProcessStart(dir, line => lines.push(line))).not.toThrow()
      expect(() => recordDesktopCleanExit(dir, 'before-quit', line => lines.push(line))).not.toThrow()
      expect(lines.some(line => line.includes('marker failed phase=start'))).toBe(true)
      expect(lines.some(line => line.includes('marker failed phase=exit'))).toBe(true)
      expect(lines.some(line => line.includes('reason=before-quit'))).toBe(false)
      expect(fs.readdirSync(dir)).toEqual(['session-lifecycle.json'])
    } finally {
      fs.rmSync(dir, { recursive: true, force: true })
    }
  })

  it('does not let an unavailable diagnostic directory interrupt startup', () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'xcagi-life-file-'))
    const lines: string[] = []
    try {
      const notDirectory = path.join(dir, 'file')
      fs.writeFileSync(notDirectory, 'occupied')
      expect(() => recordDesktopProcessStart(notDirectory, line => lines.push(line))).not.toThrow()
      expect(lines.some(line => line.includes('marker failed phase=start'))).toBe(true)
    } finally {
      fs.rmSync(dir, { recursive: true, force: true })
    }
  })
})
