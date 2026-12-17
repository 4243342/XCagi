import { contextBridge, ipcRenderer } from 'electron'

contextBridge.exposeInMainWorld('xcagiAdminControl', {
  reception: (data: Record<string, string>) => ipcRenderer.invoke('xcagi:reception', data),
  confirm: (nonce: string) => ipcRenderer.invoke('xcagi:admin-control', nonce),
})
