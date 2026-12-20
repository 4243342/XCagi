import { BrowserWindow } from 'electron'
import { execFile } from 'node:child_process'
import { mkdtemp, readFile, rm } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { promisify } from 'node:util'

let stage: BrowserWindow | undefined
let speech: AbortController | undefined

export async function liveStage(action: unknown, input?: unknown) {
  if (action === 'stop') {
    speech?.abort()
    if (stage && !stage.isDestroyed()) await stage.webContents.executeJavaScript('window.silence()')
    return '已停止播报'
  }
  if (action === 'show') {
    if (!stage || stage.isDestroyed()) {
      const win = new BrowserWindow({
        title: '小C直播舞台', width: 960, height: 540, frame: false, show: false, backgroundColor: '#061029',
        webPreferences: { sandbox: true, contextIsolation: true, nodeIntegration: false,
          backgroundThrottling: false, autoplayPolicy: 'no-user-gesture-required' },
      })
      stage = win
      win.setAspectRatio(16 / 9)
      win.webContents.setWindowOpenHandler(() => ({ action: 'deny' }))
      win.webContents.on('will-navigate', event => event.preventDefault())
      win.once('closed', () => { speech?.abort(); stage = undefined })
      try { await win.loadFile(join(__dirname, '../resources/live-stage.html')) }
      catch (error) { if (!win.isDestroyed()) win.destroy(); throw error }
    }
    stage.show()
    return '请在直播伴侣添加窗口「小C直播舞台」'
  }
  const win = stage
  if (!win || win.isDestroyed()) return '请先打开直播舞台'
  if (action === 'close') { win.close(); return '已关闭舞台' }
  if (action !== 'speak' || typeof input !== 'string' || !input.trim() || input.length > 240) return '请输入 1 至 240 字'
  if (speech) return '已有播报进行中'
  const controller = speech = new AbortController()
  const { signal } = controller
  try {
    const dir = await mkdtemp(join(tmpdir(), 'xcagi-voice-'))
    try {
      const path = join(dir, 'voice.wav')
      for (const part of input.trim().replace(/\s+/g, ' ').match(/.{1,30}(?:[，。！？、；]|$)|.{1,30}/gu) || []) {
        signal.throwIfAborted()
        await promisify(execFile)('/usr/bin/say', ['-v', 'Tingting', '--file-format=WAVE', '--data-format=LEI16@24000', '-o', path, '--', part], { signal, timeout: 20000 })
        const data = await readFile(path, { encoding: 'base64', signal })
        signal.throwIfAborted()
        const result = await win.webContents.executeJavaScript('window.narrate(' + JSON.stringify(part) + ',' + JSON.stringify(data) + ')')
        if (result !== 'ended') return result === 'stopped' ? '已停止播报' : '舞台音频播放失败'
      }
      return '舞台已播放完毕，请在直播伴侣核对收音'
    } finally { await rm(dir, { recursive: true, force: true }) }
  } catch {
    return signal.aborted ? '已停止播报' : '语音输出失败，请检查中文语音 Tingting 和舞台窗口'
  } finally { speech = undefined }
}
