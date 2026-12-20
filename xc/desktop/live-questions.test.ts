import {it,expect,vi} from 'vitest'
import {answerTopic,audience} from './live-questions'
import type {BrowserWindow} from 'electron'
vi.mock('electron',()=>({}))
it.each([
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
    expect(main.paused).toBe(true)
    clips[1].onended!()
    expect(clips[2].url).toMatch(/back.mp3$/)
    clips[2].onended!()
    expect(main.currentTime).toBe(7.04)
    expect(main.play).toHaveBeenCalledTimes(1)
    main.currentTime=12.71
    expect(q.update()?.topic).toBe('hello')
    const ended=clips[3].onended!
    q.stop()
    ended()
    expect(main.play).toHaveBeenCalledTimes(1)
    expect(clips[3].paused).toBe(true)
  } finally {vi.unstubAllGlobals()}
})
