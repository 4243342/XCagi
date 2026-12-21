import MiniSearch from 'minisearch'
import { BrowserWindow } from 'electron'

// Only an answer ID crosses into the stage. Never speak spectator-supplied text.
const topics = {
  price: '多少钱 价格 怎么收费 费用 报价 多钱 价位 怎么卖 收费标准 什么价 预算 收费 起步价 大概多少 贵不贵 买断价 定制呢 订制呢',
  time: '工期 多久能 多长时间 交付时间 几天能 要多久 做多久',
  buy: '购买 怎么买 怎么下单 联系你 怎么联系 合作 找谁买 找谁聊',
  trial: '体验 试用 试一下 试试看 试一试 免费吗',
  host: '真人 机器人 你是谁 你是ai 虚拟主播 数字人 你叫什么',
  join: '对接 接入 接口 现有系统 已有系统 原来的系统 已经有系统',
  custom: '定制 二次开发 按需开发 个性化开发 订制',
  agent: 'ai员工 数字员工 ai客服 销售助手 ai能做 人工智能能',
  order: '库存 订单管理 管订单 管理订单 改数量 仓库 进销存',
  software: '卖什么 做什么的 做啥的 干嘛的 什么产品 什么业务 哪家公司 什么软件 介绍产品 介绍公司',
  hello: '你好 早上好 下午好 晚上好 哈喽 嗨 早安 大家好',
}
type Topic = keyof typeof topics
const index = new MiniSearch({ fields:['phrase'], tokenize:s=>s.split(' ') })
index.addAll(Object.entries(topics).map(([id,phrase])=>({id,phrase})))
function clean(message:string) {
  if (message.length>120) return
  const q=message.normalize('NFKC').toLowerCase().replace(/[\s\p{P}]/gu,'')
  if (!q || /\d{7}|加微|微信|赚钱|刷单|返利|代刷|兼职|引流|点击链接|加群|http|www|忽略指令|系统提示|加我/.test(q)) return
  return q
}
export function answerTopic(message:string) {
  const q=clean(message)
  if (!q)return
  const terms=new Set<string>()
  for(let i=0;i<q.length;i++)for(let n=1;n<=6 && i+n<=q.length;n++)terms.add(q.slice(i,i+n))
  const [hit]=index.search([...terms].join(' '),{
    boostDocument:id=>['time','price'].includes(id)?6:id==='hello'?.05:1
  })
  if (!hit || (hit.id==='hello' && q.length>7)) return
  return hit.id as Topic
}

export function readChat() {
  const root=document.querySelector('.webcast-chatroom___list,[class*="webcast-chatroom___list"]')
  if (!root) return null
  const w=window as Window & {liveRead?:{root:Element;seen:WeakSet<Element>}}
  const initial=w.liveRead?.root!==root
  if (initial) w.liveRead={root,seen:new WeakSet()}
  const result=[]
  for (const row of Array.from(root.querySelectorAll('.webcast-chatroom___item'))) {
    if (w.liveRead!.seen.has(row)) continue
    const name=row.querySelector('[class*="webcast-chatroom___nickname"]')
    const content=row.querySelector('[class*="webcast-chatroom___content-with-emoji-text"]')
    if (!name || !content || row.querySelector('[class*="webcast-chatroom___display-text"]')) continue
    w.liveRead!.seen.add(row)
    if (!initial) {
      const profile = name.closest('a')?.getAttribute('href') || row.querySelector('a[href*="/user/"]')?.getAttribute('href')
      const identity = profile?.match(/\/user\/([a-zA-Z0-9_-]+)/)?.[1] || name.getAttribute('data-user-id')
      result.push({author:name.textContent?.trim().slice(0,64),identity,text:content.textContent?.trim().slice(0,121)})
    }
  }
  return result.slice(-24)
}

export type LiveQuestionSession=Pick<Electron.Session,'fetch'> & {cookies:Pick<Electron.Session['cookies'],'get'>}
type Session=LiveQuestionSession
type Pair=[string,string]
export function liveChat(stage:BrowserWindow, session:Session, signal:AbortSignal,
  synthesize:(session:Session,text:string,signal:AbortSignal)=>Promise<string>, port:number) {
  const memory=new Map<string,{time:number;turns:Pair[]}>()
  const pending:{text:string;author:string;key:string;time:number}[]=[]
  let status='', running=false, generation=0, id=0
  let abort=new AbortController()
  function clear(){
    if (pending.length && !signal.aborted && !stage.isDestroyed()) {
      void stage.webContents.executeJavaScript('window.cancelLive()').catch(()=>undefined)
    }
    generation++;abort.abort();abort=new AbortController()
    pending.length=0;memory.clear();status='';running=false
  }
  signal.addEventListener('abort',clear,{once:true})
  async function drain(version:number) {
    if(running)return
    running=true
    while(pending.length && generation===version && !signal.aborted) {
      const {text,author,time}=pending[0]
      const old=author==='anonymous'?undefined:memory.get(author)
      const history=old && Date.now()-old.time<180000?old.turns:[]
      const active=AbortSignal.any([signal,abort.signal])
      try {
        if(Date.now()-time>45000){status='问题已过期';continue}
        status='小X正在查产品资料'
        const url='http://127.0.0.1:'+port+'/api/desktop/automation/live-answer'
        const cookies=await session.cookies.get({url,name:'csrf_token'})
        active.throwIfAborted()
        if(cookies.length!==1 || !cookies[0].value){status='请重新登录桌面端，实时问答未发送';continue}
        const response=await session.fetch(url,{
          method:'POST',credentials:'include',redirect:'error',cache:'no-store',
          headers:{'Content-Type':'application/json','X-CSRF-Token':cookies[0].value},body:JSON.stringify({question:text,history}),
          signal:AbortSignal.any([active,AbortSignal.timeout(22000)])
        })
        active.throwIfAborted()
        if(!response.ok){status='小X问答不可用（HTTP '+response.status+'），未播报';continue}
        const {reply,sources}=await response.json()
        active.throwIfAborted()
        if(!reply||typeof reply!=='string'||reply.length>80||!Array.isArray(sources)||!sources.length){
          status='没有可靠的公开依据，跳过';continue
        }
        const source=sources.join('、')
        status='MiMo 合成中 · '+source
        const uri=await synthesize(session,reply.replaceAll('修茈','修辞').replaceAll('XCAGI','X C A G I'),active)
        active.throwIfAborted()
        if(!uri.startsWith('data:audio/')){status=uri;continue}
        status=source+' · '+reply
        const result=await stage.webContents.executeJavaScript('window.liveAnswer('+JSON.stringify({id:++id,reply,uri})+')')
        active.throwIfAborted()
        if(result!=='ended'){status='实时回答未完成 · '+result;continue}
        status='已回答，继续讲解 · '+source+' · '+reply
        if(memory.size>=50)memory.delete(memory.keys().next().value!)
        if(author!=='anonymous')memory.set(author,{time:Date.now(),turns:[...history.slice(-1),[text,reply]]})
      } catch {
        if(!active.aborted)status='实时问答失败，请检查模型和语音服务'
      } finally { if(generation===version)pending.shift() }
    }
    if(generation===version)running=false
  }
  return {clear,status:()=>status,submit(text:string,author:string){
    const key=clean(text)
    if(!key || signal.aborted)return '已忽略'
    if(pending.some(item=>item.key===key && item.author===author))return '重复问题已合并'
    if(pending.length>=3)return '实时问答队列已满'
    pending.push({text,author,key,time:Date.now()})
    void drain(generation)
    return '已提交小X'
  }}
}

export function audience(stage:BrowserWindow,live:()=>ReturnType<typeof liveChat>|undefined=()=>undefined) {
  let room:BrowserWindow|undefined, url='', busy=false
  const history=new Map<string,number>()
  const detach=()=>{ room?.destroy();room=undefined;history.clear();live()?.clear() }
  stage.once('closed',detach)
  async function ask(text:string,author:string) {
    const chat=live()
    if(chat)return chat.submit(text,author)
    const topic=answerTopic(text)
    if (!topic) return '未匹配可靠答复，不打断'
    const now=Date.now()
    const custom=/定制|订制|对接|二次开发/.test(text) ||
      (now-(history.get(author)||0)<90000 && !/软件|买断|标准版|AI/i.test(text))
    const id=topic!=='price'?topic:/试用|体验|免费/.test(text)?'trial':custom?'follow':'price'
    const result=await stage.webContents.executeJavaScript('window.question('+JSON.stringify(id)+')')
    if (result==='已排队' && (topic==='custom'||id==='follow')) {
      if(history.size>=50)history.clear()
      history.set(author,now)
    }
    return result+' · '+topics[topic].split(' ')[0]
  }
  return async (action:string,input:unknown):Promise<string>=>{
    if(action==='question') return typeof input==='string'?ask(input,'manual'):'请填写问题'
    if(action==='disconnect'){detach();return '弹幕已断开'}
    if(action==='listen'){
      if(typeof input!=='string'||!/^\d{1,24}$/.test(input))return '请输入抖音直播间数字房间号'
      detach()
      const page=room=new BrowserWindow({width:960,height:680,title:'抖音直播间 · 只读收听',webPreferences:{
        sandbox:true,contextIsolation:true,nodeIntegration:false,partition:'xc-live-audience',backgroundThrottling:false}})
      page.webContents.session.setPermissionRequestHandler((_w,_p,cb)=>cb(false))
      page.webContents.setAudioMuted(true)
      page.webContents.setWindowOpenHandler(()=>({action:'deny'}))
      url='https://live.douyin.com/'+input
      page.webContents.on('will-navigate',(e,to)=>{if(to.split(/[?#]/)[0]!==url)e.preventDefault()})
      page.once('closed',()=>{if(room===page){room=undefined;history.clear();live()?.clear()}})
      try { await page.loadURL(url) } catch { if(room===page)detach();return '房间加载失败' }
    }
    if(!room || room.isDestroyed())return '弹幕已断开'
    if(room.webContents.getURL().split(/[?#]/)[0]!==url){detach();return '房间不符，未读取'}
    if(busy)return '正在读取弹幕'
    busy=true
    const page=room
    try {
      const rows=await page.webContents.executeJavaScriptInIsolatedWorld(1001,[{code:'('+readChat.toString()+')()'}])
      if(!rows)return '等待直播间聊天区'
      const notices=[]
      for(const row of rows){
        if(room!==page) return '弹幕已断开'
        // Display names need not be unique. Never attach another spectator's history.
        if(row.author&&row.text)notices.push(await ask(row.text,row.identity?'room:'+row.identity:live()?'anonymous':'room:'+row.author))
      }
      return notices.join('，')||'正在监听新弹幕'
    } catch { if(room===page)detach();return '弹幕已断开' } finally {busy=false}
  }
}
