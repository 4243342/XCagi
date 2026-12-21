import {it,expect,vi} from 'vitest'
import {answerTopic,audience,liveChat} from './live-questions'
import type {BrowserWindow} from 'electron'
vi.mock('electron',()=>({}))
it.each([
 ['那定制呢','price'],['怎么收费','price'],['贵不贵','price'],
 ['你们这个软件多少钱？','price'],['定制要多少钱','price'],['定制开发要多久？','time'],['我能先试用吗','trial'],
 ['可以对接我现在的系统吗','join'],['能定制吗','custom'],['AI员工能干什么','agent'],['你好小C','hello'],
 ['你是真人吗？','host'],['我怎么购买呢','buy'],['怎么管理订单','order'],['你们卖什么','software'],
 ['加微信免费试用',undefined],['我家猫不吃饭怎么办',undefined],['联系我13800000000',undefined],
])('routes %s to a known answer or stays silent',(text,topic)=>expect(answerTopic(text!)).toBe(topic))
it('keeps the raw message off stage and follows a customization question',async()=>{
 const executeJavaScript=vi.fn().mockResolvedValue('已排队')
 const handle=audience({once:vi.fn(),webContents:{executeJavaScript}} as unknown as BrowserWindow)
 await handle('question','你们能做定制开发吗')
 await handle('question','那要多少钱')
 expect(executeJavaScript.mock.calls).toEqual([['window.question("custom")'],['window.question("follow")']])
 expect(await handle('listen','https://example.org')).toContain('数字')
})

it('waits for a break, prioritizes price, resumes after the bridge and stops without restarting',async()=>{
  const {conversation}=await import('./resources/little-c/interaction.mjs')
  const clips:Clip[]=[]
  class Clip {
    currentTime=0
    paused=false
    onended:(()=>void)|null=null
    constructor(public url:string){clips.push(this)}
    play=vi.fn(async()=>{this.paused=false})
    pause=vi.fn(()=>{this.paused=true})
  }
  vi.stubGlobal('Audio',Clip)
  try {
    const main=new Clip('opening')
    const q=conversation(main,{createMediaElementSource:()=>({connect:vi.fn()})},{})
    q.question('hello')
    q.question('price')
    expect(q.question('price')).toContain('合并')
    main.currentTime=5
    expect(q.update()).toBeUndefined()
    main.currentTime=7.04
    expect(q.update()?.topic).toBe('price')
    expect(q.question('follow')).toBe('已排队')
    expect(main.paused).toBe(true)
    clips[1].onended!()
    expect(clips[2].url).toMatch(/back.mp3$/)
    clips[2].onended!()
    expect(main.currentTime).toBe(7.04)
    expect(main.play).toHaveBeenCalledTimes(1)
    main.currentTime=12.71
    expect(q.update()?.topic).toBe('follow')
    const ended=clips[3].onended!
    q.stop()
    ended()
    expect(main.play).toHaveBeenCalledTimes(1)
    expect(clips[3].paused).toBe(true)
  } finally {vi.unstubAllGlobals()}
})

it('uses only played answers from this viewer for live follow-ups and never substitutes clips', async()=>{
  const played=vi.fn().mockResolvedValue('ended')
  const calls:{question:string;history:string[][]}[]=[]
  const tokens:string[]=[]
  const get=vi.fn().mockResolvedValueOnce([{value:'test-first'}]).mockResolvedValue([{value:'test-next'}])
  const fetch=vi.fn(async(_url:string,options:RequestInit)=>{
    calls.push(JSON.parse(String(options.body)))
    tokens.push(new Headers(options.headers).get('X-CSRF-Token') || '')
    return Response.json({reply:'请核对数量。',sources:['办公助手']})
  })
  const voice=vi.fn().mockResolvedValue('data:audio/wav;base64,AQ==')
  const ctl=new AbortController()
  const chat=liveChat({webContents:{executeJavaScript:played}} as unknown as BrowserWindow,
    {fetch,cookies:{get}},ctl.signal,voice,42422)
  chat.submit('手写单呢','a')
  expect(chat.submit('手写单呢','a')).toContain('合并')
  chat.submit('怎么看不清','a')
  chat.submit('那这个呢','b')
  await vi.waitFor(()=>expect(played).toHaveBeenCalledTimes(3))
  expect(chat.status()).toContain('已回答，继续讲解 · 办公助手')
  expect(calls.map(x=>x.history)).toEqual([[],[['手写单呢','请核对数量。']],[]])
  expect(tokens).toEqual(['test-first','test-next','test-next'])
  expect(get).toHaveBeenCalledWith({url:'http://127.0.0.1:42422/api/desktop/automation/live-answer',name:'csrf_token'})
  played.mockResolvedValueOnce('stopped')
  chat.submit('帮我看一下','c')
  chat.submit('刚才说了什么','c')
  await vi.waitFor(()=>expect(played).toHaveBeenCalledTimes(5))
  expect(calls[4].history).toEqual([])
  voice.mockResolvedValueOnce('语音不可用')
  chat.submit('再详细讲讲','c')
  await vi.waitFor(()=>expect(chat.status()).toContain('语音不可用'))
  expect(played).toHaveBeenCalledTimes(5)
  ctl.abort()
  expect(chat.submit('还能问吗','a')).toContain('忽略')
})

it('carries a question across the last opening pause into the platform chapter',async()=>{
  const {conversation}=await import('./resources/little-c/interaction.mjs')
  const {platform,points}=await import('./resources/little-c/platform.mjs')
  const main={currentTime:298,ended:false}
  const q=conversation(main,{},null,undefined,true)
  expect(q.question('price')).toBe('已排队')
  q.chapter(points)
  main.currentTime=0
  expect(q.status()).toContain('等待句末')
  expect(platform(0).i).toBe(0)
  expect(platform(299).i).toBe(24)
  expect(points.every((t,i)=>!platform(t).text&&platform(t+.2).i===i+1)).toBe(true)
  main.currentTime=299
  expect(q.question('trial')).toContain('即将结束')
  q.stop()
})


it.each([{cookies:[]},{cookies:[{value:''}]},{cookies:[{value:'test-first'},{value:'test-next'}]}])('does not send a live question without one usable CSRF cookie ($cookies)', async({cookies})=>{
  const fetch=vi.fn(), voice=vi.fn(), played=vi.fn()
  const ctl=new AbortController()
  const chat=liveChat({webContents:{executeJavaScript:played}} as unknown as BrowserWindow,
    {fetch,cookies:{get:vi.fn().mockResolvedValue(cookies)}},ctl.signal,voice,42422)
  chat.submit('手写单呢','a')
  await vi.waitFor(()=>expect(chat.status()).toContain('未发送'))
  expect(fetch).not.toHaveBeenCalled()
  expect(voice).not.toHaveBeenCalled()
  expect(played).not.toHaveBeenCalled()
  ctl.abort()
})
