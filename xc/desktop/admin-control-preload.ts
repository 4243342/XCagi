import { contextBridge, ipcRenderer } from 'electron'

contextBridge.exposeInMainWorld('xcagiAdminControl', {
  confirm: (nonce: string) => ipcRenderer.invoke('xcagi:admin-control', nonce),
})
