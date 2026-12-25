import { contextBridge, ipcRenderer } from 'electron'

/** Windows 隐藏录制窗口的最小桥接：只转发采集数据与启停控制，不暴露任何主进程能力。 */
contextBridge.exposeInMainWorld('xcagiRecorderWindow', {
  ready: () => ipcRenderer.send('xcagi:recorder-window-ready'),
  started: () => ipcRenderer.send('xcagi:recorder-window-started'),
  failed: (message: string) => ipcRenderer.send('xcagi:recorder-window-failed', String(message || '')),
  chunk: (payload: { index: number; final: boolean; data?: ArrayBuffer; durationSeconds?: number }) =>
    ipcRenderer.send('xcagi:recorder-window-chunk', payload),
  segmentStart: (index: number) => ipcRenderer.send('xcagi:recorder-window-segment-start', { index }),
  stopped: () => ipcRenderer.send('xcagi:recorder-window-stopped'),
  onPause: (callback: () => void) => {
    ipcRenderer.on('xcagi:recorder-window-pause', () => callback())
  },
  onResume: (callback: () => void) => {
    ipcRenderer.on('xcagi:recorder-window-resume', () => callback())
  },
  onStop: (callback: () => void) => {
    ipcRenderer.on('xcagi:recorder-window-stop', () => callback())
  },
})
