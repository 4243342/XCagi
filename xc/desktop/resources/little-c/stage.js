import { scene } from './scene.js'
import { linesFor } from './acting.mjs'
import { articulation } from '../../dist/live-voice.mjs'

import {conversation} from './interaction.mjs'
import {opening,paintOpening} from './opening.mjs'
import {platform,points} from './platform.mjs'
import {coursePrograms} from './course.mjs'
const ready=scene(), voice=articulation(), silence=new Float32Array(1)
window.stageReady=ready.then(()=>true,()=>false)
const show=await ready
const tempo={joy:1.035,shy:.943,ponder:.958,focus:.975,surprise:1.045,curious:1.015}
let current,last=0,mood='auto',cardCanvas,cardCtx,cardsOn=false,hideTimer
function updateCards(part){
  const layer=document.getElementById('scene')
  if(!layer)return
  if(part){
    if(!cardCanvas){cardCanvas=document.createElement('canvas');cardCanvas.width=1600;cardCanvas.height=900;cardCtx=cardCanvas.getContext('2d')}
    if(cardCanvas.parentElement!==layer){
      for(const video of layer.querySelectorAll('video')){video.pause();video.remove()}
      layer.appendChild(cardCanvas)
    }
    paintOpening(cardCtx,part)
    clearTimeout(hideTimer)
    if(!cardsOn){cardsOn=true;requestAnimationFrame(()=>layer.classList.add('on'))}
  }else if(cardsOn){
    cardsOn=false
    layer.classList.remove('on')
    hideTimer=setTimeout(()=>{if(!layer.classList.contains('on')&&cardCanvas){cardCanvas.remove();cardCanvas=undefined}},650)
  }
}
function tick(ms){
  if(ms-last>=15){
    const dt=Math.min(.08,(ms-last)/1000)
    last=ms
    const response=current?.dialog?.update()
    const part=current?.intro?current.intro(current.audio.currentTime):null
    updateCards(part)
    let text=response?.text??part?.text??''
    if(current){
      const {audio,analyser,samples,line}=current
      analyser.getFloatTimeDomainData(samples)
      if(!part&&audio.duration>0)text=line(audio.currentTime/audio.duration)
    }
    const [open,round,pitch,force]=voice(current?.samples||silence,current?.rate||24000,dt)
    const state=show.draw(ms*.001,open,round,part?text:text||'欢迎来到直播间，想看什么尽管说。',response?'idle':part?.gesture??'idle',response?ms*.001:part?.age??ms*.001,undefined,{mood,text,pitch,force,opening:part,answering:!!response,cue:part?'narrate':current?.cue,elapsed:current?.audio.currentTime})
    if(current&&!part&&current.state!==state){
      current.audio.playbackRate=tempo[state]||1
      current.state=state
    }
  }
  requestAnimationFrame(tick)
}
window.direct=show.direct
window.emote=name=>{mood=name}
window.gesture=name=>name==='idle'?show.motion.clear():show.motion.request(name)
let course
window.silence=()=>{
  current?.finish('stopped')
  if(course){course.stopped=true;course.video?.pause();course.resolve?.('stopped');show.clearVideo();course=undefined}
  show.motion.clear();show.stop()
}
window.cancelLive=()=>current?.dialog?.cancelLive()
window.liveAnswer=payload=>current?.dialog?.live(payload)??'讲解已结束'
window.question=id=>current?.dialog?.question(id)??'请先播放讲解'
window.dialogStatus=()=>current?.dialog?.status()??''
const lesson=new URL('./platform.mp3',import.meta.url).href
async function playCourse(program='product'){
  const files=coursePrograms[program]||coursePrograms.product
  const shot='full'
  const c=course={stopped:false,video:null}
  for(const file of files){
    if(c.stopped)return 'stopped'
    let video
    try{video=await show.play(new URL('./course/'+file,import.meta.url).href,shot)}
    catch{return 'error'}
    c.video=video
    const state=await new Promise(resolve=>{
      c.resolve=resolve
      video.onended=()=>resolve('ended')
      video.onerror=()=>resolve('error')
    })
    c.resolve=undefined
    if(c.stopped)return 'stopped'
    if(state!=='ended')return 'error'
  }
  show.clearVideo()
  if(course===c)course=undefined
  return 'ended'
}
window.opening=mode=>{
  const program=mode==='website'?'product':mode==='website-demo'?'demo':mode
  if(coursePrograms[program])return playCourse(program)
  return window.narrate('',mode==='platform'?lesson:new URL('./opening.mp3',import.meta.url).href,'',mode==='platform'?platform:opening,mode==='both')
}
window.narrate=(text,uri,gesture,intro,chain)=>new Promise(resolve=>{
  current?.finish('stopped')
  const audio=new Audio(uri), context=new AudioContext(), analyser=context.createAnalyser()
  audio.preservesPitch=true
  analyser.fftSize=context.sampleRate>=44100?2048:1024
  context.createMediaElementSource(audio).connect(analyser).connect(context.destination)
  function finish(state){
    if(current?.audio!==audio)return
    if(!gesture||state==='error')show.stop()
    current.dialog?.stop()
    current=null;audio.pause();context.close();resolve(state)
  }
  current={audio,intro,finish,line:linesFor(text),analyser,rate:context.sampleRate,samples:new Float32Array(analyser.fftSize)}
  if(intro)current.dialog=conversation(audio,context,analyser,intro===platform?points:undefined,chain)
  audio.onended=()=>{
    if(current?.audio!==audio)return
    if(!chain||current.intro===platform)return finish('ended')
    current.intro=platform
    current.dialog.chapter(points)
    audio.src=lesson
    audio.play().catch(()=>finish('error'))
  }
  audio.onerror=()=>finish('error')
  audio.onplaying=()=>{
    if(current?.audio===audio&&!current.cue){
      current.cue=gesture||'narrate'
      if(gesture)window.gesture(gesture)
    }
  }
  context.resume().then(()=>audio.play()).catch(()=>finish('error'))
})
const clock=document.getElementById('clock')
function tickClock(){
  if(!clock)return
  const now=new Date(),zone={timeZone:'Asia/Shanghai'}
  clock.firstElementChild.textContent=now.toLocaleDateString('zh-CN',{...zone,month:'long',day:'numeric',weekday:'short'})
  clock.lastElementChild.textContent=now.toLocaleTimeString('zh-CN',{...zone,hour12:false,hour:'2-digit',minute:'2-digit',second:'2-digit'})
}
tickClock();setInterval(tickClock,1000)
requestAnimationFrame(tick)
