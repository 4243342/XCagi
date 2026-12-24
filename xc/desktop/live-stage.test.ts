import { expect, it, vi } from 'vitest'
import { liveStage } from './live-stage'

const mock = vi.hoisted(() => ({
  open: vi.fn(), load: vi.fn(), show: vi.fn(), close: vi.fn(), speak: vi.fn(),
}))
vi.mock('electron', () => ({
  screen: { getPrimaryDisplay: () => ({ workArea: { x: 0, y: 0, width: 1440, height: 900 } }) },
  BrowserWindow: class {
    webContents = { setWindowOpenHandler: mock.open, on: vi.fn(), executeJavaScript: mock.speak }
    loadFile = mock.load
    show = mock.show
    close = mock.close
    isDestroyed = () => false
    setAspectRatio = vi.fn()
    setContentSize = vi.fn()
    setPosition = vi.fn()
    once = vi.fn()
  },
}))
vi.mock('./desktop-config', () => ({ DEFAULT_PORT: 17500 }))
const uri = 'data:audio/mpeg;base64,YQ=='
const response = (provider = 'mimo', mime = 'audio/mpeg') =>
  new Response('a', {headers:{'x-tts-provider':provider,'content-type':mime}})
const session = { fetch: vi.fn(() => Promise.resolve(response())), cookies: {get: vi.fn().mockResolvedValue([])} }

it('uses one stage, bounds speech and only reports playback after the renderer ends', async () => {
  expect(await liveStage('speak', '你好')).toContain('请先打开')
  mock.load.mockResolvedValue(undefined)
  mock.speak.mockResolvedValueOnce(true)
  await liveStage('show')
  await liveStage('portrait')
  expect(await liveStage('gesture', 'wave')).toContain('已切换')
  expect(mock.speak).toHaveBeenLastCalledWith('window.gesture("wave")')
  expect(await liveStage('gesture', 'unknown')).toContain('未知')
  for (const key of ['joy','ponder','curious','shy','focus','surprise','auto']) {
    await liveStage('emotion', key)
    expect(mock.speak).toHaveBeenLastCalledWith('window.emote("' + key + '")')
  }
  expect(await liveStage('emotion', 'invalid')).toBe('未知情绪')
  expect(mock.speak).toHaveBeenLastCalledWith('window.emote("auto")')
  const allow = mock.open.mock.calls[0][0]
  expect(allow({ url: 'about:blank', frameName: 'other' }).action).toBe('deny')
  expect(allow({ url: 'https://example.org/', frameName: 'xc-host' }).action).toBe('deny')
  for (const id of ['product', 'host']) {
    expect(allow({ url: 'about:blank', frameName: 'xc-' + id })).toMatchObject({
      action: 'allow', overrideBrowserWindowOptions: { webPreferences: { nodeIntegration: false, sandbox: true } },
    })
    mock.speak.mockResolvedValueOnce('已打开')
    expect(await liveStage('director', id)).toBe('已打开')
    expect(mock.speak).toHaveBeenLastCalledWith('window.direct("' + id + '")', true)
  }
  expect(await liveStage('director', 'no')).toContain('未知')
  expect(mock.load).toHaveBeenCalledTimes(1)
  expect(mock.load).toHaveBeenCalledWith(expect.stringContaining('live-stage.html'))
  expect(await liveStage('speak', '好'.repeat(241))).toContain('240')
  expect(await liveStage('gesture', 'heart')).toContain('未知')
  expect(session.fetch).not.toHaveBeenCalled()
  mock.speak.mockResolvedValueOnce('ended')
  expect(await liveStage('opening')).toBe('五分钟开场已播完')
  expect(mock.speak).toHaveBeenLastCalledWith('window.opening()')
  for(const mode of ['platform','both']){
    expect(await liveStage('opening',mode+'-live')).toContain('请先登录')
    mock.speak.mockResolvedValueOnce('ended')
    expect(await liveStage('opening',mode+'-live',session)).toContain('平台介绍已播完')
    expect(mock.speak).toHaveBeenLastCalledWith('window.opening("'+mode+'")')
  }
  mock.speak.mockResolvedValueOnce('error')
  expect(await liveStage('opening')).toContain('失败')
  expect(session.fetch).not.toHaveBeenCalled()
  const speak = (text: string) => liveStage('speak', text, session)
  session.fetch.mockResolvedValueOnce(response('edge'))
  expect(await speak('拒绝其他来源')).toContain('未收到 MiMo')
  session.fetch.mockResolvedValueOnce(response('mimo', 'text/html'))
  expect(await speak('无效音频')).toContain('无效')
  session.fetch.mockResolvedValueOnce(new Response(null, { status: 503 }))
  expect(await speak('不可用')).toContain('503')
  expect(mock.speak).not.toHaveBeenCalledWith(expect.stringContaining('narrate'))
  mock.speak.mockResolvedValueOnce('error')
  expect(await speak('测试')).toContain('失败')
  mock.speak.mockResolvedValue('ended')
  const text = '小C"欢迎你'
  expect(await speak(text)).toContain('播放完毕')
  expect(session.fetch).toHaveBeenLastCalledWith('http://127.0.0.1:17500/api/tts/audio?' + new URLSearchParams({ text }),
    expect.objectContaining({ credentials: 'include', redirect: 'error' }))
  expect(mock.speak).toHaveBeenLastCalledWith('window.narrate(...' + JSON.stringify([text, uri, '']) + ')')
  session.fetch.mockClear()
  expect(await liveStage('demo', undefined, session)).toContain('播放完毕')
  expect(session.fetch).toHaveBeenCalledTimes(7)
  expect(mock.speak).toHaveBeenLastCalledWith(expect.stringContaining('"bow"'))
  const pending = speak('中止')
  expect(await liveStage('speak', '重复')).toContain('进行中')
  await liveStage('stop')
  expect(await pending).toContain('已停止')
  expect(mock.speak).toHaveBeenLastCalledWith('window.silence()')
  await liveStage('close')
  expect(mock.close).toHaveBeenCalledOnce()
})

it.each([24, 30, 60])('coordinates the bow and eye contact at %i fps', async fps => {
  const { director } = await import('./resources/little-c/motion.mjs')
  const motion = director()
  const frames = Array.from({ length: 3 * fps }, (_, i) => motion.sample(i / fps, 'bow', i / fps))
  const at = (t: number) => frames[Math.round(t * fps)]
  expect(at(.15).chin).toBeGreaterThan(at(.15).bow)
  expect(at(.9).blink).toBeCloseTo(1)
  expect(frames.filter(p => p.blink > .98).length / fps).toBeCloseTo(.5, 1)
  expect(at(1.6).blink).toBeLessThan(.01)
  expect(at(1.6).chin).toBeGreaterThan(.1)
  expect(at(2.3).chin).toBe(0)
})

it.each([24000, 48000])('drives the mouth from PCM and relaxes in silence at %i Hz', async rate => {
  const { articulation } = await import('./resources/little-c/voice.mjs')
  const voice = articulation()
  const tone = (hz: number) => Float32Array.from({ length: rate / 25 },
    (_, i) => .25 * Math.sin(2 * Math.PI * hz * i / rate))
  const sustain = (hz: number) => Array.from({ length: 18 }, () => voice(tone(hz), rate, 1 / 60)).at(-1)!
  const [open, round] = sustain(200)
  const [narrow, flat] = sustain(4000)
  expect(open).toBeGreaterThan(.8)
  expect(round).toBeGreaterThan(.9)
  expect(narrow).toBeLessThan(open / 2)
  expect(flat).toBeLessThan(.1)
  expect(sustain(0)[0]).toBeLessThan(.001)
  // Equal levels with different resonances must not produce the same mouth.
  const [back, rounded] = sustain(750)
  const [front, spread] = sustain(2250)
  expect(back).toBeGreaterThan(front + .35)
  expect(rounded).toBeGreaterThan(spread + .3)
  expect(voice(new Float32Array(1), rate, .4)[0]).toBeLessThan(.001)
})

it.each([24, 30, 60])('defers a spontaneous blink to a speech pause at %i fps', async fps => {
  const { director } = await import('./resources/little-c/motion.mjs')
  const motion = director()
  const frames = Array.from({length: 3 * fps}, (_, i) =>
    motion.sample(i / fps, 'idle', i / fps, i < 2.25 * fps ? .6 : 0).blink)
  expect(Math.max(...frames.slice(0, Math.floor(2.25 * fps)))).toBe(0)
  expect(Math.max(...frames)).toBeGreaterThan(.99)
  expect(frames.at(-1)).toBe(0)
})

it.each([24, 30, 60, 120])('closes once and eases open before a queued wink at %i fps', async fps => {
  const { director } = await import('./resources/little-c/motion.mjs')
  const motion = director()
  motion.sample(0, 'idle', 0)
  const frames = Array.from({length: 2 * fps}, (_, i) => {
    if (i === Math.ceil(.08 * fps)) motion.request('wink')
    return motion.sample(2 + i / fps, 'idle', 2 + i / fps)
  })
  const lids = frames.map(p => p.blink)
  const peak = lids.indexOf(Math.max(...lids))
  const open = lids.findIndex((v,i) => i > peak && v === 0)
  expect(lids[peak]).toBeGreaterThan(.99)
  expect(open - peak).toBeGreaterThan(peak)
  expect(lids.slice(1).every((x,i) => i < peak ? x >= lids[i] : x <= lids[i])).toBe(true)
  expect(frames.some(p => p.wink > .99)).toBe(true)
  expect(frames.every(p => !p.blink || !p.wink)).toBe(true)
})

it('releases the current gesture and pending cues when scrubbing the rehearsal', async () => {
  const { director } = await import('./resources/little-c/motion.mjs')
  const motion = director()
  motion.sample(0, 'wave', 0)
  motion.request('bow')
  expect(motion.sample(1, 'wave', 1).lift).toBe(1)
  motion.clear(true)
  expect(motion.sample(0, 'idle', 0)).toMatchObject({lift: 0, bow: 0})
  motion.clear(true)
  expect(motion.sample(20, 'bow', .9).blink).toBeCloseTo(1)
})

it('follows short lines, honors manual direction and lets eyes lead the head', async () => {
  const { intent, linesFor, performer } = await import('./resources/little-c/acting.mjs')
  const { director } = await import('./resources/little-c/motion.mjs')
  const line = linesFor('哇，流星！你看到了吗？')
  expect([line(.1),line(.8)].map(intent)).toEqual(['surprise','curious'])
  expect(['真开心','让我想想','有些害羞','请认真核对','没成功'].map(intent))
    .toEqual(['joy','ponder','shy','focus','focus'])
  const act = performer(), pose = director().sample(0, 'idle', 0)
  act(0,pose)
  const a = act(.06,pose,{ mood:'shy', text:line(.1), look:1 })
  expect(a.name).toBe('shy')
  expect(a.aimX).toBeGreaterThan(a.head)
  expect(act(.1,pose,{ text:line(.8) }).name).toBe('curious')
  expect(act(0,pose).blush).toBeLessThan(.01)
})

it.each([24000,48000])('tracks a pitch rise and settles after a pause at %i Hz', async rate => {
  const { articulation } = await import('./resources/little-c/voice.mjs')
  const read = articulation()
  const note = (hz:number) => Float32Array.from({ length:rate===24000 ? 1024 : 2048 },
    (_,i) => .22 * Math.sin(2*Math.PI*i*hz/rate))
  const sing = (hz:number) => Array.from({ length:12 },()=>read(note(hz),rate,1/60)).at(-1)!
  expect(sing(200)[2]).toBeCloseTo(0,1)
  expect(sing(310)[2]).toBeGreaterThan(.45)
  sing(0)
  expect(sing(0)[2]).toBeCloseTo(0,1)
})

it('eases out a closed smile and delays a wink until after the bow', async () => {
  const { director } = await import('./resources/little-c/motion.mjs')
  const { performer } = await import('./resources/little-c/acting.mjs')
  const motion = director(), act = performer(), greeting = performer()
  const rest = motion.sample(0, 'idle', 0)
  for(let i=0;i<53;i++) act(i/60,rest,{mood:'joy'})
  expect(act(53/60,rest,{mood:'focus'}).giggle).toBeGreaterThan(.85)
  for(let i=0;i<53;i++)greeting(i/60,rest,{text:'你好'})
  expect(greeting(.87,rest,{text:'你好'}).giggle).toBeLessThan(.3)
  motion.request('bow')
  motion.request('wink')
  let seen = false
  for(let i=0;i<200;i++){
    const { chin, wink } = motion.sample(i/60, 'idle', i/60)
    if (wink > .5) seen = true
    expect(chin*wink).toBe(0)
  }
  expect(seen).toBe(true)
})

it('choreographs presentation, camera retargeting and return without jumping', async () => {
  const { direction } = await import('./resources/little-c/shots.mjs')
  const cues = direction()
  expect(cues.sample(0,'wave',0).show).toBe(0)
  expect(cues.sample(7.5,'think',2).invite).toBe(1)
  const close = cues.sample(11.5,'tilt',3)
  expect(close).toMatchObject({ show: 1, focus: 1, invite: 0 })
  cues.select('solo')
  expect(cues.sample(11.6,'nod',0).focus).toBe(close.focus)
  const halfway = cues.sample(12,'nod',.4)
  expect(halfway.focus).toBeGreaterThan(0)
  expect(halfway.focus).toBeLessThan(1)
  cues.select('present')
  expect(cues.sample(12.1,'nod',.5).show).toBeCloseTo(halfway.show)
  expect(cues.sample(13.2,'nod',1.6)).toMatchObject({ show: 1, focus: 0 })
  cues.select('auto')
  cues.sample(17,'smile',1)
  expect(cues.sample(18.75,'smile',2.75).show).toBe(0)
  expect(cues.sample(19,'bow',0).show).toBe(0)
  expect(cues.sample(21,'bow',2)).toMatchObject({ show: 0, invite: 0 })
  cues.stop()
  cues.sample(21.1,'idle',0)
  expect(cues.sample(22.1,'idle',1)).toMatchObject({ show: 1, data: 0 })
})

it('uses spoken time for unscripted product close-ups', async () => {
  const cues = (await import('./resources/little-c/shots.mjs')).direction()
  expect(cues.sample(10,'narrate',2).invite).toBe(1)
  expect(cues.sample(15,'narrate',7).focus).toBe(1)
  expect(cues.sample(20,'narrate',12).focus).toBe(0)
  cues.select('solo')
  cues.sample(21,'narrate',13)
  expect(cues.sample(29,'narrate',21).show).toBe(0)
})
