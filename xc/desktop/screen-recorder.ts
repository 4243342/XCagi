import { app, BrowserWindow, desktopCapturer, dialog, ipcMain, screen, session, shell, systemPreferences } from 'electron'
import { execFile, spawn, type ChildProcessWithoutNullStreams } from 'node:child_process'
import { createWriteStream, existsSync, mkdirSync, readFileSync, renameSync, statSync, statfsSync, writeFileSync, type WriteStream } from 'node:fs'
import path from 'node:path'
import readline from 'node:readline'
import { promisify } from 'node:util'
import { isDesktopPackaged } from './desktop-config'
import { writeBackendLog } from './backend-process'
import { broadcastToRenderer } from './window-manager'

const execFileAsync = promisify(execFile)

export type ScreenRecorderResolution = 'original' | '1080p' | '720p'
export type ScreenRecorderState = 'idle' | 'starting' | 'recording' | 'paused' | 'stopping'

export interface ScreenRecorderSettings {
  outputDir: string
  segmentMinutes: number
  fps: number
  resolution: ScreenRecorderResolution
  captureAudio: boolean
}

export interface ScreenRecorderSegment {
  index: number
  path: string
  startedAt: string
  endedAt?: string
  durationSeconds: number
  bytes: number
  status: string
}

export interface ScreenRecorderStatus {
  platform: NodeJS.Platform
  supported: boolean
  state: ScreenRecorderState
  startedAt: string | null
  elapsedSeconds: number
  currentSegmentElapsedSeconds: number
  settings: ScreenRecorderSettings
  segments: ScreenRecorderSegment[]
  message: string
  error: string
  permission: { screen: string }
  disk: { freeBytes: number; low: boolean; critical: boolean }
}

export interface ScreenRecorderResult {
  ok: boolean
  error?: string
  message?: string
  status: ScreenRecorderStatus
}

export const RECORDER_SEGMENT_MINUTES_DEFAULT = 15
export const RECORDER_MIN_FREE_BYTES = 2 * 1024 ** 3
export const RECORDER_CRITICAL_FREE_BYTES = 512 * 1024 ** 2
export const RECORDER_DISK_POLL_MS = 30_000
const RECORDER_PARTITION = 'xcagi-screen-recorder'
const RECORDER_STOP_TIMEOUT_MS = 20_000

let currentState: ScreenRecorderState = 'idle'
let settingsCache: ScreenRecorderSettings | null = null
let startedAtMs = 0
let pausedAtMs: number | null = null
let pausedAccumMs = 0
let segmentStartElapsedMs = 0
let segments: ScreenRecorderSegment[] = []
let errorMessage = ''
let noticeMessage = ''
let nativeChild: ChildProcessWithoutNullStreams | null = null
let nativeBuildPromise: Promise<string> | null = null
let nativeStopWaiter: (() => void) | null = null
let recorderWindow: BrowserWindow | null = null
let recorderReadyWaiter: (() => void) | null = null
let recorderStopWaiter: (() => void) | null = null
let recorderStartWaiter: ((error?: Error) => void) | null = null
let recorderWindowIpcRegistered = false
let windowsSessionConfigured = false
let diskTimer: NodeJS.Timeout | null = null
let chunkStream: WriteStream | null = null
let chunkIndex = 0
let chunkPath = ''
let chunkStartedAt = ''
let chunkStartElapsedMs = 0
let pendingWindowsFinalize: Promise<void> = Promise.resolve()
let sessionStamp = ''
let windowsCaptureAudio = true

export function isRecorderPlatformSupported(platform: NodeJS.Platform = process.platform): boolean {
  return platform === 'darwin' || platform === 'win32'
}

export function defaultRecorderOutputDir(platform: NodeJS.Platform = process.platform): string {
  const base = platform === 'darwin' ? path.join(app.getPath('home'), 'Movies') : app.getPath('videos')
  return path.join(base, 'XCMAX录屏')
}

function numericSetting(value: unknown): number | null {
  if (value === null || value === undefined || value === '' || typeof value === 'boolean') return null
  const parsed = Number(value)
  return Number.isFinite(parsed) ? parsed : null
}

export function sanitizeRecorderSettings(
  raw: unknown,
  defaults: ScreenRecorderSettings,
): ScreenRecorderSettings {
  const input = raw && typeof raw === 'object' ? (raw as Record<string, unknown>) : {}
  const dirRaw = typeof input.outputDir === 'string' ? input.outputDir.trim() : ''
  const outputDir = dirRaw || defaults.outputDir
  const minutesRaw = numericSetting(input.segmentMinutes)
  const segmentMinutes = minutesRaw !== null
    ? Math.min(180, Math.max(1, Math.round(minutesRaw)))
    : defaults.segmentMinutes
  const fpsRaw = numericSetting(input.fps)
  const fps = fpsRaw !== null ? Math.min(30, Math.max(5, Math.round(fpsRaw))) : defaults.fps
  const resolution: ScreenRecorderResolution =
    input.resolution === 'original' || input.resolution === '1080p' || input.resolution === '720p'
      ? input.resolution
      : defaults.resolution
  const captureAudio = typeof input.captureAudio === 'boolean' ? input.captureAudio : defaults.captureAudio
  return { outputDir, segmentMinutes, fps, resolution, captureAudio }
}

export function resolutionTargetHeight(resolution: ScreenRecorderResolution): number {
  if (resolution === '1080p') return 1080
  if (resolution === '720p') return 720
  return 0
}

export function recorderSegmentFileName(stamp: string, index: number, extension: string): string {
  return `长录屏_${stamp}_${String(index).padStart(3, '0')}.${extension}`
}

export function computeRecorderElapsedMs(input: {
  startedAtMs: number
  pausedAtMs: number | null
  pausedAccumMs: number
  nowMs: number
}): number {
  if (!input.startedAtMs) return 0
  const end = input.pausedAtMs ?? input.nowMs
  return Math.max(0, end - input.startedAtMs - input.pausedAccumMs)
}

export function freeDiskBytes(targetDir: string): number {
  try {
    const stats = statfsSync(targetDir)
    return Number(stats.bavail) * Number(stats.bsize)
  } catch {
    return Number.POSITIVE_INFINITY
  }
}

function settingsPath(): string {
  return path.join(app.getPath('userData'), 'screen-recorder-settings.json')
}

function defaultSettings(): ScreenRecorderSettings {
  return {
    outputDir: defaultRecorderOutputDir(),
    segmentMinutes: RECORDER_SEGMENT_MINUTES_DEFAULT,
    fps: 10,
    resolution: '1080p',
    captureAudio: true,
  }
}

function readSettings(): ScreenRecorderSettings {
  if (settingsCache) return settingsCache
  const defaults = defaultSettings()
  try {
    const raw = JSON.parse(readFileSync(settingsPath(), 'utf8'))
    settingsCache = sanitizeRecorderSettings(raw, defaults)
  } catch {
    settingsCache = defaults
  }
  return settingsCache
}

function writeSettings(next: ScreenRecorderSettings): void {
  settingsCache = next
  try {
    mkdirSync(path.dirname(settingsPath()), { recursive: true })
    writeFileSync(settingsPath(), JSON.stringify(next, null, 2), 'utf8')
  } catch (error) {
    writeBackendLog(`[screen-recorder] settings write failed: ${error instanceof Error ? error.message : String(error)}\n`)
  }
}

function screenPermissionStatus(): string {
  if (process.platform !== 'darwin') return 'not_required'
  try {
    return systemPreferences.getMediaAccessStatus('screen')
  } catch {
    return 'unknown'
  }
}

function elapsedNow(): number {
  return computeRecorderElapsedMs({ startedAtMs, pausedAtMs, pausedAccumMs, nowMs: Date.now() })
}

export function buildScreenRecorderStatus(): ScreenRecorderStatus {
  const settings = readSettings()
  const freeBytes = freeDiskBytes(settings.outputDir)
  const elapsedMs = elapsedNow()
  const currentSegmentElapsedSeconds =
    currentState === 'recording' || currentState === 'paused'
      ? Math.max(0, elapsedMs - segmentStartElapsedMs) / 1000
      : 0
  return {
    platform: process.platform,
    supported: isRecorderPlatformSupported(),
    state: currentState,
    startedAt: startedAtMs ? new Date(startedAtMs).toISOString() : null,
    elapsedSeconds: elapsedMs / 1000,
    currentSegmentElapsedSeconds,
    settings,
    segments: segments.map(segment => ({ ...segment })),
    message: noticeMessage,
    error: errorMessage,
    permission: { screen: screenPermissionStatus() },
    disk: {
      freeBytes,
      low: freeBytes < RECORDER_MIN_FREE_BYTES,
      critical: freeBytes < RECORDER_CRITICAL_FREE_BYTES,
    },
  }
}

function emitStatus(): void {
  broadcastToRenderer('xcagi:screen-recorder-status', buildScreenRecorderStatus())
}

function activeRecorderState(): ScreenRecorderState {
  return currentState
}

function result(ok: boolean, extra: { error?: string; message?: string } = {}): ScreenRecorderResult {
  return { ok, ...extra, status: buildScreenRecorderStatus() }
}

function setError(message: string): void {
  errorMessage = message
}

function resetSession(): void {
  startedAtMs = 0
  pausedAtMs = null
  pausedAccumMs = 0
  segmentStartElapsedMs = 0
  segments = []
  errorMessage = ''
  noticeMessage = ''
  sessionStamp = localStamp(new Date())
  chunkIndex = 0
  chunkPath = ''
  chunkStartedAt = ''
  chunkStartElapsedMs = 0
  pendingWindowsFinalize = Promise.resolve()
  void closeChunkStream()
}

function localStamp(date: Date): string {
  const pad = (value: number) => String(value).padStart(2, '0')
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}_${pad(date.getHours())}-${pad(date.getMinutes())}-${pad(date.getSeconds())}`
}

function startDiskWatch(): void {
  stopDiskWatch()
  diskTimer = setInterval(() => {
    if (currentState !== 'recording' && currentState !== 'paused') return
    const free = freeDiskBytes(readSettings().outputDir)
    if (free < RECORDER_CRITICAL_FREE_BYTES) {
      void autoStopForLowDisk('磁盘可用空间不足 512 MB，已自动停止长录屏。')
      return
    }
    if (free < RECORDER_MIN_FREE_BYTES && !noticeMessage) {
      noticeMessage = '磁盘可用空间低于 2 GB，请及时清理或停止录制。'
      emitStatus()
    }
  }, RECORDER_DISK_POLL_MS)
  diskTimer.unref?.()
}

function stopDiskWatch(): void {
  if (diskTimer) {
    clearInterval(diskTimer)
    diskTimer = null
  }
}

async function autoStopForLowDisk(message: string): Promise<void> {
  if (currentState !== 'recording' && currentState !== 'paused') return
  setError(message)
  await stopRecorderInternal()
}

// ---------- macOS 原生 ScreenCaptureKit 助手 ----------

function nativeSourcePath(): string {
  const candidates = [
    path.join(process.resourcesPath || '', 'native', 'screen-recorder.swift'),
    path.join(__dirname, '..', 'native', 'screen-recorder.swift'),
  ]
  return candidates.find(candidate => candidate && existsSync(candidate)) || candidates[1]
}

async function resolveNativeBinary(): Promise<string> {
  if (nativeBuildPromise) return nativeBuildPromise
  nativeBuildPromise = (async () => {
    const source = nativeSourcePath()
    const outDir = path.join(app.getPath('userData'), 'native-bin')
    const dest = path.join(outDir, 'screen-recorder')
    if (!existsSync(source)) throw new Error('缺少长录屏原生助手源码，请更新桌面端资源')
    mkdirSync(outDir, { recursive: true })
    const sourceTime = statSync(source).mtimeMs
    const binaryTime = existsSync(dest) ? statSync(dest).mtimeMs : 0
    if (!binaryTime || sourceTime > binaryTime) {
      const tmp = `${dest}.tmp`
      try {
        await execFileAsync('swiftc', ['-parse-as-library', '-O', source, '-o', tmp], { timeout: 180_000 })
      } catch (error) {
        const code = (error as NodeJS.ErrnoException)?.code
        if (code === 'ENOENT') throw new Error('长录屏需要 Xcode 命令行工具：请在终端执行 xcode-select --install 后重试')
        throw new Error(`长录屏原生助手编译失败：${error instanceof Error ? error.message : String(error)}`)
      }
      renameSync(tmp, dest)
    }
    return dest
  })().finally(() => { nativeBuildPromise = null })
  return nativeBuildPromise
}

function writeNativeCommand(payload: Record<string, unknown>): void {
  if (!nativeChild || nativeChild.killed || !nativeChild.stdin.writable) return
  nativeChild.stdin.write(`${JSON.stringify(payload)}\n`)
}

function handleNativeEvent(event: Record<string, unknown>): void {
  const type = String(event.event || '')
  if (type === 'started') {
    currentState = 'recording'
    startedAtMs = Date.now()
    segmentStartElapsedMs = 0
    emitStatus()
    return
  }
  if (type === 'segment-start') {
    segmentStartElapsedMs = elapsedNow()
    emitStatus()
    return
  }
  if (type === 'segment') {
    const segment: ScreenRecorderSegment = {
      index: Number(event.index) || 0,
      path: String(event.path || ''),
      startedAt: String(event.startedAt || ''),
      endedAt: String(event.endedAt || ''),
      durationSeconds: Number(event.durationSeconds) || 0,
      bytes: Number(event.bytes) || 0,
      status: String(event.status || 'ok'),
    }
    const existing = segments.findIndex(item => item.index === segment.index)
    if (existing >= 0) segments[existing] = segment
    else segments.push(segment)
    segments.sort((a, b) => a.index - b.index)
    emitStatus()
    return
  }
  if (type === 'paused') {
    emitStatus()
    return
  }
  if (type === 'resumed') {
    emitStatus()
    return
  }
  if (type === 'stopped') {
    if (Array.isArray(event.segments)) {
      segments = (event.segments as Array<Record<string, unknown>>).map(item => ({
        index: Number(item.index) || 0,
        path: String(item.path || ''),
        startedAt: String(item.startedAt || ''),
        endedAt: String(item.endedAt || ''),
        durationSeconds: Number(item.durationSeconds) || 0,
        bytes: Number(item.bytes) || 0,
        status: String(item.status || 'ok'),
      }))
    }
    const waiter = nativeStopWaiter
    nativeStopWaiter = null
    waiter?.()
    return
  }
  if (type === 'error') {
    const message = String(event.message || '长录屏失败')
    if (currentState === 'starting') {
      setError(message)
      const waiter = nativeStopWaiter
      nativeStopWaiter = null
      waiter?.()
    } else {
      failSession(message)
    }
  }
}

async function startMacNative(): Promise<void> {
  const binary = await resolveNativeBinary()
  const child = spawn(binary, [], { stdio: ['pipe', 'pipe', 'pipe'] })
  nativeChild = child
  const lines = readline.createInterface({ input: child.stdout })
  await new Promise<void>((resolve, reject) => {
    let settled = false
    const settleStart = (error?: Error) => {
      if (settled) return
      settled = true
      if (error) reject(error)
      else resolve()
    }
    const timeout = setTimeout(() => settleStart(new Error('长录屏启动超时，请检查系统录屏权限')), 15_000)
    const finishStart = (error?: Error) => {
      clearTimeout(timeout)
      settleStart(error)
    }
    lines.on('line', line => {
      let event: Record<string, unknown>
      try {
        event = JSON.parse(line) as Record<string, unknown>
      } catch {
        return
      }
      if (event.event === 'started') {
        handleNativeEvent(event)
        finishStart()
        return
      }
      if (event.event === 'error' && !settled) {
        handleNativeEvent(event)
        finishStart(new Error(String(event.message || '长录屏启动失败')))
        return
      }
      handleNativeEvent(event)
    })
    child.stderr.on('data', chunk => {
      writeBackendLog(`[screen-recorder] ${String(chunk).slice(0, 400)}\n`)
    })
    child.on('error', error => {
      finishStart(new Error(`长录屏助手启动失败：${error.message}`))
    })
    child.on('exit', (code, signal) => {
      if (nativeChild === child) nativeChild = null
      lines.close()
      const reason = `长录屏助手意外退出（${code ?? signal ?? '未知'}）`
      if (!settled) {
        finishStart(new Error(reason))
        return
      }
      if (currentState === 'recording' || currentState === 'paused' || currentState === 'starting') {
        failSession(`${reason}，已写入的分段仍保留`)
      } else {
        const waiter = nativeStopWaiter
        nativeStopWaiter = null
        waiter?.()
      }
    })
    const payload = {
      cmd: 'start',
      outputDir: readSettings().outputDir,
      segmentSeconds: readSettings().segmentMinutes * 60,
      fps: readSettings().fps,
      height: resolutionTargetHeight(readSettings().resolution),
      captureAudio: readSettings().captureAudio,
    }
    child.stdin.write(`${JSON.stringify(payload)}\n`)
  })
}

// ---------- Windows Electron loopback + MediaRecorder ----------

function recorderWindowHtml(): string {
  const candidates = [
    path.join(__dirname, 'screen-recorder.html'),
    path.join(__dirname, '..', 'resources', 'screen-recorder.html'),
  ]
  return candidates.find(candidate => existsSync(candidate)) || candidates[0]
}

function recorderWindowPreload(): string {
  return path.join(__dirname, 'recorder-window-preload.js')
}

function configureWindowsRecorderSession(): void {
  if (windowsSessionConfigured) return
  windowsSessionConfigured = true
  const ses = session.fromPartition(RECORDER_PARTITION)
  ses.setDisplayMediaRequestHandler(async (request, callback) => {
    try {
      const win = recorderWindow
      if (!win || win.isDestroyed() || request.frame !== win.webContents.mainFrame) {
        callback(null)
        return
      }
      const sources = await desktopCapturer.getSources({ types: ['screen'], thumbnailSize: { width: 1, height: 1 } })
      const primary = screen.getPrimaryDisplay()
      const source = sources.find(item => item.display_id === String(primary.id)) || sources[0]
      if (!source) {
        callback(null)
        return
      }
      const streams: Electron.Streams = { video: source }
      if (windowsCaptureAudio) streams.audio = 'loopback'
      callback(streams)
    } catch {
      callback(null)
    }
  })
  ses.setPermissionRequestHandler((webContents, permission, callback) => {
    const win = recorderWindow
    callback(Boolean(win && !win.isDestroyed() && webContents === win.webContents && (permission === 'media' || permission === 'display-capture')))
  })
  ses.setPermissionCheckHandler((webContents, permission) => {
    const win = recorderWindow
    return Boolean(webContents && win && !win.isDestroyed() && webContents === win.webContents && (permission === 'media' || permission === 'display-capture'))
  })
}

function windowVideoBitsPerSecond(): number {
  const settings = readSettings()
  const primary = screen.getPrimaryDisplay()
  const scale = Number(primary.scaleFactor) || 1
  const pixelHeight = Math.round(primary.size.height * scale)
  const targetHeight = resolutionTargetHeight(settings.resolution)
  const height = targetHeight > 0 && targetHeight < pixelHeight ? targetHeight : pixelHeight
  const width = Math.round((primary.size.width * scale * height) / Math.max(1, pixelHeight))
  return Math.max(800_000, Math.round(width * height * settings.fps * 0.09))
}

async function startWindowsLoopback(): Promise<void> {
  configureWindowsRecorderSession()
  const settings = readSettings()
  windowsCaptureAudio = settings.captureAudio
  const win = new BrowserWindow({
    show: false,
    skipTaskbar: true,
    width: 320,
    height: 240,
    title: 'XCAGI 长录屏',
    webPreferences: {
      partition: RECORDER_PARTITION,
      preload: recorderWindowPreload(),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
      backgroundThrottling: false,
    },
  })
  win.setMenu(null)
  recorderWindow = win
  win.on('closed', () => {
    if (recorderWindow === win) recorderWindow = null
    void closeChunkStream()
    if (currentState === 'recording' || currentState === 'paused' || currentState === 'starting') {
      failSession('录屏窗口已关闭，录制已停止')
    }
    const waiter = recorderStopWaiter
    recorderStopWaiter = null
    waiter?.()
  })
  const ready = new Promise<void>((resolve, reject) => {
    const timeout = setTimeout(() => reject(new Error('录屏窗口加载超时')), 12_000)
    recorderReadyWaiter = () => {
      clearTimeout(timeout)
      recorderReadyWaiter = null
      resolve()
    }
  })
  await win.loadFile(recorderWindowHtml())
  await ready
  const config = {
    segmentSeconds: settings.segmentMinutes * 60,
    fps: settings.fps,
    targetHeight: resolutionTargetHeight(settings.resolution),
    captureAudio: settings.captureAudio,
    videoBitsPerSecond: windowVideoBitsPerSecond(),
    audioBitsPerSecond: 128_000,
  }
  const started = new Promise<void>((resolve, reject) => {
    const timeout = setTimeout(() => reject(new Error('系统屏幕采集启动超时')), 15_000)
    const finish = (error?: Error) => {
      clearTimeout(timeout)
      if (error) reject(error)
      else resolve()
    }
    recorderStartWaiter = finish
  })
  try {
    await win.webContents.executeJavaScript(`window.__xcagiRecorderStart(${JSON.stringify(config)})`, true)
  } catch (error) {
    const waiter = recorderStartWaiter
    recorderStartWaiter = null
    waiter?.(new Error(`无法启动屏幕采集：${error instanceof Error ? error.message : String(error)}`))
  }
  await started
}

function recorderWindowSenderIsValid(event: Electron.IpcMainEvent): boolean {
  const win = recorderWindow
  return Boolean(win && !win.isDestroyed() && event.sender === win.webContents)
}

export function registerScreenRecorderWindowIpc(): void {
  if (recorderWindowIpcRegistered) return
  recorderWindowIpcRegistered = true
  ipcMain.on('xcagi:recorder-window-ready', event => {
    if (!recorderWindowSenderIsValid(event)) return
    recorderReadyWaiter?.()
  })
  ipcMain.on('xcagi:recorder-window-started', event => {
    if (!recorderWindowSenderIsValid(event)) return
    currentState = 'recording'
    startedAtMs = Date.now()
    segmentStartElapsedMs = 0
    const waiter = recorderStartWaiter
    recorderStartWaiter = null
    waiter?.()
    emitStatus()
  })
  ipcMain.on('xcagi:recorder-window-failed', (event, message: unknown) => {
    if (!recorderWindowSenderIsValid(event)) return
    const text = String(message || '无法开始采集屏幕与系统声音')
    if (currentState === 'starting') {
      setError(text)
      const waiter = recorderStartWaiter
      recorderStartWaiter = null
      waiter?.(new Error(text))
      return
    }
    failSession(text)
  })
  ipcMain.on('xcagi:recorder-window-chunk', (event, payload: unknown) => {
    if (!recorderWindowSenderIsValid(event)) return
    handleWindowsChunk(payload as RecorderChunkPayload)
  })
  ipcMain.on('xcagi:recorder-window-segment-start', (event) => {
    if (!recorderWindowSenderIsValid(event)) return
    segmentStartElapsedMs = elapsedNow()
    emitStatus()
  })
  ipcMain.on('xcagi:recorder-window-stopped', event => {
    if (!recorderWindowSenderIsValid(event)) return
    void closeChunkStream()
    const win = recorderWindow
    recorderWindow = null
    if (win && !win.isDestroyed()) win.destroy()
    const waiter = recorderStopWaiter
    recorderStopWaiter = null
    waiter?.()
  })
}

type RecorderChunkData = ArrayBuffer | ArrayBufferView

interface RecorderChunkPayload {
  index?: unknown
  final?: unknown
  data?: RecorderChunkData
  durationSeconds?: unknown
}

function handleWindowsChunk(payload: RecorderChunkPayload): void {
  const index = Math.max(1, Math.floor(Number(payload.index) || 1))
  if (payload.final) {
    const duration = Math.max(0, Number(payload.durationSeconds) || 0)
    const finalPath = chunkPath
    const startedAt = chunkStartedAt
    const stream = chunkStream
    chunkStream = null
    if (chunkPath === finalPath) {
      chunkPath = ''
      chunkStartedAt = ''
    }
    const closed = stream
      ? new Promise<void>(resolve => {
          const done = () => resolve()
          stream.once('finish', done)
          stream.once('error', done)
          try {
            stream.end()
          } catch {
            resolve()
          }
        })
      : Promise.resolve()
    pendingWindowsFinalize = pendingWindowsFinalize.then(async () => {
      await closed
      if (!finalPath) return
      let bytes = 0
      try {
        bytes = statSync(finalPath).size
      } catch {
        /* 文件可能已被外部移动 */
      }
      const segment: ScreenRecorderSegment = {
        index,
        path: finalPath,
        startedAt,
        endedAt: new Date().toISOString(),
        durationSeconds: duration,
        bytes,
        status: 'ok',
      }
      const existing = segments.findIndex(item => item.index === index)
      if (existing >= 0) segments[existing] = segment
      else segments.push(segment)
      segments.sort((a, b) => a.index - b.index)
      emitStatus()
    })
    return
  }
  const data = payload.data
  if (!data) return
  let bytes: Uint8Array
  if (data instanceof ArrayBuffer) bytes = new Uint8Array(data)
  else if (ArrayBuffer.isView(data)) bytes = new Uint8Array(data.buffer, data.byteOffset, data.byteLength)
  else return
  if (chunkIndex !== index || !chunkStream) {
    void closeChunkStream()
    if (!sessionStamp) sessionStamp = localStamp(new Date())
    chunkIndex = index
    const outDir = readSettings().outputDir
    try {
      mkdirSync(outDir, { recursive: true })
    } catch {
      /* createWriteStream 会报告明确错误 */
    }
    chunkPath = path.join(outDir, recorderSegmentFileName(sessionStamp, index, 'webm'))
    chunkStartedAt = new Date().toISOString()
    const stream = createWriteStream(chunkPath)
    stream.on('error', error => {
      failSession(`写入录屏分段失败：${error.message}`)
    })
    chunkStream = stream
    emitStatus()
  }
  if (!chunkStream) return
  if (bytes.byteLength > 0) chunkStream.write(Buffer.from(bytes))
}

function closeChunkStream(): Promise<void> {
  const stream = chunkStream
  chunkStream = null
  if (!stream) return Promise.resolve()
  return new Promise(resolve => {
    const done = () => resolve()
    stream.once('finish', done)
    stream.once('error', done)
    try {
      stream.end()
    } catch {
      resolve()
    }
  })
}

// ---------- 会话生命周期 ----------

async function failSession(message: string): Promise<void> {
  if (currentState === 'idle' || currentState === 'stopping') {
    setError(message)
    emitStatus()
    return
  }
  setError(message)
  stopDiskWatch()
  if (nativeChild) {
    try {
      nativeChild.stdin.write(`${JSON.stringify({ cmd: 'stop' })}\n`)
    } catch {
      /* 忽略 */
    }
    const child = nativeChild
    nativeChild = null
    setTimeout(() => {
      try {
        if (!child.killed) child.kill('SIGTERM')
      } catch {
        /* 忽略 */
      }
    }, 3000).unref?.()
  }
  if (recorderWindow && !recorderWindow.isDestroyed()) {
    try {
      recorderWindow.webContents.send('xcagi:recorder-window-stop')
    } catch {
      /* 忽略 */
    }
  }
  void closeChunkStream()
  currentState = 'idle'
  startedAtMs = 0
  pausedAtMs = null
  pausedAccumMs = 0
  emitStatus()
}

async function stopRecorderInternal(): Promise<void> {
  if (currentState === 'idle' || currentState === 'stopping') return
  const wasPaused = currentState === 'paused'
  if (wasPaused && pausedAtMs) {
    pausedAccumMs += Date.now() - pausedAtMs
    pausedAtMs = null
  }
  currentState = 'stopping'
  stopDiskWatch()
  emitStatus()
  if (process.platform === 'darwin') {
    const child = nativeChild
    if (child) {
      const stopped = new Promise<void>(resolve => {
        const timeout = setTimeout(() => {
          nativeStopWaiter = null
          resolve()
        }, RECORDER_STOP_TIMEOUT_MS)
        nativeStopWaiter = () => {
          clearTimeout(timeout)
          resolve()
        }
      })
      writeNativeCommand({ cmd: 'stop' })
      await stopped
      setTimeout(() => {
        try {
          if (nativeChild === child && !child.killed) child.kill('SIGTERM')
        } catch {
          /* 忽略 */
        }
      }, 4000).unref?.()
    }
  } else if (process.platform === 'win32') {
    const win = recorderWindow
    if (win && !win.isDestroyed()) {
      const stopped = new Promise<void>(resolve => {
        const timeout = setTimeout(() => {
          recorderStopWaiter = null
          resolve()
        }, RECORDER_STOP_TIMEOUT_MS)
        recorderStopWaiter = () => {
          clearTimeout(timeout)
          resolve()
        }
      })
      win.webContents.send('xcagi:recorder-window-stop')
      await stopped
      if (recorderWindow && !recorderWindow.isDestroyed()) recorderWindow.destroy()
      recorderWindow = null
    }
    await pendingWindowsFinalize
    await closeChunkStream()
  }
  currentState = 'idle'
  startedAtMs = 0
  pausedAtMs = null
  pausedAccumMs = 0
  noticeMessage = ''
  emitStatus()
}

export async function startRecorder(payload?: unknown): Promise<ScreenRecorderResult> {
  if (currentState !== 'idle') return result(false, { error: '当前已有长录屏任务在进行' })
  if (!isRecorderPlatformSupported()) {
    return result(false, { error: '长录屏仅支持 Windows 与 macOS 桌面端' })
  }
  const current = readSettings()
  const input = payload && typeof payload === 'object' ? (payload as Record<string, unknown>) : {}
  const next = sanitizeRecorderSettings({ ...current, ...input }, current)
  writeSettings(next)
  try {
    mkdirSync(next.outputDir, { recursive: true })
  } catch (error) {
    return result(false, { error: `无法创建保存目录：${error instanceof Error ? error.message : String(error)}` })
  }
  if (freeDiskBytes(next.outputDir) < RECORDER_MIN_FREE_BYTES) {
    return result(false, { error: '磁盘可用空间不足 2 GB，无法开始长录屏。请清理磁盘或更换保存目录。' })
  }
  resetSession()
  currentState = 'starting'
  emitStatus()
  try {
    if (process.platform === 'darwin') {
      await startMacNative()
    } else {
      await startWindowsLoopback()
    }
    if (activeRecorderState() !== 'recording') {
      currentState = 'recording'
      startedAtMs = Date.now()
      segmentStartElapsedMs = 0
    }
    noticeMessage = next.captureAudio ? '正在录制整块屏幕与系统声音（不采集麦克风）' : '正在录制整块屏幕（已关闭系统声音）'
    startDiskWatch()
    emitStatus()
    return result(true)
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error)
    setError(message)
    await cleanupFailedStart()
    emitStatus()
    return result(false, { error: message })
  }
}

async function cleanupFailedStart(): Promise<void> {
  stopDiskWatch()
  if (nativeChild) {
    try {
      nativeChild.stdin.write(`${JSON.stringify({ cmd: 'stop' })}\n`)
    } catch {
      /* 忽略 */
    }
    const child = nativeChild
    nativeChild = null
    setTimeout(() => {
      try {
        if (!child.killed) child.kill('SIGTERM')
      } catch {
        /* 忽略 */
      }
    }, 2000).unref?.()
  }
  if (recorderWindow && !recorderWindow.isDestroyed()) {
    recorderWindow.destroy()
  }
  recorderWindow = null
  void closeChunkStream()
  currentState = 'idle'
  startedAtMs = 0
  pausedAtMs = null
  pausedAccumMs = 0
}

export function pauseRecorder(): ScreenRecorderResult {
  if (currentState !== 'recording') return result(false, { error: '当前没有正在进行的录制' })
  currentState = 'paused'
  pausedAtMs = Date.now()
  if (process.platform === 'darwin') writeNativeCommand({ cmd: 'pause' })
  else if (process.platform === 'win32') recorderWindow?.webContents.send('xcagi:recorder-window-pause')
  emitStatus()
  return result(true)
}

export function resumeRecorder(): ScreenRecorderResult {
  if (currentState !== 'paused') return result(false, { error: '当前没有已暂停的录制' })
  if (pausedAtMs) pausedAccumMs += Date.now() - pausedAtMs
  pausedAtMs = null
  currentState = 'recording'
  if (process.platform === 'darwin') writeNativeCommand({ cmd: 'resume' })
  else if (process.platform === 'win32') recorderWindow?.webContents.send('xcagi:recorder-window-resume')
  emitStatus()
  return result(true)
}

export async function stopRecorder(): Promise<ScreenRecorderResult> {
  if (currentState === 'idle' || currentState === 'stopping') return result(true)
  await stopRecorderInternal()
  return result(true)
}

export async function updateRecorderSettings(payload: unknown): Promise<ScreenRecorderResult> {
  if (currentState !== 'idle') return result(false, { error: '请先停止录制再修改设置' })
  const current = readSettings()
  const input = payload && typeof payload === 'object' ? (payload as Record<string, unknown>) : {}
  const next = sanitizeRecorderSettings({ ...current, ...input }, current)
  writeSettings(next)
  emitStatus()
  return result(true)
}

export async function chooseRecorderOutputDir(): Promise<ScreenRecorderResult> {
  if (currentState !== 'idle') return result(false, { error: '请先停止录制再更换保存目录' })
  const parent = recorderWindow?.isDestroyed() === false ? recorderWindow : undefined
  const options: Electron.OpenDialogOptions = {
    title: '选择长录屏保存目录',
    defaultPath: readSettings().outputDir,
    properties: ['openDirectory', 'createDirectory'],
  }
  const picked = parent ? await dialog.showOpenDialog(parent, options) : await dialog.showOpenDialog(options)
  if (picked.canceled || !picked.filePaths[0]) return result(true, { message: '已取消选择' })
  const next = sanitizeRecorderSettings({ ...readSettings(), outputDir: picked.filePaths[0] }, readSettings())
  writeSettings(next)
  emitStatus()
  return result(true)
}

export async function openRecorderOutputDir(): Promise<ScreenRecorderResult> {
  const dir = readSettings().outputDir
  try {
    mkdirSync(dir, { recursive: true })
  } catch {
    /* 打开失败由 shell 返回 */
  }
  const error = await shell.openPath(dir)
  return result(!error, error ? { error } : {})
}

export async function openRecorderPermissionSettings(): Promise<ScreenRecorderResult> {
  if (process.platform !== 'darwin') return result(true)
  try {
    await shell.openExternal('x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture')
    return result(true)
  } catch (error) {
    return result(false, { error: error instanceof Error ? error.message : String(error) })
  }
}

export async function handleScreenRecorderAction(action: string, payload?: unknown): Promise<ScreenRecorderResult> {
  switch (action) {
    case 'status':
      return result(true)
    case 'start':
      return startRecorder(payload)
    case 'pause':
      return pauseRecorder()
    case 'resume':
      return resumeRecorder()
    case 'stop':
      return stopRecorder()
    case 'update-settings':
      return updateRecorderSettings(payload)
    case 'choose-output-dir':
      return chooseRecorderOutputDir()
    case 'open-output-dir':
      return openRecorderOutputDir()
    case 'open-permission-settings':
      return openRecorderPermissionSettings()
    default:
      return result(false, { error: `未知操作：${action}` })
  }
}

let shutdownPromise: Promise<void> | null = null

/** 退出前收尾：先请求正常结束并落盘当前分段，超时后强制终止子进程。 */
export async function shutdownScreenRecorder(): Promise<void> {
  if (shutdownPromise) return shutdownPromise
  shutdownPromise = (async () => {
    stopDiskWatch()
    if (currentState === 'recording' || currentState === 'paused') {
      try {
        await stopRecorderInternal()
      } catch {
        /* 退出收尾不阻塞主流程 */
      }
    }
    if (nativeChild) {
      const child = nativeChild
      nativeChild = null
      try {
        child.stdin.write(`${JSON.stringify({ cmd: 'stop' })}\n`)
      } catch {
        /* 忽略 */
      }
      setTimeout(() => {
        try {
          if (!child.killed) child.kill('SIGKILL')
        } catch {
          /* 忽略 */
        }
      }, 4000).unref?.()
    }
    if (recorderWindow && !recorderWindow.isDestroyed()) {
      try {
        recorderWindow.webContents.send('xcagi:recorder-window-stop')
      } catch {
        /* 忽略 */
      }
      setTimeout(() => {
        try {
          if (recorderWindow && !recorderWindow.isDestroyed()) recorderWindow.destroy()
        } catch {
          /* 忽略 */
        }
      }, 4000).unref?.()
    }
    await pendingWindowsFinalize
    await closeChunkStream()
  })().finally(() => {
    shutdownPromise = null
  })
  return shutdownPromise
}

export const __screenRecorderTestOnly = {
  reset(): void {
    currentState = 'idle'
    settingsCache = null
    startedAtMs = 0
    pausedAtMs = null
    pausedAccumMs = 0
    segmentStartElapsedMs = 0
    segments = []
    errorMessage = ''
    noticeMessage = ''
    nativeChild = null
    nativeBuildPromise = null
    nativeStopWaiter = null
    recorderWindow = null
    recorderReadyWaiter = null
    recorderStopWaiter = null
    recorderStartWaiter = null
    shutdownPromise = null
    recorderWindowIpcRegistered = false
    windowsSessionConfigured = false
    diskTimer = null
    chunkStream = null
    chunkIndex = 0
    chunkPath = ''
    chunkStartedAt = ''
    chunkStartElapsedMs = 0
    pendingWindowsFinalize = Promise.resolve()
    sessionStamp = ''
    windowsCaptureAudio = true
  },
  setStateForTest(next: ScreenRecorderState): void {
    currentState = next
  },
  setNativeChildForTest(child: ChildProcessWithoutNullStreams | null): void {
    nativeChild = child
  },
  setNativeBuildPromiseForTest(promise: Promise<string> | null): void {
    nativeBuildPromise = promise
  },
  getChunkState(): { index: number; path: string; startedAt: string } {
    return { index: chunkIndex, path: chunkPath, startedAt: chunkStartedAt }
  },
  awaitPendingWindowsFinalize(): Promise<void> {
    return pendingWindowsFinalize
  },
  isPackaged: isDesktopPackaged,
  handleNativeEvent,
  handleWindowsChunk,
  nativeSourcePath,
  recorderWindowHtml,
}
