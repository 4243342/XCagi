import { liveStudio } from './live-studio'
import { handleScreenRecorderAction, registerScreenRecorderWindowIpc } from './screen-recorder'
import { Notification, app, clipboard, dialog, ipcMain, shell } from 'electron'
import type { IpcMainEvent, IpcMainInvokeEvent } from 'electron'
import { createAdminCenter } from './admin-center'
import { createHmac, randomUUID } from 'node:crypto'
import { desktopWorkspaceToken } from './backend-env'
import fs from 'node:fs'
import { networkInterfaces } from 'node:os'
import { APP_NAME, DEFAULT_PORT, isDesktopPackaged, readPackagedAppVersion } from './desktop-config'
import { desktopRuntime } from './runtime-state'
import { isTrustedIpcSender } from './ipc-sender-guard'
import { broadcastToRenderer, desktopWindowCount, openAuxiliaryWindow, showMainWindow } from './window-manager'
import { desktopAssistantUrl, moveDesktopAssistant, resizeDesktopAssistant } from './desktop-assistant'
import { runBackendMigrationWithRollback, stopBackend, writeBackendLog } from './backend-process'
import {
  captureFullScreenScreenshot,
  consumeReleaseNotes,
  exportSupportBundleInteractive,
  getAutoLaunchEnabled,
  openKellaiDesktop,
  setAutoLaunchEnabled,
} from './app-shell'
import {
  downloadUpdate,
  getUpdateStatus,
  runUpdateCheckWithDirectNet,
} from './updater'
import { cancelPreparedRollback } from './rollback'
import { assertSelfUpdateInstallSupported, getDesktopInstallIdentity, installUpdate } from './desktop-install-update'
import { desktopOfflineDbPath } from './data-bridge'
import { queryOfflineForSession } from './data-bridge-session'
import { deleteSecret, getSecret, listSecrets, setSecret } from './secure-store'
import { reportRendererError } from './desktop-resilience'
import { warmPersistedDesktopSessionCookieStore } from './session-cookie-warmup'

function getLanIPv4(): string {
  const nets = networkInterfaces()
  for (const name of Object.keys(nets)) {
    for (const iface of nets[name] || []) {
      if (iface.family === 'IPv4' && !iface.internal) {
        return iface.address
      }
    }
  }
  return '127.0.0.1'
}

/**
 * 审计 R02 整改：所有 ipcMain.handle 通道统一经来源校验后再执行。
 * 拒绝非主窗口、子 frame 与导航后外部来源的调用；密钥/剪贴板/路径打开/
 * 更新安装等高权限 handler 不再无条件信任任意 webContents。
 */
function senderIsTrusted(event: IpcMainInvokeEvent): boolean {
  return isTrustedIpcSender(
    event,
    desktopRuntime.mainWindow,
    { port: DEFAULT_PORT, splashUrl: desktopRuntime.splashUrl },
    [...desktopRuntime.auxiliaryWindows],
  )
}

function handleTrusted<T extends unknown[]>(
  channel: string,
  handler: (event: IpcMainInvokeEvent, ...args: T) => unknown,
): void {
  ipcMain.handle(channel, (event: IpcMainInvokeEvent, ...args: unknown[]) => {
    if (!senderIsTrusted(event)) {
      writeBackendLog(`[ipc] rejected call from untrusted sender channel=${channel}\n`)
      return { ok: false, reason: 'untrusted_sender' }
    }
    return handler(event, ...(args as T))
  })
}

/**
 * 注册渲染端可见的全部 IPC handler（preload.ts 的 xcagiDesktop 一一对应）。
 * 仅在 app.whenReady 之后调用一次。
 */
export function registerDesktopIpcHandlers(): void {
  const fromAssistant = (event: IpcMainInvokeEvent) => {
    const win = desktopRuntime.assistantWindow
    return win && event.senderFrame?.url === desktopAssistantUrl()
      && isTrustedIpcSender(event, win, { port: DEFAULT_PORT, splashUrl: '' }) ? win : null
  }
  ipcMain.handle('xcagi:assistant-expand', (event, expanded: unknown) => {
    const win = fromAssistant(event)
    if (!win || typeof expanded !== 'boolean') return { ok: false, reason: 'untrusted_sender' }
    resizeDesktopAssistant(win, expanded)
  })
  ipcMain.handle('xcagi:assistant-open-main', event => {
    if (!fromAssistant(event)) return { ok: false, reason: 'untrusted_sender' }
    showMainWindow()
  })
  ipcMain.handle('xcagi:assistant-open-products', (event, query: unknown) => {
    if (!fromAssistant(event) || typeof query !== 'string' || query.length > 500) {
      return { ok: false, reason: 'untrusted_sender' }
    }
    const main = desktopRuntime.mainWindow
    if (!main || main.isDestroyed() || main.webContents.isLoading()) {
      return { ok: false, reason: 'main_renderer_unavailable' }
    }
    // Only the mounted product editor acknowledges delivery; a login/loading page cannot.
    return new Promise(resolve => {
      const requestId = randomUUID()
      const done = (ok: boolean) => {
        clearTimeout(timer)
        ipcMain.removeListener('xcagi:assistant-products-opened', onOpened)
        resolve({ ok })
      }
      const onOpened = (reply: IpcMainEvent, id: unknown) => {
        if (id === requestId && isTrustedIpcSender(reply, main, { port: DEFAULT_PORT, splashUrl: '' })) done(true)
      }
      const timer = setTimeout(() => done(false), 3000)
      ipcMain.on('xcagi:assistant-products-opened', onOpened)
      showMainWindow()
      main.webContents.send('xcagi:assistant-open-products', { requestId, query: query.trim() })
    })
  })
  ipcMain.handle('xcagi:assistant-move', (event, x: unknown, y: unknown) => {
    const win = fromAssistant(event)
    if (!win?.isVisible() || typeof x !== 'number' || typeof y !== 'number'
      || !Number.isFinite(x) || !Number.isFinite(y) || Math.abs(x) > 32767 || Math.abs(y) > 32767) {
      return { ok: false, reason: 'untrusted_sender' }
    }
    moveDesktopAssistant(win, x, y)
  })

  handleTrusted('xcagi:pairing-qr', async () => {
    const host = getLanIPv4()
    const port = DEFAULT_PORT
    try {
      const res = await fetch(`http://127.0.0.1:${port}/api/mobile/v1/pairing/issue`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ host, port })
      })
      if (res.ok) {
        const json = (await res.json()) as { data?: { nonce?: string; exp?: number; host?: string; port?: number } }
        if (json?.data?.nonce) {
          return JSON.stringify(json.data)
        }
      }
    } catch {
      /* The backend must issue and store the nonce; an IPC-only code cannot pair. */
    }
    return null
  })

  handleTrusted('xcagi:get-data-dir', () => app.getPath('userData'))
  handleTrusted('xcagi:consume-bootstrap-session-hint', async (event) => {
    const aux = [...desktopRuntime.auxiliaryWindows].some(
      win => !win.isDestroyed() && win.webContents.id === event.sender.id,
    )
    // 附加窗口的存储分区是空的，不能靠主窗口已经消费过的一次性标记。
    // 只看该窗口自己的会话 cookie，不把主窗口的 localStorage 拷过去。
    if (aux) return warmPersistedDesktopSessionCookieStore(DEFAULT_PORT, event.sender.session?.cookies)
    const available = desktopRuntime.desktopBootstrapSessionHintAvailable
    desktopRuntime.desktopBootstrapSessionHintAvailable = false
    return available
  })
  handleTrusted('xcagi:get-app-identity', () => ({
    name: app.getName(),
    version: readPackagedAppVersion(),
    isPackaged: isDesktopPackaged(),
    install: getDesktopInstallIdentity(),
  }))
  handleTrusted('xcagi:open-kellai-desktop', () => openKellaiDesktop())
  handleTrusted('xcagi:live-stage', async (event, action: unknown, input: unknown) => {
    const win = desktopRuntime.mainWindow
    if (!win || win.isDestroyed() || event.sender !== win.webContents || event.senderFrame !== win.webContents.mainFrame) return '请在桌面主窗口操作'
    const { liveStage } = await import('./live-stage.js')
    return liveStage(action, input, event.sender.session)
  })
  handleTrusted('xcagi:live-studio', (event, action: unknown) => {
    const win = desktopRuntime.mainWindow
    if (!win || win.isDestroyed() || event.sender !== win.webContents || event.senderFrame !== win.webContents.mainFrame) return { state: 'blocked', message: '请在桌面主窗口操作' }
    return liveStudio(action, async account => (await dialog.showMessageBox(win, {
      type: 'warning', title: '小X直播', message: '确认使用「' + account + '」公开开播？',
      detail: '请先核对直播伴侣的画面和声音。确认后可能立即对外直播。',
      buttons: ['取消', '确认开播'], defaultId: 0, cancelId: 0,
    })).response === 1)
  })
  handleTrusted('xcagi:export-support-bundle', () => exportSupportBundleInteractive())
  handleTrusted('xcagi:check-for-updates', () => runUpdateCheckWithDirectNet())
  handleTrusted('xcagi:get-update-status', () => getUpdateStatus())
  handleTrusted('xcagi:download-update', () => {
    assertSelfUpdateInstallSupported()
    return downloadUpdate()
  })
  handleTrusted('xcagi:install-update', () => {
    assertSelfUpdateInstallSupported()
    // prepareQuit：quitAndInstall 前先同步停掉后端，确保 macOS 原生 terminate 路径下应用能真正退出
    return installUpdate(runBackendMigrationWithRollback, cancelPreparedRollback, stopBackend)
  })
  handleTrusted('xcagi:set-badge', (_event, count: number) => {
    const n = Math.max(0, Math.floor(Number(count) || 0))
    if (process.platform === 'darwin' || process.platform === 'linux') {
      app.setBadgeCount(n)
      return
    }
    const mainWindow = desktopRuntime.mainWindow
    if (mainWindow) {
      mainWindow.flashFrame(n > 0)
    }
  })
  handleTrusted(
    'xcagi:show-notification',
    (_event, payload: { title?: string; body?: string }) => {
      const title = String(payload?.title || APP_NAME).trim() || APP_NAME
      const body = String(payload?.body || '').trim()
      if (!Notification.isSupported()) {
        return { ok: false, reason: 'unsupported' }
      }
      const notification = new Notification({ title, body })
      notification.on('click', () => {
        const mainWindow = desktopRuntime.mainWindow
        if (mainWindow && !mainWindow.isDestroyed()) {
          mainWindow.show()
          mainWindow.focus()
        }
      })
      notification.show()
      return { ok: true }
    }
  )

  // Offline reads use the sender's current session cookie, never renderer-supplied user IDs.
  handleTrusted('xcagi:offline-query', async (event, params: unknown) => {
    const p = (params && typeof params === 'object' ? params : {}) as {
      kind?: string
      keyword?: string
      limit?: number
    }
    const result = await queryOfflineForSession(
      event.sender.session,
      desktopOfflineDbPath(),
      { kind: String(p.kind || ''), keyword: p.keyword, limit: p.limit },
      `http://127.0.0.1:${DEFAULT_PORT}/`,
      (process.env.SESSION_COOKIE_NAME || 'session_id').trim(),
    )
    if (!senderIsTrusted(event)) {
      return { ok: false, reason: 'untrusted_sender' }
    }
    return result
  })

  // 端侧密钥链（safeStorage）：敏感配置加密落盘，明文只驻内存。
  handleTrusted('xcagi:secure-get', (_event, key: string) => getSecret(String(key)))
  handleTrusted('xcagi:secure-set', (_event, key: string, value: string) =>
    setSecret(String(key), value === undefined ? '' : String(value)),
  )
  handleTrusted('xcagi:secure-delete', (_event, key: string) => deleteSecret(String(key)))
  handleTrusted('xcagi:secure-list', () => listSecrets())

  // 剪贴板原生读写（P2 高频微交互）。
  handleTrusted('xcagi:clipboard-read-text', () => clipboard.readText())
  handleTrusted('xcagi:clipboard-write-text', async (_event, text: string) => {
    await clipboard.writeText(String(text ?? ''))
    return { ok: true }
  })
  // 原生打开本地路径（文件/目录），供拖拽文件、导出等场景系统级打开。
  handleTrusted('xcagi:open-path', async (_event, target: string) => {
    const p = String(target || '')
    if (!p || !fs.existsSync(p)) return { ok: false, reason: 'not_found' }
    const err = await shell.openPath(p)
    return { ok: !err, reason: err || undefined }
  })

  // 本机文件（只读）授权：原生目录/文件选择与 macOS 权限探测。
  handleTrusted('xcagi:choose-directory', async () => {
    const options: Electron.OpenDialogOptions = {
      title: '选择要授权 AI 只读的文件夹',
      properties: ['openDirectory', 'createDirectory'],
    }
    const parent = desktopRuntime.mainWindow
    const result = parent
      ? await dialog.showOpenDialog(parent, options)
      : await dialog.showOpenDialog(options)
    return { canceled: result.canceled, paths: result.canceled ? [] : result.filePaths }
  })
  handleTrusted('xcagi:choose-files', async () => {
    const options: Electron.OpenDialogOptions = {
      title: '选择要授权 AI 只读的文件',
      properties: ['openFile', 'multiSelections'],
    }
    const parent = desktopRuntime.mainWindow
    const result = parent
      ? await dialog.showOpenDialog(parent, options)
      : await dialog.showOpenDialog(options)
    return { canceled: result.canceled, paths: result.canceled ? [] : result.filePaths }
  })
  handleTrusted('xcagi:full-disk-access-status', () => {
    if (process.platform !== 'darwin') return { status: 'not_required' as const }
    const probes = [
      `${app.getPath('home')}/Library/Application Support/com.apple.TCC/TCC.db`,
      `${app.getPath('home')}/Library/Safari/Bookmarks.plist`,
    ]
    for (const probe of probes) {
      try {
        const fd = fs.openSync(probe, 'r')
        fs.closeSync(fd)
        return { status: 'granted' as const }
      } catch (error) {
        const code = (error as NodeJS.ErrnoException)?.code
        if (code === 'ENOENT') continue
        if (code === 'EACCES' || code === 'EPERM') return { status: 'denied' as const }
      }
    }
    return { status: 'unknown' as const }
  })
  handleTrusted('xcagi:open-privacy-settings', async () => {
    if (process.platform !== 'darwin') return { ok: false, reason: 'not_macos' }
    await shell.openExternal(
      'x-apple.systempreferences:com.apple.preference.security?Privacy_AllFiles',
    )
    return { ok: true }
  })

  // 开机自启开关。
  handleTrusted('xcagi:get-auto-launch', () => getAutoLaunchEnabled())
  handleTrusted('xcagi:set-auto-launch', (_event, enabled: boolean) =>
    setAutoLaunchEnabled(Boolean(enabled)),
  )

  // 深链：渲染端启动后可一次性拉取在窗口就绪前到达的唤起。
  handleTrusted('xcagi:consume-deep-link', () => {
    const url = desktopRuntime.pendingDeepLink
    desktopRuntime.pendingDeepLink = null
    return url
  })

  // 渲染进程错误遥测：复用后端 crash-report 通道（opt-in 由后端统一聚合），best-effort。
  handleTrusted(
    'xcagi:report-error',
    (_event, payload: { type?: string; error?: unknown; stack?: string; source?: string }) => {
      const p = payload && typeof payload === 'object' ? payload : {}
      const source = typeof p.source === 'string' ? p.source : ''
      const stack = typeof p.stack === 'string' ? p.stack : ''
      const raw = p.error && typeof p.error === 'object'
        ? String((p.error as { message?: unknown }).message || '')
        : String(p.error || '')
      const message = raw.trim()
      const stackSummary = stack.split('\n').map(line => line.trim()).find(line => line && !line.startsWith('at '))
        ?.replace(/^Error:\s*/, '') || ''
      const useful = message && message !== 'unknown' ? message : stackSummary
      reportRendererError(
        { port: DEFAULT_PORT, writeLog: writeBackendLog },
        {
          type: String(p.type || 'renderer:error'),
          error: useful || (source ? `renderer error at ${source}` : 'renderer error without message'),
          stack: stack || undefined,
          source: source || undefined,
        },
      )
    },
  )

  async function confirmControl(nonce: unknown, admin = false) {
    const win = desktopRuntime.mainWindow
    if (!win || typeof nonce !== 'string' || !/^[a-f0-9]{64}$/.test(nonce)) return ''
    const { response } = await dialog.showMessageBox(win, {
      type: 'question', buttons: ['取消', '允许本次登录使用'], defaultId: 0, cancelId: 0,
      message: admin ? '允许本机管理端小X使用这台电脑？' : '允许企业助手小C使用这台电脑？',
      detail: admin
        ? '允许后小X可以查看主屏。在「全权限自动」对话中，小X可直接使用本机键鼠，其他模式仍逐次审批。请先移开敏感窗口，可随时点「停止控制」。'
        : '允许后可读取整个主屏。键鼠操作仍需任务审批。请先移开敏感窗口，可随时点击「停止控制」。',
    })
    if (response !== 1 || win.isDestroyed() || win !== desktopRuntime.mainWindow) return ''
    return createHmac('sha256', desktopWorkspaceToken).update((admin ? 'xcagi-admin-input-v2:' : 'xcagi-control-v1:') + nonce).digest('hex')
  }
  handleTrusted('xcagi:confirm-local-control', (event, nonce: unknown) =>
    event.sender === desktopRuntime.mainWindow?.webContents && event.senderFrame?.url !== desktopRuntime.splashUrl
      ? confirmControl(nonce) : '')

  let adminCenter: ReturnType<typeof createAdminCenter> | undefined
  handleTrusted('xcagi:admin-center', (event, action: unknown) => {
    const win = desktopRuntime.mainWindow
    if (!win || event.sender !== win.webContents || event.senderFrame?.url === desktopRuntime.splashUrl) return { ok: false }
    if (!adminCenter) {
      adminCenter = createAdminCenter(win, confirmControl)
      win.once('closed', () => { adminCenter = undefined })
    }
    return adminCenter(action)
  })

  handleTrusted('xcagi:open-window', (_event, payload: { url?: string } | undefined) => {
    const requested = payload && typeof payload.url === 'string' ? payload.url.trim() : ''
    const url = requested || `http://127.0.0.1:${DEFAULT_PORT}/`
    const opened = openAuxiliaryWindow(url)
    return { ok: Boolean(opened), windows: desktopWindowCount() }
  })

  // 首次引导 + 更新日志。
  handleTrusted('xcagi:consume-release-notes', () => consumeReleaseNotes())

  // 全局截图（渲染端主动触发 / 快捷键触发共用）。
  handleTrusted('xcagi:capture-screenshot', async () => {
    const result = await captureFullScreenScreenshot()
    broadcastToRenderer('xcagi:screenshot-captured', result)
    return result
  })

  // 长录屏：仅主窗口主框架可控制；隐藏录制窗口的数据通道单独注册来源校验。
  registerScreenRecorderWindowIpc()
  handleTrusted('xcagi:screen-recorder', (event, action: unknown, payload: unknown) => {
    const win = desktopRuntime.mainWindow
    if (!win || win.isDestroyed() || event.sender !== win.webContents || event.senderFrame !== win.webContents.mainFrame) {
      return { ok: false, error: '请在桌面主窗口操作', status: null }
    }
    return handleScreenRecorderAction(String(action || ''), payload)
  })
}
