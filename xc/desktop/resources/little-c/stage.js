import { scene } from './scene.js'
import { articulation } from './voice.mjs'

const ready=scene(), voice=articulation(), silence=new Float32Array(1)
window.stageReady=ready.then(()=>true,()=>false)
const show=await ready
let current,last=0
function tick(ms){
  if(ms-last>=15){
    const dt=Math.min(.08,(ms-last)/1000)
    last=ms
    let caption='欢迎来到直播间，想看什么尽管说。'
    if(current){
      const {audio,analyser,samples,lines}=current
      analyser.getFloatTimeDomainData(samples)
      if(audio.duration>0)caption=lines[Math.min(lines.length-1,Math.floor(audio.currentTime/audio.duration*lines.length))]
    }
    const [open,round]=voice(current?.samples||silence,current?.rate||24000,dt)
    show.draw(ms*.001,open,round,caption)
  }
  requestAnimationFrame(tick)
}
window.gesture=name=>name==='idle'?show.motion.clear():show.motion.request(name)
window.silence=()=>{current?.finish('stopped');show.motion.clear()}
window.narrate=(text,uri,gesture)=>new Promise(resolve=>{
  current?.finish('stopped')
  const audio=new Audio(uri), context=new AudioContext(), analyser=context.createAnalyser()
  analyser.fftSize=context.sampleRate>=44100?2048:1024
  context.createMediaElementSource(audio).connect(analyser).connect(context.destination)
  function finish(state){
    if(current?.audio!==audio)return
    current=null;audio.pause();context.close();resolve(state)
  }
  const lines=text.match(/.{1,20}(?:[，。！？、；]|$)|.{1,20}/gu)||[text]
  current={audio,finish,lines,analyser,rate:context.sampleRate,samples:new Float32Array(analyser.fftSize)}
  audio.onended=()=>finish('ended')
  audio.onerror=()=>finish('error')
  audio.onplaying=()=>{if(gesture&&current?.audio===audio)window.gesture(gesture)}
  context.resume().then(()=>audio.play()).catch(()=>finish('error'))
})
requestAnimationFrame(tick)
