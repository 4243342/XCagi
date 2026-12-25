import { contextBridge, ipcRenderer } from 'electron'

contextBridge.exposeInMainWorld('xcagiAdminControl', {
  reception: (data: Record<string, string>) => ipcRenderer.invoke('xcagi:reception', data),
  wechatReception: (data: Record<string, unknown>) => ipcRenderer.invoke('xcagi:wechat-reception', data),
  wechatEvent: (cb: (payload: Record<string, unknown>) => void) => {
    const listener = (_event: unknown, payload: Record<string, unknown>) => cb(payload)
    ipcRenderer.on('xcagi:wechat-event', listener)
    return () => { ipcRenderer.removeListener('xcagi:wechat-event', listener) }
  },
  confirm: (nonce: string) => ipcRenderer.invoke('xcagi:admin-control', nonce),
  clipboardWriteText: (text: string) => ipcRenderer.invoke('xcagi:clipboard-write-text', text),
  clipboardReadText: () => ipcRenderer.invoke('xcagi:clipboard-read-text'),
})

if (process.argv.includes('--xcagi-main-workspace')) {
  contextBridge.exposeInMainWorld('xcagiAdminLive', {
    liveStage: (action: string, text?: string) => ipcRenderer.invoke('xcagi:admin-live-stage', action, text),
    liveStudio: (action: string) => ipcRenderer.invoke('xcagi:admin-live-studio', action),
  })
}
