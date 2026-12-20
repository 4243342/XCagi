import { scene } from './scene.js'
import { linesFor } from './acting.mjs'
import { articulation } from '../../dist/live-voice.mjs'

const ready=scene(), voice=articulation(), silence=new Float32Array(1)
window.stageReady=ready.then(()=>true,()=>false)
const show=await ready
const tempo={joy:1.035,shy:.943,ponder:.958,focus:.975,surprise:1.045,curious:1.015}
let current,last=0,mood='auto'
function tick(ms){
  if(ms-last>=15){
    const dt=Math.min(.08,(ms-last)/1000)
    last=ms
    let text=''
    if(current){
      const {audio,analyser,samples,line}=current
      analyser.getFloatTimeDomainData(samples)
      if(audio.duration>0)text=line(audio.currentTime/audio.duration)
    }
    const [open,round,pitch,force]=voice(current?.samples||silence,current?.rate||24000,dt)
    const state=show.draw(ms*.001,open,round,text||'欢迎来到直播间，想看什么尽管说。','idle',ms*.001,undefined,{mood,text,pitch,force,cue:current?.cue,elapsed:current?.audio.currentTime})
    if(current&&current.state!==state){
      current.audio.playbackRate=tempo[state]||1
      current.state=state
    }
  }
  requestAnimationFrame(tick)
}
window.direct=show.direct
window.emote=name=>{mood=name}
window.gesture=name=>name==='idle'?show.motion.clear():show.motion.request(name)
window.silence=()=>{current?.finish('stopped');show.motion.clear();show.stop()}
window.narrate=(text,uri,gesture)=>new Promise(resolve=>{
  current?.finish('stopped')
  const audio=new Audio(uri), context=new AudioContext(), analyser=context.createAnalyser()
  audio.preservesPitch=true
  analyser.fftSize=context.sampleRate>=44100?2048:1024
  context.createMediaElementSource(audio).connect(analyser).connect(context.destination)
  function finish(state){
    if(current?.audio!==audio)return
    if(!gesture||state==='error')show.stop()
    current=null;audio.pause();context.close();resolve(state)
  }
  current={audio,finish,line:linesFor(text),analyser,rate:context.sampleRate,samples:new Float32Array(analyser.fftSize)}
  audio.onended=()=>finish('ended')
  audio.onerror=()=>finish('error')
  audio.onplaying=()=>{
    if(current?.audio===audio&&!current.cue){
      current.cue=gesture||'narrate'
      if(gesture)window.gesture(gesture)
    }
  }
  context.resume().then(()=>audio.play()).catch(()=>finish('error'))
})
requestAnimationFrame(tick)
