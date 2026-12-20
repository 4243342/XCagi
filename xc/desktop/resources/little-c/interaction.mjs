import {linesFor} from './acting.mjs'
import {answers,breaks as introBreaks} from './answers.mjs'

export function conversation(main,context,analyser,breaks=introBreaks,chain=false){
  const pending=[], recent=new Map()
  let next=0, threshold=0, player, reply, stopped=false, last=''
  const ending=()=>stopped||(!chain&&(main.ended||main.currentTime>breaks.at(-1)))
  function question(id){
    if(!Object.hasOwn(answers,id)||id==='back')return '问题类型未知'
    if(ending())return '本段即将结束'
    const topic=id
    const now=performance.now()
    if(pending.some(q=>q.topic===topic)||reply?.topic===topic||now-(recent.get(topic)??-Infinity)<60000)return '重复问题已合并'
    const priority=['buy','price','follow','time'].includes(topic)?2:topic==='hello'?0:1
    const row={id,topic,priority,expires:now+(['price','follow','trial'].includes(id)?75000:45000)}
    pending.push(row)
    pending.sort((a,b)=>b.priority-a.priority)
    if(pending.length>3&&pending.pop()===row)return '队列已满'
    return '已排队'
  }
  function live({id,reply:text,uri}){
    if(ending())return '本段即将结束'
    if(pending.length>=3)return '队列已满'
    return new Promise(done=>pending.push({id:'live',topic:'live'+id,uri,line:linesFor(text),done,priority:1,expires:performance.now()+45000}))
  }
  let watchdog
  function release(){
    clearTimeout(watchdog)
    if(player){player.onerror=player.onended=null;player.pause();player=null}
  }
  function resume(message){
    release()
    if(stopped)return
    threshold=main.currentTime+5
    reply?.done?.(message.startsWith('已回答')?'ended':'error')
    reply=null
    last=message
    main.play().catch(()=>main.onerror?.())
  }
  function play(id){
    release()
    const audio=player=new Audio(id==='live'?reply.uri:new URL('./answers/'+id+'.mp3',import.meta.url).href)
    reply.lines=answers[id]
    reply.dynamic=id==='live'
    const failed=()=>{if(player===audio)resume('答复音频失败，已恢复开场')}
    watchdog=setTimeout(failed,id==='live'?36000:22000)
    audio.onerror=failed
    audio.onended=()=>{
      if(player!==audio)return
      if(id==='back')resume('已回答，继续讲解')
      else play('back')
    }
    try {
      context.createMediaElementSource(audio).connect(analyser)
      audio.play().catch(failed)
    } catch { failed() }
  }
  function update(){
    const t=main.currentTime
    while(next<breaks.length && breaks[next]<=t){
      const point=breaks[next++]
      if(stopped||reply||point<threshold||t-point>.12||main.paused)continue
      while(pending.length && pending[0].expires<performance.now())pending.shift().done?.('expired')
      if(!pending.length)continue
      reply=pending.shift()
      recent.set(reply.topic,performance.now())
      main.pause()
      play(reply.id)
    }
    if(!reply)return
    if(reply.dynamic)return {text:player.duration?reply.line(player.currentTime/player.duration):'',topic:reply.topic}
    return {text:reply.lines.find(([end])=>player.currentTime<end)?.[1]||'',topic:reply.topic}
  }
  function cancelLive(){
    for(let i=pending.length-1;i>=0;i--)if(pending[i].done)pending.splice(i,1)[0].done('stopped')
    if(reply?.done)resume('互动已取消')
  }
  return {live,cancelLive,question,update,
    chapter(points){chain=false;breaks=points;next=threshold=0},
    status:()=>reply?'正在回答':pending.length?'等待句末 · '+pending.length+' 个问题':last,
    stop(){stopped=true;release();reply?.done?.('stopped');pending.splice(0).forEach(q=>q.done?.('stopped'))}}
}
