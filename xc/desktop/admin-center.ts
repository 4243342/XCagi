import { reception } from './douyin-reception'
import { wechatReception } from './wechat-reception'
import { WebContentsView, clipboard, dialog, session, type BrowserWindow, type Session } from 'electron'
import { createHmac, randomUUID } from 'node:crypto'
import { join } from 'node:path'
import { desktopWorkspaceToken } from './backend-env'
import { DEFAULT_PORT } from './desktop-config'
import { liveStudio } from './live-studio'
import { desktopRuntime, hasVerifiedDesktopBackend, isLiveDesktopBackend } from './runtime-state'
import { waitForBackendPing } from './backend-process'

const remotePortal = 'https://www.xiu-ci.com/admin/'

// The remote console never inherits the workspace preload, credentials or local API.
export function createAdminCenter(win: BrowserWindow, confirm: (nonce: unknown, admin: boolean) => Promise<string>) {
  let view: WebContentsView | undefined
  let isolated: Session | undefined
  let localSession: Session | undefined
  const layout = () => {
    const [width, height] = win.getContentSize()
    const zoom = win.webContents.getZoomFactor()
    const y = process.platform === 'win32' ? 50 : 0
    view?.setBounds({ x: 0, y, width, height: Math.max(0, height - y - Math.ceil(44 * zoom)) })
  }
  function close(reset = true) {
    const current = view
    view = undefined
    win.off('resize', layout)
    if (current) {
      if (!win.isDestroyed()) {
        if (win.contentView.children.includes(current)) win.contentView.removeChildView(current)
        if (!win.webContents.isDestroyed()) win.setTitle(win.webContents.getTitle())
      }
      if (!current.webContents.isDestroyed()) current.webContents.close()
    }
    if (localSession) {
      localSession.webRequest.onBeforeSendHeaders(null)
      void localSession.clearData().catch(() => console.warn('本机管理会话清理失败'))
      localSession = undefined
    }
    if (reset && isolated) {
      void isolated.clearData().catch(() => console.warn('管理中心临时数据清理失败'))
      isolated = undefined
    }
  }
  win.on('page-title-updated', event => { if (view) event.preventDefault() })
  win.once('closed', () => close())
  win.webContents.on('did-start-navigation', event => {
    if (event.isMainFrame && !event.isSameDocument) close()
  })
  win.webContents.on('render-process-gone', () => close())

  return async (action: unknown) => {
    if (action === 'reset' || action === 'close') {
      close(action === 'reset')
      return { ok: true }
    }
    const local = action === 'local'
    if (action !== 'open' && !local) return { ok: false }
    if (view) close(false)
    if (local && (process.platform !== 'darwin' || !hasVerifiedDesktopBackend())) return { ok: false }
    const portal = local ? `http://127.0.0.1:${DEFAULT_PORT}/admin/` : remotePortal
    const partition = () => session.fromPartition('admin-' + randomUUID(), { cache: false })
    const current = new WebContentsView({ webPreferences: {
      session: local ? (localSession = partition()) : (isolated ??= partition()),
      ...(local && { preload: join(__dirname, 'admin-control-preload.js') }),
      sandbox: true, contextIsolation: true, nodeIntegration: false,
    } })
    view = current
    win.setTitle(local ? 'XCAGI · 本机小X' : 'XCAGI · 管理中心')
    const page = current.webContents
    if (local) {
      const origin = new URL(portal).origin
      const owner = desktopRuntime.backendProcess
      const attached = () => view === current && !page.isDestroyed() && desktopRuntime.backendProcess === owner
      const live = () => attached() && hasVerifiedDesktopBackend()
      let recovering: Promise<void> | undefined
      async function recover() {
        if (live() || !attached() || !isLiveDesktopBackend(owner)) return
        recovering ??= waitForBackendPing(DEFAULT_PORT).catch(() => {
          console.warn('[admin] 未恢复本机后端身份，操作已暂停')
        }).finally(() => { recovering = undefined })
        await recovering
      }
      page.session.webRequest.onBeforeSendHeaders(async (req, done) => {
        if (!live() && new URL(req.url).origin === origin) await recover()
        if (!live() || new URL(req.url).origin !== origin) return done({ cancel: true })
        if (req.webContentsId === page.id && req.frame === page.mainFrame &&
            page.getURL().startsWith(portal) && new URL(req.url).pathname.startsWith('/api/')) {
          req.requestHeaders['X-XCAGI-Local-Admin'] = createHmac('sha256', desktopWorkspaceToken)
            .update('xcagi-admin-v1:' + req.method + ':' + new URL(req.url).pathname).digest('hex')
        }
        done({ requestHeaders: req.requestHeaders })
      })
      reception(win, page, () => live() && page.getURL().startsWith(portal), recover)
      wechatReception(page, () => live() && page.getURL().startsWith(portal), recover, win.webContents.session, win.webContents)
      page.ipc.handle('xcagi:admin-control', async (event, nonce: unknown) => {
        if (!live() || event.senderFrame !== page.mainFrame || !page.getURL().startsWith(portal)) return ''
        const signature = await confirm(nonce, true)
        return live() && event.senderFrame === page.mainFrame ? signature : ''
      })
      // 本地管理中心页面的剪贴板权限被收窄，复制/粘贴统一走主进程原生剪贴板。
      page.ipc.handle('xcagi:clipboard-write-text', (event, text: unknown) => {
        if (!attached() || event.senderFrame !== page.mainFrame || !page.getURL().startsWith(portal))
          return { ok: false }
        clipboard.writeText(String(text ?? ''))
        return { ok: true }
      })
      page.ipc.handle('xcagi:clipboard-read-text', (event) => {
        if (!attached() || event.senderFrame !== page.mainFrame || !page.getURL().startsWith(portal))
          return ''
        return clipboard.readText()
      })
      page.ipc.handle('xcagi:admin-live-stage', async (event, action: unknown, input: unknown) => {
        if (!live() || win.isDestroyed() || event.senderFrame !== page.mainFrame || !page.getURL().startsWith(portal))
          return '请在桌面主窗口操作'
        const { liveStage } = await import('./live-stage.js')
        return liveStage(action, input, win.webContents.session)
      })
      page.ipc.handle('xcagi:admin-live-studio', (event, action: unknown) => {
        if (!live() || win.isDestroyed() || event.senderFrame !== page.mainFrame || !page.getURL().startsWith(portal))
          return { state: 'blocked', message: '请在桌面主窗口操作' }
        return liveStudio(action, async account => (await dialog.showMessageBox(win, {
          type: 'warning', title: '小X直播', message: '确认使用「' + account + '」公开开播？',
          detail: '请先核对直播伴侣的画面和声音。确认后可能立即对外直播。',
          buttons: ['取消', '确认开播'], defaultId: 0, cancelId: 0,
        })).response === 1)
      })
    }
    page.on('dom-ready', () => {
      void page.insertCSS('img.login-panel-logo { display: none !important }')
        .catch(() => { if (view === current) console.warn('管理中心角标样式未加载') })
    })
    page.session.setPermissionCheckHandler(() => false)
    page.session.setPermissionRequestHandler((_contents, _permission, grant) => grant(false))
    page.setWindowOpenHandler(() => ({ action: 'deny' }))
    const guard = (event: Electron.Event & { url: string }) => {
      if (!event.url.startsWith(portal)) event.preventDefault()
    }
    page.on('will-navigate', guard)
    page.on('will-redirect', event => { if (event.isMainFrame) guard(event) })
    page.once('render-process-gone', () => {
      if (view === current) {
        close()
        if (!win.isDestroyed()) win.webContents.send('xcagi:admin-center-failed')
      }
    })
    try {
      await page.loadURL(portal)
      if (view !== current || win.isDestroyed()) return { ok: false }
      win.contentView.addChildView(current)
      win.on('resize', layout)
      layout()
      page.focus()
      return { ok: true }
    } catch {
      if (view === current) close()
      return { ok: false }
    }
  }
}
