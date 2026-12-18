import { contextBridge, ipcRenderer } from 'electron'

contextBridge.exposeInMainWorld('xcagiAdminControl', {
  reception: (data: Record<string, string>) => ipcRenderer.invoke('xcagi:reception', data),
  confirm: (nonce: string) => ipcRenderer.invoke('xcagi:admin-control', nonce),
  clipboardWriteText: (text: string) => ipcRenderer.invoke('xcagi:clipboard-write-text', text),
  clipboardReadText: () => ipcRenderer.invoke('xcagi:clipboard-read-text'),
})
