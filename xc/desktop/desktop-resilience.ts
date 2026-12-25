import { app, crashReporter, dialog } from 'electron'
import fs from 'node:fs'
import path from 'node:path'
import { randomUUID } from 'node:crypto'
import {
  downloadUpdate,
  isForceUpgradeRequired,
  readLocalProductVersion,
} from './updater'
import { assertSelfUpdateInstallSupported, installUpdate } from './desktop-install-update'

type WriteLog = (line: string) => void
type BeforeInstall = NonNullable<Parameters<typeof installUpdate>[0]>
type OnInstallFailed = NonNullable<Parameters<typeof installUpdate>[1]>
type PrepareQuit = NonNullable<Parameters<typeof installUpdate>[2]>

interface CrashReportingOptions {
  port: number
  writeLog: WriteLog
}

interface ForceUpgradeOptions {
  appName: string
  writeLog: WriteLog
  beforeInstall: BeforeInstall
  onInstallFailed: OnInstallFailed
  prepareQuit: PrepareQuit
}

// Match the local backend's per-dump limit before allocating or uploading.
const MAX_CRASH_DUMP_BYTES = 20 * 1024 * 1024

async function readCrashDump(filePath: string) {
  const file = await fs.promises.open(filePath, 'r')
  try {
    const stat = await file.stat()
    if (!stat.isFile() || stat.size > MAX_CRASH_DUMP_BYTES) {
      throw new Error('crash dump is not a regular file or exceeds 20 MiB')
    }
    // One extra byte detects growth without permitting an unbounded read.
    const buffer = Buffer.alloc(stat.size + 1)
    let offset = 0
    while (offset < buffer.length) {
      const { bytesRead } = await file.read(buffer, offset, buffer.length - offset, offset)
      if (bytesRead === 0) break
      offset += bytesRead
    }
    if (offset !== stat.size) throw new Error('crash dump changed while reading')
    return buffer.subarray(0, offset)
  } finally {
    await file.close()
  }
}

export async function uploadCrashReports(options: CrashReportingOptions): Promise<void> {
  try {
    const crashDir = app.getPath('crashDumps')
    const entries = await fs.promises.readdir(crashDir, { withFileTypes: true })
    // Crashpad 会在同目录写入 metadata / settings 等非转储文件；只上报真实 minidump。
    const pending = entries.filter(
      entry => entry.isFile()
        && entry.name.toLowerCase().endsWith('.dmp')
        && !entry.name.endsWith('.uploaded')
        && !entry.name.endsWith('.uploading'),
    )
    if (!pending.length) return

    const markerDir = path.join(crashDir, '.uploaded-markers')
    await fs.promises.mkdir(markerDir, { recursive: true })
    for (const entry of pending) {
      const filePath = path.join(crashDir, entry.name)
      const markerPath = path.join(markerDir, `${entry.name}.ok`)
      if (fs.existsSync(markerPath)) continue
      try {
        const stat = await fs.promises.stat(filePath)
        if (!stat.isFile() || stat.size === 0) continue
        const fileBuffer = await readCrashDump(filePath)
        const formData = new FormData()
        formData.append('minidump', new Blob([fileBuffer]), entry.name)
        const response = await fetch(
          `http://127.0.0.1:${options.port}/api/desktop/crash-report`,
          {
            method: 'POST',
            // 本机桌面调用无浏览器 CSRF Cookie；路由层仍校验桌面模式与回环来源。
            headers: { 'X-XCAGI-Desktop-Local': '1' },
            body: formData,
            signal: AbortSignal.timeout(10_000),
          },
        )
        if (!response.ok || response.status === 204) {
          throw new Error(`crash upload did not confirm persistence: HTTP ${response.status}`)
        }
        const receipt = await response.json() as { saved?: unknown; files?: unknown } | null
        if (receipt?.saved !== true || !Array.isArray(receipt.files) ||
            receipt.files.length !== 1 || typeof receipt.files[0] !== 'string' ||
            !receipt.files[0].trim()) {
          throw new Error('crash upload missing a saved-file receipt')
        }
        await fs.promises.writeFile(markerPath, new Date().toISOString(), 'utf8')
        options.writeLog(`[crash] uploaded ${entry.name} to backend\n`)
      } catch {
        options.writeLog(`[crash] upload failed for ${entry.name}, will retry next startup\n`)
      }
    }
  } catch {
    // crash directory is optional until Electron creates it
  }
}

async function sendJsCrashReport(
  options: CrashReportingOptions,
  payload: { type: string; error: string; stack?: string; source?: string },
): Promise<void> {
  try {
    await fetch(`http://127.0.0.1:${options.port}/api/desktop/crash-report`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        // 本机桌面调用无浏览器 CSRF Cookie；路由层仍校验桌面模式与回环来源。
        'X-XCAGI-Desktop-Local': '1',
      },
      body: JSON.stringify({
        ...payload,
        ts: new Date().toISOString(),
        appVersion: readLocalProductVersion(),
        toolchainVersion: app.getVersion(),
      }),
      signal: AbortSignal.timeout(5_000),
    })
  } catch {
    // the backend may be unavailable during startup or shutdown
  }
}

interface SessionLifetime {
  pid: number
  startedAt: string
  clean: boolean
  reason?: string
}

function sessionLifetimePath(userData: string): string {
  return path.join(userData, 'session-lifecycle.json')
}

function readSessionLifetime(userData: string): Partial<SessionLifetime> | null {
  try {
    const parsed = JSON.parse(fs.readFileSync(sessionLifetimePath(userData), 'utf8')) as Partial<SessionLifetime>
    return parsed && typeof parsed === 'object' ? parsed : null
  } catch {
    return null
  }
}

// Diagnostic state is not a business/rollback receipt. Its failure must not abort startup or shutdown.
function writeSessionLifetime(userData: string, next: SessionLifetime, writeLog: WriteLog): boolean {
  const target = sessionLifetimePath(userData)
  const temporary = `${target}.${randomUUID()}.tmp`
  try {
    fs.mkdirSync(userData, { recursive: true })
    fs.writeFileSync(temporary, JSON.stringify(next), { flag: 'wx' })
    fs.renameSync(temporary, target)
    return true
  } catch (error) {
    writeLog(`[shutdown] marker failed phase=${next.clean ? 'exit' : 'start'}: ${error instanceof Error ? error.message : String(error)}\n`)
    return false
  } finally {
    try { fs.unlinkSync(temporary) } catch { /* file already renamed or not created */ }
  }
}

/** 启动时如果上次没有干净退出标记，把异常退出写进桌面日志。SIGKILL 只能在下次启动发现。 */
export function recordDesktopProcessStart(userData: string, writeLog: WriteLog): void {
  const previous = readSessionLifetime(userData)
  if (previous && previous.clean === false) {
    writeLog(
      `[shutdown] previous_exit=abnormal pid=${previous.pid ?? 'unknown'} started=${previous.startedAt ?? 'unknown'}\n`,
    )
  }
  const next: SessionLifetime = {
    pid: process.pid,
    startedAt: new Date().toISOString(),
    clean: false,
  }
  writeSessionLifetime(userData, next, writeLog)
}

/** 正常退出或已捕获的信号。已有更具体原因时，before-quit 不再覆盖。 */
export function recordDesktopCleanExit(userData: string, reason: string, writeLog: WriteLog): void {
  const current = readSessionLifetime(userData)
  if (current?.clean === true && current.reason && reason === 'before-quit') {
    writeLog(`[shutdown] reason=${current.reason}\n`)
    return
  }
  const next: SessionLifetime = {
    pid: typeof current?.pid === 'number' ? current.pid : process.pid,
    startedAt: typeof current?.startedAt === 'string' ? current.startedAt : new Date().toISOString(),
    clean: true,
    reason,
  }
  if (writeSessionLifetime(userData, next, writeLog)) writeLog(`[shutdown] reason=${reason}\n`)
}

export function initializeLocalCrashReporting(options: CrashReportingOptions): void {
  try {
    const crashDir = path.join(app.getPath('userData'), 'crash-dumps')
    fs.mkdirSync(crashDir, { recursive: true })
    app.setPath('crashDumps', crashDir)
    crashReporter.start({ uploadToServer: false, compress: true })
    options.writeLog(`[crash] local crash capture enabled dir=${crashDir}\n`)
  } catch (error) {
    options.writeLog(
      `[crash] initialization failed: ${error instanceof Error ? error.message : String(error)}\n`,
    )
  }
  process.on('uncaughtExceptionMonitor', error => {
    options.writeLog(`[crash] main uncaughtException: ${error.stack || error.message}\n`)
    void sendJsCrashReport(options, {
      type: 'uncaughtException',
      error: error.message,
      stack: error.stack,
    })
  })
  process.on('unhandledRejection', reason => {
    const message = reason instanceof Error ? reason.stack || reason.message : String(reason)
    options.writeLog(`[crash] main unhandledRejection: ${message}\n`)
    void sendJsCrashReport(options, {
      type: 'unhandledRejection',
      error: String(reason),
      stack: reason instanceof Error ? reason.stack : undefined,
    })
  })
  setTimeout(() => void uploadCrashReports(options), 30_000)
}

/**
 * 渲染进程错误遥测：复用现有后端 crash-report 通道持久化（后端负责聚合与上报），
 * 避免再造新端点。best-effort，后端不可用则静默丢弃。
 */
export function reportRendererError(
  options: CrashReportingOptions,
  payload: { type: string; error: string; stack?: string; source?: string },
): void {
  void sendJsCrashReport(options, payload)
}

export function createForceUpgradeHandler(options: ForceUpgradeOptions): () => Promise<void> {
  let dialogOpen = false
  return async () => {
    if (!isForceUpgradeRequired() || dialogOpen) return
    dialogOpen = true
    options.writeLog('[force-upgrade] 当前版本低于最低兼容版本，触发强制升级\n')
    try {
      const { response } = await dialog.showMessageBox({
        type: 'warning',
        title: options.appName,
        message: '当前版本过低，需要更新',
        detail:
          '当前使用的 XCAGI 版本已低于最低兼容版本，部分功能可能不可用。\n\n' +
          '请点击「立即更新」下载最新版本，或从官网下载安装包手动更新。',
        buttons: ['立即更新', '退出'],
        defaultId: 0,
        cancelId: 1,
      })
      if (response !== 0) {
        app.quit()
        return
      }
      assertSelfUpdateInstallSupported()
      options.writeLog('[force-upgrade] 用户确认强制升级，开始下载…\n')
      await downloadUpdate()
      options.writeLog('[force-upgrade] 下载完成，准备安装…\n')
      await installUpdate(options.beforeInstall, options.onInstallFailed, options.prepareQuit)
    } catch (error) {
      const message = error instanceof Error ? error.message : String(error)
      options.writeLog(`[force-upgrade] 强制升级失败: ${message}\n`)
      await dialog.showMessageBox({
        type: 'error',
        title: options.appName,
        message: '强制升级失败',
        detail: `${message}\n\n请从官网下载最新安装包手动更新。`,
      })
    } finally {
      dialogOpen = false
    }
  }
}
