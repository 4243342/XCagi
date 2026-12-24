import { app, type Session, type WebContents } from 'electron'
import { execFile, spawn, type ChildProcessWithoutNullStreams } from 'node:child_process'
import { createHmac, randomUUID } from 'node:crypto'
import { existsSync, mkdirSync, promises as fs } from 'node:fs'
import { request as httpRequest } from 'node:http'
import { join } from 'node:path'
import { promisify } from 'node:util'
import { desktopWorkspaceToken } from './backend-env'
import { DEFAULT_PORT } from './desktop-config'

type Data = Record<string, unknown>
type Item = { t: string; x: number; y: number; w: number; h: number; selfMsg?: boolean }
type Badge = { x: number; y: number; count: number }
type Scan = { ok: boolean; error?: string; width: number; height: number; items: Item[]; badges?: Badge[] }
type Watch = { ok: boolean; error?: string; width: number; height: number; badges?: Badge[]; chatTabActive?: boolean }
type ProcessedState = { processed: Record<string, { fp: string; ts: number }> }

const execFileAsync = promisify(execFile)
const delay = (ms: number) => new Promise(resolve => setTimeout(resolve, ms))
const MODEL_PATH = '/api/desktop/automation/wechat-reception'

function cleanTitle(title: string): string {
  return title.trim().replace(/\s*\(\d{1,3}\)\s*$/, '').trim()
}
function stripDots(text: string): string {
  return text.replace(/(\.\.\.|…)+\s*$/, '').trim()
}
function isNoise(t: string): boolean {
  return /^\d{1,2}:\d{2}$/.test(t) || /^\d{1,2}月\d{1,2}日/.test(t) || /^星期[一二三四五六日]/.test(t)
    || t === '发送' || t === 'Q' || /^[•…·×\s]+$/.test(t) || /撤回了一条消息|已撤回/.test(t)
    || /^通话时长/.test(t) || /^\[.*\]$/.test(t)
    || /按住鼠标|可转文字|转文字|按住说话|松开发送|发送\(S\)/.test(t)
}

export function findPaneLeft(scan: { width: number; height: number; items: Item[] }): number {
  // Conversation list right edge is derived from timestamp cells next to name rows, so it follows window resizes.
  const names = scan.items.filter(it =>
    it.x >= 105 && it.x <= 130 && it.y >= 60 && it.y < scan.height - 16 && it.t.trim().length >= 1)
  let maxRight = 0
  for (const n of names) {
    const sibs = scan.items.filter(s =>
      s !== n && Math.abs(s.y - n.y) <= 4 && s.x > 140 && s.x < 480 && s.w >= 12)
    if (sibs.length) maxRight = Math.max(maxRight, ...sibs.map(s => s.x + s.w))
  }
  if (maxRight > 0) return Math.round(maxRight + 6)
  return Math.min(Math.round(scan.width * 0.32), 205)
}

export function chatPaneRight(scan: Scan, paneLeft: number): number {
  // WeChat 4.x may keep a third panel (e.g. Tencent News) open on the right; keep replies inside the middle chat pane.
  const heads = scan.items.filter(it => it.x > paneLeft + 380 && it.y < 42 && it.h >= 13 && it.w >= 30)
  if (heads.length) return Math.min(...heads.map(it => it.x)) - 32
  return scan.width
}

export function headerTitle(scan: Scan, paneLeft: number): string {
  const right = chatPaneRight(scan, paneLeft)
  const items = scan.items
    .filter(it => it.x >= paneLeft && it.x < right && it.y < 42 && it.h >= 13 && it.w >= 18 && !/^[Q…•·×\s]+$/.test(it.t))
    .sort((a, b) => a.x - b.x)
  return (items[0]?.t || '').trim()
}

export function titleMatches(target: string, actual: string): boolean {
  const a = stripDots(cleanTitle(target)), b = stripDots(cleanTitle(actual))
  if (!a || !b) return false
  if (a === b) return true
  if (a.length >= 2 && b.startsWith(a)) return true
  if (b.length >= 2 && a.startsWith(b)) return true
  return false
}

function normalizeName(text: string): string {
  return stripDots(cleanTitle(text)).replace(/\s+/g, '').toLowerCase()
}
export function allowMatch(name: string, allow: string[]): boolean {
  const a = normalizeName(name)
  if (!a) return false
  return allow.some(g => {
    const b = normalizeName(g)
    if (!b) return false
    if (a === b) return true
    if (b.length >= 2 && a.startsWith(b)) return true
    if (a.length >= 2 && b.startsWith(a)) return true
    return false
  })
}

export function findUnreadTargets(scan: Scan): { name: string; rowY: number; key: string }[] {
  const paneLeft = findPaneLeft(scan)
  const names = scan.items.filter(it =>
    it.x >= 105 && it.x <= 130 && it.t.trim().length >= 1
    && scan.items.some(sib => sib !== it && sib.x >= paneLeft - 85 && sib.x <= paneLeft - 2 && Math.abs(sib.y - it.y) <= 4 && sib.w >= 14),
  )
  const out: { name: string; rowY: number; key: string }[] = []
  for (const b of scan.badges || []) {
    const near = names
      .filter(it => Math.abs(it.y - b.y) <= 11)
      .sort((a, c) => Math.abs(a.y - b.y) - Math.abs(c.y - b.y))
    if (!near.length) continue
    const rowY = Math.round(near[0].y + 14)
    out.push({ name: near[0].t, rowY, key: `${rowY}:${near[0].t}` })
  }
  return out.sort((a, b) => a.rowY - b.rowY)
}

export function latestIncoming(scan: Scan, paneLeft: number, paneRight = scan.width): { text: string; history: string[] } | null {
  const items = scan.items
    .filter(it => it.x > paneLeft + 25 && it.x < paneRight && it.y > 48 && it.y < scan.height - 86 && !isNoise(it.t))
    .sort((a, b) => a.y - b.y || a.x - b.x)
  const lines: { self: boolean; text: string; top: number; bottom: number; x: number }[] = []
  for (const it of items) {
    const p = lines[lines.length - 1]
    const gap = p ? it.y - p.bottom : 999
    if (p && p.self === !!it.selfMsg && Math.abs(it.x - p.x) < 14 && gap <= 13) {
      p.text += ' ' + it.t
      p.bottom = it.y + it.h
    } else {
      lines.push({ self: !!it.selfMsg, text: it.t, top: it.y, bottom: it.y + it.h, x: it.x })
    }
  }
  if (!lines.length) return null
  const bottom = lines[lines.length - 1]
  if (bottom.self) return null
  const last = bottom.text.trim()
  if (!last || /^\[.*\]$/.test(last)) return null
  return { text: last.slice(0, 600), history: lines.slice(-8).map(l => `${l.self ? '我' : '对方'}：${l.text}`) }
}

class AgentClient {
  private proc: ChildProcessWithoutNullStreams | undefined
  private buffer = ''
  private nextId = 1
  private waiters = new Map<number, { resolve: (v: Data) => void; reject: (e: Error) => void; timer: NodeJS.Timeout }>()
  private queue: Promise<unknown> = Promise.resolve()
  constructor(private readonly bin: () => Promise<string>) {}
  request<T extends Data>(cmd: string, args: string[] = [], timeoutMs = 20_000): Promise<T> {
    const run = async (): Promise<T> => {
      const bin = await this.bin()
      if (!this.proc || this.proc.exitCode !== null || this.proc.killed) this.spawn(bin)
      const id = this.nextId++
      return await new Promise<T>((resolve, reject) => {
        const timer = setTimeout(() => {
          this.waiters.delete(id)
          reject(new Error('微信助手响应超时，请保持微信窗口可见'))
          // Kill the stuck native capture so ScreenCaptureKit is not blocked for later requests.
          this.close()
        }, timeoutMs)
        this.waiters.set(id, { resolve: resolve as (v: Data) => void, reject, timer })
        try { this.proc!.stdin.write(JSON.stringify({ id, cmd, args }) + '\n') }
        catch { clearTimeout(timer); this.waiters.delete(id); reject(new Error('微信助手连接已断开')) }
      })
    }
    const p = this.queue.then(run, run)
    this.queue = p.catch(() => undefined)
    return p as Promise<T>
  }
  private spawn(bin: string) {
    const proc = spawn(bin, ['daemon'], { stdio: ['pipe', 'pipe', 'pipe'] })
    proc.stderr.on('data', () => {})
    this.proc = proc
    this.buffer = ''
    proc.stdout.setEncoding('utf8')
    proc.stdout.on('data', (chunk: string) => {
      this.buffer += chunk
      let idx = this.buffer.indexOf('\n')
      while (idx >= 0) {
        const line = this.buffer.slice(0, idx).trim()
        this.buffer = this.buffer.slice(idx + 1)
        idx = this.buffer.indexOf('\n')
        if (!line) continue
        try {
          const msg = JSON.parse(line) as Data & { id?: number }
          const waiter = msg.id !== undefined ? this.waiters.get(msg.id) : undefined
          if (waiter) { clearTimeout(waiter.timer); this.waiters.delete(msg.id!); waiter.resolve(msg) }
        } catch { /* 忽略无法解析的输出行 */ }
      }
    })
    const failAll = () => {
      if (this.proc === proc) this.proc = undefined
      for (const [id, waiter] of this.waiters) { clearTimeout(waiter.timer); waiter.reject(new Error('微信助手已退出')); this.waiters.delete(id) }
    }
    proc.on('exit', failAll)
    proc.on('error', failAll)
  }
  close() {
    if (!this.proc) return
    try { this.proc.kill() } catch { /* 忽略退出异常 */ }
    this.proc = undefined
  }
}

function postModel(body: Data, cookie: string, csrf: string, activeModId: string): Promise<Data> {
  return new Promise((resolve, reject) => {
    const payload = Buffer.from(JSON.stringify(body))
    const signature = createHmac('sha256', desktopWorkspaceToken)
      .update('xcagi-admin-v1:POST:' + MODEL_PATH).digest('hex')
    const req = httpRequest({
      host: '127.0.0.1', port: DEFAULT_PORT, path: MODEL_PATH, method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'Content-Length': payload.length,
        'X-XCAGI-Local-Admin': signature,
        'X-CSRF-Token': csrf,
        'Cookie': cookie,
        ...(activeModId ? { 'X-XCAGI-Active-Mod-Id': activeModId } : {}),
      },
    }, res => {
      const chunks: Buffer[] = []
      res.on('data', c => chunks.push(c))
      res.on('end', () => {
        const text = Buffer.concat(chunks).toString('utf8')
        if ((res.statusCode || 500) >= 400) return reject(new Error(`模型接口返回 ${res.statusCode}：${text.slice(0, 80)}`))
        try { resolve(JSON.parse(text) as Data) }
        catch { reject(new Error('模型接口响应格式异常')) }
      })
    })
    req.setTimeout(100_000, () => req.destroy(new Error('小X生成回复超时')))
    req.on('error', reject)
    req.end(payload)
  })
}

export function wechatReception(admin: WebContents, live: () => boolean, recover: () => Promise<void>, session?: Session, owner?: WebContents) {
  let running = false
  let busy = false
  let loopTimer: NodeJS.Timeout | undefined
  let buildPromise: Promise<string> | undefined
  let lastStatus = '微信自动回复未开启'
  let lastEmitted = ''
  let lastScanSig = ''
  let nextScanAt = 0
  let lastTabClickAt = 0
  let lastScrollTopAt = 0
  let lastOpenCheckAt = 0
  const logs: string[] = []
  const cooldowns = new Map<string, number>()
  const lastHandledText = new Map<string, { text: string; ts: number }>()
  const agent = new AgentClient(binary)

  const allowFile = () => join(app.getPath('userData'), 'wechat-allowlist.json')
  const stateFile = () => join(app.getPath('userData'), 'wechat-state.json')
  const logFile = () => join(app.getPath('userData'), 'wechat-reception.log')

  function emit(force = false) {
    const snapshot = JSON.stringify({ running, status: lastStatus, logs })
    if (!force && snapshot === lastEmitted) return
    lastEmitted = snapshot
    if (!admin.isDestroyed()) admin.send('xcagi:wechat-event', { running, status: lastStatus, logs })
  }

  function addLog(text: string) {
    const now = new Date()
    const stamp = [now.getHours(), now.getMinutes(), now.getSeconds()].map(n => String(n).padStart(2, '0')).join(':')
    const line = `${stamp} ${text}`
    logs.push(line)
    if (logs.length > 30) logs.shift()
    void fs.appendFile(logFile(), line + '\n').catch(() => {})
  }

  function setStatus(text: string, log?: string) {
    if (log) addLog(log)
    const changed = text !== lastStatus
    lastStatus = text
    if (changed || log) emit()
  }

  async function sessionAuth(): Promise<{ cookie: string; csrf: string }> {
    const source = session ?? admin.session
    const cookies = await source.cookies.get({ url: `http://127.0.0.1:${DEFAULT_PORT}/` })
    const cookie = cookies.map(c => `${c.name}=${c.value}`).join('; ')
    const csrf = decodeURIComponent(cookies.find(c => c.name === 'csrf_token')?.value || '')
    if (!cookies.some(c => c.name === 'session_id') || !csrf) throw new Error('本机登录会话不可用，请重新登录小X')
    return { cookie, csrf }
  }

  async function activeModId(): Promise<string> {
    const source = owner && !owner.isDestroyed() ? owner : admin
    if (!source || source.isDestroyed()) return ''
    try {
      const id = await source.executeJavaScript(
        `(() => {
          try {
            const keys = Object.keys(localStorage)
            const key = keys.find(k => k === 'xcagi_active_extension_mod_id' || k.startsWith('xcagi_active_extension_mod_id:'))
            return key ? String(localStorage.getItem(key) || '').trim() : ''
          } catch { return '' }
        })()`,
        true,
      )
      return typeof id === 'string' ? id : ''
    } catch { return '' }
  }

  async function readAllowlist(): Promise<string[]> {
    try {
      const parsed = JSON.parse(await fs.readFile(allowFile(), 'utf8'))
      return Array.isArray(parsed) ? parsed.map(String).map(s => s.trim()).filter(Boolean).slice(0, 50) : []
    } catch { return [] }
  }
  async function writeAllowlist(list: string[]): Promise<string[]> {
    const clean = [...new Set(list.map(s => String(s).trim()).filter(Boolean))].slice(0, 50)
    await fs.writeFile(allowFile(), JSON.stringify(clean), 'utf8')
    return clean
  }
  async function readState(): Promise<ProcessedState> {
    try {
      const parsed = JSON.parse(await fs.readFile(stateFile(), 'utf8')) as ProcessedState
      return parsed && parsed.processed && typeof parsed.processed === 'object' ? parsed : { processed: {} }
    } catch { return { processed: {} } }
  }
  async function writeState(state: ProcessedState) {
    const entries = Object.entries(state.processed).sort((a, b) => b[1].ts - a[1].ts).slice(0, 200)
    await fs.writeFile(stateFile(), JSON.stringify({ processed: Object.fromEntries(entries) }), 'utf8')
  }

  async function binary(): Promise<string> {
    if (buildPromise) return buildPromise
    const source = join(__dirname, '../native/wechat-agent.swift')
    const outDir = join(app.getPath('userData'), 'native-bin')
    const dest = join(outDir, 'wechat-agent')
    buildPromise = (async () => {
      mkdirSync(outDir, { recursive: true })
      const srcTime = existsSync(source) ? (await fs.stat(source)).mtimeMs : 0
      const binTime = existsSync(dest) ? (await fs.stat(dest)).mtimeMs : 0
      if (!srcTime) throw new Error('缺少微信原生助手源码，请更新桌面端资源')
      if (!binTime || srcTime > binTime) {
        const tmp = dest + '.tmp'
        await execFileAsync('swiftc', ['-parse-as-library', '-O', source, '-o', tmp], { timeout: 120_000 })
        await fs.rename(tmp, dest)
      }
      return dest
    })().finally(() => { buildPromise = undefined })
    return buildPromise
  }

  const stop = (reason?: string) => {
    running = false
    busy = false
    clearTimeout(loopTimer)
    loopTimer = undefined
    cooldowns.clear()
    lastHandledText.clear()
    lastScanSig = ''
    nextScanAt = 0
    agent.close()
    if (reason) addLog(reason)
    lastStatus = reason ? `微信自动回复已停止（${reason}）` : '微信自动回复已停止'
    emit(true)
  }
  admin.once('destroyed', () => stop())
  admin.on('did-start-navigation', (e: Electron.Event & { isMainFrame?: boolean; isSameDocument?: boolean }) => {
    if (e.isMainFrame && !e.isSameDocument) stop('页面已离开')
  })

  async function readCurrentChat(expected: string, attempts = 3) {
    for (let i = 0; i < attempts; i++) {
      await delay(i === 0 ? 320 : 240)
      const scan = await agent.request<Scan>('scan', [], 15_000)
      if (!scan.ok) continue
      const paneLeft = findPaneLeft(scan)
      const title = cleanTitle(headerTitle(scan, paneLeft))
      if (titleMatches(expected, title)) return { scan, paneLeft, title }
    }
    return null
  }

  async function sendReply(targetTitle: string, reply: string): Promise<Data> {
    const current = await agent.request<Scan>('scan', [], 15_000)
    if (!current.ok) return { error: '发送前无法读取微信画面，未发送' }
    const paneLeft = findPaneLeft(current)
    const nowTitle = cleanTitle(headerTitle(current, paneLeft))
    if (!titleMatches(targetTitle, nowTitle)) {
      return { error: `当前会话为「${nowTitle || '未识别'}」，与目标「${targetTitle}」不一致，已拦截未发送` }
    }
    const paneRight = chatPaneRight(current, paneLeft)
    const x = Math.round(paneLeft + (paneRight - paneLeft) * 0.45)
    const y = Math.round(current.height - 32)
    const sent = await agent.request<Data>('send', [String(x), String(y), reply], 12_000)
    if (!sent.ok) return { error: '发送模拟操作失败：' + String(sent.error || '') }
    return { action: 'receipt', status: `已自动回复 ${targetTitle}：${reply.slice(0, 18)}` }
  }

  async function handleIncoming(title: string, scan: Scan, paneLeft: number, targetKey?: string): Promise<string | null> {
    const incoming = latestIncoming(scan, paneLeft, chatPaneRight(scan, paneLeft))
    if (!incoming) return null
    const state = await readState()
    const fp = `${title}\n${incoming.text}\n${incoming.history.join('|')}`
    const prev = state.processed[title]
    const now = Date.now()
    if (prev && prev.fp === fp && now - prev.ts < 600_000) return null
    const recent = lastHandledText.get(title)
    if (recent && recent.text === incoming.text && now - recent.ts < 30_000) return null

    setStatus(`收到「${title}」新消息，小X正在生成回复…`, `收到「${title}」：${incoming.text.slice(0, 24)}`)
    const auth = await sessionAuth()
    const decision = await postModel({
      action: 'reply', event: randomUUID(), contact: title,
      is_group: /[（(]\d{1,3}[）)]\s*$/.test(title.trim()) || /群聊|交流群|工作群|同学群/.test(cleanTitle(title)),
      message: incoming.text, history: incoming.history,
    }, auth.cookie, auth.csrf, await activeModId())
    if (decision.error) return `${title}：${String(decision.error).slice(0, 80)}`
    const reply = String(decision.reply || '').trim().slice(0, 480)
    if (!reply) return `${title}：${String(decision.reason || '小X未生成回复')}`

    const sent = await sendReply(title, reply)
    if (sent.error) return `${title}：${String(sent.error)}`
    state.processed[title] = { fp, ts: now }
    await writeState(state)
    lastHandledText.set(title, { text: incoming.text, ts: now })
    if (targetKey) cooldowns.delete(targetKey)
    lastScanSig = ''
    nextScanAt = 0
    setStatus(`已自动回复 ${title}：${reply.slice(0, 18)}`, `已发送给 ${title}：${reply.slice(0, 28)}`)
    return `已自动回复 ${title}：${reply.slice(0, 18)}`
  }

  async function step(): Promise<string> {
    const allow = await readAllowlist()
    if (!allow.length) return '微信在线 · 请先添加接待名单（好友昵称或群名）'
    if (!live()) { if (recover) await recover() }
    if (!live()) throw new Error('本机后端连接已断开')

    const quick = await agent.request<Watch>('watch', [], 8000)
    const nowMs = Date.now()
    if (!quick.ok) throw new Error('无法读取微信窗口：' + (quick.error || '请保持微信主窗口可见'))
    if (quick.chatTabActive === false) {
      if (nowMs - lastTabClickAt > 2500) {
        lastTabClickAt = nowMs
        await agent.request('click', ['22', '125'], 8000)
        addLog('切换到微信聊天标签')
      }
      return '微信在线 · 监听中（已切回聊天标签）'
    }
    // Watch the currently open chat too: when it is selected WeChat may not show an unread badge.
    if (nowMs - lastOpenCheckAt > 3500) {
      lastOpenCheckAt = nowMs
      const sc = await agent.request<Scan>('scan', [], 15_000)
      if (sc.ok) {
        const pl = findPaneLeft(sc)
        const title = cleanTitle(headerTitle(sc, pl))
        if (title && allowMatch(title, allow)) {
          const result = await handleIncoming(title, sc, pl)
          if (result) return result
        }
      }
    }
    if (!quick.badges?.length) {
      lastScanSig = ''
      if (nowMs - lastScrollTopAt > 1600) {
        lastScrollTopAt = nowMs
        await agent.request('scrollTop', [], 8000)
      }
      return '微信在线 · 监听中（暂无新未读）'
    }

    const sig = quick.badges.map(b => Math.round(b.y)).sort((a, b) => a - b).join(',')
    if (sig === lastScanSig && nowMs < nextScanAt) return '微信在线 · 监听中（未读处理中）'
    lastScanSig = sig
    nextScanAt = nowMs + 1500

    const scan = await agent.request<Scan>('scan', [], 15_000)
    if (!scan.ok) throw new Error('无法读取微信窗口：' + (scan.error || '请保持微信主窗口可见'))
    const now = Date.now()
    const targets = findUnreadTargets(scan)
      .filter(t => (cooldowns.get(t.key) || 0) < now && allowMatch(t.name, allow))
    if (!targets.length) return '微信在线 · 监听中（未读不在接待名单或处理中）'
    const target = targets[0]
    cooldowns.set(target.key, now + 10_000)
    addLog(`发现名单未读：${target.name}`)

    await agent.request('click', ['135', String(target.rowY)], 8000)
    const opened = await readCurrentChat(target.name)
    if (!opened) return `点击「${target.name}」后未切换到目标会话，已跳过`
    const { scan: after, paneLeft, title } = opened
    if (!allowMatch(title, allow) && !allowMatch(target.name, allow)) return `已忽略非名单会话：${title}`

    const handled = await handleIncoming(title, after, paneLeft, target.key)
    return handled || `${title}：最后一条为己方消息或无文字内容，跳过`
  }

  async function loopOnce() {
    if (!running || busy) return
    busy = true
    let wait = 250
    try {
      const status = await step()
      setStatus(status)
    } catch (error) {
      const msg = error instanceof Error ? error.message.slice(0, 160) : '微信自动回复异常'
      setStatus(`微信监听异常：${msg}`, `异常：${msg}`)
      wait = 1200
    } finally {
      busy = false
      if (running) {
        clearTimeout(loopTimer)
        loopTimer = setTimeout(() => { void loopOnce() }, wait)
      }
    }
  }

  admin.ipc.handle('xcagi:wechat-reception', async (e, raw: unknown): Promise<Data> => {
    if (e.senderFrame !== admin.mainFrame) return { error: '管理窗口已关闭' }
    const data = (raw && typeof raw === 'object' ? raw : {}) as Data
    const action = String(data.action || '')
    try {
      if (action === 'get_allowlist') return { list: await readAllowlist(), logs, status: lastStatus, running }
      if (action === 'set_allowlist') {
        const list = await writeAllowlist(Array.isArray(data.list) ? data.list.map(String) : [])
        addLog(`接待名单更新：${list.join('、') || '空'}`)
        emit()
        return { list }
      }
      if (action === 'status') {
        return { running, status: lastStatus, logs }
      }
      if (action === 'start') {
        if (!(await readAllowlist()).length) return { error: '请先添加微信接待名单（好友昵称或群名）' }
        await binary()
        const st = await agent.request<Data>('status', [], 8000)
        if (!st.screenPreflight) await agent.request<Data>('request', [], 8000)
        if (!st.screenPreflight) return { error: '请在系统设置「隐私与安全性 → 屏幕录制」中允许本机小X后重试' }
        if (!st.axTrusted) return { error: '请在系统设置「隐私与安全性 → 辅助功能」中允许本机小X后重试' }
        if (!st.running || !st.window) return { error: '请先登录微信并保持主窗口可见（勿最小化）' }
        if (!running) {
          running = true
          lastScanSig = ''
          nextScanAt = 0
          cooldowns.clear()
          addLog('启动微信自动回复')
          setStatus('微信在线 · 监听中', '微信自动回复已开启')
          clearTimeout(loopTimer)
          loopTimer = setTimeout(() => { void loopOnce() }, 0)
        }
        return { status: lastStatus, running, logs }
      }
      if (action === 'stop') {
        stop()
        return { running: false, status: lastStatus, logs }
      }
      return { error: '未知微信接待指令' }
    } catch (error) {
      const msg = error instanceof Error ? error.message.slice(0, 180) : '微信自动回复异常'
      addLog(`操作失败：${msg}`)
      emit()
      return { error: msg }
    }
  })
}
