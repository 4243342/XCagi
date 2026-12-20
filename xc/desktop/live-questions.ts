import MiniSearch from 'minisearch'
import { BrowserWindow } from 'electron'

// Only an answer ID crosses into the stage. Never speak spectator-supplied text.
const topics = {
  price: '多少钱 价格 怎么收费 费用 报价 多钱 价位 怎么卖 收费标准 什么价 预算',
  time: '工期 多久能 多长时间 交付时间 几天能 要多久 做多久',
  buy: '购买 怎么买 怎么下单 联系你 怎么联系 合作 找谁买 找谁聊',
  trial: '体验 试用 试一下 试试看 试一试',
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
export function answerTopic(message:string) {
  if (message.length>120) return
  const q=message.normalize('NFKC').toLowerCase().replace(/[\s\p{P}]/gu,'')
  if (!q || /\d{7}|加微|微信|赚钱|刷单|返利|代刷|兼职|引流|点击链接|加群|http|www|忽略指令|系统提示|加我/.test(q)) return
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
    if (!initial) result.push({author:name.textContent?.trim().slice(0,64),text:content.textContent?.trim().slice(0,121)})
  }
  return result.slice(-24)
}

export function audience(stage:BrowserWindow) {
  let room:BrowserWindow|undefined, url='', busy=false
  const history=new Map<string,number>()
  const detach=()=>{ room?.destroy();room=undefined;history.clear() }
  stage.once('closed',detach)
  async function ask(text:string,author:string) {
    const topic=answerTopic(text)
    if (!topic) return '未匹配可靠答复，不打断'
    const now=Date.now()
    const id=topic==='price' && (now-(history.get(author)||0)<90000 || /定制|订制/.test(text)) ? 'follow' : topic
    const result=await stage.webContents.executeJavaScript('window.question('+JSON.stringify(id)+')')
    if (result==='已排队' && topic==='custom') {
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
      page.once('closed',()=>{if(room===page)room=undefined})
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
        if(row.author&&row.text)notices.push(await ask(row.text,'room:'+row.author))
      }
      return notices.join('，')||'正在监听新弹幕'
    } catch { if(room===page)detach();return '弹幕已断开' } finally {busy=false}
  }
}
