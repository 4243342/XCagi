import { WebContentsView, session, type BrowserWindow, type Session } from 'electron'
import { randomUUID } from 'node:crypto'

const portal = 'https://www.xiu-ci.com/admin/'

// The remote console never inherits the workspace preload, credentials or local API.
export function createAdminCenter(win: BrowserWindow) {
  let view: WebContentsView | undefined
  let isolated: Session | undefined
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
    if (action !== 'open' || view) return { ok: false }
    isolated ??= session.fromPartition('admin-' + randomUUID(), { cache: false })
    const current = new WebContentsView({ webPreferences: {
      session: isolated, sandbox: true, contextIsolation: true, nodeIntegration: false,
    } })
    view = current
    win.setTitle('XCAGI · 管理中心')
    const page = current.webContents
    // Keep the one interactive XC logo in the host footer, including after a reload.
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
