import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'

const tmpRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'xcagi-recorder-test-'))

vi.mock('electron', () => ({
  app: {
    getPath: (name: string) => {
      if (name === 'home') return tmpRoot
      if (name === 'videos') return path.join(tmpRoot, 'Videos')
      return path.join(tmpRoot, 'userData')
    },
  },
  BrowserWindow: class {},
  desktopCapturer: { getSources: vi.fn() },
  dialog: { showOpenDialog: vi.fn() },
  ipcMain: { on: vi.fn(), handle: vi.fn() },
  screen: { getPrimaryDisplay: vi.fn() },
  session: { fromPartition: vi.fn() },
  shell: { openPath: vi.fn(), openExternal: vi.fn() },
  systemPreferences: { getMediaAccessStatus: vi.fn(() => 'granted') },
}))
vi.mock('./desktop-config', () => ({ isDesktopPackaged: () => false }))
vi.mock('./backend-process', () => ({ writeBackendLog: vi.fn() }))
vi.mock('./window-manager', () => ({ broadcastToRenderer: vi.fn() }))

import {
  __screenRecorderTestOnly as testOnly,
  buildScreenRecorderStatus,
  computeRecorderElapsedMs,
  handleScreenRecorderAction,
  isRecorderPlatformSupported,
  recorderSegmentFileName,
  resolutionTargetHeight,
  sanitizeRecorderSettings,
  type ScreenRecorderSettings,
} from './screen-recorder'

const defaults: ScreenRecorderSettings = {
  outputDir: path.join(tmpRoot, 'Movies', 'XCMAX录屏'),
  segmentMinutes: 15,
  fps: 10,
  resolution: '1080p',
  captureAudio: true,
}

beforeEach(() => {
  testOnly.reset()
  fs.rmSync(path.join(tmpRoot, 'userData'), { recursive: true, force: true })
})

afterEach(() => {
  testOnly.reset()
})

describe('screen recorder pure helpers', () => {
  it('keeps only supported platforms', () => {
    expect(isRecorderPlatformSupported('darwin')).toBe(true)
    expect(isRecorderPlatformSupported('win32')).toBe(true)
    expect(isRecorderPlatformSupported('linux')).toBe(false)
  })

  it('sanitizes settings within supported ranges and falls back to defaults', () => {
    expect(sanitizeRecorderSettings({}, defaults)).toEqual(defaults)
    expect(sanitizeRecorderSettings({
      outputDir: '  /tmp/rec  ',
      segmentMinutes: 999,
      fps: 2,
      resolution: '720p',
      captureAudio: false,
    }, defaults)).toEqual({
      outputDir: '/tmp/rec',
      segmentMinutes: 180,
      fps: 5,
      resolution: '720p',
      captureAudio: false,
    })
    expect(sanitizeRecorderSettings({ segmentMinutes: 'abc', fps: null, resolution: '4k' }, defaults)).toEqual(defaults)
    expect(sanitizeRecorderSettings({ segmentMinutes: 0.2, fps: 120 }, defaults)).toMatchObject({ segmentMinutes: 1, fps: 30 })
  })

  it('maps resolution options to target heights', () => {
    expect(resolutionTargetHeight('1080p')).toBe(1080)
    expect(resolutionTargetHeight('720p')).toBe(720)
    expect(resolutionTargetHeight('original')).toBe(0)
  })

  it('names segments with zero padded index and session stamp', () => {
    expect(recorderSegmentFileName('2026-12-25_09-00-00', 7, 'mp4'))
      .toBe('长录屏_2026-12-25_09-00-00_007.mp4')
    expect(recorderSegmentFileName('2026-12-25_09-00-00', 123, 'webm'))
      .toBe('长录屏_2026-12-25_09-00-00_123.webm')
  })

  it('excludes paused intervals from elapsed time', () => {
    const base = { startedAtMs: 1_000, pausedAccumMs: 0, nowMs: 6_000 }
    expect(computeRecorderElapsedMs({ ...base, pausedAtMs: null })).toBe(5_000)
    expect(computeRecorderElapsedMs({ ...base, pausedAtMs: 4_000 })).toBe(3_000)
    expect(computeRecorderElapsedMs({ ...base, pausedAtMs: null, pausedAccumMs: 2_000 })).toBe(3_000)
    expect(computeRecorderElapsedMs({ ...base, startedAtMs: 0, pausedAtMs: null })).toBe(0)
  })
})

describe('screen recorder session state', () => {
  it('starts idle with default settings and reports status', async () => {
    const status = buildScreenRecorderStatus()
    expect(status.state).toBe('idle')
    expect(status.supported).toBe(process.platform === 'darwin' || process.platform === 'win32')
    expect(status.settings.segmentMinutes).toBe(15)
    expect(status.settings.fps).toBe(10)
    expect(status.settings.resolution).toBe('1080p')
    expect(status.settings.captureAudio).toBe(true)
    expect(status.segments).toEqual([])
    const reply = await handleScreenRecorderAction('status')
    expect(reply.ok).toBe(true)
  })

  it('rejects unknown actions and non-idle updates', async () => {
    const unknown = await handleScreenRecorderAction('no-such-action')
    expect(unknown.ok).toBe(false)
    expect(unknown.error).toContain('未知操作')
    testOnly.setStateForTest('recording')
    const update = await handleScreenRecorderAction('update-settings', { fps: 20 })
    expect(update.ok).toBe(false)
    expect(update.error).toContain('停止录制')
    const start = await handleScreenRecorderAction('start')
    expect(start.ok).toBe(false)
    expect(start.error).toContain('已有长录屏')
  })

  it('persists sanitized settings through update-settings', async () => {
    const reply = await handleScreenRecorderAction('update-settings', {
      segmentMinutes: 30,
      fps: 15,
      resolution: '720p',
      captureAudio: false,
    })
    expect(reply.ok).toBe(true)
    expect(reply.status.settings).toMatchObject({
      segmentMinutes: 30,
      fps: 15,
      resolution: '720p',
      captureAudio: false,
    })
    const saved = JSON.parse(fs.readFileSync(path.join(tmpRoot, 'userData', 'screen-recorder-settings.json'), 'utf8'))
    expect(saved.segmentMinutes).toBe(30)
  })

  it('fails start with a clear error when the output directory cannot be created', async () => {
    const blocker = path.join(tmpRoot, 'blocker')
    fs.writeFileSync(blocker, 'x')
    const reply = await handleScreenRecorderAction('start', { outputDir: path.join(blocker, 'nested') })
    expect(reply.ok).toBe(false)
    expect(reply.error).toContain('无法创建保存目录')
    expect(reply.status.state).toBe('idle')
  })

  it('tracks native events and keeps finalized segments in order', () => {
    testOnly.setStateForTest('starting')
    testOnly.handleNativeEvent({ event: 'started', width: 1920, height: 1080 })
    expect(buildScreenRecorderStatus().state).toBe('recording')
    testOnly.handleNativeEvent({
      event: 'segment',
      index: 2,
      path: '/tmp/seg-2.mp4',
      startedAt: '2026-12-25T00:00:00Z',
      endedAt: '2026-12-25T00:15:00Z',
      durationSeconds: 900,
      bytes: 1234,
      status: 'ok',
    })
    testOnly.handleNativeEvent({
      event: 'segment',
      index: 1,
      path: '/tmp/seg-1.mp4',
      startedAt: '2026-12-24T23:45:00Z',
      endedAt: '2026-12-25T00:00:00Z',
      durationSeconds: 900,
      bytes: 1000,
      status: 'ok',
    })
    const status = buildScreenRecorderStatus()
    expect(status.segments.map(segment => segment.index)).toEqual([1, 2])
    expect(status.segments[0].bytes).toBe(1000)
    testOnly.handleNativeEvent({ event: 'segment', index: 1, path: '/tmp/seg-1.mp4', durationSeconds: 899, bytes: 1111, status: 'ok' })
    expect(buildScreenRecorderStatus().segments.find(segment => segment.index === 1)?.bytes).toBe(1111)
  })

  it('writes windows chunks sequentially and finalizes a webm segment', async () => {
    const outDir = path.join(tmpRoot, 'win-out')
    await handleScreenRecorderAction('update-settings', { outputDir: outDir })
    const chunk = (text: string) => new TextEncoder().encode(text).buffer
    testOnly.handleWindowsChunk({ index: 1, final: false, data: chunk('first-') })
    testOnly.handleWindowsChunk({ index: 1, final: false, data: chunk('second') })
    testOnly.handleWindowsChunk({ index: 1, final: true, durationSeconds: 12.5 })
    await new Promise(resolve => setTimeout(resolve, 60))
    const status = buildScreenRecorderStatus()
    expect(status.segments).toHaveLength(1)
    const segment = status.segments[0]
    expect(segment.index).toBe(1)
    expect(segment.durationSeconds).toBe(12.5)
    expect(segment.path.endsWith('.webm')).toBe(true)
    expect(fs.readFileSync(segment.path, 'utf8')).toBe('first-second')
    expect(segment.bytes).toBe(Buffer.byteLength('first-second'))
  })
})
