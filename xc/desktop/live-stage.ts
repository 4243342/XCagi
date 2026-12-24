import { BrowserWindow, screen } from 'electron'
import { audience, liveChat, type LiveQuestionSession } from './live-questions'
import { join } from 'node:path'
import { DEFAULT_PORT } from './desktop-config'

const demo: [string, string][] = [
  ['wave', '嗨，你好！我是小C。'],
  ['wink', '第一次见面，先跟你打个招呼。'],
  ['think', '嗯，今天想看我演示点什么呢？'],
  ['tilt', '比如，把一堆订单整理成一张报表？'],
  ['nod', '好呀。你来出题，我来操作。'],
  ['smile', '想看的功能，都可以告诉我。'],
  ['bow', '谢谢你来看我。我们下次见！'],
]

type Session = Pick<Electron.Session,'fetch'>
async function synthesize(session:Session,text:string,signal:AbortSignal) {
  const url = new URL(`http://127.0.0.1:${DEFAULT_PORT}/api/tts/audio`)
  url.searchParams.set('text', text)
  const response = await session.fetch(url.href, {
    credentials: 'include', redirect: 'error', cache: 'no-store',
    signal: AbortSignal.any([signal, AbortSignal.timeout(30000)]),
  })
  if (response.status === 401 || response.status === 403) return '请登录桌面端并检查 MiMo 语音权限'
  if (!response.ok) return `MiMo 语音合成失败（HTTP ${response.status}），已停止播报`
  if (response.headers.get('x-tts-provider') !== 'mimo') return '未收到 MiMo 语音回执，已停止播报'
  const mime = response.headers.get('content-type')?.split(';')[0].trim()
  if (!mime || !/^audio\/[a-z0-9.+-]+$/i.test(mime)) return 'MiMo 音频无效，已停止播报'
  const bytes = Buffer.from(await response.arrayBuffer())
  if (!bytes.length || bytes.length > 8000000) return 'MiMo 音频无效，已停止播报'
  return `data:${mime};base64,${bytes.toString('base64')}`
}

let realtime:ReturnType<typeof liveChat>|undefined
let stage: BrowserWindow | undefined
let speech: AbortController | undefined
let listeners: ReturnType<typeof audience> | undefined
let opening: Promise<void> | undefined

export async function liveStage(action: unknown, input?: unknown, session?: LiveQuestionSession) {
  if (opening) await opening
  if (action === 'demo' && (!stage || stage.isDestroyed())) await liveStage('show')
  if (action === 'stop') {
    speech?.abort()
    if (stage && !stage.isDestroyed()) await stage.webContents.executeJavaScript('window.silence()')
    return '已停止播报'
  }
  if (action === 'show' || action === 'portrait') {
    const portrait = action === 'portrait'
    if (!stage || stage.isDestroyed()) {
      const win = new BrowserWindow({
        title: '小C直播舞台', width: 960, height: 540, frame: false, show: false, backgroundColor: '#061029',
        webPreferences: { sandbox: true, contextIsolation: true, nodeIntegration: false,
          backgroundThrottling: false, autoplayPolicy: 'no-user-gesture-required' },
      })
      stage = win
      listeners = audience(win,()=>realtime)
      win.webContents.setWindowOpenHandler(({ url, frameName }) => {
        if (url !== 'about:blank' || !['xc-product', 'xc-host'].includes(frameName)) return { action: 'deny' }
        return { action: 'allow', overrideBrowserWindowOptions: {
          useContentSize: true, autoHideMenuBar: true, backgroundColor: '#080d22',
          webPreferences: { sandbox: true, contextIsolation: true, nodeIntegration: false },
        } }
      })
      win.webContents.on('did-create-window', (output, details) => {
        output.setAspectRatio(details.frameName === 'xc-host' ? 9 / 16 : 16 / 9)
        output.webContents.on('will-navigate', event => event.preventDefault())
        output.webContents.setWindowOpenHandler(() => ({ action: 'deny' }))
      })
      win.webContents.on('will-navigate', event => event.preventDefault())
      win.once('closed', () => { speech?.abort(); stage = undefined })
      opening = win.loadFile(join(__dirname, '../resources/live-stage.html')).then(async () => {
        const ready = await win.webContents.executeJavaScript('window.stageReady')
        if (!ready) throw new Error('小C模型加载失败')
      })
      try { await opening }
      catch (error) { if (!win.isDestroyed()) win.destroy(); throw error }
      finally { opening = undefined }
    }
    const width = portrait ? 405 : 960, height = portrait ? 720 : 540
    stage.setAspectRatio(portrait ? 9 / 16 : 16 / 9)
    stage.setContentSize(width, height)
    const area = screen.getPrimaryDisplay().workArea
    stage.setPosition(Math.max(area.x, area.x + area.width - width - 16), Math.max(area.y, area.y + area.height - height - 16))
    stage.show()
    return '请在直播伴侣添加窗口「小C直播舞台」'
  }
  const win = stage
  if (!win || win.isDestroyed()) return '请先打开直播舞台'
  if (action === 'dialogStatus') {
    const state=await win.webContents.executeJavaScript('window.dialogStatus()')
    const report=realtime?.status()
    if(report && !state.startsWith('正在') && !state.startsWith('等待') && !state.includes('失败'))return report
    return [state,report].filter(Boolean).join(' · ')
  }
  if (typeof action==='string' && ['question','listen','disconnect','receive'].includes(action) && listeners) return listeners(action,input)
  if (action === 'close') { win.close(); return '已关闭舞台' }
  if (action === 'director') {
    if (typeof input !== 'string' || !['auto','solo','present','demo','product','host','load','reset'].includes(input)) return '未知导播指令'
    return String(await win.webContents.executeJavaScript('window.direct(' + JSON.stringify(input) + ')', true))
  }
  if (action === 'emotion') {
    if (typeof input !== 'string' || !['auto','joy','ponder','curious','shy','focus','surprise'].includes(input)) return '未知情绪'
    await win.webContents.executeJavaScript('window.emote(' + JSON.stringify(input) + ')')
    return input === 'auto' ? '已恢复台词和语调驱动' : '舞台情绪已切换'
  }
  if (action === 'gesture') {
    if (!demo.some(([key]) => key === input) && input !== 'idle') return '未知动作'
    await win.webContents.executeJavaScript('window.gesture(' + JSON.stringify(input) + ')')
    return '舞台动作已切换'
  }
  if (action === 'program') {
    if (input !== 'idle') return '未知排程内容'
    if (speech) return '已有播报进行中'
    await win.webContents.executeJavaScript('window.silence()')
    await win.webContents.executeJavaScript('window.direct("solo")')
    return '已进入排程直播画面'
  }
  if (action === 'opening') {
    if (speech) return '已有播报进行中'
    const allowed=['platform','both','website','website-demo','product','demo','workflow','promo','case','learning']
    const raw=typeof input==='string'?input:''
    const base=raw.endsWith('-live')?raw.slice(0,-5):raw
    const mode=allowed.includes(base)?base:''
    const live=input==='live'||input===mode+'-live' && !!mode
    if(live && !session)return '请先登录小X桌面端'
    const playing = speech = new AbortController()
    if(live && session)realtime=liveChat(win,session,playing.signal,synthesize,DEFAULT_PORT)
    try {
      const result = await win.webContents.executeJavaScript('window.opening('+(mode?JSON.stringify(mode):'')+')')
      if (playing.signal.aborted || result === 'stopped') return '已停止播报'
      if(result!=='ended')return '讲解音频播放失败'
      const labels: Record<string,string>={both:'开场和平台介绍已播完',platform:'平台介绍已播完',website:'官网与软件实机已播完','website-demo':'产品实机演示已播完',product:'产品介绍已播完',demo:'实机演示已播完',workflow:'工作流程已播完',promo:'宣传推广已播完',case:'案例分享已播完',learning:'工具体验已播完'}
      return labels[mode]||'五分钟开场已播完'
    } finally { playing.abort(); realtime=undefined; speech = undefined }
  }
  let cues = demo
  if (action !== 'demo') {
    if (action !== 'speak' || typeof input !== 'string' || !input.trim() || input.length > 240) return '请输入 1 至 240 字'
    cues = [['', input.trim().replace(/\s+/g, ' ')]]
  }
  if (speech) return '已有播报进行中'
  const controller = speech = new AbortController()
  const { signal } = controller
  try {
    if (!session) return '请先登录桌面端再使用 MiMo 语音'
    for (const [gesture, text] of cues) {
      signal.throwIfAborted()
      const uri = await synthesize(session,text,signal)
      if (!uri.startsWith('data:')) return uri
      signal.throwIfAborted()
      const status = await win.webContents.executeJavaScript('window.narrate(...' + JSON.stringify([text, uri, gesture]) + ')')
      if (status !== 'ended') return status === 'stopped' ? '已停止播报' : '舞台音频播放失败'
    }
    return 'MiMo 语音已播放完毕，请在直播伴侣核对收音'
  } catch {
    return signal.aborted ? '已停止播报' : 'MiMo 语音输出失败，请检查平台连接和舞台窗口'
  } finally { speech = undefined }
}
